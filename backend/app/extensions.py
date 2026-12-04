"""Extension singletons and the service container (dependency wiring)."""
import logging
import threading

from flask import current_app
from flask_cors import CORS

from app.services.automation_service import AutomationService
from app.services.audit_service import AuditService
from app.services.auth_service import AuthService
from app.services.backup_service import BackupService
from app.services.credential_service import CredentialService
from app.services.device_service import DeviceService
from app.services.device_config_service import DeviceConfigService
from app.services.incident_service import IncidentService
from app.services.monitoring_service import MonitoringService, MonitorRunner
from app.services.retention_service import RetentionService
from app.services.rule_engine import RuleEngine
from app.services.user_service import UserService
from app.tasks.job_service import JobService
from app.tasks.jobs import build_celery_dispatcher, register_job_handlers
from app.tasks.locks import DistributedLockManager, create_redis_client
from app.utils.exceptions import AppError

logger = logging.getLogger(__name__)

cors = CORS()


class Container:
    """Holds one instance of every service; built once per app."""

    def __init__(self, config, repo):
        self.config = config
        self.repo = repo
        self.redis_client = create_redis_client(config.redis_url)
        self.locks = DistributedLockManager(
            self.redis_client,
            require_redis=bool(config.redis_url and config.task_backend == "celery"),
        )
        self.jobs = JobService(
            repo,
            config,
            self.locks,
            dispatcher=build_celery_dispatcher(config),
        )
        self.audit = AuditService(repo)
        self.auth = AuthService(repo)
        auth_admin = getattr(repo, "auth_admin", None)
        if auth_admin is None:
            auth_admin = getattr(getattr(getattr(repo, "client", None), "auth", None), "admin", None)
        self.users = UserService(repo, auth_admin, config, self.audit)
        self.credentials = CredentialService(repo, config)
        self.automation = AutomationService(
            repo, config, job_service=self.jobs, redis_client=self.redis_client,
        )
        self.incidents = IncidentService(repo, automation=self.automation)
        self.rules = RuleEngine(repo, incident_service=self.incidents)
        self.devices = DeviceService(repo)
        self.device_config = DeviceConfigService(repo, config, self.audit)
        self.monitoring = MonitoringService(
            repo, config, evaluator=self.rules.evaluate_and_apply, credentials=self.credentials,
        )
        self.backups = BackupService(repo, config, credentials=self.credentials)
        self.retention = RetentionService(repo, config)
        register_job_handlers(self)
        self.monitor_runner = MonitorRunner(
            self.monitoring,
            config,
            automation=self.automation,
            backups=self.backups,
            locks=self.locks,
            jobs=self.jobs,
        )
        # When the scoped n8n API token is enabled, n8n owns event-driven runs.
        # The Flask hook remains available as the standalone fallback otherwise.
        if config.backup_on_critical_incident and not config.n8n_backup_api_token:
            self.incidents.on_opened.append(self._backup_on_critical)

    def _backup_on_critical(self, incident, device, rule):
        if incident["severity"] != "critical" or not device.get("ssh_enabled"):
            return

        if self.jobs._dispatcher is not None:
            self.jobs.enqueue(
                "backup.run",
                {"device_id": device["id"], "backup_type": "incident_triggered"},
                idempotency_key=f"incident_backup:{incident['id']}",
                company_id=device.get("company_id"),
                execute_now=False,
            )
            return

        def run():
            try:
                self.backups.run_backup(device["id"], "incident_triggered")
            except AppError as exc:
                logger.warning("Incident-triggered backup for %s failed: %s",
                               device["hostname"], exc.code)

        threading.Thread(target=run, name="incident-backup", daemon=True).start()


def get_container() -> Container:
    return current_app.extensions["netops"]
