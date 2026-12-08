"""The auto-approval boundaries the worker applies after fraud scoring."""

from __future__ import annotations

import pytest
from conftest import low_risk_fraud, settings

from claims_worker import rules

CLAIM = {"claim_id": "CP-1", "total_claimed_amount": 1281.4, "claim_type": "bumper_dent"}
POLICY = {
    "policy_number": "POL-1",
    "vin": "1HGCR2F83HA120491",
    "effective_date": "2025-01-01",
    "expiration_date": "2026-06-01",
    "status": "active",
}
INCIDENT = {"date": "2026-01-10", "claim_type": "bumper_dent"}
EXTRACTION = {
    "status": "success",
    "confidence": 0.98,
    "vin_match_status": "match",
    "financials": {"declared_total": 1281.4, "mathematically_reconciled": True},
}
RULE = [
    {
        "rule_code": "BUMPER-2000",
        "max_claim_amount": 2000,
        "max_fraud_score": 29,
        "allowed_claim_types": ["bumper_dent"],
    }
]


def evaluate(**overrides):
    kwargs = {
        "claim": CLAIM,
        "policy": POLICY,
        "incident": INCIDENT,
        "extractions": [EXTRACTION],
        "line_items": [],
        "fraud": low_risk_fraud(),
        "fraud_failed": False,
        "settings": settings(),
        "rules": RULE,
    }
    kwargs.update(overrides)
    return rules.evaluate(**kwargs)


def test_a_clean_claim_is_auto_approved():
    decision = evaluate()

    assert decision["approved"] is True
    assert decision["status"] == "auto_approved"
    assert decision["reasons"] == []
    assert decision["rule_code"] == "BUMPER-2000"
    assert decision["claimed_amount"] == 1281.4


def test_an_amount_over_the_cap_is_escalated():
    expensive = {
        **EXTRACTION,
        "financials": {"declared_total": 2500.0, "mathematically_reconciled": True},
    }
    decision = evaluate(claim={**CLAIM, "total_claimed_amount": 2500.0}, extractions=[expensive])

    assert decision["approved"] is False
    assert decision["status"] == "manual_review"
    assert decision["primary_reason"] == "claim_amount_exceeds_cap"


def test_a_fraud_agent_failure_fails_safe():
    decision = evaluate(fraud=None, fraud_failed=True)

    assert decision["approved"] is False
    assert "fraud_agent_failed" in decision["reasons"]


def test_a_fraud_score_at_the_threshold_is_escalated():
    fraud = {**low_risk_fraud(), "composite_score": 29}

    assert "fraud_score_exceeds_threshold" in evaluate(fraud=fraud)["reasons"]


def test_duplicate_and_exif_flags_escalate():
    fraud = {
        **low_risk_fraud(),
        "explainability_flags": [
            {"code": "DUPLICATE_PHOTO_MATCH", "severity": "critical"},
            {"code": "EXIF_TIMESTAMP_ANOMALY", "severity": "warning"},
            {"code": "EXIF_LOCATION_ANOMALY", "severity": "warning"},
            {"code": "ESTIMATE_MATH_MISMATCH", "severity": "warning"},
        ],
    }
    decision = evaluate(fraud=fraud)

    assert decision["reasons"] == [
        "duplicate_photo_match",
        "exif_timestamp_anomaly",
        "exif_location_anomaly",
        "estimate_math_mismatch",
    ]


def test_an_inactive_policy_is_escalated():
    decision = evaluate(policy={**POLICY, "status": "cancelled"})

    assert "policy_not_active" in decision["reasons"]


def test_an_incident_outside_the_policy_period_is_escalated():
    decision = evaluate(incident={**INCIDENT, "date": "2027-01-10"})

    assert "policy_not_active" in decision["reasons"]


def test_bodily_injury_phi_is_escalated():
    decision = evaluate(claim={**CLAIM, "phi_present": True})

    assert "bodily_injury_phi_present" in decision["reasons"]


def test_a_quarantined_document_is_escalated():
    extraction = {
        "status": "phi_quarantined",
        "contains_phi": True,
        "line_items": [],
        "financials": {},
        "confidence": None,
    }
    decision = evaluate(extractions=[extraction])

    assert "bodily_injury_phi_present" in decision["reasons"]
    assert "extraction_missing" in decision["reasons"]


def test_a_vin_mismatch_is_escalated():
    decision = evaluate(extractions=[{**EXTRACTION, "vin_match_status": "mismatch"}])

    assert "vin_mismatch" in decision["reasons"]


def test_an_unreadable_document_is_escalated():
    extraction = {
        "status": "unreadable",
        "confidence": 0.0,
        "vin_match_status": "not_found",
        "financials": {},
    }
    decision = evaluate(extractions=[extraction])

    assert decision["reasons"] == ["extraction_unreadable", "low_extraction_confidence"]


def test_low_confidence_is_escalated():
    decision = evaluate(extractions=[{**EXTRACTION, "confidence": 0.7, "status": "low_confidence"}])

    assert "low_extraction_confidence" in decision["reasons"]


def test_an_unreconciled_estimate_is_escalated():
    extraction = {
        **EXTRACTION,
        "financials": {"declared_total": 1500.0, "mathematically_reconciled": False},
    }

    assert "estimate_math_mismatch" in evaluate(extractions=[extraction])["reasons"]


def test_no_parseable_extraction_blocks_approval():
    notes_only = [
        {"status": "not_parsed", "line_items": [], "financials": {}},
        {"status": "not_parsed", "line_items": [], "financials": {}},
    ]
    decision = evaluate(extractions=notes_only)

    assert decision["reasons"] == ["extraction_missing"]


def test_the_rule_matching_the_claim_type_wins_and_is_capped_by_the_system_ceiling():
    rule_set = [
        {"rule_code": "GLASS-1500", "max_claim_amount": 1500, "max_fraud_score": 25,
         "allowed_claim_types": ["windshield"]},
        {"rule_code": "BUMPER-9000", "max_claim_amount": 9000, "max_fraud_score": 20,
         "allowed_claim_types": ["bumper_dent"]},
    ]
    decision = evaluate(rules=rule_set)

    assert decision["rule_code"] == "BUMPER-9000"
    assert decision["max_claim_amount"] == 5000.0
    assert decision["max_fraud_score"] == 20.0


def test_without_rules_the_environment_defaults_apply():
    decision = evaluate(rules=[])

    assert decision["rule_code"] == "default"
    assert decision["max_claim_amount"] == 2000.0
    assert decision["approved"] is True


def test_the_estimate_total_is_preferred_over_the_claim_figure():
    assert rules.claimed_amount({"total_claimed_amount": 999.0}, [EXTRACTION], []) == 1281.4


def test_the_claim_figure_is_used_without_an_estimate():
    extraction = {**EXTRACTION, "financials": {"declared_total": None}}
    assert rules.claimed_amount({"total_claimed_amount": 640.0}, [extraction], []) == 640.0


def test_line_items_are_the_last_resort():
    assert rules.claimed_amount({}, [], [{"amount": 100.0}, {"amount": 25.5}]) == 125.5


@pytest.mark.parametrize(
    "policy,incident,expected",
    [
        ({"effective_date": "2025-01-01", "expiration_date": "2026-06-01"}, {"date": "2025-06-01"}, True),
        ({"effective_date": "2025-01-01"}, {"date": "2024-12-31"}, False),
        ({}, {"date": "2025-06-01"}, True),
    ],
)
def test_policy_coverage_window(policy, incident, expected):
    assert rules.policy_covers(policy, incident) is expected
