"""The job API: submission, inline processing, retrieval and the claim lock."""

from __future__ import annotations

from conftest import job_payload


def test_a_submitted_job_is_processed_inline_without_a_remote_queue(client, auth):
    response = client.post("/internal/jobs", json=job_payload(), headers=auth)

    assert response.status_code == 200
    job = response.json()
    assert job["status"] == "completed"
    assert job["result"]["decision"]["status"] == "auto_approved"
    assert job["finished_at"] is not None


def test_a_job_can_be_read_back_by_id(client, auth):
    job = client.post("/internal/jobs", json=job_payload(), headers=auth).json()

    response = client.get(f"/internal/jobs/{job['id']}", headers=auth)

    assert response.status_code == 200
    assert response.json()["result"]["claim_id"] == "CP-10001"


def test_an_unknown_job_is_404(client, auth):
    assert client.get("/internal/jobs/does-not-exist", headers=auth).status_code == 404


def test_recent_jobs_are_listed(client, auth):
    client.post("/internal/jobs", json=job_payload(), headers=auth)

    response = client.get("/internal/jobs", headers=auth)

    assert response.status_code == 200
    assert len(response.json()["jobs"]) == 1


def test_a_job_without_a_claim_id_is_rejected(client, auth):
    response = client.post("/internal/jobs", json={"documents": []}, headers=auth)

    assert response.status_code == 422


def test_a_claim_lock_is_released_after_the_job_finishes(client, auth):
    job = client.post("/internal/jobs", json=job_payload(), headers=auth).json()

    assert client.runtime.backend.locks.get(job["claim_id"]) is None


def test_a_job_on_a_claim_held_by_another_worker_is_refused(client, auth, runner):
    runner.backend.locks.acquire("CP-20001", "another-worker", 600)
    payload = job_payload(claim={"claim_id": "CP-20001", "total_claimed_amount": 1281.4,
                                "claim_type": "bumper_dent", "phi_present": False})

    job = runner.submit(payload, inline=True)

    assert job is None
    assert runner.backend.locks.get("CP-20001")["holder"] == "another-worker"


def test_the_queue_carries_jobs_when_a_remote_queue_is_configured(runner):
    job = runner.enqueue(job_payload())

    assert job["status"] == "queued"
    assert runner.backend.queue.size() == 1

    drained = runner.drain_once()
    assert drained == job["id"]
    assert runner.backend.jobs.get(job["id"])["status"] == "completed"
    assert runner.backend.queue.size() == 0


def test_a_job_is_queued_when_a_remote_queue_is_configured(client, auth):
    client.runtime.backend.remote_queue = True

    response = client.post("/internal/jobs", json=job_payload(), headers=auth)

    assert response.status_code == 202
    job = response.json()
    assert job["status"] == "queued"
    assert client.runtime.backend.queue.size() == 1

    client.runtime.runner.drain_once()
    completed = client.get(f"/internal/jobs/{job['id']}", headers=auth).json()
    assert completed["status"] == "completed"


def test_a_failing_job_is_recorded_as_failed(runner, monkeypatch):
    def explode(_job, job_id=None):
        raise RuntimeError("parser crashed")

    monkeypatch.setattr(runner.pipeline, "process", explode)
    job = runner.enqueue(job_payload())

    assert runner.drain_once() == job["id"]

    stored = runner.backend.jobs.get(job["id"])
    assert stored["status"] == "failed"
    assert "parser crashed" in stored["error"]
    assert runner.backend.locks.get("CP-10001") is None
