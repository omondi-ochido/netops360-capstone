"""Background job inspection and manual retry endpoints."""
from flask import Blueprint, request

from app.extensions import get_container
from app.models.constants import JOB_STATUSES, JOB_TYPES
from app.utils.auth import require_permission
from app.utils.responses import ok, ok_list
from app.utils.validators import parse_pagination, validate_choice

bp = Blueprint("jobs", __name__, url_prefix="/api/jobs")


@bp.get("", strict_slashes=False)
@require_permission("automation.read")
def list_jobs():
    limit, offset = parse_pagination(request.args)
    status = request.args.get("status")
    job_type = request.args.get("job_type")
    if status:
        validate_choice(status, JOB_STATUSES, "status")
    if job_type:
        validate_choice(job_type, JOB_TYPES, "job_type")
    rows = get_container().jobs.list_jobs(status=status, job_type=job_type, limit=limit, offset=offset)
    return ok_list(rows, limit, offset)


@bp.get("/stats")
@require_permission("automation.read")
def job_stats():
    return ok(get_container().jobs.stats())


@bp.get("/<job_id>")
@require_permission("automation.read")
def get_job(job_id):
    return ok(get_container().jobs.get_job(job_id))


@bp.post("/<job_id>/retry")
@require_permission("automation.execute")
def retry_job(job_id):
    c = get_container()
    job = c.jobs.retry_job(job_id)
    c.audit.record("job_retried", "automation", row=job)
    return ok(job, 202)
