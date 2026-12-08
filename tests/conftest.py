"""Shared fixtures: in-memory backends, a stubbed fraud agent, no live calls."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

import app as app_module
from claims_worker.backend import build_backend
from claims_worker.config import Settings
from claims_worker.pipeline import JobRunner, Pipeline

TOKEN = "test-service-token"


def settings(**overrides) -> Settings:
    base = Settings(
        main_app_url="http://main-app.test:3000",
        main_app_health_path="/up",
        fraud_agent_url="http://fraud.test:8000",
        fraud_agent_health_path="/health",
        fraud_agent_evaluate_path="/evaluate",
        database_url="",
        key_value_url="",
        host="127.0.0.1",
        port=8000,
        peer_timeout_seconds=1.0,
        fraud_timeout_seconds=2.0,
        stp_max_claim_amount=2000.0,
        stp_system_max_claim_amount=5000.0,
        stp_max_fraud_score=29.0,
        min_extraction_confidence=0.85,
        lock_ttl_seconds=28800,
        shift_end_hour=18,
        queue_name="claims:jobs",
        lock_key_prefix="claims:lock:",
        worker_poll_seconds=0.01,
    )
    return replace(base, **overrides)


def estimate_text(
    *,
    vin: str = "1HGCR2F83HA120491",
    total: str = "1281.40",
    tax: str = "78.40",
    part_cost: str = "620.00",
) -> str:
    return (
        "FACILITY: Test Collision Center\n"
        f"VIN: {vin}\n"
        f"SALES TAX: {tax}\n"
        f"TOTAL: {total}\n"
        f"PART | OEM | 52119-0T910 | Front bumper cover | {part_cost} | 0 | 0 | 0\n"
        "LABOR | | | Bumper R&I | 0 | 6.5 | 62.00 | 0\n"
        "PAINT | | | Base/clear materials | 0 | 0 | 0 | 180.00\n"
    )


def job_payload(**overrides) -> dict:
    body = {
        "claim": {
            "claim_id": "CP-10001",
            "total_claimed_amount": 1281.4,
            "claim_type": "bumper_dent",
            "phi_present": False,
        },
        "policy": {
            "policy_number": "POL-2026-00001",
            "vin": "1HGCR2F83HA120491",
            "vehicle_make_model_year": "2022 Honda Civic Sedan",
            "effective_date": "2025-01-01",
            "expiration_date": "2026-06-01",
            "status": "active",
        },
        "incident": {
            "date": "2026-01-10",
            "time": "09:30",
            "location": "Broad St & 4th Ave, Richmond, VA",
            "latitude": 37.5407,
            "longitude": -77.4360,
            "description": (
                "Rear-ended at a red light by a following vehicle; the front bumper "
                "cover and grille were crushed on impact."
            ),
            "claim_type": "bumper_dent",
        },
        "documents": [
            {
                "id": 11,
                "document_type": "repair_estimate",
                "mime_type": "application/pdf",
                "is_phi": False,
                "text": estimate_text(),
                "perceptual_hash": None,
            }
        ],
        "stp_rules": [
            {
                "rule_code": "BUMPER-2000",
                "max_claim_amount": 2000,
                "max_fraud_score": 29,
                "allowed_claim_types": ["bumper_dent", "minor_scratch"],
            }
        ],
        "photos": [{"id": 12, "perceptual_hash": "ff00ff00ff00ff00"}],
    }
    for key, value in overrides.items():
        body[key] = value
    return copy.deepcopy(body)


def low_risk_fraud() -> dict:
    return {
        "claim_id": "CP-10001",
        "composite_score": 12,
        "risk_tier": "low",
        "stp_recommendation": "stp_eligible",
        "recommended_action": "auto_approve",
        "stp_disqualification_reasons": [],
        "explainability_flags": [],
        "feature_contributions": {},
        "evaluation_summary": "Clean claim.",
        "agent_status": "completed",
    }


class FakeFraudClient:
    """Stands in for the fraud-scoring agent; never performs a network call."""

    def __init__(self, response: dict | None = None, error: Exception | None = None) -> None:
        self.response = response if response is not None else low_risk_fraud()
        self.error = error
        self.calls: list[dict] = []
        self.healthy_result = True

    def evaluate(self, payload: dict) -> dict:
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        return self.response

    def healthy(self) -> bool:
        return self.healthy_result


@pytest.fixture(autouse=True)
def service_token(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("APP_SERVICE_TOKEN", TOKEN)
    return TOKEN


@pytest.fixture
def config() -> Settings:
    return settings()


@pytest.fixture
def backend(config: Settings):
    return build_backend(config.database_url, config.key_value_url, config.queue_name, config.lock_key_prefix)


@pytest.fixture
def fraud_client() -> FakeFraudClient:
    return FakeFraudClient()


@pytest.fixture
def pipeline(config: Settings, fraud_client: FakeFraudClient) -> Pipeline:
    return Pipeline(config, fraud_client)


@pytest.fixture
def runner(config: Settings, backend, pipeline: Pipeline) -> JobRunner:
    return JobRunner(config, backend, pipeline)


@pytest.fixture
def client(config: Settings, fraud_client: FakeFraudClient):
    runtime = app_module.build_runtime(config)
    # The pipeline talks to the stubbed agent; the peers endpoint keeps the real
    # HTTP client so the probe itself can be exercised (also stubbed at the
    # HTTP boundary in test_peers.py).
    runtime.runner.pipeline.fraud_client = fraud_client
    app_module.app.dependency_overrides[app_module.get_runtime] = lambda: runtime
    app_module.app.state.runtime = None
    with TestClient(app_module.app) as test_client:
        test_client.runtime = runtime
        yield test_client
    app_module.app.dependency_overrides.clear()


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}
