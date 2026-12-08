"""Queue consumer: the `worker` process of the claims-worker service.

Pops claim jobs from the key-value queue and runs the processing pipeline
(document parsing -> fraud scoring -> auto-approval rules), recording every
outcome in Postgres. Runs until it receives SIGINT/SIGTERM.

    python worker.py
"""

from __future__ import annotations

import logging
import signal
import sys

from app import build_runtime
from claims_worker.config import Settings

LOGGER = logging.getLogger("claims_worker.worker")

SHUTDOWN = False


def _handle_signal(signum: int, _frame) -> None:
    global SHUTDOWN
    LOGGER.info("received signal %s; finishing the current job then exiting", signum)
    SHUTDOWN = True


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    settings = Settings.from_env()
    runtime = build_runtime(settings)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    LOGGER.info(
        "claims-worker listening on queue %s (key-value %s)",
        settings.queue_name,
        "configured" if settings.key_value_url else "in-memory",
    )

    while not SHUTDOWN:
        try:
            job_id = runtime.runner.drain_once(timeout=settings.worker_poll_seconds)
        except Exception:  # noqa: BLE001 - a bad queue read must not kill the worker
            LOGGER.exception("queue read failed; retrying")
            continue
        if job_id:
            LOGGER.info("processed job %s", job_id)

    LOGGER.info("claims-worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
