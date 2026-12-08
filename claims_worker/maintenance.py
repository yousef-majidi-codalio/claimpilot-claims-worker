"""Shift-end maintenance: release the claim locks this worker holds.

A file the worker picked up but never finished (a crash, a long-running parse, a
worker going home) must not stay locked. The scheduled `shift_end.py` process
calls this at the end of the work shift; the same function backs the
`POST /internal/locks/release_stale` endpoint used by operations.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from claims_worker.backend import Backend
from claims_worker.config import Settings


def utcnow() -> datetime:
    return datetime.now(UTC)


def shift_cutoff(settings: Settings, now: datetime) -> datetime:
    """Midnight-aligned start of the current shift, in the process time zone."""
    return now.replace(hour=settings.shift_end_hour, minute=0, second=0, microsecond=0)


def release_stale_locks(
    backend: Backend,
    settings: Settings,
    *,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Release every lock acquired at or before the shift boundary."""
    moment = now or utcnow()
    cutoff = shift_cutoff(settings, moment)
    if not force and moment.hour < settings.shift_end_hour:
        return {
            "released": 0,
            "skipped": "the work shift has not ended yet",
            "cutoff": cutoff.isoformat(),
            "released_at": moment.isoformat(),
        }

    released: list[dict[str, Any]] = []
    for lock in backend.locks.stale(cutoff):
        claim_id = lock.get("claim_id")
        if not claim_id:
            continue
        removed = backend.locks.release(claim_id)
        if removed is not None:
            released.append(
                {
                    "claim_id": claim_id,
                    "holder": removed.get("holder"),
                    "acquired_at": removed.get("acquired_at"),
                    "reason": "shift_end_release",
                }
            )

    return {
        "released": len(released),
        "locks": released,
        "cutoff": cutoff.isoformat(),
        "released_at": moment.isoformat(),
    }
