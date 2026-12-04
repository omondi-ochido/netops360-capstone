from flask import Blueprint, g, request

from app.extensions import get_container
from app.services.backup_service import safe_backup_view
from app.utils.auth import require_permission, require_recent_mfa
from app.utils.responses import ok, ok_list
from app.utils.validators import parse_bool_arg, parse_pagination

bp = Blueprint("backups", __name__, url_prefix="/api/backups")


@bp.get("", strict_slashes=False)
@require_permission("backups.read")
def list_backups():
    limit, offset = parse_pagination(request.args)
    rows = get_container().backups.list(
        device_id=request.args.get("device_id"), status=request.args.get("status"),
        limit=limit, offset=offset,
    )
    return ok_list([safe_backup_view(r) for r in rows], limit, offset)


@bp.get("/<backup_id>")
@require_permission("backups.read")
def get_backup(backup_id):
    """Returns sensitive configuration text to callers with backups.read permission."""
    c = get_container()
    backup = c.backups.get(backup_id)
    c.audit.record("sensitive_contents_read", "backup", row=backup)
    return ok(backup)


@bp.post("/<backup_id>/restore")
@require_permission("backups.restore")
@require_recent_mfa
def restore_backup(backup_id):
    """Restore a device configuration from a previous backup.

    Requires ``confirmed=true`` to actually push configuration to the device.
    Without it, returns a dry-run plan describing what would happen.
    """
    c = get_container()
    data = request.get_json(silent=True) or {}
    confirmed = parse_bool_arg(data.get("confirmed"), "confirmed") is True
    dry_run = parse_bool_arg(data.get("dry_run"), "dry_run") is True

    result = c.backups.restore_backup(
        backup_id,
        confirmed=confirmed,
        actor_id=g.auth_identity["sub"],
        dry_run=dry_run,
    )

    c.audit.record(
        "backup_restored" if result.get("restored") else "backup_restore_planned",
        "backup",
        row={"id": backup_id, "device_id": result.get("device_id"), "dry_run": dry_run},
    )

    status = 200 if result.get("restored") or result.get("dry_run") else 202
    return ok(result, status)


@bp.get("/<backup_id>/compare/<other_backup_id>")
@require_permission("backups.read")
def compare_backups(backup_id, other_backup_id):
    """Return a unified diff between two backups' configuration contents."""
    c = get_container()
    comparison = c.backups.compare_backups(backup_id, other_backup_id)
    c.audit.record(
        "backups_compared", "backup",
        row={"id": backup_id, "compared_with": other_backup_id,
             "identical": comparison.get("identical")},
    )
    return ok(comparison)


@bp.post("/<backup_id>/rollback")
@require_permission("backups.restore")
@require_recent_mfa
def rollback_backup(backup_id):
    """Rollback a device to the configuration captured in the specified backup.

    Convenience alias for restore with the rollback backup type implied.
    """
    c = get_container()
    data = request.get_json(silent=True) or {}
    confirmed = parse_bool_arg(data.get("confirmed"), "confirmed") is True

    result = c.backups.restore_backup(
        backup_id,
        confirmed=confirmed,
        actor_id=g.auth_identity["sub"],
        dry_run=False,
    )

    if result.get("restored"):
        result["rolled_back_to_backup_id"] = backup_id

    c.audit.record(
        "backup_rolled_back" if result.get("restored") else "backup_rollback_planned",
        "backup",
        row={"id": backup_id, "device_id": result.get("device_id"), "restored": bool(result.get("restored"))},
    )

    status = 200 if result.get("restored") else 202
    return ok(result, status)
