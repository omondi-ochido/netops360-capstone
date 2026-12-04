"""n8n webhook delivery with persistence, HMAC + replay protection, retries, and health visibility.

Incident handling never waits on, or fails because of, n8n: the automation_logs
row is written first and delivery happens via durable background jobs or a worker thread.
"""
import hashlib
import hmac
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlparse

import requests

from app.models.constants import EVENT_TYPES
from app.utils.exceptions import AuthError, ConflictError, NotFoundError, ValidationError
from app.utils.timeutil import now_iso, parse_ts, utcnow
from app.utils.validators import validate_uuid

logger = logging.getLogger(__name__)

WORKFLOW_NAME = "netops-incident"


def _parse_callback_timestamp(raw_ts: str) -> float:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise AuthError("Missing callback timestamp.", code="callback_timestamp_invalid")
    val = raw_ts.strip()
    try:
        return float(val)
    except ValueError:
        try:
            return parse_ts(val).timestamp()
        except ValueError:
            raise AuthError("Invalid callback timestamp.", code="callback_timestamp_invalid") from None


class AutomationService:
    def __init__(self, repo, config, http_post=None, job_service=None, http_get=None, redis_client=None):
        self.repo = repo
        self.config = config
        self._post = http_post or requests.post
        self._get = http_get or requests.get
        self._jobs = job_service
        self._redis = redis_client
        self._executor = None

    @property
    def configured(self):
        return bool(self.config.n8n_webhook_url and self.config.n8n_webhook_secret)

    # ----------------------------------------------------------------- payload
    @staticmethod
    def build_payload(event_type, incident, device, rule):
        return {
            "event_type": event_type,
            "timestamp": now_iso(),
            "incident": {
                "id": incident["id"], "title": incident.get("title"),
                "description": incident.get("description"), "severity": incident["severity"],
                "status": incident["status"], "triggered_at": incident.get("triggered_at"),
                "acknowledged_at": incident.get("acknowledged_at"),
                "resolved_at": incident.get("resolved_at"),
                "duration_seconds": incident.get("duration_seconds"),
                "trigger_metric": incident.get("trigger_metric"),
                "trigger_value": incident.get("trigger_value"),
                "resolution_value": incident.get("resolution_value"),
                "correlation_id": incident.get("correlation_id"),
                "parent_incident_id": incident.get("parent_incident_id"),
            },
            "device": {
                "id": device["id"], "hostname": device["hostname"],
                "ip_address": device["ip_address"], "device_type": device["device_type"],
                "site": device.get("site") or "Unspecified",
                "current_status": device.get("current_status"),
            },
            "rule": {
                "id": rule["id"], "name": rule["name"], "metric": rule["metric"],
                "operator": rule["operator"], "threshold": rule["threshold"],
                "severity": rule["severity"],
            },
        }

    # ------------------------------------------------------------------ notify
    def notify(self, event_type, incident, device, rule):
        """Record the event and dispatch delivery without blocking the caller."""
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown event type: {event_type}")
        if not self.configured:
            logger.debug("n8n webhook URL or shared secret is not configured; skipping %s", event_type)
            return None
        # flood guard: at most one event of each type per incident
        if self.repo.find_automation_log(incident["id"], event_type):
            logger.info("Duplicate %s for incident %s suppressed", event_type, incident["id"])
            return None
        log = self.repo.insert_automation_log({
            "workflow_name": WORKFLOW_NAME, "trigger_type": event_type,
            "incident_id": incident["id"], "device_id": device["id"], "rule_id": rule["id"],
            "status": "pending",
            "request_payload": self.build_payload(event_type, incident, device, rule),
        })
        payload = log["request_payload"]
        payload["automation_log_id"] = log["id"]
        log = self.repo.update_automation_log(log["id"], {"request_payload": payload}) or log
        self._dispatch(log["id"])
        return log

    def _dispatch(self, log_id, is_retry=False):
        if self.config.automation_synchronous:
            self._safe_deliver(log_id, is_retry)
            return
        if self._jobs is not None and getattr(self._jobs, "_dispatcher", None) is not None:
            retry_tag = f"retry:{utcnow().timestamp()}" if is_retry else "init"
            self._jobs.enqueue(
                "automation.deliver",
                {"automation_log_id": log_id, "is_retry": is_retry},
                idempotency_key=f"automation:deliver:{log_id}:{retry_tag}",
                execute_now=False,
            )
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="n8n")
        self._executor.submit(self._safe_deliver, log_id, is_retry)

    def _safe_deliver(self, log_id, is_retry=False):
        try:
            self.deliver(log_id, is_retry)
        except Exception:
            logger.exception("Webhook delivery crashed for log %s", log_id)

    # ---------------------------------------------------------------- delivery
    def deliver(self, log_id, is_retry=False):
        log = self.repo.get_automation_log(log_id)
        if log is None or log["status"] == "success":
            return log
        retries = log["retry_count"] + (1 if is_retry else 0)
        self.repo.update_automation_log(log_id, {"status": "running", "started_at": now_iso(),
                                                 "retry_count": retries, "completed_at": None,
                                                 "error_message": None})
        body = json.dumps(log["request_payload"], separators=(",", ":"), default=str).encode("utf-8")
        ts = str(int(time.time()))
        nonce = uuid.uuid4().hex
        headers = {
            "Content-Type": "application/json",
            "X-NetOps-Event": log["trigger_type"],
            "X-NetOps-Delivery": str(log_id),
            "X-NetOps-Timestamp": ts,
            "X-NetOps-Nonce": nonce,
        }
        if self.config.n8n_webhook_secret:
            secret_bytes = self.config.n8n_webhook_secret.encode("utf-8")
            digest = hmac.new(secret_bytes, body, hashlib.sha256).hexdigest()
            v2_input = f"{ts}.{nonce}.".encode("utf-8") + body
            digest_v2 = hmac.new(secret_bytes, v2_input, hashlib.sha256).hexdigest()
            headers["X-NetOps-Signature"] = f"sha256={digest}"
            headers["X-NetOps-Signature-V2"] = f"sha256={digest_v2}"
            headers["X-NetOps-Webhook-Token"] = self.config.n8n_webhook_secret

        update = {}
        try:
            resp = self._post(self.config.n8n_webhook_url, data=body, headers=headers,
                              timeout=self.config.automation_timeout_seconds)
            text = (getattr(resp, "text", "") or "")[:2000]
            update["response_payload"] = {"status_code": resp.status_code, "body": text}
            if 200 <= resp.status_code < 300:
                # A 2xx only confirms n8n accepted the webhook. The authenticated
                # execution callback is the sole authority for terminal status.
                update.update(status="running", error_message=None, completed_at=None)
                try:
                    update["execution_id"] = str(resp.json().get("executionId") or "") or None
                except Exception:
                    pass
            else:
                update.update(status="failed", completed_at=now_iso(),
                              error_message=f"n8n returned HTTP {resp.status_code}")
        except requests.Timeout:
            update.update(status="failed", completed_at=now_iso(), error_message="Webhook request timed out.")
        except requests.RequestException:
            update.update(status="failed", completed_at=now_iso(), error_message="Webhook endpoint unreachable.")
        except Exception:
            logger.exception("Unexpected webhook error")
            update.update(status="failed", completed_at=now_iso(), error_message="Unexpected webhook error.")
        return self.repo.update_automation_log_if_open(log_id, update)

    def _consume_nonce(self, nonce: str, ttl_seconds: int) -> bool:
        if self._redis is not None:
            try:
                return bool(self._redis.set(f"netops360:nonce:{nonce}", "1", nx=True, ex=max(60, ttl_seconds)))
            except Exception as exc:
                logger.warning("Redis nonce check failed (%s); falling back to database", type(exc).__name__)
        expires_at = (utcnow() + timedelta(seconds=max(60, ttl_seconds))).isoformat()
        return self.repo.consume_webhook_nonce(nonce, expires_at)

    def complete_callback(
        self,
        raw_body,
        signature,
        payload,
        *,
        timestamp=None,
        nonce=None,
        signature_v2=None,
    ):
        """Apply an authenticated, replay-protected terminal n8n result to its original log row."""
        secret = self.config.n8n_webhook_secret
        if not secret:
            raise AuthError("Automation callback authentication is not configured.")
        secret_bytes = secret.encode("utf-8")

        strict = bool(getattr(self.config, "n8n_strict_replay_protection", False))
        has_replay_headers = bool(timestamp is not None or nonce is not None or signature_v2 is not None)

        if strict or has_replay_headers:
            ts_epoch = _parse_callback_timestamp(timestamp or "")
            max_age = int(getattr(self.config, "n8n_callback_max_age_seconds", 300))
            now_epoch = time.time()
            if ts_epoch < now_epoch - max_age or ts_epoch > now_epoch + 60:
                raise AuthError("Callback timestamp is outside the allowed window.",
                                code="callback_timestamp_expired")
            if not isinstance(nonce, str) or not nonce.strip() or len(nonce.strip()) > 128 or any(ch.isspace() for ch in nonce.strip()):
                raise AuthError("Callback nonce is missing or invalid.", code="callback_nonce_invalid")
            clean_nonce = nonce.strip()

            if signature_v2 is not None:
                v2_input = f"{timestamp.strip()}.{clean_nonce}.".encode("utf-8") + raw_body
                expected_v2 = "sha256=" + hmac.new(secret_bytes, v2_input, hashlib.sha256).hexdigest()
                if not isinstance(signature_v2, str) or not hmac.compare_digest(expected_v2, signature_v2):
                    raise AuthError("Invalid automation callback v2 signature.")
            else:
                expected = "sha256=" + hmac.new(secret_bytes, raw_body, hashlib.sha256).hexdigest()
                if not isinstance(signature, str) or not hmac.compare_digest(expected, signature):
                    raise AuthError("Invalid automation callback signature.")

            if not self._consume_nonce(clean_nonce, max_age):
                raise ConflictError("Duplicate or replayed callback request.", code="callback_replayed")
        else:
            expected = "sha256=" + hmac.new(secret_bytes, raw_body, hashlib.sha256).hexdigest()
            if not isinstance(signature, str) or not hmac.compare_digest(expected, signature):
                raise AuthError("Invalid automation callback signature.")

        if not isinstance(payload, dict):
            raise ValidationError("Callback body must be a JSON object.")
        log_id = validate_uuid(payload.get("automation_log_id"), "automation_log_id")
        execution_id = payload.get("execution_id")
        status = payload.get("status")
        if not isinstance(execution_id, str) or not execution_id.strip() or len(execution_id) > 200:
            raise ValidationError("execution_id must be a non-empty string of at most 200 characters.")
        if status not in ("success", "failed"):
            raise ValidationError("status must be success or failed.")
        summary = payload.get("response_summary")
        error = payload.get("error_details")
        if summary is not None and not isinstance(summary, (str, dict, list)):
            raise ValidationError("response_summary must be text, an object, or an array.")
        if error is not None and not isinstance(error, str):
            raise ValidationError("error_details must be text.")
        log = self.repo.get_automation_log(log_id)
        if log is None:
            raise NotFoundError("Automation log not found.")
        if log.get("workflow_name") != WORKFLOW_NAME:
            raise ConflictError("Automation callback does not match this workflow.")
        if log["status"] in ("success", "failed"):
            if log["status"] == status and log.get("execution_id") == execution_id:
                return log  # idempotent replay
            raise ConflictError("Automation log already has a different terminal result.")
        update = {
            "status": status, "execution_id": execution_id,
            "response_payload": {"summary": summary} if summary is not None else {},
            "error_message": error[:2000] if error else None,
            "completed_at": now_iso(),
        }
        return self.repo.complete_automation_log(log_id, update)

    # ------------------------------------------------------------------ retries
    def retry(self, log_id):
        """Manual retry of a failed/pending delivery."""
        log = self.repo.get_automation_log(validate_uuid(log_id, "log_id"))
        if log is None:
            raise NotFoundError("Automation log not found.")
        if log["status"] not in ("failed", "pending"):
            raise ConflictError(f"A log with status '{log['status']}' cannot be retried.")
        if not self.configured:
            raise ConflictError("N8N_WEBHOOK_URL is not configured.")
        self._dispatch(log["id"], is_retry=True)
        return self.repo.get_automation_log(log["id"])

    def retry_due(self):
        """Retry failed deliveries whose exponential backoff has elapsed. Returns count."""
        if not self.configured:
            return 0
        now, count = utcnow(), 0
        for log in self.repo.list_retryable_automation_logs(self.config.automation_max_retries):
            reference = parse_ts(log.get("completed_at") or log["created_at"])
            wait = self.config.automation_backoff_seconds * (2 ** log["retry_count"])
            if log["status"] == "pending":
                wait = max(wait, 60)  # a delivery thread may still be working on it
            if (now - reference).total_seconds() >= wait:
                self._dispatch(log["id"], is_retry=True)
                count += 1
        return count

    # ------------------------------------------------------------------ status
    def integration_status(self, probe: bool = False) -> dict:
        recent = self.repo.list_automation_logs(limit=200)
        counts = {"pending": 0, "running": 0, "success": 0, "failed": 0}
        last_success_at = None
        last_failure_at = None
        last_error = None
        for row in recent:
            st = row.get("status")
            if st in counts:
                counts[st] += 1
            if st == "success" and last_success_at is None:
                last_success_at = row.get("completed_at") or row.get("created_at")
            if st == "failed" and last_failure_at is None:
                last_failure_at = row.get("completed_at") or row.get("created_at")
                last_error = row.get("error_message")

        health_probe = None
        if probe:
            health_url = getattr(self.config, "n8n_health_url", "") or ""
            if not health_url and self.config.n8n_webhook_url:
                parsed = urlparse(self.config.n8n_webhook_url)
                if parsed.scheme and parsed.netloc:
                    health_url = f"{parsed.scheme}://{parsed.netloc}/healthz"
            if not health_url:
                health_probe = {"status": "not_configured"}
            else:
                try:
                    resp = self._get(health_url, timeout=min(5, self.config.automation_timeout_seconds))
                    health_probe = {
                        "status": "ok" if 200 <= resp.status_code < 300 else "degraded",
                        "http_status": resp.status_code,
                    }
                except requests.RequestException as exc:
                    health_probe = {"status": "unreachable", "error": type(exc).__name__}

        return {
            "n8n_configured": self.configured,
            "webhook_url_set": bool(self.config.n8n_webhook_url),
            "webhook_secret_set": bool(self.config.n8n_webhook_secret),
            "backup_token_set": bool(self.config.n8n_backup_api_token),
            "strict_replay_protection": bool(getattr(self.config, "n8n_strict_replay_protection", False)),
            "recent_counts": counts,
            "last_success_at": last_success_at,
            "last_failure_at": last_failure_at,
            "last_error": last_error,
            "health_probe": health_probe,
        }

    # ------------------------------------------------------------------ queries
    def list_logs(self, status=None, incident_id=None, device_id=None, limit=50, offset=0):
        return self.repo.list_automation_logs(status=status, incident_id=incident_id,
                                              device_id=device_id, limit=limit, offset=offset)
