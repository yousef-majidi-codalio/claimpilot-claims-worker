"""The claim processing pipeline: parse -> score -> decide -> record.

One call to :meth:`Pipeline.process` handles a single claim job:

1. parse every uploaded document (PHI documents are quarantined unparsed),
2. ask the fraud-scoring agent for a risk verdict — a failure here is recorded
   and fails safe into manual review, no score is invented,
3. apply the ordered auto-approval boundaries,
4. return one result document the main application can persist.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from claims_worker import parsing, rules
from claims_worker.backend import Backend, new_job_id
from claims_worker.clients import FraudAgentClient, PeerError
from claims_worker.config import Settings

LOGGER = logging.getLogger("claims_worker.pipeline")


def utcnow() -> datetime:
    return datetime.now(UTC)


class Pipeline:
    def __init__(self, settings: Settings, fraud_client: FraudAgentClient) -> None:
        self.settings = settings
        self.fraud_client = fraud_client

    # -- entry point -------------------------------------------------------
    def process(self, job: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
        payload = job.get("payload") or {}
        claim = payload.get("claim") or {}
        policy = payload.get("policy") or claim.get("policy") or {}
        incident = payload.get("incident") or claim.get("incident") or {}
        documents = payload.get("documents") or []

        extractions = [parsing.build_extraction(document, policy.get("vin")) for document in documents]
        line_items = self._line_items(extractions)
        phi_present = bool(claim.get("phi_present")) or any(
            extraction.get("status") == "phi_quarantined" for extraction in extractions
        )
        amount = rules.claimed_amount(claim, extractions, line_items)

        fraud, fraud_error = self._score(
            payload=payload,
            claim=claim,
            policy=policy,
            incident=incident,
            extractions=extractions,
            line_items=line_items,
            phi_present=phi_present,
            amount=amount,
        )

        decision = rules.evaluate(
            claim={**claim, "phi_present": phi_present},
            policy=policy,
            incident=incident,
            extractions=extractions,
            line_items=line_items,
            fraud=fraud,
            fraud_failed=fraud is None,
            settings=self.settings,
            rules=payload.get("stp_rules") or [],
        )

        return {
            "job_id": job_id or job.get("id"),
            "claim_id": claim.get("claim_id") or job.get("claim_id"),
            "status": "completed",
            "processed_at": utcnow().isoformat(),
            "decision": decision,
            "extractions": extractions,
            "line_items": line_items,
            "fraud": self._fraud_summary(fraud, fraud_error),
            "notes": self._notes(documents, extractions),
        }

    # -- helpers -----------------------------------------------------------
    def _line_items(self, extractions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for extraction in extractions:
            for item in extraction.get("line_items") or []:
                items.append({**item, "document_id": extraction.get("document_id")})
        return items

    def _score(
        self,
        *,
        payload: dict[str, Any],
        claim: dict[str, Any],
        policy: dict[str, Any],
        incident: dict[str, Any],
        extractions: list[dict[str, Any]],
        line_items: list[dict[str, Any]],
        phi_present: bool,
        amount: float,
    ) -> tuple[dict[str, Any] | None, str | None]:
        request = self.fraud_payload(
            payload=payload,
            claim=claim,
            policy=policy,
            incident=incident,
            extractions=extractions,
            line_items=line_items,
            phi_present=phi_present,
            amount=amount,
        )
        try:
            return self.fraud_client.evaluate(request), None
        except PeerError as exc:
            LOGGER.warning("fraud scoring failed for %s: %s", claim.get("claim_id"), exc)
            return None, str(exc)

    def fraud_payload(
        self,
        *,
        payload: dict[str, Any],
        claim: dict[str, Any],
        policy: dict[str, Any],
        incident: dict[str, Any],
        extractions: list[dict[str, Any]],
        line_items: list[dict[str, Any]],
        phi_present: bool,
        amount: float,
    ) -> dict[str, Any]:
        confidences = [
            float(extraction["confidence"])
            for extraction in extractions
            if extraction.get("confidence") is not None
        ]
        variances = [
            float(extraction["financials"]["reconciliation_variance"])
            for extraction in extractions
            if extraction.get("financials", {}).get("reconciliation_variance") is not None
        ]
        extracted_vins = [
            extraction.get("extracted_vin")
            for extraction in extractions
            if extraction.get("extracted_vin")
        ]
        photos = payload.get("photos") or [
            {
                "id": extraction.get("document_id"),
                "perceptual_hash": extraction.get("perceptual_hash"),
            }
            for extraction in extractions
        ]
        tool_inputs = payload.get("tool_inputs") or {
            "query_perceptual_hash_database": {},
            "query_prior_loss_history": {},
            "get_regional_labor_rate_benchmarks": {
                "postal_code": payload.get("postal_code") or policy.get("postal_code"),
                "vehicle_make": (policy.get("vehicle_make_model_year") or "").split(" ")[1:2][0]
                if len((policy.get("vehicle_make_model_year") or "").split(" ")) > 1
                else None,
            },
        }
        request: dict[str, Any] = {
            "claim_id": claim.get("claim_id"),
            "incident": incident,
            "policy": policy,
            "photos": photos,
            "line_items": line_items,
            "phi_present": phi_present,
            "claim_amount": amount,
            "tool_inputs": tool_inputs,
        }
        if confidences:
            request["document_confidence"] = min(confidences)
        if variances:
            request["extraction_variance"] = max(variances, key=abs)
        if extracted_vins:
            request["extracted_vin"] = extracted_vins[0]
        return request

    def _fraud_summary(self, fraud: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
        if fraud is None:
            return {
                "score": None,
                "risk_tier": None,
                "stp_recommendation": "manual_review_required",
                "recommended_action": "route_to_adjuster",
                "flags": [],
                "agent_status": "failed",
                "error": error,
            }
        return {
            "score": fraud.get("composite_score"),
            "risk_tier": fraud.get("risk_tier"),
            "stp_recommendation": fraud.get("stp_recommendation"),
            "recommended_action": fraud.get("recommended_action"),
            "flags": fraud.get("explainability_flags") or [],
            "summary": fraud.get("evaluation_summary"),
            "agent_status": fraud.get("agent_status", "completed"),
            "error": None,
        }

    def _notes(
        self, documents: list[dict[str, Any]], extractions: list[dict[str, Any]]
    ) -> list[str]:
        notes: list[str] = []
        for document, extraction in zip(documents, extractions, strict=False):
            status = extraction.get("status")
            if status == "phi_quarantined":
                notes.append(
                    f"document {document.get('id')} quarantined: PHI stays in the encrypted vault"
                )
            elif status == "not_parsed":
                notes.append(
                    f"document {document.get('id')} of type "
                    f"{document.get('document_type')} is stored without extraction"
                )
            elif status == "unreadable":
                notes.append(
                    f"document {document.get('id')} could not be read; manual transcription required"
                )
        return notes


class JobRunner:
    """Creates, processes and records claim jobs against a backend."""

    def __init__(self, settings: Settings, backend: Backend, pipeline: Pipeline) -> None:
        self.settings = settings
        self.backend = backend
        self.pipeline = pipeline
        self.holder = f"claims-worker:{id(self)}"

    def enqueue(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create the job row and put it on the queue for a worker process."""
        job = self._create(payload)
        self.backend.queue.push(job["id"])
        return job

    def submit(self, payload: dict[str, Any], inline: bool = False) -> dict[str, Any] | None:
        """Create the job and either queue it or run it in this process."""
        job = self._create(payload)
        if inline:
            return self.run_job(job["id"])
        self.backend.queue.push(job["id"])
        return job

    def _create(self, payload: dict[str, Any]) -> dict[str, Any]:
        claim_id = payload.get("claim", {}).get("claim_id") or payload.get("claim_id") or "unknown"
        return self.backend.jobs.create(new_job_id(), claim_id, payload)

    def run_job(self, job_id: str) -> dict[str, Any] | None:
        job = self.backend.jobs.get(job_id)
        if job is None:
            return None
        claim_id = job.get("claim_id") or "unknown"
        locked = self.backend.locks.acquire(
            claim_id, self.holder, self.settings.lock_ttl_seconds
        )
        if not locked:
            LOGGER.info("claim %s is locked by another worker; leaving job %s queued", claim_id, job_id)
            return None

        self.backend.jobs.update(job_id, status="running", started_at=utcnow().isoformat())
        try:
            result = self.pipeline.process(job, job_id=job_id)
        except Exception as exc:  # noqa: BLE001 - a job failure must be recorded, not hidden
            LOGGER.exception("job %s failed", job_id)
            self.backend.jobs.update(
                job_id, status="failed", error=f"{type(exc).__name__}: {exc}",
                finished_at=utcnow().isoformat(),
            )
            self.backend.locks.release(claim_id)
            return None
        self.backend.jobs.update(
            job_id,
            status="completed",
            result=result,
            error=None,
            finished_at=utcnow().isoformat(),
        )
        self.backend.locks.release(claim_id)
        return self.backend.jobs.get(job_id)

    def drain_once(self, timeout: float = 0.0) -> str | None:
        job_id = self.backend.queue.pop(timeout=timeout)
        if job_id is None:
            return None
        self.run_job(job_id)
        return job_id
