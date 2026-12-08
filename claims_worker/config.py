"""Configuration read exclusively from the process environment.

Every name below is documented in `.env.example`; nothing is hardcoded in the
service and every value has a defensive default so the module imports (and the
tests run) with no environment at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    main_app_url: str
    main_app_health_path: str
    fraud_agent_url: str
    fraud_agent_health_path: str
    fraud_agent_evaluate_path: str
    database_url: str
    key_value_url: str
    host: str
    port: int
    peer_timeout_seconds: float
    fraud_timeout_seconds: float
    stp_max_claim_amount: float
    stp_system_max_claim_amount: float
    stp_max_fraud_score: float
    min_extraction_confidence: float
    lock_ttl_seconds: int
    shift_end_hour: int
    queue_name: str
    lock_key_prefix: str
    worker_poll_seconds: float

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            main_app_url=_text("MAIN_APP_URL"),
            main_app_health_path=_text("MAIN_APP_HEALTH_PATH", "/up"),
            fraud_agent_url=_text("FRAUD_SCORING_AGENT_URL"),
            fraud_agent_health_path=_text("FRAUD_AGENT_HEALTH_PATH", "/health"),
            fraud_agent_evaluate_path=_text("FRAUD_AGENT_EVALUATE_PATH", "/evaluate"),
            database_url=_text("DATABASE_URL"),
            key_value_url=_text("KEY_VALUE_URL"),
            host=_text("HOST", "0.0.0.0"),
            port=int(_number("PORT", 8000)),
            peer_timeout_seconds=_number("PEER_TIMEOUT_SECONDS", 3.0),
            fraud_timeout_seconds=_number("FRAUD_TIMEOUT_SECONDS", 60.0),
            stp_max_claim_amount=_number("STP_MAX_CLAIM_AMOUNT", 2000.0),
            stp_system_max_claim_amount=_number("STP_SYSTEM_MAX_CLAIM_AMOUNT", 5000.0),
            stp_max_fraud_score=_number("STP_MAX_FRAUD_SCORE", 29.0),
            min_extraction_confidence=_number("MIN_EXTRACTION_CONFIDENCE", 0.85),
            lock_ttl_seconds=int(_number("CLAIM_LOCK_TTL_SECONDS", 28800)),
            shift_end_hour=int(_number("SHIFT_END_HOUR", 18)),
            queue_name=_text("QUEUE_NAME", "claims:jobs"),
            lock_key_prefix=_text("LOCK_KEY_PREFIX", "claims:lock:"),
            worker_poll_seconds=_number("WORKER_POLL_SECONDS", 1.0),
        )

    def stp_cap(self, rule_cap: float | None) -> float:
        """The rule's cap, never above the hard system ceiling."""
        cap = self.stp_max_claim_amount if rule_cap is None else float(rule_cap)
        return min(max(cap, 0.0), self.stp_system_max_claim_amount)
