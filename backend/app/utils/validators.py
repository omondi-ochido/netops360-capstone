"""Input validation helpers. Nothing here builds SQL or executes input."""
import ipaddress
import re
import uuid

from app.models.constants import (
    DEVICE_STATUSES, DEVICE_TYPES, MONITORING_METHODS,
    SNMP_VERSIONS, SNMPV3_AUTH_PROTOCOLS, SNMPV3_PRIV_PROTOCOLS,
)
from app.utils.exceptions import ValidationError
from app.utils.timeutil import parse_ts

HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")

DEVICE_WRITABLE = {
    "hostname",
    "ip_address",
    "device_type",
    "operating_system",
    "site",
    "description",
    "ssh_enabled",
    "monitoring_enabled",
    "monitoring_method",
    "monitor_interval_seconds",
    "parent_device_id",
    "monitoring_config",
}

MONITORING_CONFIG_KEYS = {
    "monitor_port",
    "ping_count",
    "ping_timeout_seconds",
    "ping_interval_seconds",
    "snmp_version",
    "snmp_port",
    "snmp_timeout_seconds",
    "snmp_retries",
    "snmp_v3_username",
    "snmp_v3_auth_protocol",
    "snmp_v3_priv_protocol",
    "collect_interfaces",
    "collect_resources",
}


def json_body(request):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValidationError("Request body must be a JSON object.")
    return data


def is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def validate_uuid(value, field="id") -> str:
    if not is_uuid(value):
        raise ValidationError(f"{field} must be a valid UUID.")
    return str(uuid.UUID(str(value)))


def validate_ip(value, field="ip_address") -> str:
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        raise ValidationError(f"{field} must be a valid IPv4 or IPv6 address.") from None


def validate_choice(value, choices, field):
    if value not in choices:
        raise ValidationError(f"{field} must be one of: {', '.join(choices)}.")
    return value


def validate_status(value, field="status"):
    return validate_choice(value, DEVICE_STATUSES, field)


def parse_pagination(args, default=50, maximum=200):
    try:
        limit = int(args.get("limit", default))
        offset = int(args.get("offset", 0))
    except (TypeError, ValueError):
        raise ValidationError("limit and offset must be integers.") from None
    if limit < 1 or limit > maximum:
        raise ValidationError(f"limit must be between 1 and {maximum}.")
    if offset < 0:
        raise ValidationError("offset must be 0 or greater.")
    return limit, offset


def parse_timestamp_arg(value, field):
    if value in (None, ""):
        return None
    try:
        return parse_ts(value).isoformat()
    except ValueError:
        raise ValidationError(f"{field} must be an ISO-8601 timestamp.") from None


def parse_bool_arg(value, field):
    if value in (None, ""):
        return None
    lowered = str(value).strip().lower()
    if lowered in ("1", "true", "yes"):
        return True
    if lowered in ("0", "false", "no"):
        return False
    raise ValidationError(f"{field} must be true or false.")


def _clean_str(payload, key, *, max_len=255, required=False, nullable=True):
    if key not in payload:
        if required:
            raise ValidationError(f"{key} is required.")
        return None
    value = payload[key]
    if value is None:
        if required or not nullable:
            raise ValidationError(f"{key} cannot be null.")
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be a string.")
    value = value.strip()
    if required and not value:
        raise ValidationError(f"{key} cannot be empty.")
    if len(value) > max_len:
        raise ValidationError(f"{key} must be at most {max_len} characters.")
    return value or None


def validate_device_payload(payload, *, partial=False):
    """Validate/whitelist a device create (partial=False) or patch (partial=True) body."""
    if not isinstance(payload, dict):
        raise ValidationError("Request body must be a JSON object.")
    unknown = sorted(set(payload) - DEVICE_WRITABLE)
    if unknown:
        raise ValidationError(f"Unknown or read-only fields: {', '.join(unknown)}.")

    clean = {}
    required = not partial

    if "hostname" in payload or required:
        hostname = _clean_str(payload, "hostname", max_len=63, required=True, nullable=False)
        if not HOSTNAME_RE.match(hostname):
            raise ValidationError(
                "hostname must start with a letter or digit and contain only letters, "
                "digits, '.', '_' or '-' (max 63 characters)."
            )
        clean["hostname"] = hostname

    if "ip_address" in payload or required:
        clean["ip_address"] = validate_ip(payload.get("ip_address"))

    if "device_type" in payload or required:
        clean["device_type"] = validate_choice(payload.get("device_type"), DEVICE_TYPES, "device_type")

    for key in ("operating_system", "site", "description"):
        if key in payload:
            clean[key] = _clean_str(
                payload,
                key,
                max_len=500 if key == "description" else 120,
                nullable=(key != "site"),
                required=(key == "site"),
            )

    for key in ("ssh_enabled", "monitoring_enabled"):
        if key in payload:
            if not isinstance(payload[key], bool):
                raise ValidationError(f"{key} must be a boolean.")
            clean[key] = payload[key]

    if "monitoring_method" in payload:
        method = payload["monitoring_method"]
        if not isinstance(method, str):
            raise ValidationError("monitoring_method must be a string.")
        clean["monitoring_method"] = validate_choice(
            method.strip().lower(), MONITORING_METHODS, "monitoring_method"
        )

    if "monitor_interval_seconds" in payload:
        value = payload["monitor_interval_seconds"]
        if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 3600:
            raise ValidationError("monitor_interval_seconds must be an integer between 5 and 3600.")
        clean["monitor_interval_seconds"] = value

    if "parent_device_id" in payload:
        parent_id = payload["parent_device_id"]
        clean["parent_device_id"] = validate_uuid(parent_id, "parent_device_id") if parent_id is not None else None

    if "monitoring_config" in payload:
        clean["monitoring_config"] = validate_monitoring_config(payload["monitoring_config"])

    return clean


def validate_monitoring_config(cfg):
    if cfg is None:
        return {}
    if not isinstance(cfg, dict):
        raise ValidationError("monitoring_config must be a JSON object.")
    unknown = sorted(set(cfg) - MONITORING_CONFIG_KEYS)
    if unknown:
        raise ValidationError(f"Unknown monitoring_config keys: {', '.join(unknown)}.")
    out = {}
    for port_key in ("monitor_port", "snmp_port"):
        if port_key in cfg and cfg[port_key] is not None:
            p = cfg[port_key]
            if isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 65535:
                raise ValidationError(f"{port_key} must be an integer between 1 and 65535.")
            out[port_key] = p
    if "ping_count" in cfg and cfg["ping_count"] is not None:
        v = cfg["ping_count"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 10:
            raise ValidationError("ping_count must be an integer between 1 and 10.")
        out["ping_count"] = v
    if "ping_timeout_seconds" in cfg and cfg["ping_timeout_seconds"] is not None:
        v = cfg["ping_timeout_seconds"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 30:
            raise ValidationError("ping_timeout_seconds must be an integer between 1 and 30.")
        out["ping_timeout_seconds"] = v
    if "ping_interval_seconds" in cfg and cfg["ping_interval_seconds"] is not None:
        v = cfg["ping_interval_seconds"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.2 <= float(v) <= 5.0:
            raise ValidationError("ping_interval_seconds must be between 0.2 and 5.")
        out["ping_interval_seconds"] = float(v)
    if "snmp_version" in cfg and cfg["snmp_version"] is not None:
        out["snmp_version"] = validate_choice(str(cfg["snmp_version"]).strip(), SNMP_VERSIONS, "snmp_version")
    if "snmp_timeout_seconds" in cfg and cfg["snmp_timeout_seconds"] is not None:
        v = cfg["snmp_timeout_seconds"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.5 <= float(v) <= 30.0:
            raise ValidationError("snmp_timeout_seconds must be between 0.5 and 30.")
        out["snmp_timeout_seconds"] = float(v)
    if "snmp_retries" in cfg and cfg["snmp_retries"] is not None:
        v = cfg["snmp_retries"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 5:
            raise ValidationError("snmp_retries must be between 0 and 5.")
        out["snmp_retries"] = v
    if "snmp_v3_username" in cfg and cfg["snmp_v3_username"] is not None:
        u = str(cfg["snmp_v3_username"]).strip()
        if not u or len(u) > 64:
            raise ValidationError("snmp_v3_username must be 1-64 characters.")
        out["snmp_v3_username"] = u
    if "snmp_v3_auth_protocol" in cfg and cfg["snmp_v3_auth_protocol"] is not None:
        out["snmp_v3_auth_protocol"] = validate_choice(
            str(cfg["snmp_v3_auth_protocol"]).strip().upper(),
            SNMPV3_AUTH_PROTOCOLS,
            "snmp_v3_auth_protocol",
        )
    if "snmp_v3_priv_protocol" in cfg and cfg["snmp_v3_priv_protocol"] is not None:
        out["snmp_v3_priv_protocol"] = validate_choice(
            str(cfg["snmp_v3_priv_protocol"]).strip().upper(),
            SNMPV3_PRIV_PROTOCOLS,
            "snmp_v3_priv_protocol",
        )
    for bkey in ("collect_interfaces", "collect_resources"):
        if bkey in cfg and cfg[bkey] is not None:
            if not isinstance(cfg[bkey], bool):
                raise ValidationError(f"{bkey} must be a boolean.")
            out[bkey] = cfg[bkey]
    return out
