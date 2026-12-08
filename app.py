"""HTTP entry point for the claims processing worker.

Routes
------
* ``GET  /health``                        – unauthenticated liveness probe.
* ``GET  /internal/peers``                – bearer token; one real call per peer.
* ``POST /internal/jobs``                 – bearer token; queue (or run) a claim job.
* ``GET  /internal/jobs/{job_id}``        – bearer token; job status and result.
* ``GET  /internal/jobs``                 – bearer token; the most recent jobs.
* ``POST /internal/locks/release_stale``  – bearer token; shift-end lock release.

Every route except ``/health`` rejects a request without
``Authorization: Bearer $APP_SERVICE_TOKEN``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from claims_worker.auth import require_service_token
from claims_worker.backend import Backend, build_backend
from claims_worker.clients import FraudAgentClient, MainAppClient
from claims_worker.config import Settings
from claims_worker.maintenance import release_stale_locks
from claims_worker.pipeline import JobRunner, Pipeline

app = FastAPI(title="ClaimPilot claims processing worker", version="1.0.0")


@dataclass
class Runtime:
    settings: Settings
    backend: Backend
    runner: JobRunner
    fraud_client: FraudAgentClient
    main_app_client: MainAppClient


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or Settings.from_env()
    backend = build_backend(
        settings.database_url, settings.key_value_url, settings.queue_name, settings.lock_key_prefix
    )
    fraud_client = FraudAgentClient(
        settings.fraud_agent_url, settings.fraud_timeout_seconds, settings.fraud_agent_evaluate_path
    )
    main_app = MainAppClient(
        settings.main_app_url, settings.main_app_health_path, settings.peer_timeout_seconds
    )
    pipeline = Pipeline(settings, fraud_client)
    return Runtime(
        settings=settings,
        backend=backend,
        runner=JobRunner(settings, backend, pipeline),
        fraud_client=fraud_client,
        main_app_client=main_app,
    )


def get_runtime(request: Request) -> Runtime:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        runtime = build_runtime()
        request.app.state.runtime = runtime
    return runtime


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "claims-worker"}


@app.get("/internal/peers", dependencies=[Depends(require_service_token)])
def peers(runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    return {
        "peers": {
            "main-app": runtime.main_app_client.healthy(),
            "fraud-scoring-agent": runtime.fraud_client.healthy(),
        }
    }


@app.post("/internal/jobs", dependencies=[Depends(require_service_token)])
def create_job(payload: dict[str, Any], runtime: Runtime = Depends(get_runtime)):
    claim = payload.get("claim") or {}
    if not (claim.get("claim_id") or payload.get("claim_id")):
        raise HTTPException(
            status_code=422,
            detail="A claim_id is required to process a job.",
        )

    job = runtime.runner.submit(payload, inline=not runtime.backend.remote_queue)
    if job is None:  # pragma: no cover - only when the claim lock is held
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This claim is already being processed.",
        )
    if job.get("status") == "completed":
        return JSONResponse(status_code=status.HTTP_200_OK, content=job)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=job)


@app.get("/internal/jobs/{job_id}", dependencies=[Depends(require_service_token)])
def read_job(job_id: str, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    job = runtime.backend.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such job.")
    return job


@app.get("/internal/jobs", dependencies=[Depends(require_service_token)])
def list_jobs(
    limit: int = Query(default=20, ge=1, le=200),
    runtime: Runtime = Depends(get_runtime),
) -> dict[str, Any]:
    return {"jobs": runtime.backend.jobs.list_recent(limit)}


@app.post("/internal/locks/release_stale", dependencies=[Depends(require_service_token)])
def release_locks(
    body: dict[str, Any] | None = None,
    runtime: Runtime = Depends(get_runtime),
) -> dict[str, Any]:
    force = bool((body or {}).get("force", False))
    return release_stale_locks(runtime.backend, runtime.settings, force=force)


if __name__ == "__main__":
    settings = Settings.from_env()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
