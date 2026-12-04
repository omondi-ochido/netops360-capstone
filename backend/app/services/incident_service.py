"""Incident lifecycle, deterministic event correlation, escalation, assignment, and history."""
import logging

from app.models.constants import INCIDENT_STATUSES, RULE_SEVERITIES
from app.services.rule_engine import OPERATOR_SYMBOLS
from app.utils.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.utils.timeutil import now_iso, parse_ts, utcnow
from app.utils.validators import validate_choice, validate_uuid

logger = logging.getLogger(__name__)


class IncidentService:
    def __init__(self, repo, automation=None):
        self.repo = repo
        self.automation = automation
        self.on_opened = []  # callables(incident, device, rule); failures are isolated

    # ------------------------------------------------------------ correlation
    def _correlate_new_incident(self, incident, device):
        """Link a newly opened incident to upstream parent or site-level peers (deterministic)."""
        parent_inc = None
        corr_reason = None
        visited = {str(device["id"])}
        cursor = device.get("parent_device_id")

        for _ in range(5):
            if not cursor or str(cursor) in visited:
                break
            visited.add(str(cursor))
            parent_dev = self.repo.get_device(str(cursor))
            if not parent_dev:
                break
            active_parent = self.repo.list_incidents(device_id=parent_dev["id"], active_only=True, limit=10)
            critical_or_offline = next(
                (i for i in active_parent if i.get("severity") == "critical" or i.get("trigger_metric") == "device_status"),
                None,
            )
            if critical_or_offline:
                parent_inc = critical_or_offline
                corr_reason = f"Upstream device {parent_dev['hostname']} has an active {critical_or_offline['severity']} incident"
                break
            cursor = parent_dev.get("parent_device_id")

        if parent_inc is None:
            same_device_active = [
                i for i in self.repo.list_incidents(device_id=device["id"], active_only=True, limit=10)
                if i["id"] != incident["id"]
            ]
            if same_device_active:
                root = next((i for i in same_device_active if i.get("severity") == "critical"), same_device_active[0])
                parent_inc = root
                corr_reason = f"Co-occurring incident on {device['hostname']}"

        correlation_id = None
        parent_incident_id = None
        if parent_inc is not None:
            correlation_id = parent_inc.get("correlation_id") or parent_inc["id"]
            parent_incident_id = parent_inc["id"]
        else:
            site = device.get("site")
            now = utcnow()
            if site:
                for peer in self.repo.list_incidents(rule_id=incident["rule_id"], active_only=True, limit=25):
                    if peer["id"] == incident["id"]:
                        continue
                    peer_dev = self.repo.get_device(peer["device_id"])
                    if peer_dev and peer_dev.get("site") == site:
                        triggered = peer.get("triggered_at")
                        if triggered and abs((now - parse_ts(triggered)).total_seconds()) <= 120:
                            correlation_id = peer.get("correlation_id") or peer["id"]
                            corr_reason = f"Site-wide {site} correlation for same rule"
                            break

        if correlation_id is None:
            correlation_id = incident["id"]

        patch = {"correlation_id": correlation_id}
        if parent_incident_id:
            patch["parent_incident_id"] = parent_incident_id
        if corr_reason:
            patch["correlated_reason"] = corr_reason

        if hasattr(self.repo, "update_incident"):
            updated = self.repo.update_incident(incident["id"], patch)
            if updated:
                incident = updated
        return incident

    def _record_event(self, incident, event_type: str, actor_id: str | None = None,
                      message: str | None = None, metadata: dict | None = None):
        if not hasattr(self.repo, "insert_incident_event"):
            return
        try:
            self.repo.insert_incident_event({
                "incident_id": incident["id"],
                "company_id": incident.get("company_id"),
                "event_type": event_type,
                "actor_user_id": actor_id,
                "message": message,
                "metadata": metadata or {},
            })
        except Exception:
            logger.exception("Failed to write incident event for %s", incident.get("id"))

    # ---------------------------------------------------------------- lifecycle
    def open_incident(self, device, rule, actual):
        """Open (or touch) the active incident for device+rule. Returns (incident, created)."""
        symbol = OPERATOR_SYMBOLS.get(rule["operator"], rule["operator"])
        title = f"{rule['name']}: {device['hostname']}"
        description = (f"{rule['metric']} {symbol} {rule['threshold']} on {device['hostname']} "
                       f"({device['ip_address']}); observed {actual}.")
        incident, created = self.repo.open_incident(
            device["id"], rule["id"], title, description, rule["severity"],
            rule["metric"], actual,
        )
        if created:
            incident = self._correlate_new_incident(incident, device)
            self._record_event(
                incident, "opened",
                message=description,
                metadata={"severity": incident["severity"], "correlation_id": incident.get("correlation_id")},
            )
            if incident.get("parent_incident_id"):
                self._record_event(
                    incident, "correlated",
                    message=incident.get("correlated_reason"),
                    metadata={"parent_incident_id": incident["parent_incident_id"]},
                )
            logger.info("Incident opened: %s", title)
            self._notify("incident.opened", incident, device, rule)
            for hook in self.on_opened:
                try:
                    hook(incident, device, rule)
                except Exception:
                    logger.exception("Post-open hook failed")
        return incident, created

    def resolve_for_rule(self, device, rule, actual, reason):
        """Resolve ONLY the active incident for this exact device+rule (if any)."""
        active = self.repo.find_active_incident(device["id"], rule["id"])
        if not active:
            return None
        incident, changed = self.repo.resolve_incident(active["id"], actual, reason)
        if changed:
            self._record_event(incident, "resolved", message=reason, metadata={"resolution_value": actual})
            logger.info("Incident resolved: %s", incident.get("title"))
            self._notify("incident.resolved", incident, device, rule)
            return incident
        return None

    def acknowledge(self, incident_id, actor_id=None):
        incident = self._get(incident_id)
        if incident["status"] == "resolved":
            raise ConflictError("A resolved incident cannot be acknowledged.")
        updated, changed = self.repo.acknowledge_incident(incident["id"])
        if changed:
            self._record_event(updated, "acknowledged", actor_id=actor_id, message="Incident acknowledged")
            self._notify("incident.acknowledged", updated)
        return updated

    def resolve(self, incident_id, reason="manually resolved", actor_id=None):
        incident = self._get(incident_id)
        updated, changed = self.repo.resolve_incident(incident["id"], None, reason)
        if updated is None:
            raise NotFoundError("Incident not found.")
        if changed:
            self._record_event(updated, "resolved", actor_id=actor_id, message=reason)
            self._notify("incident.resolved", updated)
        return updated

    def assign(self, incident_id: str, assignee_user_id: str, actor_id: str | None = None):
        incident = self._get(incident_id)
        if incident["status"] == "resolved":
            raise ConflictError("A resolved incident cannot be assigned.")
        assignee_id = validate_uuid(assignee_user_id, "assigned_to")
        profile = self.repo.get_profile(assignee_id)
        if not profile or profile.get("account_status") != "active":
            raise ValidationError("Assignee must be an active user account.")
        inc_company = incident.get("company_id")
        if inc_company and str(profile.get("company_id") or "") != str(inc_company):
            raise ForbiddenError("Cannot assign an incident to a user from another company.")
        updated = self.repo.update_incident(incident["id"], {
            "assigned_to": assignee_id,
            "assigned_at": now_iso(),
        })
        self._record_event(
            updated, "assigned", actor_id=actor_id,
            message=f"Assigned to {profile.get('full_name') or profile.get('email')}",
            metadata={"assigned_to": assignee_id},
        )
        return updated

    def escalate(self, incident_id: str, reason: str | None = None, actor_id: str | None = None):
        incident = self._get(incident_id)
        if incident["status"] == "resolved":
            raise ConflictError("A resolved incident cannot be escalated.")
        current_level = int(incident.get("escalation_level") or 0)
        new_level = current_level + 1
        new_severity = "critical" if incident.get("severity") in ("info", "warning") else incident.get("severity")
        updated = self.repo.update_incident(incident["id"], {
            "escalation_level": new_level,
            "escalated_at": now_iso(),
            "severity": new_severity,
        })
        msg = reason or f"Escalated to level {new_level}"
        self._record_event(
            updated, "escalated", actor_id=actor_id, message=msg,
            metadata={"escalation_level": new_level, "severity": new_severity},
        )
        return updated

    def check_escalations(self, default_minutes: int = 15, max_level: int = 2) -> list[dict]:
        """Automatically escalate unacknowledged open incidents whose rule/policy threshold elapsed."""
        now = utcnow()
        escalated = []
        rules_by_id = {r["id"]: r for r in self.repo.list_rules(limit=500)}
        for inc in self.repo.list_incidents(status="open", limit=200):
            level = int(inc.get("escalation_level") or 0)
            if level >= max_level:
                continue
            rule = rules_by_id.get(inc.get("rule_id"), {})
            esc_minutes = int(rule.get("escalation_minutes") or default_minutes)
            if esc_minutes <= 0:
                continue
            ref = inc.get("escalated_at") or inc.get("triggered_at")
            if ref and (now - parse_ts(ref)).total_seconds() >= esc_minutes * 60:
                escalated.append(self.escalate(inc["id"], reason=f"Unacknowledged for {esc_minutes}m"))
        return escalated

    def add_comment(self, incident_id: str, message: str, actor_id: str | None = None):
        incident = self._get(incident_id)
        if not isinstance(message, str) or not message.strip() or len(message.strip()) > 2000:
            raise ValidationError("comment must be 1-2000 characters.")
        if not hasattr(self.repo, "insert_incident_event"):
            return None
        return self.repo.insert_incident_event({
            "incident_id": incident["id"],
            "company_id": incident.get("company_id"),
            "event_type": "comment",
            "actor_user_id": actor_id,
            "message": message.strip(),
            "metadata": {},
        })

    def history(self, incident_id: str, limit: int = 100, offset: int = 0) -> list[dict]:
        incident = self._get(incident_id)
        if not hasattr(self.repo, "list_incident_events"):
            return []
        return self.repo.list_incident_events(incident["id"], limit=limit, offset=offset)

    def correlated_groups(self, active_only: bool = True) -> list[dict]:
        rows = self.repo.list_incidents(active_only=active_only, limit=200)
        groups = {}
        for inc in rows:
            cid = inc.get("correlation_id") or inc["id"]
            groups.setdefault(cid, []).append(inc)
        result = []
        for cid, items in groups.items():
            items.sort(key=lambda i: (i.get("parent_incident_id") is not None, i.get("triggered_at", "")))
            root = items[0]
            result.append({
                "correlation_id": cid,
                "root_incident": root,
                "related_incidents": items[1:],
                "count": len(items),
                "highest_severity": "critical" if any(i["severity"] == "critical" for i in items)
                else ("warning" if any(i["severity"] == "warning" for i in items) else "info"),
            })
        return result

    # ---------------------------------------------------------------- queries
    def _get(self, incident_id):
        incident = self.repo.get_incident(validate_uuid(incident_id, "incident_id"))
        if incident is None:
            raise NotFoundError("Incident not found.")
        return incident

    def get(self, incident_id):
        return self._get(incident_id)

    def list(self, status=None, severity=None, device_id=None, rule_id=None,
             active_only=False, correlation_id=None, assigned_to=None, limit=50, offset=0):
        if status:
            validate_choice(status, INCIDENT_STATUSES, "status")
        if severity:
            validate_choice(severity, RULE_SEVERITIES, "severity")
        if correlation_id:
            correlation_id = validate_uuid(correlation_id, "correlation_id")
        if assigned_to:
            assigned_to = validate_uuid(assigned_to, "assigned_to")
        return self.repo.list_incidents(
            status=status, severity=severity, device_id=device_id,
            rule_id=rule_id, active_only=active_only,
            correlation_id=correlation_id, assigned_to=assigned_to,
            limit=limit, offset=offset,
        )

    def active(self, limit=200):
        return self.repo.list_incidents(active_only=True, limit=limit)

    # ---------------------------------------------------------------- internals
    def _notify(self, event, incident, device=None, rule=None):
        """Never lets an automation problem affect incident handling."""
        if self.automation is None:
            return
        try:
            device = device or self.repo.get_device(incident["device_id"])
            rule = rule or self.repo.get_rule(incident["rule_id"])
            self.automation.notify(event, incident, device, rule)
        except Exception:
            logger.exception("Automation notification failed for incident %s", incident.get("id"))
