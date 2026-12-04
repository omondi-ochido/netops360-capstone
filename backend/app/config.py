"""Centralised, validated configuration. Secret values are never logged or returned."""
import os


class ConfigError(RuntimeError):
    pass


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer.") from None


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number.") from None


def _env_str(name, default=""):
    return os.environ.get(name, default).strip()


class Config:
    def __init__(self):
        self.env = "development"
        self.debug = False
        self.testing = False
        self.port = 5050

        self.supabase_url = ""
        self.supabase_service_role_key = ""

        self.api_key = ""
        self.supabase_jwt_issuer = ""
        self.supabase_jwt_audience = "authenticated"
        self.auth_test_bypass = False
        self.mfa_enforcement_enabled = True
        self.auth_registration_limit = 5
        self.auth_registration_window_seconds = 3600
        self.auth_invitation_limit = 30
        self.auth_invitation_window_seconds = 3600
        self.frontend_url = "http://localhost:5173"

        self.ssh_username = ""
        self.ssh_password = ""
        self.ssh_timeout_seconds = 15
        self.switch_ssh_username = "root"
        self.switch_ssh_password = ""
        self.ssh_strict_host_key = False
        self.ssh_known_hosts_file = ""

        self.n8n_webhook_url = ""
        self.n8n_webhook_secret = ""
        self.n8n_backup_api_token = ""
        self.n8n_health_url = ""
        self.n8n_callback_max_age_seconds = 300
        self.n8n_strict_replay_protection = False
        self.automation_timeout_seconds = 10
        self.automation_max_retries = 5
        self.automation_backoff_seconds = 30
        self.automation_synchronous = False  # tests only

        self.redis_url = ""
        self.celery_broker_url = ""
        self.celery_result_backend = ""
        self.task_backend = "auto"  # auto | celery | local
        self.scheduler_mode = "auto"  # auto | celery_beat | embedded | disabled
        self.job_default_max_retries = 3
        self.job_backoff_base_seconds = 15
        self.job_backoff_max_seconds = 900
        self.job_lock_ttl_seconds = 120

        self.monitoring_enabled = True
        self.monitoring_interval_seconds = 30
        self.monitoring_workers = 12
        self.ping_count = 1
        self.ping_interval_seconds = 0.2
        self.ping_timeout_seconds = 1
        self.partial_loss_status = "Warning"  # status for 0% < loss < 100%
        self.snmp_community = "netops360"
        self.snmp_timeout_seconds = 2.0
        self.snmp_retries = 1
        self.snmp_v3_username = ""
        self.snmp_v3_auth_protocol = "SHA"
        self.snmp_v3_auth_password = ""
        self.snmp_v3_priv_protocol = "AES"
        self.snmp_v3_priv_password = ""

        self.backup_schedule_seconds = 0  # 0 disables scheduled backups
        self.backup_on_critical_incident = False
        self.backup_encryption_key = ""
        self.credential_encryption_key = ""
        self.backup_retention_count = 30
        self.backup_retention_days = 90
        self.backup_offsite_dir = ""

        self.monitoring_retention_days = 90
        self.incident_archive_days = 180
        self.retention_cleanup_interval_seconds = 86400

        self.log_level = "INFO"
        self.log_format = "text"  # text | json

        self.cors_origins = ["http://localhost:5173"]

    @classmethod
    def from_env(cls, overrides=None, load_env_file=True):
        if load_env_file:
            from dotenv import load_dotenv

            load_dotenv(override=False)

        c = cls()
        c.env = _env_str("FLASK_ENV", "development")
        c.debug = _env_bool("FLASK_DEBUG", False)
        c.port = _env_int("PORT", 5050)

        c.supabase_url = _env_str("SUPABASE_URL")
        c.supabase_service_role_key = _env_str("SUPABASE_SERVICE_ROLE_KEY")
        c.api_key = _env_str("API_KEY")
        c.supabase_jwt_issuer = _env_str(
            "SUPABASE_JWT_ISSUER",
            f"{c.supabase_url.rstrip('/')}/auth/v1" if c.supabase_url else "",
        )
        c.supabase_jwt_audience = _env_str("SUPABASE_JWT_AUDIENCE", "authenticated")
        c.auth_test_bypass = _env_bool("AUTH_TEST_BYPASS", False)
        c.mfa_enforcement_enabled = _env_bool("MFA_ENFORCEMENT_ENABLED", True)
        c.auth_registration_limit = _env_int("AUTH_REGISTRATION_LIMIT", 5)
        c.auth_registration_window_seconds = _env_int("AUTH_REGISTRATION_WINDOW_SECONDS", 3600)
        c.auth_invitation_limit = _env_int("AUTH_INVITATION_LIMIT", 30)
        c.auth_invitation_window_seconds = _env_int("AUTH_INVITATION_WINDOW_SECONDS", 3600)
        c.frontend_url = _env_str("FRONTEND_URL", "http://localhost:5173").rstrip("/")

        c.ssh_username = _env_str("NETOPS_SSH_USERNAME")
        c.ssh_password = os.environ.get("NETOPS_SSH_PASSWORD", "")
        c.ssh_timeout_seconds = _env_int("SSH_TIMEOUT_SECONDS", 15)
        c.switch_ssh_username = _env_str("NETOPS_SWITCH_SSH_USERNAME", "root")
        c.switch_ssh_password = os.environ.get("NETOPS_SWITCH_SSH_PASSWORD", "")
        c.ssh_strict_host_key = _env_bool("SSH_STRICT_HOST_KEY", False)
        c.ssh_known_hosts_file = _env_str("SSH_KNOWN_HOSTS_FILE")

        c.n8n_webhook_url = _env_str("N8N_WEBHOOK_URL")
        c.n8n_webhook_secret = _env_str("N8N_WEBHOOK_SECRET")
        c.n8n_backup_api_token = _env_str("N8N_BACKUP_API_TOKEN")
        c.n8n_health_url = _env_str("N8N_HEALTH_URL")
        c.n8n_callback_max_age_seconds = _env_int("N8N_CALLBACK_MAX_AGE_SECONDS", 300)
        c.n8n_strict_replay_protection = _env_bool(
            "N8N_STRICT_REPLAY_PROTECTION", c.env == "production"
        )
        c.automation_timeout_seconds = _env_int("AUTOMATION_TIMEOUT_SECONDS", 10)
        c.automation_max_retries = _env_int("AUTOMATION_MAX_RETRIES", 5)
        c.automation_backoff_seconds = _env_int("AUTOMATION_BACKOFF_SECONDS", 30)

        c.redis_url = _env_str("REDIS_URL")
        c.celery_broker_url = _env_str("CELERY_BROKER_URL", c.redis_url)
        c.celery_result_backend = _env_str("CELERY_RESULT_BACKEND", c.redis_url)
        c.task_backend = _env_str("TASK_BACKEND", "auto").lower() or "auto"
        c.scheduler_mode = _env_str("SCHEDULER_MODE", "auto").lower() or "auto"
        c.job_default_max_retries = _env_int("JOB_MAX_RETRIES", 3)
        c.job_backoff_base_seconds = _env_int("JOB_BACKOFF_BASE_SECONDS", 15)
        c.job_backoff_max_seconds = _env_int("JOB_BACKOFF_MAX_SECONDS", 900)
        c.job_lock_ttl_seconds = _env_int("JOB_LOCK_TTL_SECONDS", 120)

        c.monitoring_enabled = _env_bool("MONITORING_ENABLED", True)
        c.monitoring_interval_seconds = _env_int("MONITORING_INTERVAL_SECONDS", 30)
        c.monitoring_workers = _env_int("MONITORING_WORKERS", 12)
        c.ping_count = _env_int("PING_COUNT", 1)
        c.ping_interval_seconds = _env_float("PING_INTERVAL_SECONDS", 0.2)
        c.ping_timeout_seconds = _env_int("PING_TIMEOUT_SECONDS", 1)
        c.partial_loss_status = _env_str("PARTIAL_LOSS_STATUS", "Warning") or "Warning"
        c.snmp_community = _env_str("NETOPS_SNMP_COMMUNITY", "netops360") or "netops360"
        c.snmp_timeout_seconds = _env_float("SNMP_TIMEOUT_SECONDS", 2.0)
        c.snmp_retries = _env_int("SNMP_RETRIES", 1)
        c.snmp_v3_username = _env_str("NETOPS_SNMPV3_USERNAME")
        c.snmp_v3_auth_protocol = _env_str("NETOPS_SNMPV3_AUTH_PROTOCOL", "SHA").upper() or "SHA"
        c.snmp_v3_auth_password = os.environ.get("NETOPS_SNMPV3_AUTH_PASSWORD", "")
        c.snmp_v3_priv_protocol = _env_str("NETOPS_SNMPV3_PRIV_PROTOCOL", "AES").upper() or "AES"
        c.snmp_v3_priv_password = os.environ.get("NETOPS_SNMPV3_PRIV_PASSWORD", "")

        c.backup_schedule_seconds = _env_int("BACKUP_SCHEDULE_SECONDS", 0)
        c.backup_on_critical_incident = _env_bool("BACKUP_ON_CRITICAL_INCIDENT", False)
        c.backup_encryption_key = _env_str("NETOPS_BACKUP_ENCRYPTION_KEY")
        c.credential_encryption_key = _env_str("NETOPS_CREDENTIAL_ENCRYPTION_KEY")
        c.backup_retention_count = _env_int("BACKUP_RETENTION_COUNT", 30)
        c.backup_retention_days = _env_int("BACKUP_RETENTION_DAYS", 90)
        c.backup_offsite_dir = _env_str("BACKUP_OFFSITE_DIR")

        c.monitoring_retention_days = _env_int("MONITORING_RETENTION_DAYS", 90)
        c.incident_archive_days = _env_int("INCIDENT_ARCHIVE_DAYS", 180)
        c.retention_cleanup_interval_seconds = _env_int("RETENTION_CLEANUP_INTERVAL_SECONDS", 86400)

        c.log_level = _env_str("LOG_LEVEL", "INFO").upper() or "INFO"
        c.log_format = _env_str("LOG_FORMAT", "text").lower() or "text"

        origins = _env_str("CORS_ALLOWED_ORIGINS", "http://localhost:5173")
        c.cors_origins = [o.strip() for o in origins.split(",") if o.strip()]

        for key, value in (overrides or {}).items():
            if not hasattr(c, key):
                raise ConfigError(f"Unknown config override: {key}")
            setattr(c, key, value)
        return c

    def validate(self, require_supabase=True):
        """Raise ConfigError naming every problem. Never includes secret values."""
        problems = []
        if require_supabase:
            if not self.supabase_url:
                problems.append("SUPABASE_URL is required")
            if not self.supabase_service_role_key:
                problems.append("SUPABASE_SERVICE_ROLE_KEY is required")
        if self.auth_test_bypass and not self.testing:
            problems.append("AUTH_TEST_BYPASS is allowed only in testing")
        if self.env == "production" and not self.testing:
            if self.debug:
                problems.append("FLASK_DEBUG must be false in production")
            if self.n8n_webhook_url and len(self.n8n_webhook_secret) < 16:
                problems.append("N8N_WEBHOOK_SECRET must contain at least 16 characters in production")
            if self.n8n_webhook_secret and self.n8n_webhook_secret.lower() in {"changeme", "secret", "test", "default"}:
                problems.append("N8N_WEBHOOK_SECRET must not use a weak default in production")
            if self.ssh_strict_host_key and not self.ssh_known_hosts_file:
                problems.append("SSH_KNOWN_HOSTS_FILE is required when SSH_STRICT_HOST_KEY=true")
        if not 1 <= self.ping_count <= 10:
            problems.append("PING_COUNT must be between 1 and 10")
        if not 0.2 <= self.ping_interval_seconds <= 5:
            problems.append("PING_INTERVAL_SECONDS must be between 0.2 and 5")
        if self.auth_registration_limit < 1 or self.auth_invitation_limit < 1:
            problems.append("Auth rate limits must be positive")
        if self.auth_registration_window_seconds < 1 or self.auth_invitation_window_seconds < 1:
            problems.append("Auth rate limit windows must be positive")
        if not 1 <= self.ping_timeout_seconds <= 30:
            problems.append("PING_TIMEOUT_SECONDS must be between 1 and 30")
        if self.monitoring_interval_seconds < 5:
            problems.append("MONITORING_INTERVAL_SECONDS must be at least 5")
        if not 1 <= self.monitoring_workers <= 32:
            problems.append("MONITORING_WORKERS must be between 1 and 32")
        if self.partial_loss_status not in ("Online", "Warning"):
            problems.append("PARTIAL_LOSS_STATUS must be 'Online' or 'Warning'")
        if self.automation_max_retries < 0:
            problems.append("AUTOMATION_MAX_RETRIES must be 0 or greater")
        if self.n8n_backup_api_token and len(self.n8n_backup_api_token) < 32:
            problems.append("N8N_BACKUP_API_TOKEN must contain at least 32 characters")
        if self.task_backend not in ("auto", "celery", "local"):
            problems.append("TASK_BACKEND must be 'auto', 'celery', or 'local'")
        if self.scheduler_mode not in ("auto", "celery_beat", "embedded", "disabled"):
            problems.append("SCHEDULER_MODE must be 'auto', 'celery_beat', 'embedded', or 'disabled'")
        if self.job_default_max_retries < 0:
            problems.append("JOB_MAX_RETRIES must be 0 or greater")
        if self.job_backoff_base_seconds < 1:
            problems.append("JOB_BACKOFF_BASE_SECONDS must be at least 1")
        if self.n8n_callback_max_age_seconds < 10:
            problems.append("N8N_CALLBACK_MAX_AGE_SECONDS must be at least 10")
        if self.snmp_timeout_seconds <= 0 or self.snmp_timeout_seconds > 30:
            problems.append("SNMP_TIMEOUT_SECONDS must be between 0 and 30")
        if self.snmp_retries < 0 or self.snmp_retries > 5:
            problems.append("SNMP_RETRIES must be between 0 and 5")
        if self.backup_retention_count < 1 or self.backup_retention_days < 1:
            problems.append("Backup retention count and days must be at least 1")
        if self.monitoring_retention_days < 1 or self.incident_archive_days < 1:
            problems.append("Monitoring retention and incident archive days must be at least 1")
        if "*" in self.cors_origins:
            problems.append("CORS_ALLOWED_ORIGINS must list explicit origins, not '*'")
        if problems:
            raise ConfigError("Invalid configuration: " + "; ".join(problems) + ".")
        return self
