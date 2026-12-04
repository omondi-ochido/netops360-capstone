from flask import Blueprint, jsonify

from app.extensions import get_container
from app.tasks.celery_app import is_celery_available
from app.utils.exceptions import AppError
from app.utils.timeutil import now_iso

bp = Blueprint("health", __name__, url_prefix="/api")


@bp.get("/health")
def health():
    c = get_container()
    try:
        c.repo.ping()
        database = {"status": "ok"}
    except AppError:
        database = {"status": "unavailable"}

    redis_health = c.locks.health()
    scheduler_mode = (
        "celery_beat"
        if (c.config.scheduler_mode == "celery_beat"
            or (c.config.scheduler_mode == "auto" and (c.config.redis_url or c.config.celery_broker_url) and is_celery_available()))
        else ("disabled" if c.config.scheduler_mode == "disabled" or not c.config.monitoring_enabled else "embedded")
    )

    overall_ok = database["status"] == "ok" and (
        not redis_health.get("configured") or redis_health.get("status") == "ok"
    )
    return jsonify({
        "status": "ok" if overall_ok else "degraded",
        "service": "netops360-backend",
        "database": database,
        "redis": redis_health,
        "celery": {"available": is_celery_available(), "backend": c.config.task_backend},
        "monitoring": {"running": c.monitor_runner.running, "scheduler_mode": scheduler_mode},
        "n8n": {"configured": c.automation.configured},
        "timestamp": now_iso(),
    })
