"""Celery application factory and Beat schedule for NetOps360 background workers."""
import logging
import threading

from app.config import Config

logger = logging.getLogger(__name__)

try:
    from celery import Celery
    CELERY_AVAILABLE = True
except ImportError:  # pragma: no cover - optional in lightweight test environments
    Celery = None
    CELERY_AVAILABLE = False

_worker_lock = threading.Lock()
_worker_container = None


def is_celery_available() -> bool:
    return CELERY_AVAILABLE


def get_worker_container():
    """Return a singleton Container for Celery worker processes (never starts MonitorRunner)."""
    global _worker_container
    with _worker_lock:
        if _worker_container is None:
            from app.extensions import Container
            from app.services.supabase_service import create_repository

            config = Config.from_env(load_env_file=True)
            config.validate(require_supabase=True)
            repo = create_repository(config)
            _worker_container = Container(config, repo)
        return _worker_container


def build_beat_schedule(config: Config) -> dict:
    monitor_every = max(10, int(config.monitoring_interval_seconds))
    schedule = {
        "monitoring-cycle": {
            "task": "netops360.monitoring_cycle",
            "schedule": float(monitor_every),
        },
        "automation-retry-due": {
            "task": "netops360.automation_retry_due",
            "schedule": 30.0,
        },
        "job-recovery-and-retries": {
            "task": "netops360.recover_and_retry_jobs",
            "schedule": 30.0,
        },
        "retention-cleanup": {
            "task": "netops360.retention_cleanup",
            "schedule": float(max(300, int(getattr(config, "retention_cleanup_interval_seconds", 86400)))),
        },
    }
    if config.backup_schedule_seconds and not config.n8n_backup_api_token:
        schedule["scheduled-config-backup"] = {
            "task": "netops360.scheduled_backups",
            "schedule": float(max(60, int(config.backup_schedule_seconds))),
        }
    return schedule


def create_celery_app(config: Config | None = None):
    if not CELERY_AVAILABLE:
        return None
    cfg = config or Config.from_env(load_env_file=True)
    broker = cfg.celery_broker_url or cfg.redis_url or "redis://localhost:6379/0"
    backend = cfg.celery_result_backend or cfg.redis_url or broker

    celery = Celery("netops360", broker=broker, backend=backend, include=["app.tasks.jobs"])
    celery.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_connection_retry_on_startup=True,
        task_track_started=True,
        result_expires=3600,
        beat_schedule=build_beat_schedule(cfg),
    )
    return celery


celery_app = create_celery_app() if CELERY_AVAILABLE else None
