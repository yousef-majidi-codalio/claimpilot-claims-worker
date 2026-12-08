"""`GET /internal/peers`: one real call per peer, stubbed at the HTTP boundary."""

from __future__ import annotations

import httpx
import pytest

from claims_worker import clients as clients_module


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.text = ""


class RecordingClient:
    calls: list[tuple[str, dict[str, str]]] = []
    status_code = 200
    error: Exception | None = None

    def __init__(self, timeout=None, follow_redirects=True) -> None:
        self.timeout = timeout

    def __enter__(self) -> RecordingClient:
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def get(self, url: str, headers: dict[str, str] | None = None) -> FakeResponse:
        RecordingClient.calls.append((url, headers or {}))
        if RecordingClient.error is not None:
            raise RecordingClient.error
        return FakeResponse(RecordingClient.status_code)


@pytest.fixture(autouse=True)
def fake_http(monkeypatch):
    RecordingClient.calls = []
    RecordingClient.status_code = 200
    RecordingClient.error = None
    monkeypatch.setattr(clients_module.httpx, "Client", RecordingClient)
    return RecordingClient


def test_peers_reports_both_peers_when_they_answer(client, auth, fake_http):
    response = client.get("/internal/peers", headers=auth)

    assert response.status_code == 200
    assert response.json() == {"peers": {"main-app": True, "fraud-scoring-agent": True}}
    urls = [url for url, _headers in fake_http.calls]
    assert sorted(urls) == ["http://fraud.test:8000/health", "http://main-app.test:3000/up"]
    assert all(
        headers.get("Authorization") == "Bearer test-service-token"
        for _url, headers in fake_http.calls
    )


def test_peers_reports_false_when_a_peer_is_unreachable(client, auth, fake_http):
    fake_http.error = httpx.ConnectError("connection refused")

    assert client.get("/internal/peers", headers=auth).json() == {
        "peers": {"main-app": False, "fraud-scoring-agent": False}
    }


def test_peers_reports_false_on_a_non_2xx_answer(client, auth, fake_http):
    fake_http.status_code = 503

    assert client.get("/internal/peers", headers=auth).json() == {
        "peers": {"main-app": False, "fraud-scoring-agent": False}
    }


def test_peers_reports_false_without_configured_urls(client, auth, fake_http):
    client.runtime.main_app_client.base_url = ""
    client.runtime.fraud_client.base_url = ""

    assert client.get("/internal/peers", headers=auth).json() == {
        "peers": {"main-app": False, "fraud-scoring-agent": False}
    }
    assert fake_http.calls == []


def test_probe_rejects_a_non_http_url():
    assert clients_module.probe("main-app:3000", "/up", 1.0) is False
