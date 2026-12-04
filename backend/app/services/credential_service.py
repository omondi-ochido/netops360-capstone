"""Encrypted per-device SSH and SNMP credential storage and rotation."""
import json
import logging

from app.services.device_service import resolve_device
from app.utils.crypto import decrypt_text, encrypt_text, is_encrypted, rotate_ciphertext
from app.utils.exceptions import ServiceUnavailableError, ValidationError
from app.utils.timeutil import now_iso
from app.utils.validators import validate_choice

logger = logging.getLogger(__name__)

CREDENTIAL_TYPES = ("ssh", "snmpv2c", "snmpv3")


class CredentialService:
    """Manages per-device encrypted credentials with safe fallback to global config."""

    def __init__(self, repo, config):
        self.repo = repo
        self.config = config

    def _key(self) -> str:
        return getattr(self.config, "credential_encryption_key", "") or ""

    def _require_key_if_production(self):
        if getattr(self.config, "env", "") == "production" and not getattr(self.config, "testing", False):
            if not self._key():
                raise ServiceUnavailableError(
                    "NETOPS_CREDENTIAL_ENCRYPTION_KEY is required to store device credentials in production.",
                    code="encryption_key_missing",
                )

    @staticmethod
    def safe_view(row: dict) -> dict:
        if not row:
            return {}
        return {
            "id": row.get("id"),
            "device_id": row.get("device_id"),
            "credential_type": row.get("credential_type"),
            "username": row.get("username"),
            "has_secret": bool(row.get("encrypted_payload")),
            "encrypted": is_encrypted(row.get("encrypted_payload")),
            "rotated_at": row.get("rotated_at"),
            "updated_at": row.get("updated_at"),
        }

    def set_credential(self, identifier: str, credential_type: str, payload: dict) -> dict:
        validate_choice(credential_type, CREDENTIAL_TYPES, "credential_type")
        if not isinstance(payload, dict):
            raise ValidationError("Credential payload must be a JSON object.")
        self._require_key_if_production()
        device = resolve_device(self.repo, identifier)

        username = payload.get("username")
        if username is not None and (not isinstance(username, str) or len(username.strip()) > 120):
            raise ValidationError("username must be a string of at most 120 characters.")

        secret_obj = {}
        if credential_type == "ssh":
            password = payload.get("password")
            if not isinstance(password, str) or not password:
                raise ValidationError("password is required for ssh credentials.")
            secret_obj = {"password": password}
            if not username:
                raise ValidationError("username is required for ssh credentials.")
        elif credential_type == "snmpv2c":
            community = payload.get("community")
            if not isinstance(community, str) or not community.strip():
                raise ValidationError("community is required for snmpv2c credentials.")
            secret_obj = {"community": community.strip()}
        elif credential_type == "snmpv3":
            if not username or not username.strip():
                raise ValidationError("username is required for snmpv3 credentials.")
            auth_proto = str(payload.get("auth_protocol") or "SHA").upper()
            priv_proto = str(payload.get("priv_protocol") or "AES").upper()
            auth_pw = payload.get("auth_password") or ""
            priv_pw = payload.get("priv_password") or ""
            if auth_proto != "NONE" and len(str(auth_pw)) < 8:
                raise ValidationError("auth_password must be at least 8 characters when auth_protocol is enabled.")
            if priv_proto != "NONE" and len(str(priv_pw)) < 8:
                raise ValidationError("priv_password must be at least 8 characters when priv_protocol is enabled.")
            secret_obj = {
                "auth_protocol": auth_proto,
                "auth_password": auth_pw,
                "priv_protocol": priv_proto,
                "priv_password": priv_pw,
            }

        serialized = json.dumps(secret_obj, separators=(",", ":"))
        encrypted_payload, _ = encrypt_text(serialized, self._key())
        row = self.repo.upsert_device_credential({
            "device_id": device["id"],
            "company_id": device.get("company_id"),
            "credential_type": credential_type,
            "username": username.strip() if isinstance(username, str) and username.strip() else None,
            "encrypted_payload": encrypted_payload,
            "rotated_at": now_iso(),
        })
        return self.safe_view(row)

    def list_device_credentials(self, identifier: str) -> list[dict]:
        device = resolve_device(self.repo, identifier)
        if not hasattr(self.repo, "list_device_credentials"):
            return []
        return [self.safe_view(r) for r in self.repo.list_device_credentials(device["id"])]

    def delete_credential(self, identifier: str, credential_type: str) -> bool:
        validate_choice(credential_type, CREDENTIAL_TYPES, "credential_type")
        device = resolve_device(self.repo, identifier)
        if not hasattr(self.repo, "delete_device_credential"):
            return False
        return self.repo.delete_device_credential(device["id"], credential_type)

    def _decrypt_record(self, row: dict | None) -> dict | None:
        if not row or not row.get("encrypted_payload"):
            return None
        raw = decrypt_text(row["encrypted_payload"], self._key())
        data = json.loads(raw)
        return {"username": row.get("username"), **data}

    def get_ssh_credentials(self, device: dict) -> tuple[str, str]:
        if hasattr(self.repo, "get_device_credential"):
            rec = self._decrypt_record(self.repo.get_device_credential(device["id"], "ssh"))
            if rec and rec.get("username") and rec.get("password"):
                return rec["username"], rec["password"]
        is_switch = str(device.get("device_type", "")).lower() == "switch"
        username = self.config.switch_ssh_username if is_switch else self.config.ssh_username
        password = self.config.switch_ssh_password if is_switch else self.config.ssh_password
        return username, password

    def get_snmp_settings(self, device: dict) -> dict:
        mcfg = device.get("monitoring_config") if isinstance(device.get("monitoring_config"), dict) else {}
        version = str(mcfg.get("snmp_version") or ("3" if getattr(self.config, "snmp_v3_username", "") else "2c"))
        port = int(mcfg.get("snmp_port") or 161)
        timeout = float(mcfg.get("snmp_timeout_seconds") or getattr(self.config, "snmp_timeout_seconds", 2.0))
        retries = int(mcfg.get("snmp_retries") if mcfg.get("snmp_retries") is not None else getattr(self.config, "snmp_retries", 1))

        if version == "3":
            rec = None
            if hasattr(self.repo, "get_device_credential"):
                rec = self._decrypt_record(self.repo.get_device_credential(device["id"], "snmpv3"))
            if rec:
                return {
                    "version": "3",
                    "port": port,
                    "timeout": timeout,
                    "retries": retries,
                    "username": rec.get("username") or mcfg.get("snmp_v3_username") or "",
                    "auth_protocol": rec.get("auth_protocol") or mcfg.get("snmp_v3_auth_protocol") or "SHA",
                    "auth_password": rec.get("auth_password") or "",
                    "priv_protocol": rec.get("priv_protocol") or mcfg.get("snmp_v3_priv_protocol") or "AES",
                    "priv_password": rec.get("priv_password") or "",
                }
            return {
                "version": "3",
                "port": port,
                "timeout": timeout,
                "retries": retries,
                "username": mcfg.get("snmp_v3_username") or getattr(self.config, "snmp_v3_username", ""),
                "auth_protocol": mcfg.get("snmp_v3_auth_protocol") or getattr(self.config, "snmp_v3_auth_protocol", "SHA"),
                "auth_password": getattr(self.config, "snmp_v3_auth_password", ""),
                "priv_protocol": mcfg.get("snmp_v3_priv_protocol") or getattr(self.config, "snmp_v3_priv_protocol", "AES"),
                "priv_password": getattr(self.config, "snmp_v3_priv_password", ""),
            }

        community = self.config.snmp_community
        if hasattr(self.repo, "get_device_credential"):
            rec = self._decrypt_record(self.repo.get_device_credential(device["id"], "snmpv2c"))
            if rec and rec.get("community"):
                community = rec["community"]
        return {
            "version": "2c",
            "port": port,
            "timeout": timeout,
            "retries": retries,
            "community": community,
        }

    def rotate_all(self, device_id: str | None = None) -> int:
        """Re-encrypt stored device credentials under the primary encryption key."""
        key = self._key()
        if not key:
            raise ServiceUnavailableError("NETOPS_CREDENTIAL_ENCRYPTION_KEY is not configured.")
        if not hasattr(self.repo, "list_all_device_credentials"):
            return 0
        count = 0
        for row in self.repo.list_all_device_credentials(device_id=device_id):
            rotated = rotate_ciphertext(row["encrypted_payload"], key)
            self.repo.upsert_device_credential({
                "device_id": row["device_id"],
                "company_id": row.get("company_id"),
                "credential_type": row["credential_type"],
                "username": row.get("username"),
                "encrypted_payload": rotated,
                "rotated_at": now_iso(),
            })
            count += 1
        return count
