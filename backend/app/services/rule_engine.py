"""Rule validation and evaluation. Rules are data only - nothing is ever eval()'d."""
import logging
import operator as op

from app.models.constants import (
    DEVICE_STATUSES, RULE_METRICS, RULE_OPERATORS, RULE_SCOPES, RULE_SEVERITIES,
)
from app.utils.exceptions import ConflictError, NotFoundError, ValidationError
from app.utils.timeutil import parse_ts, utcnow
from app.utils.validators import validate_uuid

logger = logging.getLogger(__name__)

OPERATOR_FUNCS = {"eq": op.eq, "neq": op.ne, "gt": op.gt, "gte": op.ge, "lt": op.lt, "lte": op.le}
OPERATOR_SYMBOLS = {"eq": "=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
RULE_WRITABLE = {
    "name", "description", "metric", "operator", "threshold", "severity",
    "enabled", "scope", "device_id", "cooldown_seconds", "escalation_minutes",
}
SKIP_STATUSES = ("Unmonitored", "Unknown")  # no trustworthy measurement -> no evaluation
INTERFACE_STATUSES = ("up", "degraded", "down")
PERCENTAGE_METRICS = ("packet_loss", "cpu_utilization", "memory_utilization", "bandwidth_utilization")


def _normalize_threshold(metric, operator_name, threshold):
    if metric == "device_status":
        if operator_name not in ("eq", "neq"):
            raise ValidationError("device_status rules only support the eq and neq operators.")
        if not isinstance(threshold, str):
            raise ValidationError("device_status threshold must be a status string.")
        canonical = {s.lower(): s for s in DEVICE_STATUSES}.get(threshold.strip().lower())
        if canonical is None:
            raise ValidationError(f"device_status threshold must be one of: {', '.join(DEVICE_STATUSES)}.")
        return canonical
    if metric == "interface_status":
        if operator_name not in ("eq", "neq"):
            raise ValidationError("interface_status rules only support the eq and neq operators.")
        if not isinstance(threshold, str):
            raise ValidationError("interface_status threshold must be a status string.")
        canonical = threshold.strip().lower()
        if canonical not in INTERFACE_STATUSES:
            raise ValidationError(f"interface_status threshold must be one of: {', '.join(INTERFACE_STATUSES)}.")
        return canonical
    if isinstance(threshold, bool) or threshold is None:
        raise ValidationError(f"{metric} threshold must be a number.")
    try:
        number = float(threshold)
    except (TypeError, ValueError):
        raise ValidationError(f"{metric} threshold must be a number.") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ValidationError(f"{metric} threshold must be a finite number.")
    if number < 0:
        raise ValidationError(f"{metric} threshold cannot be negative.")
    if metric in PERCENTAGE_METRICS and number > 100:
        raise ValidationError(f"{metric} threshold must be between 0 and 100.")
    return int(number) if number.is_integer() else number


def validate_rule(data):
    """Validate a *complete* rule definition and return a clean, whitelisted dict."""
    if not isinstance(data, dict):
        raise ValidationError("Rule must be a JSON object.")
    allowed_existing = {
        "id", "created_at", "updated_at", "company_id",
        "cooldown_seconds", "escalation_minutes",
    }
    unknown = sorted(set(data) - RULE_WRITABLE - allowed_existing)
    if unknown:
        raise ValidationError(f"Unknown fields: {', '.join(unknown)}.")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise ValidationError("name is required (1-120 characters).")
    description = data.get("description")
    if description is not None and (not isinstance(description, str) or len(description) > 500):
        raise ValidationError("description must be a string of at most 500 characters.")

    metric, operator_name = data.get("metric"), data.get("operator")
    if metric not in RULE_METRICS:
        raise ValidationError(f"metric must be one of: {', '.join(RULE_METRICS)}.")
    if operator_name not in RULE_OPERATORS:
        raise ValidationError(f"operator must be one of: {', '.join(RULE_OPERATORS)}.")
    severity = data.get("severity")
    if severity not in RULE_SEVERITIES:
        raise ValidationError(f"severity must be one of: {', '.join(RULE_SEVERITIES)}.")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValidationError("enabled must be a boolean.")
    scope = data.get("scope", "global")
    if scope not in RULE_SCOPES:
        raise ValidationError(f"scope must be one of: {', '.join(RULE_SCOPES)}.")
    device_id = data.get("device_id")
    if scope == "device":
        device_id = validate_uuid(device_id, "device_id")
    elif device_id is not None:
        raise ValidationError("device_id is only allowed when scope is 'device'.")

    clean = {
        "name": name.strip(), "description": description, "metric": metric,
        "operator": operator_name,
        "threshold": _normalize_threshold(metric, operator_name, data.get("threshold")),
        "severity": severity, "enabled": enabled, "scope": scope, "device_id": device_id,
    }
    if "cooldown_seconds" in data and data["cooldown_seconds"] is not None:
        cd = data["cooldown_seconds"]
        if isinstance(cd, bool) or not isinstance(cd, int) or not 0 <= cd <= 86400:
            raise ValidationError("cooldown_seconds must be an integer between 0 and 86400.")
        clean["cooldown_seconds"] = cd
    if "escalation_minutes" in data and data["escalation_minutes"] is not None:
        em = data["escalation_minutes"]
        if isinstance(em, bool) or not isinstance(em, int) or not 0 <= em <= 1440:
            raise ValidationError("escalation_minutes must be an integer between 0 and 1440.")
        clean["escalation_minutes"] = em
    return clean


def compare(operator_name, actual, threshold):
    func = OPERATOR_FUNCS.get(operator_name)
    if func is None:
        raise ValidationError(f"Unsupported operator: {operator_name}")
    try:
        return bool(func(actual, threshold))
    except TypeError:
        raise ValidationError("Cannot compare values of different types.") from None


def extract_metric(result, metric):
    metrics_map = result.get("metrics") or (result.get("metadata") or {}).get("metrics") or {}
    if metric == "device_status":
        value = result.get("status")
    elif metric in ("latency_ms", "packet_loss"):
        value = result.get(metric)
    else:
        value = result.get(metric) if metric in result else metrics_map.get(metric)
    if value is None:
        return None
    if metric in ("device_status", "interface_status"):
        return str(value)
    return float(value)


class RuleEngine:
    def __init__(self, repo, incident_service=None):
        self.repo = repo
        self.incidents = incident_service

    # ------------------------------------------------------------ CRUD (logic)
    def list_rules(self, enabled_only=False, limit=None, offset=0):
        return self.repo.list_rules(enabled_only=enabled_only, limit=limit, offset=offset)

    def get_rule(self, rule_id):
        rule = self.repo.get_rule(validate_uuid(rule_id, "rule_id"))
        if rule is None:
            raise NotFoundError("Rule not found.")
        return rule

    def create_rule(self, payload):
        clean = validate_rule(payload)
        if clean["scope"] == "device" and self.repo.get_device(clean["device_id"]) is None:
            raise ValidationError("device_id does not refer to an existing device.")
        return self.repo.create_rule(clean)

    def update_rule(self, rule_id, payload):
        existing = self.get_rule(rule_id)
        if not isinstance(payload, dict) or not payload:
            raise ValidationError("No updatable fields supplied.")
        unknown = sorted(set(payload) - RULE_WRITABLE)
        if unknown:
            raise ValidationError(f"Unknown or read-only fields: {', '.join(unknown)}.")
        merged = {k: existing.get(k) for k in RULE_WRITABLE if k in existing}
        merged.update(payload)
        if merged.get("scope") == "global" and "device_id" not in payload:
            merged["device_id"] = None
        clean = validate_rule(merged)
        updated = self.repo.update_rule(existing["id"], clean)
        if updated is None:
            raise NotFoundError("Rule not found.")
        return updated

    def delete_rule(self, rule_id):
        rule = self.get_rule(rule_id)
        if self.repo.rule_has_incidents(rule["id"]):
            raise ConflictError("This rule has incident history and cannot be deleted. "
                                "Disable it instead (PATCH enabled=false).")
        self.repo.delete_rule(rule["id"])

    # -------------------------------------------------------------- evaluation
    def evaluate(self, result, rules, device_id=None, company_id=None):
        """Pure evaluation: returns one structured entry per rule, performs no I/O."""
        evaluations = []
        for rule in rules:
            if not rule.get("enabled", True):
                continue
            rule_company_id = rule.get("company_id")
            if rule_company_id is not None and str(rule_company_id) != str(company_id):
                continue
            if rule.get("scope") == "device" and device_id and rule.get("device_id") != device_id:
                continue
            try:
                clean = validate_rule(rule)
            except ValidationError as exc:
                logger.warning("Skipping invalid rule %s: %s", rule.get("id"), exc.message)
                evaluations.append({"rule": rule, "valid": False, "evaluable": False,
                                    "triggered": False, "actual": None, "error": exc.message})
                continue
            actual = extract_metric(result, clean["metric"])
            if actual is None:  # missing metric: neither triggers nor clears
                evaluations.append({"rule": rule, "valid": True, "evaluable": False,
                                    "triggered": False, "actual": None, "error": None})
                continue
            triggered = compare(clean["operator"], actual, clean["threshold"])
            evaluations.append({"rule": rule, "valid": True, "evaluable": True,
                                "triggered": triggered, "actual": actual, "error": None})
        return evaluations

    def _in_cooldown(self, device, rule) -> bool:
        cooldown = int(rule.get("cooldown_seconds") or 0)
        if cooldown <= 0:
            return False
        if self.repo.find_active_incident(device["id"], rule["id"]) is not None:
            return False
        recent = self.repo.list_incidents(
            status="resolved", device_id=device["id"], rule_id=rule["id"], limit=1,
        )
        if not recent:
            return False
        resolved_at = recent[0].get("resolved_at")
        if not resolved_at:
            return False
        return (utcnow() - parse_ts(resolved_at)).total_seconds() < cooldown

    def evaluate_and_apply(self, device, result):
        """Evaluate enabled rules for a monitoring result and open/resolve incidents."""
        summary = {"opened": [], "resolved": [], "touched": [], "suppressed": [], "skipped": None}
        if result.get("status") in SKIP_STATUSES:
            summary["skipped"] = f"status {result.get('status')} is not evaluated"
            return summary
        rules = self.repo.list_rules(enabled_only=True)
        for ev in self.evaluate(result, rules, device_id=device["id"],
                                company_id=device.get("company_id")):
            if not ev["valid"] or not ev["evaluable"]:
                continue
            rule = ev["rule"]
            if ev["triggered"]:
                if self._in_cooldown(device, rule):
                    summary["suppressed"].append(rule["id"])
                    continue
                incident, created = self.incidents.open_incident(device, rule, ev["actual"])
                (summary["opened"] if created else summary["touched"]).append(incident["id"])
            else:
                resolved = self.incidents.resolve_for_rule(
                    device, rule, ev["actual"],
                    reason=f"{rule['metric']} returned within threshold",
                )
                if resolved:
                    summary["resolved"].append(resolved["id"])
        return summary
