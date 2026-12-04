"""Background job handlers and Celery task definitions."""
import logging
import socket

from app.tasks.celery_app import celery_app, get_worker_container
from app.tasks.locks import LockUnavailableError

logger = logging.getLogger(__name__)


def _worker_id(suffix: str = "") -> str:
    host = socket.gethostname()
    return f"{host}:{suffix}" if suffix else host


def register_job_handlers(container):
    """Bind all durable job_type handlers to the Container's JobService."""
    jobs = container.jobs

    def handle_monitoring_cycle(payload, job):
        only_due = bool(payload.get("only_due", True))
        results = container.monitoring.run_cycle(only_due=only_due, persist_async=False)
        return {"checked": len(results), "results": results}

    def handle_monitoring_device(payload, job):
        device = container.devices.get(payload["device_id"])
        result = container.monitoring.check_and_record(device)
        return {"device_id": device["id"], "status": result["status"]}

    def handle_backup_run(payload, job):
        result = container.backups.run_backup(
            payload["device_id"],
            payload.get("backup_type", "manual"),
        )
        return {
            "success": result.get("success", True),
            "changed": result.get("changed", False),
            "backup_id": (result.get("backup") or {}).get("id"),
        }

    def handle_backup_scheduled(payload, job):
        results = container.backups.run_scheduled_backups()
        return {"devices": [{"hostname": h, "status": s} for h, s in results]}

    def handle_backup_restore(payload, job):
        return container.backups.restore_backup(
            payload["backup_id"],
            confirmed=bool(payload.get("confirmed", False)),
            actor_id=payload.get("actor_id"),
            dry_run=bool(payload.get("dry_run", False)),
        )

    def handle_automation_deliver(payload, job):
        log_id = payload["automation_log_id"]
        is_retry = bool(payload.get("is_retry", False))
        log = container.automation.deliver(log_id, is_retry=is_retry)
        return {"automation_log_id": log_id, "status": (log or {}).get("status")}

    def handle_retention_cleanup(payload, job):
        return container.retention.run_cleanup()

    jobs.register_handler("monitoring.cycle", handle_monitoring_cycle)
    jobs.register_handler("monitoring.device", handle_monitoring_device)
    jobs.register_handler("backup.run", handle_backup_run)
    jobs.register_handler("backup.scheduled", handle_backup_scheduled)
    jobs.register_handler("backup.restore", handle_backup_restore)
    jobs.register_handler("automation.deliver", handle_automation_deliver)
    jobs.register_handler("retention.cleanup", handle_retention_cleanup)


def build_celery_dispatcher(config):
    """Return a callable (job_id, job_type) -> task_id when Celery is enabled and available."""
    if celery_app is None:
        return None
    if getattr(config, "task_backend", "auto") == "local":
        return None
    if getattr(config, "task_backend", "auto") == "auto" and not (
        getattr(config, "redis_url", "") or getattr(config, "celery_broker_url", "")
    ):
        return None

    def dispatch(job_id: str, job_type: str):
        async_res = execute_background_job_task.apply_async(args=[job_id])
        return async_res.id

    return dispatch


if celery_app is not None:

    @celery_app.task(
        name="netops360.execute_job",
        bind=True,
        autoretry_for=(LockUnavailableError,),
        retry_backoff=True,
        retry_backoff_max=300,
        max_retries=5,
    )
    def execute_background_job_task(self, job_id: str):
        container = get_worker_container()
        return container.jobs.execute_job(job_id, worker_id=_worker_id(self.request.id or "celery"))

    @celery_app.task(name="netops360.monitoring_cycle", bind=True)
    def monitoring_cycle_task(self):
        container = get_worker_container()
        with container.locks.hold("scheduled:monitoring:cycle", ttl_seconds=60) as lease:
            if not lease.acquired:
                return {"skipped": "lock_held"}
            results = container.monitoring.run_cycle(only_due=True, persist_async=False)
            return {"checked": len(results)}

    @celery_app.task(name="netops360.automation_retry_due", bind=True)
    def automation_retry_due_task(self):
        container = get_worker_container()
        with container.locks.hold("scheduled:automation:retry_due", ttl_seconds=60) as lease:
            if not lease.acquired:
                return {"skipped": "lock_held"}
            return {"retried": container.automation.retry_due()}

    @celery_app.task(name="netops360.recover_and_retry_jobs", bind=True)
    def recover_and_retry_jobs_task(self):
        container = get_worker_container()
        with container.locks.hold("scheduled:jobs:recover", ttl_seconds=60) as lease:
            if not lease.acquired:
                return {"skipped": "lock_held"}
            return container.jobs.process_due_retries_and_stale()

    @celery_app.task(name="netops360.scheduled_backups", bind=True)
    def scheduled_backups_task(self):
        container = get_worker_container()
        with container.locks.hold("scheduled:backups:run", ttl_seconds=600) as lease:
            if not lease.acquired:
                return {"skipped": "lock_held"}
            job, _ = container.jobs.enqueue(
                "backup.scheduled",
                payload={"trigger": "celery_beat"},
                idempotency_key="scheduled:backups:active",
                execute_now=True,
            )
            return job

    @celery_app.task(name="netops360.retention_cleanup", bind=True)
    def retention_cleanup_task(self):
        container = get_worker_container()
        with container.locks.hold("scheduled:retention:cleanup", ttl_seconds=600) as lease:
            if not lease.acquired:
                return {"skipped": "lock_held"}
            return container.retention.run_cleanup()
