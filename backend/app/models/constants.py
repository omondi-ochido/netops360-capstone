"""Shared enumerations. Must stay in sync with database/schema.sql CHECK constraints."""

DEVICE_STATUSES = ("Online", "Offline", "Warning", "Unknown", "Unmonitored")
DEVICE_TYPES = ("router", "switch", "server", "host", "firewall", "access_point", "other")
MONITORING_METHODS = ("icmp", "tcp", "snmp", "none")
SUPPORTED_MONITORING_METHODS = ("icmp", "snmp")

SNMP_VERSIONS = ("2c", "3")
SNMPV3_AUTH_PROTOCOLS = ("NONE", "MD5", "SHA", "SHA224", "SHA256", "SHA384", "SHA512")
SNMPV3_PRIV_PROTOCOLS = ("NONE", "DES", "AES", "AES192", "AES256")

RULE_METRICS = (
    "device_status",
    "latency_ms",
    "packet_loss",
    "cpu_utilization",
    "memory_utilization",
    "interface_status",
    "interface_errors",
    "interface_discards",
    "bandwidth_utilization",
    "uptime_seconds",
)
RULE_OPERATORS = ("eq", "neq", "gt", "gte", "lt", "lte")
RULE_SEVERITIES = ("info", "warning", "critical")
RULE_SCOPES = ("global", "device")

INCIDENT_STATUSES = ("open", "acknowledged", "resolved")
ACTIVE_INCIDENT_STATUSES = ("open", "acknowledged")

BACKUP_TYPES = ("manual", "scheduled", "incident_triggered", "pre_restore", "rollback")
BACKUP_STATUSES = ("success", "failed")

AUTOMATION_STATUSES = ("pending", "running", "success", "failed")
EVENT_TYPES = ("incident.opened", "incident.acknowledged", "incident.resolved")

JOB_STATUSES = ("pending", "running", "retrying", "completed", "failed", "cancelled")
JOB_TYPES = (
    "monitoring.cycle",
    "monitoring.device",
    "backup.run",
    "backup.scheduled",
    "backup.restore",
    "automation.deliver",
    "retention.cleanup",
)
