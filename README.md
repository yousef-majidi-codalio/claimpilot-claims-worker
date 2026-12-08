# claims-worker

ClaimPilot's background claims processing service. It takes a submitted claim,
parses the uploaded documents, asks the fraud-scoring agent for a risk verdict,
applies the straight-through auto-approval rules and releases stale claim locks
at the end of the work shift.

## Processes

| Process | Command | Purpose |
| --- | --- | --- |
| `web` | `python app.py` | Internal HTTP API (`/health`, `/internal/peers`, `/internal/jobs`, `/internal/locks/release_stale`). |
| `worker` | `python worker.py` | Consumes the job queue and runs the pipeline. |
| `shift-end-locks` | `python shift_end.py` (cron `0 18 * * *`) | Releases claim locks left behind at shift end. |

## HTTP surface

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | none | Liveness probe. |
| `GET /internal/peers` | bearer | One real call per peer: `{"peers": {"main-app": …, "fraud-scoring-agent": …}}`. |
| `POST /internal/jobs` | bearer | Submit a claim job. With a key-value store configured the job is queued (`202`); without one it is processed inline (`200`). |
| `GET /internal/jobs/{id}` | bearer | Job status and result. |
| `GET /internal/jobs` | bearer | Recent jobs. |
| `POST /internal/locks/release_stale` | bearer | Run the shift-end lock release (`{"force": true}` ignores the clock). |

Every route except `/health` requires `Authorization: Bearer $APP_SERVICE_TOKEN`.
A blank `APP_SERVICE_TOKEN` rejects every internal request; the comparison is
constant-time.

## The pipeline

1. **Parse** every document in the job. Repair estimates and parts invoices are
   parsed into line items, the VIN, sales tax and the printed total, then
   reconciled (±$1.00). A document with no parseable rows is `unreadable`, a
   composite confidence below 0.85 is `low_confidence`, a VIN that is not the
   insured vehicle's is `vin_mismatch`. Documents flagged PHI are quarantined
   without extraction and never contribute line items.
2. **Score** the claim with the fraud agent (`POST /evaluate`). The call is
   bounded by `FRAUD_TIMEOUT_SECONDS`; a failure is recorded and the claim fails
   safe into manual review — no score is invented.
3. **Decide** against the ordered boundaries: claim amount cap (never above the
   `STP_SYSTEM_MAX_CLAIM_AMOUNT` ceiling), fraud agent failure, fraud score
   threshold, policy coverage window, bodily injury/PHI, VIN mismatch,
   unreadable/low-confidence extraction, estimate math mismatch, duplicate photo
   and EXIF anomalies. Every breached rule is reported; the claim is only
   auto-approved when all pass.
4. **Record** the result on the job row.

## Claim locks

A worker takes a distributed lock (`KEY_VALUE_URL`, key prefix
`LOCK_KEY_PREFIX`) before processing a claim, so two workers never touch the
same file. `shift_end.py` releases every lock acquired at or before
`SHIFT_END_HOUR` and prints a JSON summary. Adjuster-facing adjudication locks
live in the main application; this service owns the processing leases.

## Configuration

Everything comes from the environment — see `.env.example` for the full list.
`HOST`/`PORT` bind the web process, `DATABASE_URL` holds the job records,
`KEY_VALUE_URL` the queue and locks, `APP_SERVICE_TOKEN` the shared secret and
`MAIN_APP_URL` / `FRAUD_SCORING_AGENT_URL` the peers.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q     # tests
.venv/bin/ruff check .            # lint
.venv/bin/python app.py           # API on $HOST:$PORT
.venv/bin/python worker.py        # queue consumer
```

Tests never call a running service: the fraud agent is stubbed in-process and
the peers are stubbed at the HTTP boundary.
