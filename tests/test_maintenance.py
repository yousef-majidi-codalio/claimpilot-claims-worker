"""Shift-end lock release."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import settings

from claims_worker.maintenance import release_stale_locks, shift_cutoff


def lock_then(release, backend, claim_id="CP-1", ttl=28800):
    assert backend.locks.acquire(claim_id, "claims-worker:1", ttl)
    return release


def test_stale_locks_are_released_after_the_shift_ends(backend):
    now = datetime(2026, 1, 10, 18, 5, tzinfo=UTC)
    backend.locks.acquire("CP-1", "claims-worker:1", 28800)
    backend.locks._locks["CP-1"]["acquired_at"] = now - timedelta(hours=6)

    summary = release_stale_locks(backend, settings(), now=now)

    assert summary["released"] == 1
    assert summary["locks"][0]["claim_id"] == "CP-1"
    assert summary["locks"][0]["reason"] == "shift_end_release"
    assert backend.locks.get("CP-1") is None


def test_nothing_is_released_before_the_shift_ends(backend):
    now = datetime(2026, 1, 10, 11, 0, tzinfo=UTC)
    backend.locks.acquire("CP-1", "claims-worker:1", 28800)

    summary = release_stale_locks(backend, settings(), now=now)

    assert summary["released"] == 0
    assert summary["skipped"] == "the work shift has not ended yet"
    assert backend.locks.get("CP-1") is not None


def test_force_releases_outside_the_shift_window(backend):
    now = datetime(2026, 1, 10, 11, 0, tzinfo=UTC)
    backend.locks.acquire("CP-1", "claims-worker:1", 28800)
    backend.locks._locks["CP-1"]["acquired_at"] = now - timedelta(hours=2)

    summary = release_stale_locks(backend, settings(), now=now, force=True)

    assert summary["released"] == 1


def test_locks_taken_after_the_cutoff_are_kept(backend):
    now = datetime(2026, 1, 10, 18, 5, tzinfo=UTC)
    backend.locks.acquire("CP-EARLY", "claims-worker:1", 28800)
    backend.locks.acquire("CP-LATE", "claims-worker:2", 28800)
    backend.locks._locks["CP-EARLY"]["acquired_at"] = now - timedelta(hours=6)
    backend.locks._locks["CP-LATE"]["acquired_at"] = now

    summary = release_stale_locks(backend, settings(), now=now)

    assert [lock["claim_id"] for lock in summary["locks"]] == ["CP-EARLY"]
    assert backend.locks.get("CP-LATE") is not None


def test_the_cutoff_is_the_configured_shift_end_hour():
    now = datetime(2026, 1, 10, 18, 42, tzinfo=UTC)

    assert shift_cutoff(settings(shift_end_hour=18), now) == datetime(
        2026, 1, 10, 18, 0, tzinfo=UTC
    )


def test_the_release_endpoint_reports_a_summary(client, auth):
    locks = client.runtime.backend.locks
    locks.acquire("CP-1", "claims-worker:1", 28800)
    locks._locks["CP-1"]["acquired_at"] = datetime(2020, 1, 1, tzinfo=UTC)

    response = client.post("/internal/locks/release_stale", json={"force": True}, headers=auth)

    assert response.status_code == 200
    assert response.json()["released"] == 1


def test_a_second_worker_cannot_take_a_held_claim_lock(backend):
    assert backend.locks.acquire("CP-1", "worker-a", 60) is True
    assert backend.locks.acquire("CP-1", "worker-b", 60) is False


def test_an_expired_lock_can_be_taken_over(backend):
    backend.locks.acquire("CP-1", "worker-a", -1)

    assert backend.locks.acquire("CP-1", "worker-b", 60) is True
    assert backend.locks.get("CP-1")["holder"] == "worker-b"
