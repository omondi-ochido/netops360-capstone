from flask import Blueprint, request

from app.extensions import get_container
from app.models.constants import AUTOMATION_STATUSES
from app.utils.auth import require_permission
from app.utils.responses import ok, ok_list
from app.utils.validators import json_body, parse_bool_arg, parse_pagination, validate_choice, validate_uuid

bp = Blueprint("automation", __name__, url_prefix="/api/automation")


@bp.post("/callback")
def callback():
    """n8n-only callback; authentication uses HMAC + timestamp/nonce replay protection."""
    payload = json_body(request)
    result = get_container().automation.complete_callback(
        request.get_data(cache=True),
        request.headers.get("X-NetOps-Signature"),
        payload,
        timestamp=request.headers.get("X-NetOps-Timestamp"),
        nonce=request.headers.get("X-NetOps-Nonce") or request.headers.get("X-NetOps-Request-ID"),
        signature_v2=request.headers.get("X-NetOps-Signature-V2"),
    )
    return ok(result)


@bp.get("/status")
@require_permission("automation.read")
def status():
    probe = bool(parse_bool_arg(request.args.get("probe"), "probe"))
    return ok(get_container().automation.integration_status(probe=probe))


@bp.get("/logs")
@require_permission("automation.read")
def logs():
    limit, offset = parse_pagination(request.args)
    status_val = request.args.get("status")
    if status_val:
        validate_choice(status_val, AUTOMATION_STATUSES, "status")
    incident_id = request.args.get("incident_id")
    device_id = request.args.get("device_id")
    rows = get_container().automation.list_logs(
        status=status_val,
        incident_id=validate_uuid(incident_id, "incident_id") if incident_id else None,
        device_id=validate_uuid(device_id, "device_id") if device_id else None,
        limit=limit, offset=offset,
    )
    return ok_list(rows, limit, offset)


@bp.post("/retry/<log_id>")
@require_permission("automation.execute")
def retry(log_id):
    c = get_container()
    log = c.automation.retry(log_id)
    c.audit.record("retry_requested", "automation", row=log)
    return ok(log, 202)
