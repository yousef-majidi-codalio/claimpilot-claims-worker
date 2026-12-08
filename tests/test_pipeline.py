"""The pipeline end to end, with the fraud agent stubbed."""

from __future__ import annotations

from conftest import FakeFraudClient, estimate_text, job_payload, low_risk_fraud

from claims_worker import parsing
from claims_worker.clients import PeerError
from claims_worker.pipeline import Pipeline


def test_a_low_risk_claim_is_auto_approved(pipeline: Pipeline):
    result = pipeline.process({"payload": job_payload()}, job_id="job-1")

    assert result["status"] == "completed"
    assert result["claim_id"] == "CP-10001"
    assert result["decision"]["approved"] is True
    assert result["decision"]["status"] == "auto_approved"
    assert result["decision"]["reasons"] == []
    assert result["fraud"]["score"] == 12
    assert result["fraud"]["agent_status"] == "completed"
    assert len(result["line_items"]) == 3
    assert result["extractions"][0]["status"] == "success"


def test_the_fraud_agent_receives_the_parsed_estimate(pipeline: Pipeline, fraud_client: FakeFraudClient):
    pipeline.process({"payload": job_payload()})

    request = fraud_client.calls[0]
    assert request["claim_id"] == "CP-10001"
    assert request["claim_amount"] == 1281.4
    assert request["document_confidence"] == 0.98
    assert request["extracted_vin"] == "1HGCR2F83HA120491"
    assert request["extraction_variance"] == 0.0
    assert len(request["line_items"]) == 3
    assert request["tool_inputs"]["get_regional_labor_rate_benchmarks"]["vehicle_make"] == "Honda"


def test_a_fraud_agent_failure_routes_the_claim_to_an_adjuster(config):
    pipeline = Pipeline(config, FakeFraudClient(error=PeerError("agent unreachable")))

    result = pipeline.process({"payload": job_payload()})

    assert result["decision"]["approved"] is False
    assert result["decision"]["status"] == "manual_review"
    assert "fraud_agent_failed" in result["decision"]["reasons"]
    assert result["fraud"]["agent_status"] == "failed"
    assert result["fraud"]["score"] is None
    assert "unreachable" in result["fraud"]["error"]


def test_an_expensive_claim_is_not_auto_approved(pipeline: Pipeline):
    payload = job_payload(
        documents=[
            {
                "id": 11,
                "document_type": "repair_estimate",
                "is_phi": False,
                "text": estimate_text(part_cost="4200.00", total="4861.40"),
            }
        ]
    )

    result = pipeline.process({"payload": payload})

    assert result["decision"]["approved"] is False
    assert result["decision"]["primary_reason"] == "claim_amount_exceeds_cap"


def test_a_phi_document_blocks_auto_approval_and_leaks_no_line_items(pipeline: Pipeline):
    payload = job_payload(
        documents=[
            {
                "id": 11,
                "document_type": "repair_estimate",
                "is_phi": False,
                "text": estimate_text(),
            },
            {
                "id": 12,
                "document_type": "medical_bill",
                "is_phi": True,
                "text": "CPT 72040 emergency evaluation",
            },
        ]
    )

    result = pipeline.process({"payload": payload})

    assert result["decision"]["approved"] is False
    assert "bodily_injury_phi_present" in result["decision"]["reasons"]
    quarantined = result["extractions"][1]
    assert quarantined["status"] == "phi_quarantined"
    assert quarantined["line_items"] == []
    assert any("quarantined" in note for note in result["notes"])


def test_an_unreadable_estimate_is_escalated(pipeline: Pipeline):
    payload = job_payload(
        documents=[{"id": 11, "document_type": "repair_estimate", "text": "scan too faint"}]
    )

    result = pipeline.process({"payload": payload})

    assert "extraction_unreadable" in result["decision"]["reasons"]
    assert any("could not be read" in note for note in result["notes"])


def test_a_police_report_is_noted_but_not_parsed(pipeline: Pipeline):
    payload = job_payload(
        documents=[
            {"id": 11, "document_type": "repair_estimate", "text": estimate_text()},
            {"id": 13, "document_type": "police_report", "text": "Report narrative"},
        ]
    )

    result = pipeline.process({"payload": payload})

    assert result["extractions"][1]["status"] == "not_parsed"
    assert result["decision"]["approved"] is True


def test_a_high_fraud_score_is_escalated(pipeline: Pipeline, fraud_client: FakeFraudClient):
    fraud_client.response = {**low_risk_fraud(), "composite_score": 74, "risk_tier": "high"}

    result = pipeline.process({"payload": job_payload()})

    assert result["decision"]["approved"] is False
    assert "fraud_score_exceeds_threshold" in result["decision"]["reasons"]
    assert result["fraud"]["risk_tier"] == "high"


def test_line_items_are_tagged_with_their_document(pipeline: Pipeline):
    result = pipeline.process({"payload": job_payload()})

    assert {item["document_id"] for item in result["line_items"]} == {11}
    assert parsing.PARSEABLE_DOCUMENTS == {"repair_estimate", "parts_invoice"}
