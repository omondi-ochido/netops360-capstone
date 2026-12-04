"""Configuration backups over SSH (Netmiko / multi-vendor device drivers)."""
import difflib
import hashlib
import logging

from app.drivers import driver_for_device
from app.models.constants import BACKUP_TYPES
from app.services.device_service import resolve_device
from app.utils.exceptions import (
    AppError, ExternalServiceError, NotFoundError, ServiceUnavailableError, ValidationError,
)
from app.utils.timeutil import now_iso
from app.utils.validators import validate_choice, validate_uuid

logger = logging.getLogger(__name__)


class BackupFailedError(ExternalServiceError):
    code = "backup_failed"
    default_message = "The configuration backup failed."


def _default_connect(**kwargs):
    from netmiko import ConnectHandler  # imported lazily: it is slow to import

    return ConnectHandler(**kwargs)


def classify_ssh_error(exc):
    name = type(exc).__name__.lower()
    if "authentication" in name:
        return "authentication_failed", "SSH authentication failed."
    if "timeout" in name or isinstance(exc, TimeoutError):
        return "connection_timeout", "SSH connection timed out."
    return "connection_error", "SSH connection to the device failed."


def safe_backup_view(row):
    """Backup metadata only - never the configuration text."""
    return {k: row.get(k) for k in ("id", "device_id", "backup_type", "status", "checksum",
                                    "created_at", "completed_at", "error_message", "metadata")}


class BackupService:
    def __init__(self, repo, config, connect=None, credentials=None):
        self.repo = repo
        self.config = config
        self._connect = connect or _default_connect
        self._credentials = credentials

    def _ssh_credentials(self, device):
        """Resolve SSH username/password: per-device credentials first, then global config."""
        if self._credentials is not None:
            try:
                username, password = self._credentials.get_ssh_credentials(device)
                if username and password:
                    return username, password
            except Exception:  # pragma: no cover - defensive
                logger.debug("Per-device credential lookup failed for %s", device.get("hostname"))
        is_switch = str(device.get("device_type", "")).lower() == "switch"
        username = self.config.switch_ssh_username if is_switch else self.config.ssh_username
        password = self.config.switch_ssh_password if is_switch else self.config.ssh_password
        return username, password

    def run_backup(self, identifier, backup_type="manual"):
        validate_choice(backup_type, BACKUP_TYPES, "backup_type")
        device = resolve_device(self.repo, identifier)
        driver = driver_for_device(device)

        if not device.get("ssh_enabled"):
            raise ValidationError("SSH is not enabled for this device.")

        username, password = self._ssh_credentials(device)
        if not (username and password):
            message = "SSH credentials are not configured for this device."
            row = self._record_failure(device, backup_type, message, {"error_type": "ssh_not_configured"})
            raise ServiceUnavailableError(
                message,
                details={"reason": "ssh_not_configured", "backup_id": row.get("id")},
                code="ssh_not_configured",
            )

        started = now_iso()
        try:
            conn = self._connect(**driver.connect_kwargs(
                host=device["ip_address"], username=username, password=password,
                timeout=self.config.ssh_timeout_seconds,
            ))
            try:
                configuration = driver.collect_config(conn)
                interfaces = driver.collect_interfaces(conn)
                commands = [getattr(driver, "CONFIG_COMMAND", "config"),
                            getattr(driver, "INTERFACES_COMMAND", "interfaces")]
                has_configuration = driver.has_configuration(configuration)
            finally:
                try:
                    conn.disconnect()
                except Exception:  # pragma: no cover
                    pass
        except AppError:
            raise
        except Exception as exc:
            kind, message = classify_ssh_error(exc)
            logger.error("Backup SSH failure for %s: %s", device["hostname"], kind)
            row = self._record_failure(device, backup_type, message, {"error_type": kind})
            raise BackupFailedError(message, details={"reason": kind, "backup_id": row.get("id")}) from None

        if not has_configuration:
            message = "The device returned an empty configuration."
            row = self._record_failure(device, backup_type, message, {"error_type": "empty_configuration"})
            raise BackupFailedError(message, details={"reason": "empty_configuration",
                                                      "backup_id": row["id"]})

        checksum = hashlib.sha256(configuration.encode("utf-8")).hexdigest()
        previous = self.repo.latest_successful_backup(device["id"])
        changed = previous is None or previous.get("checksum") != checksum
        row = self.repo.insert_backup({
            "device_id": device["id"], "configuration": configuration,
            "interfaces_snapshot": interfaces if isinstance(interfaces, str) else None,
            "backup_type": backup_type, "status": "success", "checksum": checksum,
            "created_at": started, "completed_at": now_iso(),
            "metadata": {"changed": changed, "previous_backup_id": previous["id"] if previous else None,
                         "config_lines": len(configuration.splitlines()),
                         "commands": commands, "driver": driver.vendor},
        })
        return {"success": True, "changed": changed, "backup": safe_backup_view(row),
                "configuration": configuration, "interfaces": interfaces}

    def _record_failure(self, device, backup_type, message, metadata):
        try:
            return self.repo.insert_backup({
                "device_id": device["id"], "backup_type": backup_type, "status": "failed",
                "error_message": message, "completed_at": now_iso(), "metadata": metadata,
            })
        except AppError:
            logger.error("Could not persist failed backup record for %s", device["hostname"])
            return {"id": None}

    # ------------------------------------------------------------------ history
    def history(self, identifier, status=None, limit=50, offset=0):
        device = resolve_device(self.repo, identifier)
        return self.repo.list_backups(device_id=device["id"], status=status, limit=limit, offset=offset)

    def list(self, device_id=None, status=None, limit=50, offset=0):
        if device_id:
            device_id = validate_uuid(device_id, "device_id")
        return self.repo.list_backups(device_id=device_id, status=status, limit=limit, offset=offset)

    def get(self, backup_id):
        row = self.repo.get_backup(validate_uuid(backup_id, "backup_id"))
        if row is None:
            raise NotFoundError("Backup not found.")
        return row

    # ---------------------------------------------------------------- scheduling
    def run_scheduled_backups(self):
        results = []
        for device in self.repo.list_devices(monitoring_enabled=None):
            if not device.get("ssh_enabled"):
                continue
            try:
                self.run_backup(device["id"], "scheduled")
                results.append((device["hostname"], "success"))
            except AppError as exc:
                results.append((device["hostname"], exc.code))
        return results

    # ---------------------------------------------------------------- restore
    def restore_backup(self, backup_id, confirmed=False, actor_id=None, dry_run=False):
        """Restore a device configuration from a previous backup.

        Returns a result dict. When ``confirmed`` is False or ``dry_run`` is
        True, no configuration is pushed to the device; the caller learns what
        would happen. When both are True, the current running configuration is
        captured as a ``pre_restore`` backup, the target configuration is pushed
        over SSH, and a ``rollback``-type backup row is recorded.
        """
        backup_id = validate_uuid(backup_id, "backup_id")
        backup = self.repo.get_backup(backup_id)
        if backup is None:
            raise NotFoundError("Backup not found.")
        if backup.get("status") != "success":
            raise ValidationError("Only successful backups can be restored.")
        configuration = backup.get("configuration") or ""
        if not configuration.strip():
            raise ValidationError("This backup has no configuration contents to restore.")

        device = resolve_device(self.repo, backup["device_id"])
        driver = driver_for_device(device)

        result = {
            "backup_id": backup_id,
            "device_id": device["id"],
            "device_hostname": device["hostname"],
            "restored_from_backup_id": backup_id,
            "dry_run": dry_run,
            "confirmed": confirmed,
            "driver": driver.vendor,
        }

        if dry_run or not confirmed:
            result["would_restore"] = True
            result["confirmation_required"] = (not confirmed) and not dry_run
            result["configuration_lines"] = len(configuration.splitlines())
            result["checksum"] = backup.get("checksum")
            result["restored"] = False
            return result

        # Capture the current running configuration before overwriting it.
        pre_restore_backup_id = None
        try:
            current = self.run_backup(device["id"], "pre_restore")
            pre_restore_backup_id = (current.get("backup") or {}).get("id")
        except Exception as exc:  # pragma: no cover - best-effort snapshot
            logger.warning(
                "Could not create pre-restore backup for %s: %s",
                device["hostname"], exc,
            )
        result["pre_restore_backup_id"] = pre_restore_backup_id

        # Push the configuration to the device.
        try:
            self._push_configuration(device, configuration, driver)
        except AppError:
            raise
        except Exception as exc:
            kind, message = classify_ssh_error(exc)
            logger.error("Restore SSH failure for %s: %s", device["hostname"], kind)
            row = self._record_failure(
                device, "rollback", message,
                {"error_type": kind, "restore_backup_id": backup_id},
            )
            raise BackupFailedError(
                message,
                details={"reason": kind, "backup_id": row.get("id")},
            ) from None

        # Record the restored configuration as a new rollback backup row.
        restored_checksum = hashlib.sha256(
            configuration.encode("utf-8")
        ).hexdigest()
        row = self.repo.insert_backup({
            "device_id": device["id"],
            "configuration": configuration,
            "interfaces_snapshot": None,
            "backup_type": "rollback",
            "status": "success",
            "checksum": restored_checksum,
            "created_at": now_iso(),
            "completed_at": now_iso(),
            "metadata": {
                "restored_from_backup_id": backup_id,
                "pre_restore_backup_id": pre_restore_backup_id,
                "restored_by": actor_id,
                "restored_at": now_iso(),
                "config_lines": len(configuration.splitlines()),
                "driver": driver.vendor,
            },
        })

        result.update({
            "success": True,
            "restored": True,
            "confirmation_required": False,
            "backup": safe_backup_view(row),
            "checksum": restored_checksum,
        })
        return result

    def compare_backups(self, backup_id_a, backup_id_b):
        """Return a unified diff between two backups' configuration contents.

        Both backups must exist; their configuration text is compared line by
        line. Metadata views are returned for both so callers can identify them.
        """
        backup_id_a = validate_uuid(backup_id_a, "backup_id_a")
        backup_id_b = validate_uuid(backup_id_b, "backup_id_b")

        a = self.repo.get_backup(backup_id_a)
        b = self.repo.get_backup(backup_id_b)
        if a is None or b is None:
            raise NotFoundError("One or both backups were not found.")

        config_a = a.get("configuration") or ""
        config_b = b.get("configuration") or ""

        diff = "\n".join(
            difflib.unified_diff(
                config_a.splitlines(),
                config_b.splitlines(),
                fromfile=f"backup-{backup_id_a[:8]}",
                tofile=f"backup-{backup_id_b[:8]}",
                lineterm="",
            )
        )

        return {
            "identical": config_a == config_b,
            "backup_a": safe_backup_view(a),
            "backup_b": safe_backup_view(b),
            "lines_a": len(config_a.splitlines()),
            "lines_b": len(config_b.splitlines()),
            "diff": diff,
        }

    # ------------------------------------------------------------------ internal
    def _push_configuration(self, device, configuration, driver):
        """Push configuration text to a device over SSH using its vendor driver."""
        is_switch = str(device.get("device_type", "")).lower() == "switch"
        is_router = str(device.get("device_type", "")).lower() == "router"
        if not is_switch and not is_router:
            raise ValidationError(
                "Configuration restore is supported for router and switch devices only."
            )
        username, password = self._ssh_credentials(device)
        if not (username and password):
            raise ServiceUnavailableError(
                "SSH credentials are not configured for this device.",
                code="ssh_not_configured",
            )

        conn = self._connect(**driver.connect_kwargs(
            host=device["ip_address"], username=username, password=password,
            timeout=self.config.ssh_timeout_seconds,
        ))
        try:
            driver.push_config(conn, configuration)
        finally:
            try:
                conn.disconnect()
            except Exception:  # pragma: no cover
                pass
