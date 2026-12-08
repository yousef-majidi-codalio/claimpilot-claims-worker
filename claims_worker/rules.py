"""The straight-through processing rules the worker applies after scoring.

The boundaries are evaluated in a fixed order (a claim is only auto-approved
when every one of them passes) and every breached rule is reported, so the
adjuster queue can explain exactly why a file was escalated. The reason codes
match the vocabulary the main application's STP engine uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from claims_worker.config import Settings

PARSEABLE_STATUSES = {"success", "low_confidence", "vin_mismatch", "unreadable"}


@dataclass
class Rule:
    rule_code: str
    max_claim_amount: float
    max_fraud_score: float
    allowed_claim_types: list[str]

    @classmethod
    def from_payload(cls, payload: dict[str, Any], settings: Settings) -> Rule:
        allowed = payload.get("allowed_claim_types") or []
        if isinstance(allowed, str):
            allowed = [allowed]
        fraud_threshold = payload.get("max_fraud_score")
        return cls(
            rule_code=str(payload.get("rule_code") or payload.get("rule_name") or "default"),
            max_claim_amount=settings.stp_cap(payload.get("max_claim_amount")),
            max_fraud_score=(
                settings.stp_max_fraud_score if fraud_threshold is None else float(fraud_threshold)
            ),
            allowed_claim_types=[str(item) for item in allowed],
        )

    def matches(self, claim_type: str | None) -> bool:
        if not self.allowed_claim_types:
            return True
        return (claim_type or "") in self.allowed_claim_types


def select_rule(
    rules: list[dict[str, Any]], claim_type: str | None, settings: Settings
) -> Rule:
    """The most restrictive active rule that lists the claim type, else the first."""
    candidates = [Rule.from_payload(rule, settings) for rule in rules or []]
    if not candidates:
        return Rule(
            rule_code="default",
            max_claim_amount=settings.stp_cap(None),
            max_fraud_score=settings.stp_max_fraud_score,
            allowed_claim_types=[],
        )
    candidates.sort(key=lambda rule: rule.max_claim_amount)
    for candidate in candidates:
        if candidate.matches(claim_type):
            return candidate
    return candidates[0]


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def claimed_amount(
    claim: dict[str, Any], extractions: list[dict[str, Any]], line_items: list[dict[str, Any]]
) -> float:
    """The repair total: printed estimate total, else the claim figure, else line items."""
    declared = [
        extraction["financials"].get("declared_total")
        for extraction in extractions
        if extraction.get("financials", {}).get("declared_total") is not None
    ]
    if declared:
        return round(float(max(declared)), 2)
    if claim.get("total_claimed_amount") is not None:
        return round(float(claim["total_claimed_amount"]), 2)
    return round(sum(float(item.get("amount") or 0.0) for item in line_items), 2)


def policy_covers(policy: dict[str, Any], incident: dict[str, Any]) -> bool:
    status = (policy.get("status") or "active").lower()
    if status not in {"active", ""}:
        return False
    effective = _as_date(policy.get("effective_date"))
    expiration = _as_date(policy.get("expiration_date"))
    incident_date = _as_date(incident.get("date"))
    if expiration is not None and incident_date is not None and incident_date > expiration:
        return False
    return not (effective is not None and incident_date is not None and incident_date < effective)


def evaluate(
    *,
    claim: dict[str, Any],
    policy: dict[str, Any],
    incident: dict[str, Any],
    extractions: list[dict[str, Any]],
    line_items: list[dict[str, Any]],
    fraud: dict[str, Any] | None,
    fraud_failed: bool,
    settings: Settings,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rule = select_rule(rules or [], incident.get("claim_type"), settings)
    amount = claimed_amount(claim, extractions, line_items)
    parseable = [item for item in extractions if item.get("status") in PARSEABLE_STATUSES]
    reasons: list[str] = []

    if amount > rule.max_claim_amount:
        reasons.append("claim_amount_exceeds_cap")
    if fraud_failed or fraud is None:
        reasons.append("fraud_agent_failed")
    else:
        if int(fraud.get("composite_score") or 0) >= rule.max_fraud_score:
            reasons.append("fraud_score_exceeds_threshold")
        flag_codes = {flag.get("code") for flag in fraud.get("explainability_flags") or []}
        if "DUPLICATE_PHOTO_MATCH" in flag_codes:
            reasons.append("duplicate_photo_match")
        if "EXIF_TIMESTAMP_ANOMALY" in flag_codes:
            reasons.append("exif_timestamp_anomaly")
        if "EXIF_LOCATION_ANOMALY" in flag_codes:
            reasons.append("exif_location_anomaly")
        if "ESTIMATE_MATH_MISMATCH" in flag_codes:
            reasons.append("estimate_math_mismatch")

    if not policy_covers(policy, incident):
        reasons.append("policy_not_active")

    if claim.get("phi_present") or any(
        extraction.get("status") == "phi_quarantined" for extraction in extractions
    ):
        reasons.append("bodily_injury_phi_present")

    if any(extraction.get("vin_match_status") == "mismatch" for extraction in parseable):
        reasons.append("vin_mismatch")

    if not parseable:
        reasons.append("extraction_missing")
    else:
        if any(extraction.get("status") == "unreadable" for extraction in parseable):
            reasons.append("extraction_unreadable")
        confidences = [
            float(extraction["confidence"])
            for extraction in parseable
            if extraction.get("confidence") is not None
        ]
        if confidences and min(confidences) < settings.min_extraction_confidence:
            reasons.append("low_extraction_confidence")
        for extraction in parseable:
            financials = extraction.get("financials") or {}
            if (
                financials.get("declared_total") is not None
                and financials.get("mathematically_reconciled") is False
            ):
                if "estimate_math_mismatch" not in reasons:
                    reasons.append("estimate_math_mismatch")

    deduped = list(dict.fromkeys(reasons))
    approved = not deduped
    return {
        "approved": approved,
        "status": "auto_approved" if approved else "manual_review",
        "reasons": deduped,
        "primary_reason": deduped[0] if deduped else None,
        "rule_code": rule.rule_code,
        "max_claim_amount": rule.max_claim_amount,
        "max_fraud_score": rule.max_fraud_score,
        "claimed_amount": amount,
    }
