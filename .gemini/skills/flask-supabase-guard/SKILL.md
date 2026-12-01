---
name: flask-supabase-guard
description: Enforces thread-safe Supabase access, RBAC permissions, PostgreSQL inet type safety, and unit test preservation in backend/.
---
# NetOps360 Backend & Supabase Guardrails
- **Never** run shell commands (`run_shell_command` is prohibited).
- Use thread-local Supabase clients (`threading.local()`) and transient `RemoteProtocolError` retries inside `backend/app/repositories/supabase_repository.py`.
- Cast IP addresses to `inet` in PostgreSQL SQL queries (`::inet`) and keep `monitoring_method` aligned with `('none', 'icmp', 'ping', 'tcp', 'snmp')`.
- Never expose `SUPABASE_SERVICE_ROLE_KEY` or real credentials in frontend code or `.env.example`, and preserve all `backend/tests/`.
