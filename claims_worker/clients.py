"""HTTP clients for the worker's two peers.

* `FraudAgentClient` — `POST {FRAUD_SCORING_AGENT_URL}/evaluate`.
* `MainAppClient`   — reachability probe of the Rails application.

Both send `Authorization: Bearer $APP_SERVICE_TOKEN` on every call, both are
bounded by a timeout, and neither hides a failure: callers decide what to do
(the pipeline fails safe into manual review).
"""

from __future__ import annotations

import os
from typing import Any

import httpx


class PeerError(RuntimeError):
    """A peer could not be reached or answered with a non-2xx status."""


def service_token() -> str:
    return os.environ.get("APP_SERVICE_TOKEN", "")


def _auth_headers() -> dict[str, str]:
    token = service_token()
    return {"Authorization": f"Bearer {token}"} if token.strip() else {}


def _join(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


class FraudAgentClient:
    """Evaluates one claim with the Python fraud risk scoring agent."""

    def __init__(self, base_url: str, timeout: float, evaluate_path: str = "/evaluate") -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.evaluate_path = evaluate_path

    def evaluate(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url:
            raise PeerError("FRAUD_SCORING_AGENT_URL is not configured")
        url = _join(self.base_url, self.evaluate_path)
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(url, json=payload, headers=_auth_headers())
        except httpx.HTTPError as exc:
            raise PeerError(f"fraud agent unreachable: {exc}") from exc
        if not 200 <= response.status_code < 300:
            raise PeerError(f"fraud agent returned {response.status_code}: {response.text[:200]}")
        try:
            body = response.json()
        except ValueError as exc:
            raise PeerError(f"fraud agent returned malformed JSON: {exc}") from exc
        if not isinstance(body, dict) or "composite_score" not in body:
            raise PeerError("fraud agent response is missing composite_score")
        return body

    def healthy(self) -> bool:
        return probe(self.base_url, "/health", self.timeout)


class MainAppClient:
    """Reachability of the ClaimPilot main application."""

    def __init__(self, base_url: str, health_path: str, timeout: float) -> None:
        self.base_url = base_url
        self.health_path = health_path
        self.timeout = timeout

    def healthy(self) -> bool:
        return probe(self.base_url, self.health_path, self.timeout)


def probe(base_url: str, path: str, timeout: float) -> bool:
    """One real call to `base_url + path`; True only for a 2xx answer."""
    if not base_url:
        return False
    url = _join(base_url, path)
    if not url.startswith(("http://", "https://")):
        return False
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            response = client.get(url, headers=_auth_headers())
    except httpx.HTTPError:
        return False
    return 200 <= response.status_code < 300
