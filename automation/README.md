# NetOps360 n8n Automation Setup & Operations Guide

This directory contains exportable n8n workflow definitions for NetOps360 incident alerting and scheduled/event-driven configuration backups.

## Workflows

1. **`workflows/incident-alerting.json`** — Receives signed `incident.opened`, `incident.acknowledged`, and `incident.resolved` webhooks from Flask, verifies HMAC-SHA256 signatures and timestamps, formats alerts, delivers to **Telegram**, **Discord**, **Slack**, or **Email**, sends a signed + replay-protected callback (`X-NetOps-Signature-V2`, `X-NetOps-Timestamp`, `X-NetOps-Nonce`) to `POST /api/automation/callback`, and optionally forwards qualifying incidents to the backup workflow.
2. **`workflows/scheduled-config-backup.json`** — Runs daily at `02:00` (`Africa/Nairobi`) and also exposes an event webhook (`POST /webhook/netops-config-backup-event`). Paginates `GET /api/devices`, triggers `POST /api/devices/<id>/backup` using the scoped `N8N_BACKUP_API_TOKEN`, and dispatches run summaries via **Telegram**, **Discord**, **Slack**, or **Email**.

## Prerequisites in n8n

Enable Node `crypto` and environment variable access in n8n's environment (required by the Code nodes):

```env
NODE_FUNCTION_ALLOW_BUILTIN=crypto
N8N_BLOCK_ENV_ACCESS_IN_NODE=false
N8N_CONCURRENCY_PRODUCTION_LIMIT=1
```

Never place secrets inside the workflow JSON files. Configure them in the n8n container/host environment and credential store.

## Required Environment Variables in n8n

| Variable | Workflow(s) | Purpose |
|---|---|---|
| `NETOPS_WEBHOOK_SECRET` | `incident-alerting` | Must match Flask `N8N_WEBHOOK_SECRET` (32+ chars in production) |
| `NETOPS_FLASK_CALLBACK_URL` | `incident-alerting` | e.g. `http://backend:5050/api/automation/callback` |
| `NETOPS_ALERT_CHANNEL` | `incident-alerting` | `discord`, `telegram`, `slack`, `email`, or `none` |
| `NETOPS_NOTIFY_INFO` | `incident-alerting` | `true` to deliver `info` severity alerts (default `false`) |
| `NETOPS_NOTIFY_ACKNOWLEDGED` | `incident-alerting` | `true` to deliver `incident.acknowledged` events (default `false`) |
| `NETOPS_DISCORD_WEBHOOK_URL` | both | Discord incoming webhook URL (when channel is `discord`) |
| `NETOPS_TELEGRAM_BOT_TOKEN` | both | Telegram bot token (when channel is `telegram`) |
| `NETOPS_TELEGRAM_CHAT_ID` | both | Target Telegram chat/channel ID |
| `NETOPS_SLACK_WEBHOOK_URL` | both | Slack incoming webhook URL (when channel is `slack`) |
| `NETOPS_ALERT_FROM`, `NETOPS_ALERT_TO` | `incident-alerting` | Sender/recipient for email alerts (requires SMTP credential `NetOps360 SMTP`) |
| `NETOPS_FLASK_BASE_URL` | `scheduled-config-backup` | e.g. `http://backend:5050` |
| `NETOPS_BACKUP_API_TOKEN` | `scheduled-config-backup` | Must match Flask `N8N_BACKUP_API_TOKEN` (32+ chars) |
| `NETOPS_BACKUP_SUMMARY_CHANNEL` | `scheduled-config-backup` | `telegram`, `discord`, `slack`, `email`, or `none` |
| `NETOPS_BACKUP_SUMMARY_FROM`, `NETOPS_BACKUP_SUMMARY_TO` | `scheduled-config-backup` | Email summary addresses |
| `NETOPS_BACKUP_EVENT_ENABLED` | `incident-alerting` | `true` to trigger backups on qualifying incidents |
| `NETOPS_BACKUP_WORKFLOW_URL` | `incident-alerting` | Production webhook URL of `Incident Backup Webhook` |
| `NETOPS_BACKUP_EVENT_TOKEN` | both | Shared high-entropy token between both workflows |
| `NETOPS_BACKUP_ON_CRITICAL` / `NETOPS_BACKUP_ON_WARNING` | `incident-alerting` | Policy toggles (`true`/`false`) |

## Importing, Configuring, and Activating

1. Open n8n UI -> **Workflows** -> **Import from File** and import both JSON files from `automation/workflows/`.
2. If using Email notifications, create an **SMTP** credential named exactly `NetOps360 SMTP`.
3. Open **Incident Webhook** in `NetOps360 Incident Alerting`, copy its **Production URL**, and set `N8N_WEBHOOK_URL` in `backend/.env`.
4. Open **Incident Backup Webhook** in `NetOps360 Scheduled and Incident Configuration Backups`, copy its **Production URL**, and set `NETOPS_BACKUP_WORKFLOW_URL` in n8n's environment.
5. Toggle both workflows **Active**.

## Testing the Integration

1. Check Flask integration visibility:
   ```bash
   curl -H "Authorization: Bearer <token>" "http://localhost:5050/api/automation/status?probe=true"
   ```
2. Trigger a test monitoring/incident cycle or run an existing failed automation retry (`POST /api/automation/retry/<log_id>`).
3. Verify the alert arrives in your configured channel and `GET /api/automation/logs` shows `status: "success"` with a populated `execution_id`.
4. Replay protection test: re-sending an identical `X-NetOps-Nonce` + `X-NetOps-Timestamp` to `POST /api/automation/callback` returns `409 callback_replayed`.
