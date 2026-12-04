"""ICMP/TCP/SNMP (v2c & v3) monitoring, extended metrics, classification, persistence, and scheduling."""
import logging
import platform
import re
import socket
import subprocess
import threading
import time
from contextlib import nullcontext
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

from app.models.constants import SUPPORTED_MONITORING_METHODS
from app.tasks.locks import LockUnavailableError
from app.utils.exceptions import ValidationError
from app.utils.timeutil import now_iso, parse_ts, utcnow
from app.utils.validators import validate_ip

logger = logging.getLogger(__name__)

_STATS_RE = re.compile(r"(\d+)\s+packets transmitted,\s+(\d+)\s+(?:packets\s+)?received", re.I)
_RTT_RE = re.compile(r"(?:rtt|round-trip)[^=]*=\s*[\d.]+/([\d.]+)/", re.I)
_INTERPRETER_SHUTDOWN_ERROR = "cannot schedule new futures after interpreter shutdown"
_MIN_BACKGROUND_CYCLE_INTERVAL_SECONDS = 10

_OID_SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
_OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"
_OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
_OID_HR_CPU_LOAD = "1.3.6.1.2.1.25.3.3.1.2"
_OID_MEM_TOTAL = "1.3.6.1.4.1.2021.4.5.0"
_OID_MEM_AVAIL = "1.3.6.1.4.1.2021.4.6.0"
_OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
_OID_IF_SPEED = "1.3.6.1.2.1.2.2.1.5"
_OID_IF_OPER_STATUS = "1.3.6.1.2.1.2.2.1.8"
_OID_IF_IN_OCTETS = "1.3.6.1.2.1.2.2.1.10"
_OID_IF_IN_DISCARDS = "1.3.6.1.2.1.2.2.1.13"
_OID_IF_IN_ERRORS = "1.3.6.1.2.1.2.2.1.14"
_OID_IF_OUT_OCTETS = "1.3.6.1.2.1.2.2.1.16"
_OID_IF_OUT_DISCARDS = "1.3.6.1.2.1.2.2.1.19"
_OID_IF_OUT_ERRORS = "1.3.6.1.2.1.2.2.1.20"


def parse_ping_output(output):
    """Return (packets_sent, packets_received, avg_latency_ms|None) or None if unparseable."""
    stats = _STATS_RE.search(output or "")
    if not stats:
        return None
    sent, received = int(stats.group(1)), int(stats.group(2))
    rtt = _RTT_RE.search(output)
    return sent, received, (float(rtt.group(1)) if rtt else None)


def build_ping_command(ip, count, timeout, system=None, interval=None):
    system = system or platform.system()
    command = ["ping", "-c", str(count)]
    if interval is not None:
        command.extend(["-i", str(interval)])
    if system == "Linux":
        return [*command, "-W", str(timeout), ip]
    if system == "Darwin":  # macOS -W is in milliseconds
        return [*command, "-W", str(timeout * 1000), ip]
    raise OSError(f"ICMP monitoring is not supported on {system}")


def classify(packet_loss, partial_status="Warning"):
    if packet_loss >= 100:
        return "Offline"
    if packet_loss > 0:
        return partial_status
    return "Online"


def _result(status, **extra):
    base = {
        "status": status, "latency_ms": None, "packet_loss": None, "packets_sent": None,
        "packets_received": None, "error_message": None, "check_type": "icmp",
        "checked_at": now_iso(),
    }
    base.update(extra)
    return base


def _check_tcp(ip_address: str, port: int = 22, timeout: float = 1.5):
    start = time.perf_counter()
    try:
        with socket.create_connection((str(ip_address), int(port)), timeout=timeout):
            end = time.perf_counter()
        return _result(
            "Online", latency_ms=round((end - start) * 1000, 2),
            packet_loss=0, check_type="tcp",
            metadata={"port": int(port)},
        )
    except (socket.timeout, ConnectionRefusedError, OSError):
        return _result("Offline", latency_ms=None, packet_loss=100, check_type="tcp",
                       error_message=f"TCP connection to port {int(port)} failed")


def _format_snmp_uptime(uptime_ticks: int) -> str:
    total_minutes = max(0, int(uptime_ticks)) // 6000
    days, remaining_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remaining_minutes, 60)
    if days:
        return f"{days}d {hours:02}h {minutes:02}m"
    return f"{hours}h {minutes:02}m"


def validate_device_metrics(raw: dict) -> dict:
    """Validate and sanitize collected numeric/categorical device metrics."""
    clean = {}
    for pct_key in ("cpu_utilization", "memory_utilization", "bandwidth_utilization"):
        val = raw.get(pct_key)
        if val is not None:
            try:
                num = float(val)
                if 0.0 <= num <= 100.0:
                    clean[pct_key] = round(num, 2)
            except (TypeError, ValueError):
                pass
    for count_key in ("interface_errors", "interface_discards", "uptime_seconds"):
        val = raw.get(count_key)
        if val is not None:
            try:
                num = float(val)
                if num >= 0:
                    clean[count_key] = int(num) if count_key != "uptime_seconds" else round(num, 2)
            except (TypeError, ValueError):
                pass
    if raw.get("interface_status") in ("up", "degraded", "down"):
        clean["interface_status"] = raw["interface_status"]
    if isinstance(raw.get("interfaces"), list):
        clean["interfaces"] = raw["interfaces"]
    return clean


def _build_usm_user(hlapi, snmp_v3: dict):
    auth_proto_map = {
        "NONE": getattr(hlapi, "usmNoAuthProtocol", None),
        "MD5": getattr(hlapi, "usmHMACMD5AuthProtocol", None),
        "SHA": getattr(hlapi, "usmHMACSHAAuthProtocol", None),
        "SHA224": getattr(hlapi, "usmHMAC128SHA224AuthProtocol", None),
        "SHA256": getattr(hlapi, "usmHMAC192SHA256AuthProtocol", None),
        "SHA384": getattr(hlapi, "usmHMAC256SHA384AuthProtocol", None),
        "SHA512": getattr(hlapi, "usmHMAC384SHA512AuthProtocol", None),
    }
    priv_proto_map = {
        "NONE": getattr(hlapi, "usmNoPrivProtocol", None),
        "DES": getattr(hlapi, "usmDESPrivProtocol", None),
        "AES": getattr(hlapi, "usmAesCfb128Protocol", None),
        "AES192": getattr(hlapi, "usmAesCfb192Protocol", None),
        "AES256": getattr(hlapi, "usmAesCfb256Protocol", None),
    }
    username = snmp_v3.get("username") or ""
    if not username:
        raise ValueError("SNMPv3 username is required")
    auth_key = snmp_v3.get("auth_password") or None
    priv_key = snmp_v3.get("priv_password") or None
    auth_name = str(snmp_v3.get("auth_protocol") or "SHA").upper()
    priv_name = str(snmp_v3.get("priv_protocol") or "AES").upper()
    auth_proto = auth_proto_map.get(auth_name) if auth_key and auth_name != "NONE" else auth_proto_map.get("NONE")
    priv_proto = priv_proto_map.get(priv_name) if priv_key and priv_name != "NONE" else priv_proto_map.get("NONE")
    kwargs = {}
    if auth_key and auth_proto is not None:
        kwargs["authKey"] = auth_key
        kwargs["authProtocol"] = auth_proto
    if priv_key and priv_proto is not None:
        kwargs["privKey"] = priv_key
        kwargs["privProtocol"] = priv_proto
    return hlapi.UsmUserData(username, **kwargs)


def _snmp_walk(hlapi, engine, auth_data, target, oid: str, max_rows: int = 64) -> dict[str, str]:
    next_cmd = getattr(hlapi, "nextCmd", None)
    if next_cmd is None:
        return {}
    rows = {}
    try:
        iterator = next_cmd(
            engine, auth_data, target, hlapi.ContextData(),
            hlapi.ObjectType(hlapi.ObjectIdentity(oid)),
            lexicographicMode=False,
        )
        for idx, (err_ind, err_stat, _, var_binds) in enumerate(iterator):
            if idx >= max_rows or err_ind or err_stat:
                break
            for roid, rval in var_binds:
                suffix = str(roid).replace(oid + ".", "")
                rows[suffix] = str(rval)
    except Exception:
        return {}
    return rows


def _collect_extended_snmp(
    hlapi, engine, auth_data, target, uptime_ticks: int, previous_metrics: dict | None = None,
) -> dict:
    raw = {"uptime_seconds": max(0, int(uptime_ticks)) / 100.0}

    cpu_rows = _snmp_walk(hlapi, engine, auth_data, target, _OID_HR_CPU_LOAD, max_rows=32)
    cpu_vals = []
    for v in cpu_rows.values():
        try:
            cpu_vals.append(float(v))
        except (TypeError, ValueError):
            pass
    if cpu_vals:
        raw["cpu_utilization"] = sum(cpu_vals) / len(cpu_vals)

    try:
        err_ind, err_stat, _, mem_binds = next(hlapi.getCmd(
            engine, auth_data, target, hlapi.ContextData(),
            hlapi.ObjectType(hlapi.ObjectIdentity(_OID_MEM_TOTAL)),
            hlapi.ObjectType(hlapi.ObjectIdentity(_OID_MEM_AVAIL)),
        ))
        if not err_ind and not err_stat and mem_binds:
            mvals = {str(oid): val for oid, val in mem_binds}
            total = float(mvals.get(_OID_MEM_TOTAL, 0) or 0)
            avail = float(mvals.get(_OID_MEM_AVAIL, 0) or 0)
            if total > 0 and avail >= 0:
                raw["memory_utilization"] = ((total - min(total, avail)) / total) * 100.0
    except Exception:
        pass

    if_descrs = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_DESCR, max_rows=64)
    if if_descrs:
        if_status = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_OPER_STATUS, max_rows=64)
        if_speed = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_SPEED, max_rows=64)
        if_in_oct = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_IN_OCTETS, max_rows=64)
        if_out_oct = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_OUT_OCTETS, max_rows=64)
        if_in_err = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_IN_ERRORS, max_rows=64)
        if_out_err = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_OUT_ERRORS, max_rows=64)
        if_in_disc = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_IN_DISCARDS, max_rows=64)
        if_out_disc = _snmp_walk(hlapi, engine, auth_data, target, _OID_IF_OUT_DISCARDS, max_rows=64)

        interfaces = []
        up_count = 0
        down_count = 0
        total_err = 0
        total_disc = 0
        bw_samples = []

        prev_if_map = {}
        elapsed_s = None
        if isinstance(previous_metrics, dict):
            prev_ts = previous_metrics.get("collected_at_epoch")
            if isinstance(prev_ts, (int, float)) and time.time() > prev_ts:
                elapsed_s = time.time() - prev_ts
            for item in previous_metrics.get("interfaces") or []:
                if isinstance(item, dict) and item.get("index"):
                    prev_if_map[str(item["index"])] = item

        for idx, name in if_descrs.items():
            oper_raw = str(if_status.get(idx, "")).strip()
            oper_up = oper_raw in ("1", "up")
            if oper_up:
                up_count += 1
            else:
                down_count += 1
            in_oct = int(if_in_oct.get(idx, 0) or 0) if str(if_in_oct.get(idx, "")).isdigit() else 0
            out_oct = int(if_out_oct.get(idx, 0) or 0) if str(if_out_oct.get(idx, "")).isdigit() else 0
            speed_bps = int(if_speed.get(idx, 0) or 0) if str(if_speed.get(idx, "")).isdigit() else 0
            in_err = int(if_in_err.get(idx, 0) or 0) if str(if_in_err.get(idx, "")).isdigit() else 0
            out_err = int(if_out_err.get(idx, 0) or 0) if str(if_out_err.get(idx, "")).isdigit() else 0
            in_disc = int(if_in_disc.get(idx, 0) or 0) if str(if_in_disc.get(idx, "")).isdigit() else 0
            out_disc = int(if_out_disc.get(idx, 0) or 0) if str(if_out_disc.get(idx, "")).isdigit() else 0
            total_err += in_err + out_err
            total_disc += in_disc + out_disc

            util_pct = None
            prev = prev_if_map.get(str(idx))
            if prev and elapsed_s and elapsed_s > 0 and speed_bps > 0:
                delta_oct = max(0, (in_oct - int(prev.get("in_octets", in_oct))) + (out_oct - int(prev.get("out_octets", out_oct))))
                util_pct = min(100.0, round((delta_oct * 8.0) / (speed_bps * elapsed_s) * 100.0, 2))
                bw_samples.append(util_pct)

            interfaces.append({
                "index": str(idx),
                "name": name,
                "status": "up" if oper_up else "down",
                "speed_bps": speed_bps,
                "in_octets": in_oct,
                "out_octets": out_oct,
                "errors": in_err + out_err,
                "discards": in_disc + out_disc,
                "utilization_pct": util_pct,
            })

        raw["interfaces"] = interfaces
        raw["interface_errors"] = total_err
        raw["interface_discards"] = total_disc
        if up_count and down_count:
            raw["interface_status"] = "degraded"
        elif up_count:
            raw["interface_status"] = "up"
        else:
            raw["interface_status"] = "down"
        if bw_samples:
            raw["bandwidth_utilization"] = max(bw_samples)

    cleaned = validate_device_metrics(raw)
    cleaned["collected_at_epoch"] = time.time()
    return cleaned


def _check_snmp(
    ip_address: str,
    community: str = "netops360",
    port: int = 161,
    timeout: float = 1.5,
    *,
    retries: int = 0,
    snmp_version: str = "2c",
    snmp_v3: dict | None = None,
    collect_extended: bool = False,
    previous_metrics: dict | None = None,
):
    """Query MIB-2 system information (and optional extended metrics) over SNMPv2c or SNMPv3."""
    try:
        import pysnmp.hlapi as hlapi

        engine = hlapi.SnmpEngine()
        if str(snmp_version) == "3":
            auth_data = _build_usm_user(hlapi, snmp_v3 or {})
        else:
            auth_data = hlapi.CommunityData(community, mpModel=1)

        target = hlapi.UdpTransportTarget((str(ip_address), int(port)), timeout=timeout, retries=retries)
        request = hlapi.getCmd(
            engine,
            auth_data,
            target,
            hlapi.ContextData(),
            hlapi.ObjectType(hlapi.ObjectIdentity(_OID_SYS_UPTIME)),
            hlapi.ObjectType(hlapi.ObjectIdentity(_OID_SYS_NAME)),
            hlapi.ObjectType(hlapi.ObjectIdentity(_OID_SYS_DESCR)),
        )
        start = time.perf_counter()
        error_indication, error_status, _, variable_bindings = next(request)
        end = time.perf_counter()
        if error_indication or error_status:
            logger.warning("SNMP request failed for %s", ip_address)
            return _result(
                "Offline", packet_loss=100, check_type="snmp",
                error_message="SNMP request failed",
            )

        values = {str(oid): value for oid, value in variable_bindings}
        uptime_ticks = int(values[_OID_SYS_UPTIME])
        sys_name = str(values[_OID_SYS_NAME])
        sys_descr = str(values[_OID_SYS_DESCR])
        snmp_info = {
            "sys_name": sys_name,
            "uptime_formatted": _format_snmp_uptime(uptime_ticks),
            "sys_descr": sys_descr,
        }
        metadata = {
            "sys_name": sys_name,
            "uptime_ticks": uptime_ticks,
            "snmp_info": snmp_info,
        }
        metrics = {"uptime_seconds": max(0, uptime_ticks) / 100.0}
        if collect_extended:
            metrics = _collect_extended_snmp(
                hlapi, engine, auth_data, target, uptime_ticks, previous_metrics=previous_metrics,
            )
            metadata["metrics"] = metrics
            metadata["snmp_version"] = str(snmp_version)

        return _result(
            "Online",
            latency_ms=round((end - start) * 1000, 2),
            packet_loss=0,
            check_type="snmp",
            metrics=metrics,
            metadata=metadata,
        )
    except Exception as exc:
        logger.warning("SNMP request failed for %s (%s)", ip_address, type(exc).__name__)
        return _result(
            "Offline", packet_loss=100, check_type="snmp",
            error_message="SNMP request failed",
        )


def ping_host(ip, count=3, timeout=2, partial_status="Warning", runner=subprocess.run, system=None,
              interval=None):
    """Ping one host without a shell. Never raises; failures become result dicts."""
    try:
        ip = validate_ip(ip)
        cmd = build_ping_command(ip, count, timeout, system, interval)
    except ValidationError as exc:
        return _result("Unknown", error_message=exc.message)
    except OSError as exc:
        return _result("Unknown", error_message=str(exc))

    try:
        proc = runner(cmd, capture_output=True, text=True, shell=False,
                      timeout=max(1.5, count * (timeout + 0.5)))
    except subprocess.TimeoutExpired:
        return _result("Unknown", error_message="ping command timed out")
    except FileNotFoundError:
        return _result("Unknown", error_message="ping executable not found")
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Unexpected ping failure: %s", type(exc).__name__)
        return _result("Unknown", error_message="unexpected ping failure")

    output = (proc.stdout or "") + (proc.stderr or "")
    parsed = parse_ping_output(output)
    if parsed is None:
        if "unreachable" in output.lower():
            return _result("Offline", packet_loss=100.0, packets_sent=count, packets_received=0,
                           error_message="network unreachable")
        return _result("Unknown", error_message=f"unparseable ping output (exit code {proc.returncode})")

    sent, received, avg = parsed
    loss = round(100.0 * (sent - received) / sent, 2) if sent else 100.0
    return _result(
        classify(loss, partial_status),
        latency_ms=avg if received else None,
        packet_loss=loss, packets_sent=sent, packets_received=received,
    )


class MonitoringService:
    def __init__(self, repo, config, evaluator=None, ping=ping_host, credentials=None):
        self.repo = repo
        self.config = config
        self.evaluator = evaluator  # callable(device, result) -> any; set by the container
        self._ping = ping
        self._credentials = credentials
        self._stop_event = threading.Event()
        self._cycle_lock = threading.Lock()
        self._last_full_run = None
        self._last_cycle_metrics = {"last_cycle_at": None, "duration_ms": None, "devices_checked": 0}
        self._snapshot_lock = threading.Lock()
        self._latest_snapshot = None
        self._persistence_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="monitor-persist",
        )

    @staticmethod
    def _switch_monitoring_method(device):
        method = str(device.get("monitoring_method") or "").strip().lower()
        return method if method in ("icmp", "tcp", "snmp") else "tcp"

    # ------------------------------------------------------------- one device
    def check_device(self, device):
        """Run the check for one device. Does not persist anything."""
        if not device.get("monitoring_enabled"):
            return _result("Unmonitored", error_message="monitoring disabled")
        method = str(device.get("monitoring_method") or "ICMP").strip().lower()
        mcfg = device.get("monitoring_config") if isinstance(device.get("monitoring_config"), dict) else {}
        if method == "none":
            return _result("Unmonitored", error_message="device has no monitoring method")
        if method == "tcp":
            port = mcfg.get("monitor_port") or device.get("monitor_port") or device.get("port") or 22
            timeout = float(mcfg.get("ping_timeout_seconds") or 1.5)
            return _check_tcp(device["ip_address"], port, timeout=timeout)
        if method == "snmp":
            settings = (
                self._credentials.get_snmp_settings(device)
                if self._credentials is not None
                else {"version": mcfg.get("snmp_version") or "2c", "community": self.config.snmp_community,
                      "port": mcfg.get("snmp_port") or 161, "timeout": self.config.snmp_timeout_seconds,
                      "retries": self.config.snmp_retries}
            )
            collect_ext = bool(mcfg.get("collect_resources") or mcfg.get("collect_interfaces"))
            if (
                settings.get("version", "2c") == "2c"
                and int(settings.get("port", 161)) == 161
                and not collect_ext
            ):
                return _check_snmp(device["ip_address"], settings.get("community", self.config.snmp_community))
            return _check_snmp(
                device["ip_address"],
                settings.get("community", self.config.snmp_community),
                port=int(settings.get("port", 161)),
                timeout=float(settings.get("timeout", 1.5)),
                retries=int(settings.get("retries", 0)),
                snmp_version=str(settings.get("version", "2c")),
                snmp_v3=settings if settings.get("version") == "3" else None,
                collect_extended=collect_ext,
                previous_metrics=device.get("last_metrics"),
            )
        if method == "ping":
            method = "icmp"
        if method not in SUPPORTED_MONITORING_METHODS:
            return _result("Unknown", check_type=method if method in ("tcp", "snmp") else "icmp",
                           error_message=f"unsupported monitoring method: {method}")
        count = int(mcfg.get("ping_count") or self.config.ping_count or 1)
        timeout = int(mcfg.get("ping_timeout_seconds") or self.config.ping_timeout_seconds or 1)
        interval = float(mcfg.get("ping_interval_seconds") or self.config.ping_interval_seconds or 0.2)
        return self._ping(device["ip_address"], count, timeout, self.config.partial_loss_status, interval=interval)

    def record_result(self, device, result):
        """Persist the log row and refresh the device's latest-state columns."""
        if result["status"] == "Unmonitored":
            return device
        meta = {"ip_address": device["ip_address"], **result.get("metadata", {})}
        if result.get("metrics") and "metrics" not in meta:
            meta["metrics"] = result["metrics"]
        self.repo.insert_monitoring_log({
            "device_id": device["id"], "status": result["status"],
            "latency_ms": result["latency_ms"], "packet_loss": result["packet_loss"],
            "checked_at": result["checked_at"], "check_type": result["check_type"],
            "packets_sent": result["packets_sent"], "packets_received": result["packets_received"],
            "error_message": result["error_message"],
            "metadata": meta,
        })
        update = {
            "current_status": result["status"], "last_latency_ms": result["latency_ms"],
            "last_packet_loss": result["packet_loss"], "last_checked_at": result["checked_at"],
        }
        if result.get("metrics"):
            update["last_metrics"] = result["metrics"]
        if result["status"] in ("Online", "Warning"):
            update["last_seen_at"] = result["checked_at"]
        return self.repo.update_device(device["id"], update) or device

    def check_and_record(self, device):
        result = self.check_device(device)
        self._process(device, result)
        return result

    def _process(self, device, result):
        updated = self.record_result(device, result)
        if self.evaluator is not None and result["status"] != "Unmonitored":
            try:
                self.evaluator(updated, result)
            except Exception:
                logger.exception("Rule evaluation failed for device %s", device.get("hostname"))

    # --------------------------------------------------------------- scheduling
    @staticmethod
    def _is_due(device, now):
        last = device.get("last_checked_at")
        if not last:
            return True
        interval = device.get("monitor_interval_seconds") or 15
        return (now - parse_ts(last)).total_seconds() >= interval * 0.9

    def latest_snapshot(self, max_age_seconds=None):
        """Return a copy of the most recent in-memory inventory and poll results."""
        with self._snapshot_lock:
            snapshot = deepcopy(self._latest_snapshot)
        if snapshot is None or max_age_seconds is None:
            return snapshot
        age = (utcnow() - parse_ts(snapshot["timestamp"])).total_seconds()
        return snapshot if age < max_age_seconds else None

    def _cache_snapshot(self, inventory, checked_devices, results):
        previous = self.latest_snapshot()
        previous_by_id = {
            device["id"]: device for device in (previous or {}).get("devices", [])
        }
        snapshot_devices = []
        for device in inventory:
            row = dict(device)
            if (
                not self.config.testing
                and not self.config.auth_test_bypass
                and str(device.get("device_type", "")).lower() == "switch"
            ):
                row.update(
                    monitoring_enabled=True,
                    monitoring_method=self._switch_monitoring_method(device),
                    monitor_port=22,
                )
            cached = previous_by_id.get(device["id"])
            if cached and (
                device.get("monitoring_enabled")
                or str(device.get("device_type", "")).lower() == "switch"
            ):
                for field in ("current_status", "last_latency_ms", "last_packet_loss",
                              "last_checked_at", "last_seen_at", "last_metrics"):
                    if field in cached:
                        row[field] = cached.get(field)
                if (
                    str(row.get("monitoring_method", "")).strip().lower() == "snmp"
                    and cached.get("snmp_info")
                ):
                    row["snmp_info"] = cached["snmp_info"]
            snapshot_devices.append(row)

        rows_by_id = {device["id"]: device for device in snapshot_devices}
        for device, result in zip(checked_devices, results):
            row = rows_by_id[device["id"]]
            row.update({
                "current_status": result["status"],
                "last_latency_ms": result["latency_ms"],
                "last_packet_loss": result["packet_loss"],
                "last_checked_at": result["checked_at"],
            })
            if result.get("metrics"):
                row["last_metrics"] = result["metrics"]
            snmp_info = (result.get("metadata") or {}).get("snmp_info")
            if snmp_info:
                row["snmp_info"] = snmp_info
            if result["status"] in ("Online", "Warning"):
                row["last_seen_at"] = result["checked_at"]

        with self._snapshot_lock:
            self._latest_snapshot = {
                "timestamp": now_iso(),
                "devices": snapshot_devices,
            }

    def _persist_batch(self, checked_devices, results):
        def persist_results():
            for index, (device, result) in enumerate(zip(checked_devices, results)):
                try:
                    self._process(device, result)
                except Exception:
                    logger.exception("Could not persist result for %s", device.get("hostname"))
                if index + 1 < len(checked_devices):
                    time.sleep(0.05)

        cache_enabled_rules = getattr(self.repo, "cache_enabled_rules", None)
        if self.evaluator is not None and callable(cache_enabled_rules):
            try:
                with cache_enabled_rules():
                    persist_results()
                return
            except Exception:
                logger.exception("Could not cache active rules for monitoring batch")
        persist_results()

    def run_cycle(self, only_due=True, persist_async=False, use_snapshot=False, refresh=False):
        """Check devices in parallel and optionally persist results off-thread."""
        if self._stop_event.is_set():
            return []
        if refresh:
            snapshot = self.latest_snapshot(max_age_seconds=2)
            if snapshot is not None:
                return [
                    {"device_id": device["id"], "hostname": device["hostname"],
                     "status": device["current_status"],
                     "latency_ms": device.get("last_latency_ms"),
                     "packet_loss": device.get("last_packet_loss")}
                    for device in snapshot["devices"] if device.get("monitoring_enabled")
                ]
        snapshot = self.latest_snapshot() if use_snapshot else None
        inventory = (
            snapshot["devices"] if snapshot is not None
            else self.repo.list_devices(monitoring_enabled=None)
        )
        poll_switches = not self.config.testing and not self.config.auth_test_bypass
        devices = []
        for device in inventory:
            is_switch = str(device.get("device_type", "")).lower() == "switch"
            if not device.get("monitoring_enabled") and not (poll_switches and is_switch):
                continue
            devices.append(
                {
                    **device,
                    "monitoring_enabled": True,
                    "monitoring_method": self._switch_monitoring_method(device),
                    "monitor_port": 22,
                }
                if poll_switches and is_switch else device
            )
        now = utcnow()
        if only_due:
            devices = [d for d in devices if self._is_due(d, now)]
        if not devices:
            return []

        def probe(device):
            try:
                return self.check_device(device)
            except Exception:
                logger.exception("Check crashed for %s", device.get("hostname"))
                return _result("Unknown", error_message="check failed unexpectedly")

        cycle_start = time.perf_counter()
        max_workers = max(1, min(int(getattr(self.config, "monitoring_workers", 12)), len(devices)))
        try:
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ping") as pool:
                results = list(pool.map(probe, devices))
        except RuntimeError as error:
            if self._stop_event.is_set() or _INTERPRETER_SHUTDOWN_ERROR in str(error):
                return []
            raise

        self._last_cycle_metrics = {
            "last_cycle_at": now_iso(),
            "duration_ms": round((time.perf_counter() - cycle_start) * 1000, 2),
            "devices_checked": len(devices),
        }

        self._cache_snapshot(inventory, devices, results)
        if persist_async:
            try:
                self._persistence_executor.submit(self._persist_batch, devices, results)
            except RuntimeError as error:
                if self._stop_event.is_set() or _INTERPRETER_SHUTDOWN_ERROR in str(error):
                    return []
                raise
            return [
                {"device_id": device["id"], "hostname": device["hostname"],
                 "status": result["status"], "latency_ms": result["latency_ms"],
                 "packet_loss": result["packet_loss"]}
                for device, result in zip(devices, results)
            ]

        summary = []
        for device, result in zip(devices, results):
            try:
                self._process(device, result)
            except Exception:
                logger.exception("Could not persist result for %s", device.get("hostname"))
                continue
            summary.append({"device_id": device["id"], "hostname": device["hostname"],
                            "status": result["status"], "latency_ms": result["latency_ms"],
                            "packet_loss": result["packet_loss"]})
        return summary

    def refresh(self, min_age_seconds=5, persist_async=False, use_snapshot=True):
        """On-demand full check, rate-limited so dashboards cannot hammer the network."""
        with self._cycle_lock:
            if self.latest_snapshot(max_age_seconds=2) is not None:
                return None
            now = utcnow()
            if self._last_full_run and (now - self._last_full_run).total_seconds() < min_age_seconds:
                return None
            self._last_full_run = now
            return self.run_cycle(
                only_due=False, persist_async=persist_async, use_snapshot=use_snapshot,
                refresh=True,
            )

    # ------------------------------------------------------------------ summary
    def summary(self):
        devices = self.repo.list_devices(limit=1000)
        by_status = {}
        by_method = {}
        for d in devices:
            by_status[d["current_status"]] = by_status.get(d["current_status"], 0) + 1
            m = d.get("monitoring_method") or "none"
            by_method[m] = by_method.get(m, 0) + 1
        latencies = [float(d["last_latency_ms"]) for d in devices
                     if d.get("last_latency_ms") is not None and d["current_status"] in ("Online", "Warning")]
        active = self.repo.list_incidents(active_only=True, limit=200)
        by_sev = {"critical": 0, "warning": 0, "info": 0}
        for inc in active:
            by_sev[inc["severity"]] = by_sev.get(inc["severity"], 0) + 1
        return {
            "total_devices": len(devices),
            "monitored_devices": sum(1 for d in devices if d["monitoring_enabled"]),
            "by_status": by_status,
            "by_method": by_method,
            "average_latency_ms": round(sum(latencies) / len(latencies), 3) if latencies else None,
            "active_incidents": {"total": len(active), **by_sev},
        }

    def health_status(self):
        devices = self.repo.list_devices(limit=1000)
        now = utcnow()
        stale = 0
        monitored = 0
        unknown = 0
        for d in devices:
            if d.get("monitoring_enabled"):
                monitored += 1
                last = d.get("last_checked_at")
                interval = d.get("monitor_interval_seconds") or 30
                if not last or (now - parse_ts(last)).total_seconds() > interval * 3:
                    stale += 1
            if d.get("current_status") == "Unknown":
                unknown += 1
        recent_logs = self.repo.list_monitoring_logs(limit=200)
        failed_probes = sum(1 for r in recent_logs if r.get("status") in ("Offline", "Unknown"))
        return {
            "monitored_devices": monitored,
            "stale_devices": stale,
            "unknown_devices": unknown,
            "recent_sample_count": len(recent_logs),
            "recent_non_ok_count": failed_probes,
            **self._last_cycle_metrics,
        }


class MonitorRunner:
    """Background loop: monitoring cycle, automation retries, optional scheduled backups."""

    def __init__(self, monitoring, config, automation=None, backups=None, locks=None, jobs=None):
        self.monitoring = monitoring
        self.config = config
        self.automation = automation
        self.backups = backups
        self.locks = locks
        self.jobs = jobs
        self._stop_event = monitoring._stop_event
        self._thread = None
        self._last_scheduled_backup = None
        self._cycle_interval_seconds = max(
            config.monitoring_interval_seconds,
            _MIN_BACKGROUND_CYCLE_INTERVAL_SECONDS,
        )

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _hold_lock(self, name, ttl_seconds=60):
        if self.locks is None:
            return nullcontext(type("_Lease", (), {"acquired": True})())
        return self.locks.hold(name, ttl_seconds=ttl_seconds)

    def start(self):
        if self.running:  # idempotent: never two loops in one process
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="netops-monitor", daemon=True)
        self._thread.start()
        logger.info("Monitoring loop started (tick=%ss)",
                    self._cycle_interval_seconds)
        return True

    def stop(self, timeout=5):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout)

    def tick(self, skip_monitoring=False):
        """One loop iteration; each part is isolated so one failure never stops the rest."""
        if self._stop_event.is_set():
            return
        if not skip_monitoring:
            try:
                with self._hold_lock("scheduled:monitoring:cycle", ttl_seconds=60) as lease:
                    if lease.acquired:
                        self.monitoring.run_cycle(only_due=True, persist_async=True)
            except LockUnavailableError:
                logger.warning("Skipping monitoring cycle: distributed lock unavailable")
            except RuntimeError as error:
                if self._stop_event.is_set() or _INTERPRETER_SHUTDOWN_ERROR in str(error):
                    return
                logger.exception("Monitoring cycle failed")
            except Exception:
                logger.exception("Monitoring cycle failed")
        if self.automation is not None:
            try:
                with self._hold_lock("scheduled:automation:retry_due", ttl_seconds=60) as lease:
                    if lease.acquired:
                        self.automation.retry_due()
            except LockUnavailableError:
                logger.warning("Skipping automation retry pass: distributed lock unavailable")
            except Exception:
                logger.exception("Automation retry pass failed")
        if self.jobs is not None:
            try:
                with self._hold_lock("scheduled:jobs:recover", ttl_seconds=60) as lease:
                    if lease.acquired:
                        self.jobs.process_due_retries_and_stale()
            except LockUnavailableError:
                logger.warning("Skipping background job recovery: distributed lock unavailable")
            except Exception:
                logger.exception("Background job recovery failed")
        self._maybe_scheduled_backups()

    def _maybe_scheduled_backups(self):
        every = self.config.backup_schedule_seconds
        if not every or self.backups is None or self.config.n8n_backup_api_token:
            return
        now = utcnow()
        if self._last_scheduled_backup and (now - self._last_scheduled_backup).total_seconds() < every:
            return
        try:
            with self._hold_lock("scheduled:backups:run", ttl_seconds=600) as lease:
                if not lease.acquired:
                    return
                self._last_scheduled_backup = now
                self.backups.run_scheduled_backups()
        except LockUnavailableError:
            logger.warning("Skipping scheduled backups: distributed lock unavailable")
        except Exception:
            logger.exception("Scheduled backups failed")

    def _loop(self):
        initial_cycle_succeeded = False
        try:
            self.monitoring.refresh(min_age_seconds=0, persist_async=True)
            initial_cycle_succeeded = True
        except Exception:
            logger.exception("Initial monitoring cycle failed")
        self.tick(skip_monitoring=initial_cycle_succeeded)
        while not self._stop_event.is_set():
            self._stop_event.wait(self._cycle_interval_seconds)
            if not self._stop_event.is_set():
                self.tick()
