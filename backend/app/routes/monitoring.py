from flask import Blueprint, request

from app.extensions import get_container
from app.utils.auth import require_permission
from app.utils.responses import ok, ok_list
from app.utils.validators import (
    parse_bool_arg, parse_pagination, parse_timestamp_arg, validate_status,
)

bp = Blueprint("monitoring", __name__, url_prefix="/api/monitoring")


@bp.get("/history")
@require_permission("monitoring.read")
def history():
    c = get_container()
    limit, offset = parse_pagination(request.args)
    status = request.args.get("status")
    if status:
        validate_status(status)
    since = parse_timestamp_arg(request.args.get("since"), "since")
    until = parse_timestamp_arg(request.args.get("until"), "until")
    device_ref = request.args.get("device_id")
    if device_ref:
        rows = c.devices.history(device_ref, status=status, since=since, until=until,
                                 limit=limit, offset=offset)
    else:
        rows = c.repo.list_monitoring_logs(status=status, since=since, until=until,
                                           limit=limit, offset=offset)
    return ok_list(rows, limit, offset)


@bp.get("/latest")
@require_permission("monitoring.read")
def latest():
    devices = get_container().devices.list()
    fields = ("id", "hostname", "ip_address", "current_status", "last_latency_ms",
              "last_packet_loss", "last_checked_at", "last_seen_at", "monitoring_enabled")
    return ok([{k: d.get(k) for k in fields} for d in devices])


@bp.get("/summary")
@require_permission("monitoring.read")
def summary():
    return ok(get_container().monitoring.summary())


@bp.get("/health")
@require_permission("monitoring.read")
def monitoring_health():
    return ok(get_container().monitoring.health_status())


@bp.post("/run")
@require_permission("monitoring.manage")
def run_now():
    """Trigger an immediate check of all monitored devices."""
    c = get_container()
    if parse_bool_arg(request.args.get("async"), "async"):
        job, created = c.jobs.enqueue(
            "monitoring.cycle",
            {"only_due": False},
            idempotency_key="manual:monitoring:cycle",
            execute_now=False,
        )
        return ok({"queued": True, "created": created, "job": job}, 202)
    results = c.monitoring.run_cycle(
        only_due=False, persist_async=True, use_snapshot=True,
    )
    return ok({"checked": len(results), "results": results})
