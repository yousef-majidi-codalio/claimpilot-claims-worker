"""Persistence, queueing and claim locking for the worker.

* **Jobs** live in Postgres (`DATABASE_URL`), or in memory when it is unset.
* **The queue** and the **claim locks** live in the key-value store
  (`KEY_VALUE_URL`, a Redis URL), or in memory when it is unset. A lock is what
  stops two workers processing the same claim at once; locks carry a TTL and are
  released at shift end if the worker never finished the file.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_job_id() -> str:
    return uuid.uuid4().hex


class JobStore(Protocol):
    def create(self, job_id: str, claim_id: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def get(self, job_id: str) -> dict[str, Any] | None: ...

    def update(self, job_id: str, **fields: Any) -> None: ...

    def list_recent(self, limit: int) -> list[dict[str, Any]]: ...


class MemoryJobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create(self, job_id: str, claim_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        job = {
            "id": job_id,
            "claim_id": claim_id,
            "status": "queued",
            "payload": payload,
            "result": None,
            "error": None,
            "created_at": utcnow().isoformat(),
            "started_at": None,
            "finished_at": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        return dict(job)

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(fields)

    def list_recent(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            jobs = [dict(job) for job in self._jobs.values()]
        jobs.sort(key=lambda job: job["created_at"], reverse=True)
        return jobs[:limit]


JOB_SCHEMA = """
CREATE TABLE IF NOT EXISTS processing_jobs (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload JSONB NOT NULL,
    result JSONB,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
)
"""


class PostgresJobStore:  # pragma: no cover - requires a live database
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._schema_ready = False
        self._lock = threading.Lock()

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5)

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._lock:
            if self._schema_ready:
                return
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(JOB_SCHEMA)
                conn.commit()
            self._schema_ready = True

    def create(self, job_id: str, claim_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.ensure_schema()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO processing_jobs (id, claim_id, status, payload)
                VALUES (%s, %s, 'queued', %s)
                RETURNING id, claim_id, status, payload, created_at
                """,
                (job_id, claim_id, json.dumps(payload)),
            )
            row = cur.fetchone()
            conn.commit()
        row["created_at"] = row["created_at"].isoformat()
        row["result"] = None
        row["error"] = None
        return row

    def get(self, job_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, claim_id, status, payload, result, error, created_at, started_at, finished_at
                FROM processing_jobs WHERE id = %s
                """,
                (job_id,),
            )
            row = cur.fetchone()
        return _serialise(row) if row else None

    def update(self, job_id: str, **fields: Any) -> None:
        self.ensure_schema()
        columns = []
        values: list[Any] = []
        for name, value in fields.items():
            if name not in {"status", "result", "error", "started_at", "finished_at"}:
                continue
            columns.append(f"{name} = %s")
            values.append(json.dumps(value) if name == "result" and value is not None else value)
        if not columns:
            return
        values.append(job_id)
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE processing_jobs SET {', '.join(columns)} WHERE id = %s", values)
            conn.commit()

    def list_recent(self, limit: int) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, claim_id, status, payload, result, error, created_at, started_at, finished_at
                FROM processing_jobs ORDER BY created_at DESC LIMIT %s
                """,
                (limit,),
            )
            return [_serialise(row) for row in cur.fetchall()]


def _serialise(row: dict[str, Any]) -> dict[str, Any]:
    job = dict(row)
    for key in ("created_at", "started_at", "finished_at"):
        if job.get(key) is not None and hasattr(job[key], "isoformat"):
            job[key] = job[key].isoformat()
    return job


class JobQueue(Protocol):
    def push(self, job_id: str) -> None: ...

    def pop(self, timeout: float = 0.0) -> str | None: ...

    def size(self) -> int: ...


class MemoryQueue:
    def __init__(self) -> None:
        self._items: list[str] = []
        self._lock = threading.Lock()

    def push(self, job_id: str) -> None:
        with self._lock:
            self._items.append(job_id)

    def pop(self, timeout: float = 0.0) -> str | None:
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            with self._lock:
                if self._items:
                    return self._items.pop(0)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)

    def size(self) -> int:
        with self._lock:
            return len(self._items)


class RedisQueue:  # pragma: no cover - requires a live key-value store
    def __init__(self, url: str, name: str) -> None:
        self._url = url
        self._name = name

    def _client(self):
        import redis

        return redis.Redis.from_url(self._url)

    def push(self, job_id: str) -> None:
        self._client().lpush(self._name, job_id)

    def pop(self, timeout: float = 0.0) -> str | None:
        result = self._client().brpop(self._name, timeout=max(int(timeout), 1))
        if not result:
            return None
        return result[1].decode() if isinstance(result[1], bytes) else str(result[1])

    def size(self) -> int:
        return int(self._client().llen(self._name))


class ClaimLocks(Protocol):
    def acquire(self, claim_id: str, holder: str, ttl_seconds: int) -> bool: ...

    def release(self, claim_id: str) -> dict[str, Any] | None: ...

    def get(self, claim_id: str) -> dict[str, Any] | None: ...

    def stale(self, before: datetime) -> list[dict[str, Any]]: ...


class MemoryLocks:
    def __init__(self) -> None:
        self._locks: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def acquire(self, claim_id: str, holder: str, ttl_seconds: int) -> bool:
        now = utcnow()
        with self._lock:
            existing = self._locks.get(claim_id)
            if existing is not None and existing["expires_at"] > now:
                return False
            self._locks[claim_id] = {
                "claim_id": claim_id,
                "holder": holder,
                "acquired_at": now,
                "expires_at": now + timedelta(seconds=ttl_seconds),
            }
            return True

    def release(self, claim_id: str) -> dict[str, Any] | None:
        with self._lock:
            lock = self._locks.pop(claim_id, None)
        return dict(lock) if lock else None

    def get(self, claim_id: str) -> dict[str, Any] | None:
        with self._lock:
            lock = self._locks.get(claim_id)
        return dict(lock) if lock else None

    def stale(self, before: datetime) -> list[dict[str, Any]]:
        with self._lock:
            locks = [dict(lock) for lock in self._locks.values()]
        return [lock for lock in locks if lock["expires_at"] <= before or lock["acquired_at"] <= before]


class RedisLocks:  # pragma: no cover - requires a live key-value store
    def __init__(self, url: str, prefix: str) -> None:
        self._url = url
        self._prefix = prefix

    def _client(self):
        import redis

        return redis.Redis.from_url(self._url)

    def _key(self, claim_id: str) -> str:
        return f"{self._prefix}{claim_id}"

    def acquire(self, claim_id: str, holder: str, ttl_seconds: int) -> bool:
        payload = json.dumps(
            {
                "claim_id": claim_id,
                "holder": holder,
                "acquired_at": utcnow().isoformat(),
            }
        )
        return bool(self._client().set(self._key(claim_id), payload, nx=True, ex=ttl_seconds))

    def release(self, claim_id: str) -> dict[str, Any] | None:
        client = self._client()
        key = self._key(claim_id)
        raw = client.get(key)
        if raw is None:
            return None
        client.delete(key)
        lock = json.loads(raw)
        lock.setdefault("claim_id", claim_id)
        return lock

    def get(self, claim_id: str) -> dict[str, Any] | None:
        raw = self._client().get(self._key(claim_id))
        if raw is None:
            return None
        lock = json.loads(raw)
        lock.setdefault("claim_id", claim_id)
        return lock

    def stale(self, before: datetime) -> list[dict[str, Any]]:
        client = self._client()
        stale = []
        for key in client.scan_iter(match=f"{self._prefix}*"):
            raw = client.get(key)
            if raw is None:
                continue
            lock = json.loads(raw)
            raw_key = key.decode() if isinstance(key, bytes) else str(key)
            claim_id = raw_key.removeprefix(self._prefix)
            lock["claim_id"] = claim_id
            acquired = datetime.fromisoformat(lock["acquired_at"])
            if acquired.tzinfo is None:
                acquired = acquired.replace(tzinfo=UTC)
            if acquired <= before:
                stale.append(lock)
        return stale


@dataclass
class Backend:
    jobs: JobStore
    queue: JobQueue
    locks: ClaimLocks
    remote_queue: bool

    def close(self) -> None:  # pragma: no cover - nothing to release
        return None


def build_backend(database_url: str, key_value_url: str, queue_name: str, lock_prefix: str) -> Backend:
    jobs: JobStore = PostgresJobStore(database_url) if database_url else MemoryJobStore()
    if key_value_url:
        return Backend(
            jobs=jobs,
            queue=RedisQueue(key_value_url, queue_name),
            locks=RedisLocks(key_value_url, lock_prefix),
            remote_queue=True,
        )
    return Backend(jobs=jobs, queue=MemoryQueue(), locks=MemoryLocks(), remote_queue=False)
