"""Scheduled job: release stale claim locks at the end of the work shift.

The platform runs this process on a cron schedule (`0 18 * * *`); it can also be
run by hand, and `--force` releases regardless of the clock. Prints a JSON
summary so the scheduler log records what was released.

    python shift_end.py [--force]
"""

from __future__ import annotations

import json
import logging
import sys

from app import build_runtime
from claims_worker.config import Settings
from claims_worker.maintenance import release_stale_locks

LOGGER = logging.getLogger("claims_worker.shift_end")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    argv = argv if argv is not None else sys.argv[1:]
    force = "--force" in argv

    settings = Settings.from_env()
    runtime = build_runtime(settings)
    summary = release_stale_locks(runtime.backend, settings, force=force)
    print(json.dumps(summary))
    LOGGER.info("shift-end lock release: %s", summary.get("released", 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
