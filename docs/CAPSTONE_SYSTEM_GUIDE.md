# NetOps360 Capstone System Guide

Comprehensive technical and presentation reference for **NetOps360** — a multi-protocol network monitoring, incident management, configuration backup, and RBAC-secured operations platform built for a 9-node GNS3 network topology.

---

## Table of Contents

1. [End-to-End System Architecture](#1-end-to-end-system-architecture)
2. [Multi-Protocol Polling Engine (ICMP, TCP, SNMPv2c)](#2-multi-protocol-polling-engine-icmp-tcp-snmpv2c)
3. [Security Model: RBAC, Multi-Tenancy & Supabase MFA (`aal2`)](#3-security-model-rbac-multi-tenancy--supabase-mfa-aal2)
4. [5-Minute Live Demo Script](#4-5-minute-live-demo-script)

---

## 1. End-to-End System Architecture

NetOps360 connects a live emulated enterprise network in **GNS3** to a **Flask parallel polling and API backend**, persists telemetry, incidents, backups, and security metadata in **Supabase PostgreSQL / Auth**, and delivers real-time visibility through a **responsive React dashboard**.

### Architecture Diagram

```mermaid
flowchart LR
    subgraph GNS3["1. GNS3 9-Node Topology + Host Bridge"]
        direction TB
        BR["Host Bridge mgmt0 + tap0<br/>192.168.100.1/24<br/>Route: 192.168.10.0/24 via 192.168.100.10"]
        MGMT["MANAGEMENT-SW (L2)<br/>192.168.100.2"]
        RTR["main-rtr (VyOS 1.5)<br/>192.168.100.10 / 192.168.10.1<br/>ICMP / SNMPv2c / SSH"]
        SW1["SW1 (L2 Switch)<br/>192.168.10.2"]
        SW2["SW2 (L2 Switch)<br/>192.168.10.3"]
        SRV["MAIN-SERVER (Linux)<br/>192.168.10.100"]
        PCS["VPCS Hosts PC1–PC4<br/>192.168.10.11 – .14"]

        BR --- MGMT --- RTR
        RTR --- SW1 --- SW2
        SW1 --- SRV
        SW1 --- PCS
        SW2 --- PCS
    end

    subgraph FLASK["2. Flask Backend & Parallel Poller (:5050)"]
        direction TB
        RUNNER["MonitorRunner Daemon Thread<br/>Tick every min(interval, 5s)"]
        POOL["MonitoringService<br/>ThreadPoolExecutor(max_workers=12)<br/>ICMP | TCP/22 | SNMPv2c UDP/161"]
        SNAP["In-Memory _latest_snapshot<br/>2–3s Freshness Cache"]
        PERSIST["Async Persistence Worker<br/>ThreadPoolExecutor(max_workers=1)"]
        RULES["RuleEngine + IncidentService<br/>Declarative Threshold Evaluation"]
        SSH["BackupService (Netmiko SSH)<br/>VyOS & Linux + SHA-256"]
        API["REST API Blueprints + Auth/RBAC<br/>PyJWKClient / GoTrue + Rate Limiter"]

        RUNNER --> POOL --> SNAP
        POOL --> PERSIST --> RULES
    end

    subgraph SUPA["3. Supabase Cloud (PostgreSQL + Auth)"]
        direction TB
        AUTH["Supabase Auth (GoTrue)<br/>Email/OAuth, OTP Recovery,<br/>TOTP MFA (aal1 -> aal2), JWKS"]
        DB[("Supabase PostgreSQL (RLS Locked)<br/>devices, monitoring_logs, rules,<br/>incidents, config_backups, automation_logs,<br/>companies, profiles, roles, audit_logs")]
    end

    subgraph REACT["4. React Responsive Dashboard (:5173)"]
        direction TB
        UI["React 18 + Vite + React Router<br/>Mobile Drawer (<1024px) & Desktop Shell<br/>3s Live Device/Topology Polling"]
        SEC["SecurityCenter (/security)<br/>TOTP Enrollment, aal2 Upgrade,<br/>Session Revocation"]
    end

    subgraph AUTO["Optional n8n Automation"]
        N8N["n8n Workflows<br/>incident-alerting & scheduled-config-backup<br/>HMAC-SHA256 Signed Webhooks & Callbacks"]
    end

    POOL -- "ICMP / TCP / SNMP" --> BR
    SSH -- "SSH (TCP/22)" --> BR
    API <-- "Service-Role SQL & RPCs" --> DB
    PERSIST -- "Logs, Devices, Incidents" --> DB
    API -. "JWT JWKS / GoTrue Verify" .-> AUTH
    RULES -- "HMAC Webhook" --> N8N
    N8N -- "Signed Callback / Backup Trigger" --> API
    UI <-- "Bearer JWT + REST JSON" --> API
    SEC <-- "TOTP Enroll / Verify / Refresh" --> AUTH
```

### Component Breakdown

| Layer | Key Files | Responsibilities |
|---|---|---|
| **GNS3 Lab & Host Networking** | `gns3/start_mgmt_bridge.sh`, `database/seed.sql` | Creates Linux bridge `mgmt0` (`192.168.100.1/24`) bound to `tap0`, disables bridge netfilter iptables interception, adds `FORWARD`/`DOCKER-USER` allow rules, and routes `192.168.10.0/24` through `main-rtr` (`192.168.100.10`). |
| **Flask Application & Poller** | `backend/app/__init__.py`, `backend/app/extensions.py`, `backend/app/services/monitoring_service.py` | Application factory (`create_app()`) wires services into `Container` once per process, attaches `X-Request-ID` correlation headers, enforces CORS allow-lists, and starts a single `MonitorRunner` daemon thread (`netops-monitor`). |
| **Rule Engine, Backups & Automation** | `backend/app/services/rule_engine.py`, `backend/app/services/incident_service.py`, `backend/app/services/backup_service.py`, `backend/app/services/automation_service.py` | Evaluates declarative rules (`device_status`, `latency_ms`, `packet_loss`), opens/auto-resolves deduplicated incidents via Postgres RPCs, runs Netmiko SSH backups (`vyos` / `linux`) with SHA-256 change detection, and dispatches HMAC-SHA256 webhooks to n8n. |
| **Database & Repository Layer** | `database/schema.sql`, `database/migrations/*.sql`, `backend/app/repositories/supabase_repository.py`, `backend/app/repositories/memory_repository.py` | RLS enabled on every table with zero `anon`/`authenticated` policies; backend connects via `service_role`. `InMemoryRepository` enables fast offline `pytest` execution without Supabase or GNS3. |
| **React Frontend** | `frontend/src/App.jsx`, `frontend/src/components/layout/Layout.jsx`, `frontend/src/pages/*`, `frontend/src/index.css` | Responsive layout with fixed desktop sidebar (`>= 1024px`), sticky mobile header + slide-out drawer (`< 1024px`), responsive KPI grids (1/2/4 columns), scrollable SVG topology map (`1200×850`), live latency charts, and MFA-gated admin workflows. |

### 9-Node GNS3 Topology Inventory

Seeded idempotently by `database/seed.sql` (alongside the `Host Gateway` reference node at `192.168.100.1` in `frontend/src/pages/Topology.jsx`):

| # | Hostname | IP Address | Type | OS / Platform | Site | Seeded Monitoring | SSH Backup |
|---:|---|---|---|---|---|---|---|
| 1 | `main-rtr` | `192.168.100.10` (`192.168.10.1` LAN) | `router` | VyOS 1.5 | `main-site` | `icmp` (5s) | Yes (`vyos`) |
| 2 | `MAIN-SERVER` | `192.168.10.100` | `server` | Linux | `main-site` | `icmp` (5s) | No |
| 3 | `PC1` | `192.168.10.11` | `host` | VPCS | `main-site` | `icmp` (5s) | No |
| 4 | `PC2` | `192.168.10.12` | `host` | VPCS | `main-site` | `icmp` (5s) | No |
| 5 | `PC3` | `192.168.10.13` | `host` | VPCS | `main-site` | `icmp` (5s) | No |
| 6 | `PC4` | `192.168.10.14` | `host` | VPCS | `main-site` | `icmp` (5s) | No |
| 7 | `MANAGEMENT-SW` | `192.168.100.2` | `switch` | GNS3 Ethernet Switch | `main-site` | Seeded `none`/`Unmonitored`; runtime defaults to `tcp/22` | Optional (`linux`) |
| 8 | `SW1` | `192.168.10.2` | `switch` | GNS3 Ethernet Switch | `main-site` | Seeded `none`/`Unmonitored`; runtime defaults to `tcp/22` | Optional (`linux`) |
| 9 | `SW2` | `192.168.10.3` | `switch` | GNS3 Ethernet Switch | `main-site` | Seeded `none`/`Unmonitored`; runtime defaults to `tcp/22` | Optional (`linux`) |

---

## 2. Multi-Protocol Polling Engine (ICMP, TCP, SNMPv2c)

All network probing lives in `backend/app/services/monitoring_service.py` (`MonitoringService` and `MonitorRunner`).

### Scheduling, Parallelism & Snapshot Caching

1. **Single Daemon Loop (`MonitorRunner`)**:
   - Started once by `create_app()` when `MONITORING_ENABLED=true` and `FLASK_DEBUG` reloader parent is excluded (`_should_start_monitor()`).
   - Runs an initial immediate refresh on startup, then wakes every `min(MONITORING_INTERVAL_SECONDS, 5)` seconds (default `5s`).
   - Each tick executes three isolated stages: `monitoring.run_cycle(only_due=True, persist_async=True)`, `automation.retry_due()`, and optional scheduled backups.
2. **Per-Device Due Calculation (`_is_due`)**:
   - Computes `interval = min(device.monitor_interval_seconds or 5, 5)` and checks if `(now - last_checked_at) >= interval * 0.9`.
3. **Bounded Parallel Probing**:
   - Due devices are dispatched concurrently via `ThreadPoolExecutor(max_workers=12, thread_name_prefix="ping")` (`pool.map(probe, devices)`).
   - Crashes inside individual probes are caught and converted into an `Unknown` result so one device never stalls the cycle.
4. **Fast Snapshot Cache + Off-Thread Persistence**:
   - `_cache_snapshot()` immediately updates `_latest_snapshot` in memory under `_snapshot_lock`.
   - `GET /api/devices?refresh=true` serves cached snapshots within `2–3s` (`max_age_seconds=3` on `list_devices`, `2s` rate-limit in `refresh()`) so a 3-second UI polling interval never floods the GNS3 lab.
   - Database writes (`monitoring_logs` inserts, `devices` status updates, and `RuleEngine.evaluate_and_apply()`) run off-thread on a single-worker `_persistence_executor` (`monitor-persist`) wrapped in `repo.cache_enabled_rules()` to minimize round-trips to Supabase.

### Protocol Mechanics

`MonitoringService.check_device(device)` dispatches by `monitoring_method` (case-insensitive):

#### 1. ICMP (`ping_host`)
- **Validation & Safety**: Validates the target IP via `validate_ip()` (`ipaddress`) before building the OS-specific command (`build_ping_command()`):
  - **Linux**: `ping -c 1 -W 1 <ip>`
  - **macOS (`Darwin`)**: `ping -c 1 -W 1000 <ip>` (macOS `-W` expects milliseconds)
  - **Other OS (e.g. Windows)**: Raises `OSError`, returning `Unknown`.
- **Execution**: Runs `subprocess.run(cmd, capture_output=True, text=True, shell=False, timeout=max(1.5, count * (timeout + 0.5)))`. `shell=False` prevents command injection.
- **Parsing & Classification**:
  - Regexes `_STATS_RE` and `_RTT_RE` extract `packets_sent`, `packets_received`, and average RTT (`latency_ms`).
  - `packet_loss = round(100.0 * (sent - received) / sent, 2)`.
  - `classify()` maps: `100%` loss (or `"unreachable"` in output) → `Offline`; `0% < loss < 100%` → `PARTIAL_LOSS_STATUS` (default `Warning`); `0%` loss → `Online`; timeouts, missing `ping` binary, or unparseable output → `Unknown`.

#### 2. TCP (`_check_tcp`)
- **Execution**: Opens a TCP connection using `socket.create_connection((ip_address, port), timeout=1.5)`. The target port comes from `device.get("monitor_port") or device.get("port") or 22`.
- **Timing & Result**:
  - Successful handshake: `latency_ms = round((end - start) * 1000, 2)`, `packet_loss = 0`, `status = "Online"`, `check_type = "tcp"`.
  - `socket.timeout`, `ConnectionRefusedError`, or `OSError`: `latency_ms = None`, `packet_loss = 100`, `status = "Offline"`, `check_type = "tcp"`.
- **Switch Override Behavior**: Because GNS3 Layer 2 Ethernet switches lack an IP stack that replies to ICMP, `seed.sql` seeds them as `monitoring_method='none'` / `Unmonitored`. In live runtime (when `testing=False` and `auth_test_bypass=False`), `MonitoringService.run_cycle()` enables switch polling on `monitor_port=22` using `_switch_monitoring_method(device)`, which defaults to `"tcp"` while respecting an explicitly configured `"icmp"`, `"tcp"`, or `"snmp"` method.

#### 3. SNMPv2c (`_check_snmp`)
- **Library & Transport**: Uses `pysnmp.hlapi` (`SnmpEngine`, `CommunityData(community, mpModel=1)` for SNMPv2c, `UdpTransportTarget((ip_address, 161), timeout=1.5, retries=0)`). Community string defaults to `NETOPS_SNMP_COMMUNITY` (`"netops360"`).
- **Queried MIB-2 System OIDs**:
  - `1.3.6.1.2.1.1.3.0` (`sysUpTime`) → stored as raw `uptime_ticks` and formatted via `_format_snmp_uptime()` (`Xd HHh MMm` or `Xh MMm`).
  - `1.3.6.1.2.1.1.5.0` (`sysName`) → device SNMP system name.
  - `1.3.6.1.2.1.1.1.0` (`sysDescr`) → system description string.
- **Telemetry Storage & UI Surfacing**:
  - Success measures `latency_ms` via `time.perf_counter()`, sets `packet_loss = 0`, `status = "Online"`, `check_type = "snmp"`, and attaches `metadata.snmp_info` (`sys_name`, `uptime_formatted`, `sys_descr`).
  - `error_indication`, `error_status`, or any exception returns `Offline`, `packet_loss = 100`, `error_message = "SNMP request failed"`.
  - `routes/devices.py` (`_include_latest_snmp_info`) attaches `snmp_info` from the live snapshot or latest `monitoring_logs` row so `DeviceDetails.jsx` renders the **SNMP System Telemetry** panel automatically.

### Protocol Comparison Summary

| Protocol | Transport / Tool | Default Port / Target | Metrics Captured | Failure Behavior |
|---|---|---|---|---|
| **ICMP** | OS `ping` subprocess (`shell=False`) | ICMP Echo (count `1`, timeout `1s`) | `status`, `latency_ms`, `packet_loss`, `packets_sent`, `packets_received` | `100%` loss → `Offline`; parse/binary error → `Unknown` |
| **TCP** | Python `socket.create_connection` | TCP/`22` (configurable `monitor_port`, timeout `1.5s`) | `status`, handshake `latency_ms`, `packet_loss` (`0` or `100`) | Timeout / connection refused → `Offline` |
| **SNMPv2c** | `pysnmp` `getCmd` (`mpModel=1`) | UDP/`161` (`NETOPS_SNMP_COMMUNITY`, timeout `1.5s`, retries `0`) | `status`, query `latency_ms`, `sysUpTime`, `sysName`, `sysDescr` | SNMP error / timeout → `Offline` |

### Rule Evaluation & Incident Deduplication

Every non-`Unmonitored` and non-`Unknown` check result is passed to `RuleEngine.evaluate_and_apply(device, result)`:
- **Safe Data-Only Evaluation**: Rules are strictly `(metric, operator, threshold)` rows (`device_status`, `latency_ms`, `packet_loss`; operators `eq`, `neq`, `gt`, `gte`, `lt`, `lte`) — nothing is ever `eval()`'d. Missing metrics (e.g., `latency_ms` when a host is `Offline`) are marked non-evaluable and neither open nor resolve incidents.
- **Tenant Isolation in Background Jobs**: Rules with a non-null `company_id` only evaluate devices belonging to the same `company_id`.
- **Atomic Incident Lifecycle**: `open_incident()` (Postgres RPC + partial unique index on active `(device_id, rule_id)`) guarantees **at most one active incident per device + rule**. Repeated violations only update `last_observed_at`; recovery automatically calls `resolve_incident()` and computes `duration_seconds`.

---

## 3. Security Model: RBAC, Multi-Tenancy & Supabase MFA (`aal2`)

NetOps360 enforces defense-in-depth across the React client, Flask API middleware, and Supabase PostgreSQL.

### Layer 1: Database & RLS Hardening
- **Zero Direct Browser DB Access**: Row-Level Security (`RLS`) is enabled on **every** operational, auth, RBAC, rate-limit, and audit table with **no** `anon` or `authenticated` policies. Privileges on tables and security-critical PL/pgSQL RPCs (`register_company_with_initial_admin`, `provision_company_invitation`, `accept_company_invitation`, `open_incident`, `resolve_incident`, `consume_auth_rate_limit`, `guard_last_active_super_admin`) are revoked from `PUBLIC`, `anon`, and `authenticated` and granted solely to `service_role`.
- **Backend-Only Key**: `SUPABASE_SERVICE_ROLE_KEY` lives exclusively in `backend/.env` and is never exposed to the React bundle.

### Layer 2: JWT Verification & Session Lifecycle (`backend/app/utils/auth.py`)

Every protected endpoint runs `_authenticate()`:

1. **Bearer Token Validation**: Rejects missing, malformed, or oversized (`> 8192` chars) `Authorization: Bearer <jwt>` headers.
2. **Cryptographic Verification (`verify_supabase_token`)**:
   - **`ES256` / `RS256`**: Fetches signing keys from `<SUPABASE_URL>/auth/v1/.well-known/jwks.json` using a thread-safe cached `PyJWKClient` (`lifespan=300s`, `timeout=5s`). Enforces `iss` (`SUPABASE_JWT_ISSUER`), `aud` (`authenticated`), `exp`, `sub`, and 5s clock leeway.
   - **`HS256` (legacy)**: Delegates verification to Supabase GoTrue `/auth/v1/user` so the Flask process never stores symmetric JWT secrets.
   - **Claims Hygiene**: Rejects `is_anonymous: true` and validates UUID format for both `sub` and `session_id`.
3. **Account & Dual-Revocation Checks**:
   - **Suspension**: If `profile.account_status == "suspended"`, returns `401 account_inactive`.
   - **Global Cutoff (`sessions_revoked_at`)**: If `profile.sessions_revoked_at >= token.iat`, returns `401 session_revoked`.
   - **Single-Session Revocation (`revoked_sessions`)**: If `session_id` exists in `revoked_sessions`, returns `401 session_revoked`.

### Layer 3: RBAC & Tenant Scoping (`backend/app/models/rbac.py`, `user_service.py`)

Permissions are stored in PostgreSQL (`roles`, `permissions`, `user_roles`, `role_permissions`) — never trusted from client-supplied JWT metadata.

| Role | Scope & Authority | Granted Permissions |
|---|---|---|
| `super_admin` | Global platform administrator (protected by `guard_last_active_super_admin` DB trigger + advisory lock) | `*` (all 26 permissions including `system.manage`) |
| `admin` | Legacy global operations & user administrator | All operational + user/role/audit permissions (excludes `backups.restore`, `system.manage`) |
| `company_admin` | Initial admin created atomically on company registration (`POST /api/auth/register-company`) | `users.read`, `users.create`, `users.update`, `users.suspend`, `roles.read`, `roles.assign`, `audit.read`, `devices.read`, `monitoring.read`, `rules.read`, `incidents.read`, `automation.read`, `backups.read` |
| `network_operator` | Day-to-day NOC monitoring & incident response | `devices.read`, `monitoring.read`, `monitoring.manage`, `rules.read`, `incidents.read`, `incidents.acknowledge`, `incidents.resolve`, `automation.read`, `automation.execute`, `backups.read` |
| `viewer` | Read-only operational visibility | `devices.read`, `monitoring.read`, `rules.read`, `incidents.read` |

**Key Guardrails**:
- **Onboarding & Membership Gates (`@require_permission`)**: Unonboarded users receive `403 onboarding_required`; pending invitees receive `403 invitation_pending`; non-`system.manage` users without a `company_id` receive `403 company_membership_required`.
- **Company Admin Boundaries (`UserService`)**: Company Admins are strictly scoped to their `company_id`, may only invite `network_operator` or `viewer` accounts (expiring in 24h via `company_invitations`), cannot modify their own account via user management, and cannot target `admin`, `super_admin`, or other `company_admin` accounts.
- **Scoped Automation Token (`@require_backup_automation`)**: `GET /api/devices` and `POST /api/devices/<id>/backup` accept a constant-time (`hmac.compare_digest`) `N8N_BACKUP_API_TOKEN` (>= 32 chars) for n8n backup workflows, returning metadata only (never configuration text).

### Layer 4: Supabase TOTP MFA (`aal2`) & 5-Minute Step-Up (`require_recent_mfa`)

```mermaid
sequenceDiagram
    actor Admin as Admin User
    participant UI as React App & SecurityCenter
    participant Supa as Supabase Auth (GoTrue)
    participant API as Flask API

    Admin->>UI: Sign in (Email/Password or OAuth)
    Supa-->>UI: JWT (aal: "aal1")
    UI->>API: GET /api/auth/me
    API-->>UI: { roles: ["company_admin"], mfa_required: true }
    Note over UI: ProtectedApp redirects aal1 admins to /security

    Admin->>UI: Enroll TOTP (QR + secret) / Enter 6-digit code
    UI->>Supa: mfa.challenge() + mfa.verify() + refreshSession()
    Supa-->>UI: JWT (aal: "aal2", amr: [{ method: "totp", timestamp }])

    UI->>API: GET /api/devices (with aal2 Bearer JWT)
    API->>API: require_permission() checks permissions + aal == "aal2"
    API-->>UI: 200 OK (Dashboard & Inventory unlocked)

    Admin->>UI: Sensitive action (Invite/Suspend/Role/Revoke-All)
    UI->>API: POST /api/users/invite (with aal2 JWT)
    API->>API: require_recent_mfa checks amr[totp].timestamp >= now - 300s
    alt TOTP verified within 5 minutes
        API-->>UI: 201 Created + audit_logs entry
    else TOTP older than 5 minutes
        API-->>UI: 403 step_up_required
        UI-->>Admin: Prompt to re-verify on /security
    end
```

- **Mandatory `aal2` for Elevated Roles**: Any user holding `super_admin`, `company_admin`, or `admin` (`g.auth_requires_mfa = True`) is blocked (`403 mfa_required`) from all `@require_permission` and `@require_backup_automation` endpoints while at `aal1`. `ProtectedApp` in `frontend/src/App.jsx` automatically redirects them to `/security` (`SecurityCenter.jsx`) until Supabase issues an `aal2` token.
- **5-Minute Step-Up (`@require_recent_mfa`)**: High-impact routes — `POST /api/auth/sessions/revoke-all`, `POST /api/users/invite`, `PATCH /api/users/<id>`, `PATCH /api/users/<id>/status`, and `POST/DELETE /api/users/<id>/roles` — inspect the JWT `amr` claim for a `totp` proof timestamp within `[now - 300s, now + 60s]`, returning `403 step_up_required` if stale.
- **Abuse & Audit Controls**: `consume_auth_rate_limit()` enforces fixed-window PostgreSQL rate limits (`5/hr` per IP on company registration; `30/hr` per inviter on invitations), while `audit_logs` records logins, revocations, MFA changes, user invitations, device edits, and sensitive backup reads without storing passwords, tokens, TOTP secrets, or device configs.

---

## 4. 5-Minute Live Demo Script

### Pre-Demo Checklist (Run 5 Minutes Before Presenting)

1. **Start GNS3 & Host Bridge**:
   ```bash
   ./gns3/start_mgmt_bridge.sh
   ```
   Verify all 9 GNS3 nodes are booted in GNS3 (`main-rtr`, `MANAGEMENT-SW`, `SW1`, `SW2`, `MAIN-SERVER`, `PC1`–`PC4`) and confirm reachability from the host (`ping -c 1 192.168.100.10` and `ping -c 1 192.168.10.100`).
2. **Start Flask Backend (`:5050`)**:
   ```bash
   cd backend && source .venv/bin/activate && python run.py
   ```
   Verify `curl -s http://localhost:5050/api/health` returns `"status": "ok"`, `"database": {"status": "ok"}`, and `"monitoring": {"running": true}`.
3. **Start React Frontend (`:5173`)**:
   ```bash
   cd frontend && npm run dev
   ```
4. **Prepare Demo Tools**:
   - Have your authenticator app (for TOTP 6-digit code) ready.
   - Keep GNS3 open in a secondary window/workspace so you can stop/start `PC4` (or disable its link) to trigger a real outage.
   - Ensure `main-rtr` (`192.168.100.10`) is currently set to `ICMP` before starting so you can demonstrate switching it live to `SNMP`.

---

### Minute-by-Minute Presentation Script

| Time | Segment | Presenter Actions & UI Path | Talking Points |
|---|---|---|---|
| **0:00 – 0:45** | **1. Intro & MFA Sign-In (`aal1` → `aal2`)** | Open `http://localhost:5173/login`. Sign in with an admin account (`super_admin` or `admin`). Show the automatic redirect to **Account security** (`/security`). Enter the 6-digit TOTP code and click **Verify code**. | *"NetOps360 monitors our 9-node GNS3 network using a Flask parallel poller, Supabase PostgreSQL, and a React dashboard. Notice that administrator accounts cannot reach operational APIs at `aal1` — Flask enforces Supabase `aal2` MFA verification before unlocking the workspace."* |
| **0:45 – 1:45** | **2. Dashboard & 9-Node Topology** | On **Dashboard**, point out the 4 KPI cards (`Total Devices`, `Online`, `Offline`, `Avg Latency`), the **Topology status** donut chart, and the **Active Incidents** table. Click **Open Network Topology** (`/topology`). | *"The dashboard polls Flask every 3 seconds, served from a thread-safe in-memory snapshot while a 12-worker pool probes the lab in parallel. On the topology map, we see all 4 tiers — from our Linux `Host Gateway` (`192.168.100.1`) through `MANAGEMENT-SW`, `main-rtr`, and access switches `SW1`/`SW2` down to `MAIN-SERVER` and `PC1`–`PC4`. Notice the Layer 2 switches are probed over `TCP/22` rather than ICMP."* |
| **1:45 – 2:45** | **3. Multi-Protocol Polling (ICMP → SNMPv2c) & SSH Backup** | Click **`main-rtr`** on the topology map to open **Device Details**. Show the **Response latency** SVG chart. Change **Monitoring protocol** from `ICMP` to `SNMP`. Wait ~5 seconds for the next cycle (or refresh), showing the **SNMP System Telemetry** card (`SNMP System Name`, `System Uptime`, `System Description`). Scroll down and click **Backup Configuration**. | *"Every device supports ICMP, TCP, or SNMPv2c. Switching `main-rtr` to SNMPv2c queries MIB-2 `sysUpTime`, `sysName`, and `sysDescr` over UDP/161. Below, our Netmiko SSH integration pulls `show configuration commands` and `show interfaces` directly from VyOS, hashes the output with SHA-256, and detects configuration drift."* |
| **2:45 – 3:45** | **4. Rule Engine & Live Outage / Recovery** | Open **Monitoring Rules** briefly to show the 3 declarative rules (`Device Offline`, `High Latency`, `High Packet Loss`). Switch to GNS3 and **stop `PC4`** (`192.168.10.14`). Return to **Network Topology** (within ~5–10s `PC4` turns red/`Offline`), then open **Alerts & Incidents**. Click **Acknowledge** on the new `Device Offline` critical incident. Now **start `PC4`** back up in GNS3 and refresh **Alerts & Incidents** after ~5–10s to show auto-resolution. | *"Rules are stored purely as data — no dynamic code evaluation. When `PC4` goes offline, the Postgres `open_incident` RPC and partial unique index guarantee a single deduplicated incident per device and rule. When `PC4` recovers, the rule engine automatically resolves the incident and computes its exact outage duration — and if n8n is connected, signed HMAC-SHA256 alerts and incident-triggered backups fire asynchronously."* |
| **3:45 – 4:30** | **5. RBAC, Step-Up Security & Responsive UI** | Open **User management** to show role-based access and **Account security** (`/security`) to highlight `Assurance: aal2`, **Revoke all sessions**, and the 5-minute `amr` step-up check. Resize the browser window below `1024px` (or toggle mobile view in DevTools) and open the hamburger drawer (`☰`) to show the responsive layout. | *"Security doesn't stop at login: RLS locks every Supabase table to the backend `service_role`, sensitive user-management and session-revocation endpoints require a TOTP check within the last 5 minutes (`require_recent_mfa`), and the entire UI adapts cleanly from desktop NOC monitors down to mobile screens."* |
| **4:30 – 5:00** | **6. Wrap-Up & Testing Summary** | Return to **Dashboard** (now all 9 nodes healthy). | *"To recap: NetOps360 delivers parallel ICMP/TCP/SNMPv2c polling, declarative rule evaluation with deduplicated incidents, Netmiko SSH configuration backups, and zero-trust RBAC with `aal2` MFA — backed by an offline `InMemoryRepository` test suite so every service and security boundary is verifiable in `pytest`. Happy to take your questions."* |

### Live-Demo Contingency Tips

- **If `PC4` takes longer than 10s to flip status**: Click **Refresh Poll** on **Dashboard** or check `GET /api/health` to confirm `monitoring.running` is `true` and `gns3/start_mgmt_bridge.sh` route `192.168.10.0/24 via 192.168.100.10` is active.
- **If a sensitive user action returns `403 step_up_required`**: That is a live demonstration of `@require_recent_mfa` working as designed — click the inline link to `/security`, enter a fresh 6-digit TOTP code, and retry.
- **If n8n is not running during the demo**: Point out the **Automation Management** page's recorded backup history and explain that incident webhook delivery activates automatically once `N8N_WEBHOOK_URL` and `N8N_WEBHOOK_SECRET` are set.
