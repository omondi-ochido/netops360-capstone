"""Supabase (PostgREST) implementation of the repository interface.

All access goes through the supabase-py query builder or RPC with bound
parameters - no SQL string is ever assembled from request data.
Raw database errors are logged (sanitised) and converted to safe AppErrors.
"""
import logging
import re
import threading
from contextlib import contextmanager

import httpx

from app.models.constants import ACTIVE_INCIDENT_STATUSES
from app.utils.exceptions import ConflictError, DatabaseError, ValidationError
from app.utils.timeutil import now_iso, parse_ts

try:  # postgrest ships with supabase-py
    from postgrest.exceptions import APIError
except ImportError:  # pragma: no cover
    class APIError(Exception):
        pass

logger = logging.getLogger(__name__)
_RULE_CACHE_UNSET = object()

BACKUP_META_COLUMNS = (
    "id,device_id,backup_type,status,checksum,created_at,completed_at,error_message,metadata"
)

TENANT_TABLES = {"profiles", "devices", "monitoring_logs", "rules", "incidents",
                 "incident_events", "config_backups", "automation_logs", "audit_logs",
                 "background_jobs", "device_credentials"}


class _TenantBuilder:
    """Add the authenticated tenant predicate to all user-facing table queries."""
    def __init__(self, builder, table, company_id=None, filter_enabled=True):
        self._builder = builder
        self._table = table
        self._company_id = company_id if table in TENANT_TABLES else None
        self._filter_enabled = filter_enabled

    def __getattr__(self, name):
        attr = getattr(self._builder, name)
        if not callable(attr):
            return attr

        def invoke(*args, **kwargs):
            if self._company_id and name in ("insert", "upsert", "update") and args:
                payload = args[0]
                if isinstance(payload, dict):
                    payload = {**payload, "company_id": self._company_id}
                elif isinstance(payload, list):
                    payload = [{**row, "company_id": self._company_id} for row in payload]
                args = (payload, *args[1:])
            result = attr(*args, **kwargs)
            filter_enabled = self._filter_enabled and name not in ("insert", "upsert")
            return _TenantBuilder(result, self._table, self._company_id, filter_enabled)
        return invoke

    def apply_tenant_filter(self):
        if self._company_id and self._filter_enabled:
            self._builder = self._builder.eq("company_id", self._company_id)
        return self._builder


def _execute(builder):
    if isinstance(builder, _TenantBuilder):
        builder = builder.apply_tenant_filter()
    for attempt in range(2):
        try:
            return builder.execute()
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            if attempt == 0:
                logger.warning("Transient Supabase transport error (%s); retrying once",
                               type(exc).__name__)
                continue
            logger.error("Supabase request failed after retry: %s", type(exc).__name__)
            raise DatabaseError() from None
        except APIError as exc:
            code = str(getattr(exc, "code", "") or "")
            message = str(getattr(exc, "message", "") or "")[:200]
            logger.error("Supabase API error code=%s message=%s", code, message)
            if code == "23505":
                raise ConflictError("A record with the same unique value already exists.") from None
            if code == "23503":
                raise ConflictError("The record is referenced by, or refers to, other records.") from None
            if code in ("23514", "23502", "22P02", "22023", "22007", "22003"):
                raise ValidationError("The data violates a database constraint.") from None
            raise DatabaseError() from None
        except Exception as exc:  # network errors, timeouts, bad credentials, ...
            logger.error("Supabase request failed: %s", type(exc).__name__)
            raise DatabaseError() from None


def _first(response):
    data = response.data
    return data[0] if data else None


def _rpc_row(response):
    data = response.data
    if isinstance(data, list):
        return data[0] if data else None
    return data


class SupabaseRepository:
    def __init__(self, client, client_factory=None):
        self._initial_client = client
        self._client_factory = client_factory
        self._rule_cache = threading.local()

    @property
    def client(self):
        if self._client_factory is not None:
            return self._client_factory()
        return self._initial_client

    @contextmanager
    def cache_enabled_rules(self):
        previous = getattr(self._rule_cache, "enabled_rules", _RULE_CACHE_UNSET)
        self._rule_cache.enabled_rules = None
        try:
            rules = self.list_rules(enabled_only=True)
            self._rule_cache.enabled_rules = rules
            yield rules
        finally:
            if previous is _RULE_CACHE_UNSET:
                del self._rule_cache.enabled_rules
            else:
                self._rule_cache.enabled_rules = previous

    def _t(self, name):
        company_id = None
        try:
            from flask import g, has_request_context
            if has_request_context():
                profile = getattr(g, "auth_profile", None)
                permissions = getattr(g, "auth_permissions", set()) or set()
                if profile and profile.get("company_id") and "system.manage" not in permissions:
                    company_id = str(profile["company_id"])
        except RuntimeError:
            pass
        return _TenantBuilder(self.client.table(name), name, company_id)

    def insert_audit_log(self, data):
        return _first(_execute(self._t("audit_logs").insert(data)))

    # ---------------------------------------------------------- auth / RBAC
    def get_profile(self, user_id):
        return _first(_execute(self._t("profiles").select("*").eq("id", str(user_id)).limit(1)))

    def profile_exists_by_email(self, email):
        return bool(_execute(self._t("profiles").select("id").ilike("email", str(email)).limit(1)).data)

    def list_profiles(self, limit=50, offset=0, search=None, status=None, company_id=None):
        q = self._t("profiles").select("*", count="exact").order("email")
        if company_id:
            q = q.eq("company_id", str(company_id))
        if status:
            q = q.eq("account_status", status)
        if search:
            term = re.sub(r"[^A-Za-z0-9@.+_ -]", "", str(search).strip())[:100]
            q = q.or_(f"email.ilike.%{term}%,full_name.ilike.%{term}%")
        res = _execute(q.range(offset, offset + limit - 1))
        return res.data, res.count

    def create_profile(self, data):
        return _first(_execute(self._t("profiles").insert(data)))

    def create_company_invitation(self, data):
        return _first(_execute(self._t("company_invitations").insert(data)))

    def provision_company_invitation(self, data):
        return _rpc_row(_execute(self.client.rpc("provision_company_invitation", {
            "p_user_id": str(data["user_id"]), "p_email": data["email"],
            "p_full_name": data["full_name"], "p_phone_number": data.get("phone_number"),
            "p_invited_by": str(data["invited_by"]), "p_role_id": str(data["role_id"]),
            "p_expires_at": data["expires_at"],
        })))

    def accept_company_invitation(self, user_id):
        return _rpc_row(_execute(self.client.rpc("accept_company_invitation", {
            "p_user_id": str(user_id),
        })))

    def register_company(self, data):
        try:
            response = _execute(self.client.rpc("register_company_with_initial_admin", {
                "p_user_id": str(data["id"]),
                "p_email": data["email"],
                "p_full_name": data["full_name"],
                "p_company_name": data["company_name"],
            }))
            return _rpc_row(response)
        except ConflictError:
            normalized = " ".join(data["company_name"].split()).lower()
            exists = _execute(self._t("companies").select("id")
                              .eq("normalized_company_name", normalized).limit(1)).data
            if exists:
                return {"status": "company_exists"}
            raise

    def update_profile(self, user_id, data):
        return _first(_execute(self._t("profiles").update(data).eq("id", str(user_id))))

    def list_roles(self):
        return _execute(self._t("roles").select("*").order("name")).data

    def get_role(self, role_id):
        return _first(_execute(self._t("roles").select("*").eq("id", str(role_id)).limit(1)))

    def get_role_by_name(self, role_name):
        return _first(_execute(self._t("roles").select("*").eq("name", role_name).limit(1)))

    def list_permissions(self):
        return _execute(self._t("permissions").select("*").order("permission_key")).data

    def list_user_role_rows(self, user_id):
        return _execute(self._t("user_roles").select(
            "id,user_id,role_id,assigned_by,assigned_at,role:roles(id,name,description)"
        ).eq("user_id", str(user_id))).data

    def get_user_roles(self, user_id):
        return [row["role"]["name"] for row in self.list_user_role_rows(user_id) if row.get("role")]

    def get_user_permissions(self, user_id, role_ids=None):
        if role_ids is None:
            roles = _execute(self._t("user_roles").select("role_id").eq("user_id", str(user_id))).data
            role_ids = [row["role_id"] for row in roles]
        if not role_ids:
            return []
        rows = _execute(self._t("role_permissions").select(
            "permission:permissions(permission_key)"
        ).in_("role_id", role_ids)).data
        return sorted({row["permission"]["permission_key"] for row in rows if row.get("permission")})

    def get_role_permissions(self, role_id):
        rows = _execute(self._t("role_permissions").select(
            "permission:permissions(permission_key)"
        ).eq("role_id", str(role_id))).data
        return sorted({row["permission"]["permission_key"] for row in rows if row.get("permission")})

    def assign_user_role(self, user_id, role_id, assigned_by):
        return _first(_execute(self._t("user_roles").insert({
            "user_id": str(user_id), "role_id": str(role_id), "assigned_by": str(assigned_by),
        })))

    def remove_user_role(self, user_id, role_id):
        return bool(_execute(self._t("user_roles").delete()
                             .eq("user_id", str(user_id)).eq("role_id", str(role_id))).data)

    def count_active_super_admins(self):
        role = self.get_role_by_name("super_admin")
        if not role:
            return 0
        rows = _execute(self._t("user_roles").select("user_id").eq("role_id", role["id"])).data
        user_ids = [row["user_id"] for row in rows]
        if not user_ids:
            return 0
        return len(_execute(self._t("profiles").select("id").in_("id", user_ids)
                            .eq("account_status", "active")).data)

    def count_company_assistant_users(self, actor_id, company_name):
        response = _execute(self.client.rpc("count_company_assistant_users", {
            "p_actor_id": str(actor_id),
            "p_company_name": company_name,
        }))
        value = _rpc_row(response)
        if isinstance(value, int):
            return value
        if isinstance(value, dict):
            count = value.get("count_company_assistant_users")
            if isinstance(count, int):
                return count
        raise DatabaseError("The company assistant invite count could not be retrieved.")

    def reserve_company_assistant_invite(self, actor_id, invitee_email, company_name):
        response = _execute(self.client.rpc("reserve_company_assistant_invite", {
            "p_actor_id": str(actor_id),
            "p_invitee_email": invitee_email.lower(),
            "p_company_name": company_name,
        }))
        value = _rpc_row(response)
        if isinstance(value, bool):
            return value
        if isinstance(value, dict):
            reserved = value.get("reserve_company_assistant_invite")
            if isinstance(reserved, bool):
                return reserved
        raise DatabaseError("The company assistant invite slot could not be reserved.")

    def cancel_company_assistant_invite(self, actor_id, invitee_email):
        _execute(self.client.rpc("cancel_company_assistant_invite", {
            "p_actor_id": str(actor_id),
            "p_invitee_email": invitee_email.lower(),
        }))

    def list_user_audit_logs(self, user_id, limit=50, offset=0):
        return _execute(self._t("audit_logs").select("*").eq("actor_user_id", str(user_id))
                        .order("occurred_at", desc=True).range(offset, offset + limit - 1)).data

    def list_company_audit_logs(self, company_id, limit=50, offset=0):
        response = _execute(self._t("audit_logs").select("*", count="exact")
                            .eq("company_id", str(company_id))
                            .order("occurred_at", desc=True).range(offset, offset + limit - 1))
        return response.data, response.count

    def is_session_revoked(self, session_id):
        return bool(_execute(self._t("revoked_sessions").select("session_id")
                             .eq("session_id", str(session_id)).limit(1)).data)

    def revoke_session(self, session_id, user_id, expires_at):
        return _first(_execute(self._t("revoked_sessions").upsert({
            "session_id": str(session_id), "user_id": str(user_id), "expires_at": expires_at,
        }, on_conflict="session_id")))

    def consume_auth_rate_limit(self, bucket_key, limit, window_seconds):
        response = _execute(self.client.rpc("consume_auth_rate_limit", {
            "p_bucket_key": bucket_key, "p_limit": limit, "p_window_seconds": window_seconds,
        }))
        value = _rpc_row(response)
        if isinstance(value, bool):
            return value
        if isinstance(value, dict):
            return bool(value.get("consume_auth_rate_limit"))
        raise DatabaseError("The authentication rate limit could not be checked.")

    # ------------------------------------------------------------------ health
    def ping(self):
        _execute(self._t("rules").select("id").limit(1))
        return True

    # ----------------------------------------------------------------- devices
    def list_devices(self, include_inactive=False, monitoring_enabled=None, status=None,
                     limit=None, offset=0):
        q = self._t("devices").select("*")
        if not include_inactive:
            q = q.eq("is_active", True)
        if monitoring_enabled is not None:
            q = q.eq("monitoring_enabled", monitoring_enabled)
        if status is not None:
            q = q.eq("current_status", status)
        q = q.order("hostname")
        if limit is not None:
            q = q.range(offset, offset + limit - 1)
        return _execute(q).data

    def get_device(self, device_id):
        return _first(_execute(self._t("devices").select("*").eq("id", str(device_id)).limit(1)))

    def get_device_by_hostname(self, hostname):
        # ilike with an escaped literal gives case-insensitive equality
        escaped = str(hostname).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return _first(_execute(self._t("devices").select("*").ilike("hostname", escaped).limit(1)))

    def create_device(self, data):
        return _first(_execute(self._t("devices").insert(data)))

    def update_device(self, device_id, data):
        return _first(_execute(self._t("devices").update(data).eq("id", str(device_id))))

    # ------------------------------------------------------- monitoring logs
    def insert_monitoring_log(self, data):
        return _first(_execute(self._t("monitoring_logs").insert(data)))

    def list_monitoring_logs(self, device_id=None, status=None, since=None, until=None,
                             limit=50, offset=0):
        q = self._t("monitoring_logs").select("*")
        if device_id:
            q = q.eq("device_id", device_id)
        if status:
            q = q.eq("status", status)
        if since:
            q = q.gte("checked_at", since)
        if until:
            q = q.lte("checked_at", until)
        q = q.order("checked_at", desc=True).range(offset, offset + limit - 1)
        return _execute(q).data

    # ------------------------------------------------------------------ rules
    def list_rules(self, enabled_only=False, limit=None, offset=0):
        cached_rules = getattr(self._rule_cache, "enabled_rules", _RULE_CACHE_UNSET)
        if enabled_only and limit is None and offset == 0 and cached_rules is not _RULE_CACHE_UNSET:
            if cached_rules is not None:
                return cached_rules
        q = self._t("rules").select("*")
        if enabled_only:
            q = q.eq("enabled", True)
        q = q.order("name")
        if limit is not None:
            q = q.range(offset, offset + limit - 1)
        return _execute(q).data

    def get_rule(self, rule_id):
        return _first(_execute(self._t("rules").select("*").eq("id", str(rule_id)).limit(1)))

    def create_rule(self, data):
        return _first(_execute(self._t("rules").insert(data)))

    def update_rule(self, rule_id, data):
        return _first(_execute(self._t("rules").update(data).eq("id", str(rule_id))))

    def delete_rule(self, rule_id):
        return bool(_execute(self._t("rules").delete().eq("id", str(rule_id))).data)

    def rule_has_incidents(self, rule_id):
        res = _execute(self._t("incidents").select("id").eq("rule_id", str(rule_id)).limit(1))
        return bool(res.data)

    # -------------------------------------------------------------- incidents
    def open_incident(self, device_id, rule_id, title, description, severity,
                      trigger_metric, trigger_value):
        res = _execute(self.client.rpc("open_incident", {
            "p_device_id": device_id, "p_rule_id": rule_id, "p_title": title,
            "p_description": description, "p_severity": severity,
            "p_trigger_metric": trigger_metric, "p_trigger_value": trigger_value,
        }))
        row = _rpc_row(res)
        if not row or not row.get("incident"):
            raise DatabaseError()
        return row["incident"], bool(row["created"])

    def resolve_incident(self, incident_id, resolution_value, reason):
        res = _execute(self.client.rpc("resolve_incident", {
            "p_incident_id": str(incident_id), "p_resolution_value": resolution_value,
            "p_reason": reason,
        }))
        row = _rpc_row(res)
        if not row or not row.get("incident"):
            return None, False
        return row["incident"], bool(row["changed"])

    def acknowledge_incident(self, incident_id):
        now = now_iso()
        res = _execute(
            self._t("incidents")
            .update({"status": "acknowledged", "acknowledged_at": now})
            .eq("id", str(incident_id))
            .eq("status", "open")  # atomic: only an open incident can be acknowledged
        )
        row = _first(res)
        if row:
            return row, True
        return self.get_incident(incident_id), False

    def find_active_incident(self, device_id, rule_id):
        q = (self._t("incidents").select("*").eq("device_id", device_id).eq("rule_id", rule_id)
             .in_("status", list(ACTIVE_INCIDENT_STATUSES)).limit(1))
        return _first(_execute(q))

    def get_incident(self, incident_id):
        return _first(_execute(self._t("incidents").select("*").eq("id", str(incident_id)).limit(1)))

    def list_incidents(self, status=None, severity=None, device_id=None, rule_id=None,
                       active_only=False, correlation_id=None, assigned_to=None,
                       limit=50, offset=0):
        q = self._t("incidents").select("*")
        if status:
            q = q.eq("status", status)
        if severity:
            q = q.eq("severity", severity)
        if device_id:
            q = q.eq("device_id", device_id)
        if rule_id:
            q = q.eq("rule_id", rule_id)
        if correlation_id:
            q = q.eq("correlation_id", correlation_id)
        if assigned_to:
            q = q.eq("assigned_to", assigned_to)
        if active_only:
            q = q.in_("status", list(ACTIVE_INCIDENT_STATUSES))
        q = q.order("triggered_at", desc=True).range(offset, offset + limit - 1)
        return _execute(q).data

    def update_incident(self, incident_id, data):
        return _first(_execute(self._t("incidents").update(data).eq("id", str(incident_id))))

    def insert_incident_event(self, data):
        return _first(_execute(self._t("incident_events").insert(data)))

    def list_incident_events(self, incident_id, limit=100, offset=0):
        q = (self._t("incident_events").select("*").eq("incident_id", str(incident_id))
             .order("created_at").range(offset, offset + limit - 1))
        return _execute(q).data

    def upsert_device_credential(self, data):
        return _first(_execute(self._t("device_credentials").upsert(
            data, on_conflict="device_id,credential_type"
        )))

    def get_device_credential(self, device_id, credential_type):
        return _first(_execute(
            self._t("device_credentials").select("*")
            .eq("device_id", str(device_id))
            .eq("credential_type", credential_type)
            .limit(1)
        ))

    def list_device_credentials(self, device_id):
        return _execute(
            self._t("device_credentials").select("*").eq("device_id", str(device_id))
        ).data

    def list_all_device_credentials(self, device_id=None):
        q = self._t("device_credentials").select("*")
        if device_id:
            q = q.eq("device_id", str(device_id))
        return _execute(q).data

    def delete_device_credential(self, device_id, credential_type):
        return bool(_execute(
            self._t("device_credentials").delete()
            .eq("device_id", str(device_id))
            .eq("credential_type", credential_type)
        ).data)

    # ---------------------------------------------------------------- backups
    def insert_backup(self, data):
        if data.get("status") == "success" and not (data.get("configuration") or "").strip():
            raise ValidationError("A successful backup cannot have an empty configuration.")
        return _first(_execute(self._t("config_backups").insert(data)))

    def list_backups(self, device_id=None, status=None, limit=50, offset=0):
        q = self._t("config_backups").select(BACKUP_META_COLUMNS)
        if device_id:
            q = q.eq("device_id", device_id)
        if status:
            q = q.eq("status", status)
        q = q.order("created_at", desc=True).range(offset, offset + limit - 1)
        return _execute(q).data

    def get_backup(self, backup_id):
        return _first(_execute(self._t("config_backups").select("*").eq("id", str(backup_id)).limit(1)))

    def latest_successful_backup(self, device_id):
        q = (self._t("config_backups").select(BACKUP_META_COLUMNS).eq("device_id", device_id)
             .eq("status", "success").order("created_at", desc=True).limit(1))
        return _first(_execute(q))

    def prune_old_backups(self, keep_latest=30, older_than=None):
        """Prune old successful backups per device.

        Keeps the latest ``keep_latest`` successful backups per device, and
        removes any backup older than ``older_than`` (an ISO-8601 timestamp)
        that is not among those kept.
        """
        if older_than is None:
            return 0
        cutoff = parse_ts(older_than)
        rows = _execute(
            self._t("config_backups").select("id,device_id,created_at").eq("status", "success")
        ).data
        by_device = {}
        for row in rows:
            by_device.setdefault(str(row["device_id"]), []).append(row)

        pruned = 0
        for device_id, device_backups in by_device.items():
            device_backups.sort(
                key=lambda r: parse_ts(r.get("created_at") or ""), reverse=True
            )
            keep_ids = {str(r["id"]) for r in device_backups[:keep_latest]}
            for row in device_backups[keep_latest:]:
                row_time = parse_ts(row.get("created_at") or "")
                if row_time is not None and row_time < cutoff and str(row["id"]) not in keep_ids:
                    _execute(self._t("config_backups").delete().eq("id", str(row["id"])))
                    pruned += 1
        return pruned

    # ------------------------------------------------------- automation logs
    def insert_automation_log(self, data):
        return _first(_execute(self._t("automation_logs").insert(data)))

    def update_automation_log(self, log_id, data):
        return _first(_execute(self._t("automation_logs").update(data).eq("id", str(log_id))))

    def complete_automation_log(self, log_id, data):
        # Conditional update makes terminal callback application safe under replays/races.
        result = _first(_execute(self._t("automation_logs").update(data)
                                 .eq("id", str(log_id)).in_("status", ["pending", "running"])))
        return result or self.get_automation_log(log_id)

    def update_automation_log_if_open(self, log_id, data):
        result = _first(_execute(self._t("automation_logs").update(data)
                                 .eq("id", str(log_id)).in_("status", ["pending", "running"])
                                 .is_("completed_at", "null")))
        return result or self.get_automation_log(log_id)

    def get_automation_log(self, log_id):
        return _first(_execute(self._t("automation_logs").select("*").eq("id", str(log_id)).limit(1)))

    def list_automation_logs(self, status=None, incident_id=None, device_id=None,
                             limit=50, offset=0):
        q = self._t("automation_logs").select("*")
        if status:
            q = q.eq("status", status)
        if incident_id:
            q = q.eq("incident_id", incident_id)
        if device_id:
            q = q.eq("device_id", device_id)
        q = q.order("created_at", desc=True).range(offset, offset + limit - 1)
        return _execute(q).data

    def find_automation_log(self, incident_id, trigger_type):
        q = (self._t("automation_logs").select("*").eq("incident_id", incident_id)
             .eq("trigger_type", trigger_type).limit(1))
        return _first(_execute(q))

    def find_automation_log_for_execution(self, execution_id, device_id, trigger_type):
        q = (self._t("automation_logs").select("*").eq("workflow_name", "n8n-config-backup")
             .eq("execution_id", execution_id).eq("device_id", str(device_id))
             .eq("trigger_type", trigger_type).limit(1))
        return _first(_execute(q))

    def list_retryable_automation_logs(self, max_retries):
        q = (self._t("automation_logs").select("*").in_("status", ["failed", "pending"])
             .lt("retry_count", max_retries).order("created_at").limit(100))
        return _execute(q).data

    # -------------------------------------------------------- background jobs
    def insert_background_job(self, data):
        return _first(_execute(self._t("background_jobs").insert(data)))

    def get_background_job(self, job_id):
        return _first(_execute(self._t("background_jobs").select("*").eq("id", str(job_id)).limit(1)))

    def update_background_job(self, job_id, data):
        return _first(_execute(self._t("background_jobs").update(data).eq("id", str(job_id))))

    def claim_background_job(self, job_id, worker_id):
        now = now_iso()
        return _first(_execute(
            self._t("background_jobs")
            .update({"status": "running", "locked_by": worker_id, "started_at": now})
            .eq("id", str(job_id))
            .in_("status", ["pending", "retrying"])
        ))

    def find_active_background_job(self, idempotency_key):
        return _first(_execute(
            self._t("background_jobs")
            .select("*")
            .eq("idempotency_key", idempotency_key)
            .in_("status", ["pending", "running", "retrying"])
            .limit(1)
        ))

    def list_background_jobs(self, status=None, job_type=None, limit=50, offset=0):
        q = self._t("background_jobs").select("*")
        if status:
            q = q.eq("status", status)
        if job_type:
            q = q.eq("job_type", job_type)
        q = q.order("created_at", desc=True).range(offset, offset + limit - 1)
        return _execute(q).data

    def consume_webhook_nonce(self, nonce, expires_at):
        try:
            _execute(self._t("webhook_nonces").insert({"nonce": str(nonce), "expires_at": expires_at}))
            return True
        except ConflictError:
            return False
