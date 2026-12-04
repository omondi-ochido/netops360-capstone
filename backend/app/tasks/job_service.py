"""Durable background job tracking, idempotency, retries with exponential backoff, and crash recovery."""
import logging
from datetime import timedelta

from app.models.constants import JOB_STATUSES, JOB_TYPES
from app.tasks.locks import LockUnavailableError
from app.utils.exceptions import ConflictError, NotFoundError, ValidationError
from app.utils.timeutil import now_iso, parse_ts, utcnow
from app.utils.validators import validate_choice, validate_uuid

logger = logging.getLogger(__name__)


class JobService:
    """Manages persistent background job records and worker execution lifecycle."""

    def __init__(self, repo, config, lock_manager, dispatcher=None):
        self.repo = repo
        self.config = config
        self.locks = lock_manager
        self._dispatcher = dispatcher
        self._handlers = {}

    def register_handler(self, job_type: str, handler):
        self._handlers[job_type] = handler

    def set_dispatcher(self, dispatcher):
        self._dispatcher = dispatcher

    def compute_backoff_seconds(self, retry_count: int) -> int:
        base = max(1, int(getattr(self.config, "job_backoff_base_seconds", 15)))
        cap = max(base, int(getattr(self.config, "job_backoff_max_seconds", 900)))
        return min(cap, base * (2 ** max(0, int(retry_count))))

    def enqueue(
        self,
        job_type: str,
        payload: dict | None = None,
        *,
        idempotency_key: str | None = None,
        company_id: str | None = None,
        max_retries: int | None = None,
        execute_now: bool | None = None,
    ):
        """Create (or deduplicate) a background job and dispatch it to the configured backend."""
        validate_choice(job_type, JOB_TYPES, "job_type")
        if idempotency_key:
            existing = self.repo.find_active_background_job(idempotency_key)
            if existing is not None:
                return existing, False

        retries_limit = (
            int(max_retries)
            if max_retries is not None
            else int(getattr(self.config, "job_default_max_retries", 3))
        )
        job = self.repo.insert_background_job({
            "company_id": company_id,
            "job_type": job_type,
            "idempotency_key": idempotency_key,
            "status": "pending",
            "payload": payload or {},
            "result": None,
            "error_message": None,
            "retry_count": 0,
            "max_retries": max(0, retries_limit),
            "next_retry_at": None,
            "locked_by": None,
            "started_at": None,
            "completed_at": None,
        })
        if execute_now or (execute_now is None and getattr(self.config, "automation_synchronous", False)):
            return self.execute_job(job["id"]), True
        if self._dispatcher is not None:
            try:
                task_id = self._dispatcher(job["id"], job_type)
                if task_id:
                    job = self.repo.update_background_job(job["id"], {"celery_task_id": str(task_id)}) or job
            except Exception as exc:
                logger.error("Failed to dispatch background job %s (%s)", job["id"], type(exc).__name__)
                self.repo.update_background_job(job["id"], {
                    "status": "retrying" if retries_limit > 0 else "failed",
                    "error_message": f"Task dispatch failed ({type(exc).__name__})",
                    "next_retry_at": (
                        (utcnow() + timedelta(seconds=self.compute_backoff_seconds(0))).isoformat()
                        if retries_limit > 0 else None
                    ),
                })
        return self.repo.get_background_job(job["id"]) or job, True

    def execute_job(self, job_id: str, *, worker_id: str = "worker"):
        """Execute a job safely with distributed locking, idempotency, and retry tracking."""
        job_id = validate_uuid(job_id, "job_id")
        job = self.repo.get_background_job(job_id)
        if job is None:
            raise NotFoundError("Background job not found.")
        if job["status"] in ("completed", "cancelled"):
            return job

        lock_name = f"job:{job['idempotency_key'] or job['id']}"
        ttl = int(getattr(self.config, "job_lock_ttl_seconds", 120))
        try:
            with self.locks.hold(lock_name, ttl_seconds=ttl, owner=worker_id) as lease:
                if not lease.acquired:
                    logger.info("Skipping job %s: lock already held", job_id)
                    return self.repo.get_background_job(job_id) or job

                claimed = self.repo.claim_background_job(job_id, worker_id)
                if claimed is None:
                    return self.repo.get_background_job(job_id) or job

                handler = self._handlers.get(claimed["job_type"])
                if handler is None:
                    return self.repo.update_background_job(job_id, {
                        "status": "failed",
                        "completed_at": now_iso(),
                        "error_message": f"No handler registered for job type {claimed['job_type']}",
                    })

                try:
                    result = handler(claimed.get("payload") or {}, claimed)
                    return self.repo.update_background_job(job_id, {
                        "status": "completed",
                        "result": result if isinstance(result, dict) else {"value": result},
                        "error_message": None,
                        "completed_at": now_iso(),
                        "next_retry_at": None,
                    })
                except Exception as exc:
                    return self._handle_failure(claimed, exc)
        except LockUnavailableError as exc:
            logger.warning("Cannot execute job %s without distributed lock: %s", job_id, exc)
            return self.repo.get_background_job(job_id) or job

    def _handle_failure(self, job: dict, exc: Exception) -> dict:
        retry_count = int(job.get("retry_count") or 0)
        max_retries = int(job.get("max_retries") or 0)
        safe_error = f"{type(exc).__name__}: {str(exc)[:300]}" if str(exc) else type(exc).__name__
        if retry_count < max_retries:
            delay = self.compute_backoff_seconds(retry_count)
            next_at = (utcnow() + timedelta(seconds=delay)).isoformat()
            logger.warning(
                "Background job %s (%s) failed on attempt %s/%s; scheduling retry in %ss",
                job["id"], job["job_type"], retry_count + 1, max_retries, delay,
            )
            return self.repo.update_background_job(job["id"], {
                "status": "retrying",
                "retry_count": retry_count + 1,
                "next_retry_at": next_at,
                "error_message": safe_error,
                "locked_by": None,
            })
        logger.error("Background job %s (%s) exhausted %s retries", job["id"], job["job_type"], max_retries)
        return self.repo.update_background_job(job["id"], {
            "status": "failed",
            "completed_at": now_iso(),
            "next_retry_at": None,
            "error_message": safe_error,
            "locked_by": None,
        })

    def process_due_retries_and_stale(self, *, stale_after_seconds: int = 300) -> dict:
        """Recover crashed worker jobs and dispatch due retrying jobs."""
        now = utcnow()
        recovered = 0
        dispatched = 0

        for running_job in self.repo.list_background_jobs(status="running", limit=100):
            started = running_job.get("started_at") or running_job.get("created_at")
            if started and (now - parse_ts(started)).total_seconds() >= stale_after_seconds:
                retry_count = int(running_job.get("retry_count") or 0)
                max_retries = int(running_job.get("max_retries") or 0)
                if retry_count < max_retries:
                    self.repo.update_background_job(running_job["id"], {
                        "status": "retrying",
                        "retry_count": retry_count + 1,
                        "next_retry_at": now.isoformat(),
                        "error_message": "Worker heartbeat expired; job requeued after worker crash/restart.",
                        "locked_by": None,
                    })
                else:
                    self.repo.update_background_job(running_job["id"], {
                        "status": "failed",
                        "completed_at": now.isoformat(),
                        "error_message": "Worker crashed and max retries were exhausted.",
                        "locked_by": None,
                    })
                recovered += 1

        for retry_job in self.repo.list_background_jobs(status="retrying", limit=100):
            due_at = retry_job.get("next_retry_at")
            if due_at and parse_ts(due_at) > now:
                continue
            if getattr(self.config, "automation_synchronous", False):
                self.execute_job(retry_job["id"])
                dispatched += 1
            elif self._dispatcher is not None:
                try:
                    task_id = self._dispatcher(retry_job["id"], retry_job["job_type"])
                    if task_id:
                        self.repo.update_background_job(retry_job["id"], {"celery_task_id": str(task_id)})
                    dispatched += 1
                except Exception as exc:
                    logger.warning("Retry dispatch failed for job %s (%s)", retry_job["id"], type(exc).__name__)
        return {"recovered_stale": recovered, "dispatched_retries": dispatched}

    def retry_job(self, job_id: str):
        job = self.get_job(job_id)
        if job["status"] not in ("failed", "retrying", "pending"):
            raise ConflictError(f"Job in status '{job['status']}' cannot be retried.")
        updated = self.repo.update_background_job(job["id"], {
            "status": "pending",
            "next_retry_at": None,
            "error_message": None,
            "completed_at": None,
            "locked_by": None,
        })
        if getattr(self.config, "automation_synchronous", False):
            return self.execute_job(job["id"])
        if self._dispatcher is not None:
            task_id = self._dispatcher(job["id"], job["job_type"])
            if task_id:
                updated = self.repo.update_background_job(job["id"], {"celery_task_id": str(task_id)}) or updated
        return updated

    def get_job(self, job_id: str):
        row = self.repo.get_background_job(validate_uuid(job_id, "job_id"))
        if row is None:
            raise NotFoundError("Background job not found.")
        return row

    def list_jobs(self, *, status=None, job_type=None, limit=50, offset=0):
        if status:
            validate_choice(status, JOB_STATUSES, "status")
        if job_type:
            validate_choice(job_type, JOB_TYPES, "job_type")
        return self.repo.list_background_jobs(status=status, job_type=job_type, limit=limit, offset=offset)

    def stats(self) -> dict:
        counts = {s: 0 for s in JOB_STATUSES}
        for row in self.repo.list_background_jobs(limit=500):
            st = row.get("status")
            if st in counts:
                counts[st] += 1
        return {"counts": counts, "lock_backend": self.locks.health()}
