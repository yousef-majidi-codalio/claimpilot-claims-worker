"""Health endpoint and the bearer-token gate on every internal route."""

from __future__ import annotations

import pytest
from conftest import job_payload

pytestmark = pytest.mark.usefixtures("client")


def test_health_answers_without_a_token(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "claims-worker"}


def test_creating_a_job_without_a_token_is_rejected(client):
    assert client.post("/internal/jobs", json=job_payload()).status_code == 401


def test_creating_a_job_with_a_wrong_token_is_rejected(client):
    response = client.post(
        "/internal/jobs", json=job_payload(), headers={"Authorization": "Bearer nope"}
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/internal/peers"),
        ("get", "/internal/jobs/abc"),
        ("get", "/internal/jobs"),
        ("post", "/internal/locks/release_stale"),
    ],
)
def test_every_internal_route_rejects_an_anonymous_call(client, method, path):
    assert getattr(client, method)(path).status_code == 401


def test_blank_configured_token_rejects_even_a_matching_request(client, monkeypatch):
    monkeypatch.setenv("APP_SERVICE_TOKEN", "  ")
    response = client.get("/internal/peers", headers={"Authorization": "Bearer   "})
    assert response.status_code == 401


def test_missing_configured_token_rejects_every_internal_route(client, monkeypatch, auth):
    monkeypatch.delenv("APP_SERVICE_TOKEN", raising=False)
    assert client.get("/internal/peers", headers=auth).status_code == 401
    assert client.post("/internal/jobs", json=job_payload(), headers=auth).status_code == 401
    assert client.get("/internal/jobs", headers=auth).status_code == 401
