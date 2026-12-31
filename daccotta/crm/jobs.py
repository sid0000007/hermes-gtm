"""Idempotent, retryable steps.

    result = run_job("research", f"research:company:{cid}:v1", lambda: do_research(cid), lead_id=lid)

- A step that already finished returns its saved result without running again, so a failed
  proposal never repeats the research before it.
- A failure is recorded with its error; after `max_attempts` the job is `needs_human` and
  stays that way until someone calls `reset_job`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .models import Job
from .session import session_scope

log = logging.getLogger("daccotta.jobs")


class NeedsHuman(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def run_job(kind: str, key: str, fn: Callable[[], dict[str, Any] | None], *, lead_id: int | None = None,
            max_attempts: int = 3, url: str | None = None) -> dict[str, Any]:
    with session_scope(url) as s:
        s.execute(insert(Job).values(kind=kind, idempotency_key=key, lead_id=lead_id, status="pending",
                                     attempts=0, result={}).on_conflict_do_nothing(index_elements=["idempotency_key"]))
        job = s.scalar(select(Job).where(Job.idempotency_key == key).with_for_update())
        if job.status == "done":
            return job.result
        if job.status == "needs_human":
            raise NeedsHuman(f"{key}: failed {job.attempts} times; last error: {job.last_error}")
        if job.status == "running" and job.started_at and (_now() - job.started_at).total_seconds() < 1800:
            raise RuntimeError(f"{key}: already running")
        job.status, job.started_at, job.attempts = "running", _now(), job.attempts + 1
        attempt = job.attempts

    try:
        result = fn() or {}
    except Exception as e:
        with session_scope(url) as s:
            job = s.scalar(select(Job).where(Job.idempotency_key == key))
            job.last_error = f"{type(e).__name__}: {e}"[:2000]
            job.status = "needs_human" if attempt >= max_attempts else "failed"
            job.finished_at = _now()
        log.warning("job failed", extra={"job": key, "attempt": attempt, "error": str(e)[:300]})
        raise

    with session_scope(url) as s:
        job = s.scalar(select(Job).where(Job.idempotency_key == key))
        job.status, job.result, job.finished_at, job.last_error = "done", result, _now(), None
    log.info("job done", extra={"job": key, "attempt": attempt})
    return result


def reset_job(key: str, url: str | None = None) -> bool:
    with session_scope(url) as s:
        job = s.scalar(select(Job).where(Job.idempotency_key == key))
        if not job:
            return False
        job.status, job.attempts, job.last_error = "pending", 0, None
        return True


def job_status(key: str, url: str | None = None) -> dict[str, Any] | None:
    with session_scope(url) as s:
        job = s.scalar(select(Job).where(Job.idempotency_key == key))
        if not job:
            return None
        return {"key": key, "kind": job.kind, "status": job.status, "attempts": job.attempts,
                "last_error": job.last_error}
