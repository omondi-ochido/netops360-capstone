from flask import Blueprint, g, request

from app.extensions import get_container
from app.utils.auth import require_permission
from app.utils.responses import ok, ok_list
from app.utils.validators import json_body, parse_bool_arg, parse_pagination, validate_uuid

bp = Blueprint("incidents", __name__, url_prefix="/api/incidents")


def _actor_id():
    return (getattr(g, "auth_identity", {}) or {}).get("sub")


@bp.get("", strict_slashes=False)
@require_permission("incidents.read")
def list_incidents():
    c = get_container()
    limit, offset = parse_pagination(request.args)
    device_ref = request.args.get("device_id")
    device_id = c.devices.get(device_ref)["id"] if device_ref else None
    rule_id = request.args.get("rule_id")
    if rule_id:
        rule_id = validate_uuid(rule_id, "rule_id")
    rows = c.incidents.list(
        status=request.args.get("status"), severity=request.args.get("severity"),
        device_id=device_id, rule_id=rule_id,
        active_only=bool(parse_bool_arg(request.args.get("active"), "active")),
        correlation_id=request.args.get("correlation_id"),
        assigned_to=request.args.get("assigned_to"),
        limit=limit, offset=offset,
    )
    return ok_list(rows, limit, offset)


@bp.get("/correlated")
@require_permission("incidents.read")
def correlated_incidents():
    active_only = request.args.get("active")
    flag = True if active_only is None else bool(parse_bool_arg(active_only, "active"))
    return ok(get_container().incidents.correlated_groups(active_only=flag))


@bp.get("/<incident_id>")
@require_permission("incidents.read")
def get_incident(incident_id):
    return ok(get_container().incidents.get(incident_id))


@bp.get("/<incident_id>/history")
@require_permission("incidents.read")
def incident_history(incident_id):
    limit, offset = parse_pagination(request.args)
    rows = get_container().incidents.history(incident_id, limit=limit, offset=offset)
    return ok_list(rows, limit, offset)


@bp.post("/<incident_id>/acknowledge")
@require_permission("incidents.acknowledge")
def acknowledge(incident_id):
    c = get_container()
    before = c.incidents.get(incident_id)
    incident = c.incidents.acknowledge(incident_id, actor_id=_actor_id())
    if before.get("status") == "open" and incident.get("status") == "acknowledged":
        c.audit.record("acknowledged", "incident", row=incident, before=before)
    return ok(incident)


@bp.post("/<incident_id>/resolve")
@require_permission("incidents.resolve")
def resolve(incident_id):
    c = get_container()
    before = c.incidents.get(incident_id)
    body = request.get_json(silent=True) or {}
    reason = body.get("reason") if isinstance(body, dict) and isinstance(body.get("reason"), str) else "manually resolved"
    incident = c.incidents.resolve(incident_id, reason=reason, actor_id=_actor_id())
    if before.get("status") in ("open", "acknowledged") and incident.get("status") == "resolved":
        c.audit.record("resolved", "incident", row=incident, before=before)
    return ok(incident)


@bp.post("/<incident_id>/assign")
@require_permission("incidents.acknowledge")
def assign(incident_id):
    c = get_container()
    body = json_body(request)
    before = c.incidents.get(incident_id)
    incident = c.incidents.assign(incident_id, body.get("assigned_to"), actor_id=_actor_id())
    c.audit.record("assigned", "incident", row=incident, before=before)
    return ok(incident)


@bp.post("/<incident_id>/escalate")
@require_permission("incidents.acknowledge")
def escalate(incident_id):
    c = get_container()
    body = request.get_json(silent=True) or {}
    reason = body.get("reason") if isinstance(body, dict) and isinstance(body.get("reason"), str) else None
    before = c.incidents.get(incident_id)
    incident = c.incidents.escalate(incident_id, reason=reason, actor_id=_actor_id())
    c.audit.record("escalated", "incident", row=incident, before=before)
    return ok(incident)


@bp.post("/<incident_id>/comments")
@require_permission("incidents.acknowledge")
def add_comment(incident_id):
    c = get_container()
    body = json_body(request)
    event = c.incidents.add_comment(incident_id, body.get("message"), actor_id=_actor_id())
    return ok(event, 201)
