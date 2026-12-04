"""Thread-safe, validated SSH operations for managed network devices."""
import base64
import hashlib
import ipaddress
import logging
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from app.services.backup_service import classify_ssh_error
from app.services.device_service import resolve_device
from app.utils.exceptions import AppError, ExternalServiceError, ForbiddenError, NotFoundError, ValidationError
from app.utils.timeutil import now_iso

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 300
MAX_CONFIG_BYTES = 256_000
DESTRUCTIVE_COMMAND_RE = re.compile(
    r"(?:rm\s+-rf\s+/(?:\s|$)|mkfs\b|dd\s+if\s*=|:\s*\(\s*\)\s*\{|"
    r"\bshutdown\b|\breboot\b)",
    re.IGNORECASE,
)
HOSTNAME_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+netops360\.local$")
PORT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
ROUTER_READ_COMMANDS = {
    "show configuration commands",
    "show interfaces",
    "show ip route",
    "show version",
}
LINUX_READ_COMMANDS = {
    "ip addr",
    "ip route",
    "ovs-vsctl show",
    "ovs-vsctl list port",
    "cat /etc/network/interfaces",
    "cat /etc/dnsmasq.conf",
    "uname -a",
}


def _default_connect(**kwargs):
    from netmiko import ConnectHandler

    return ConnectHandler(**kwargs)


def _ipv4(value, field):
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError:
        raise ValidationError(f"{field} must be a valid IP address.") from None
    if address.version != 4:
        raise ValidationError(f"{field} must be an IPv4 address.")
    return address


def _ipv4_network(value, field):
    try:
        network = ipaddress.ip_network(str(value).strip(), strict=False)
    except ValueError:
        raise ValidationError(f"{field} must be a valid IPv4 subnet.") from None
    if network.version != 4:
        raise ValidationError(f"{field} must be a valid IPv4 subnet.")
    return network


class DeviceConfigService:
    def __init__(self, repo, config, audit, connect=None):
        self.repo = repo
        self.config = config
        self.audit = audit
        self._connect = connect or _default_connect
        self._lock = threading.RLock()
        self._device_locks = {}
        self._sessions = {}
        self._lease_cache = None
        self._lease_cache_at = 0

    def _device_lock(self, device_id):
        with self._lock:
            return self._device_locks.setdefault(device_id, threading.RLock())

    @contextmanager
    def _connection(self, device, credentials):
        device_type = str(device.get("device_type") or "").lower()
        if device_type not in ("router", "switch", "server"):
            raise ValidationError("SSH configuration is only available for routers, switches, and servers.")
        if not credentials.get("username") or not credentials.get("password"):
            raise ValidationError("SSH username and password are required.")
        kwargs = {
            "device_type": "vyos" if device_type == "router" else "linux",
            "host": device["ip_address"],
            "port": 22,
            "username": credentials["username"],
            "password": credentials["password"],
            "timeout": self.config.ssh_timeout_seconds,
            "conn_timeout": self.config.ssh_timeout_seconds,
            "auth_timeout": self.config.ssh_timeout_seconds,
        }
        try:
            connection = self._connect(**kwargs)
        except Exception as exc:
            kind, message = classify_ssh_error(exc)
            logger.warning("Device SSH connection failed for %s: %s", device.get("hostname"), kind)
            raise ExternalServiceError(message, details={"reason": kind}) from None
        try:
            yield connection
        except AppError:
            raise
        except Exception as exc:
            kind, message = classify_ssh_error(exc)
            logger.warning("Device SSH operation failed for %s: %s", device.get("hostname"), kind)
            raise ExternalServiceError(message, details={"reason": kind}) from None
        finally:
            try:
                connection.disconnect()
            except Exception:
                logger.warning("Could not close SSH connection for device %s", device.get("id"))

    def saved_credentials(self, device):
        is_switch = str(device.get("device_type", "")).lower() == "switch"
        username = self.config.switch_ssh_username if is_switch else self.config.ssh_username
        password = self.config.switch_ssh_password if is_switch else self.config.ssh_password
        metadata = device.get("metadata") or {}
        if isinstance(metadata, dict):
            username = metadata.get("ssh_username") or username
            password = metadata.get("ssh_password") or password
        if not username or not password:
            raise ValidationError(
                "Saved SSH credentials are not configured for this device.",
                details={"reason": "ssh_not_configured"},
            )
        return {"username": username, "password": password}

    def resolve_credentials(self, device, payload):
        if not isinstance(payload, dict):
            raise ValidationError("Request body must be a JSON object.")
        if payload.get("use_saved_credentials") is True:
            return self.saved_credentials(device)
        credentials = payload.get("credentials", payload)
        if not isinstance(credentials, dict):
            raise ValidationError("credentials must contain a username and password.")
        username = credentials.get("username")
        password = credentials.get("password")
        if not isinstance(username, str) or not username.strip() or len(username) > 128:
            raise ValidationError("username must be a non-empty string of at most 128 characters.")
        if not isinstance(password, str) or not password or len(password) > 512:
            raise ValidationError("password must be a non-empty string of at most 512 characters.")
        return {"username": username.strip(), "password": password}

    def login(self, identifier, payload, user_id):
        device = resolve_device(self.repo, identifier)
        credentials = self.resolve_credentials(device, payload)
        command = "show version" if device["device_type"] == "router" else "uname -a"
        with self._device_lock(device["id"]):
            with self._connection(device, credentials) as connection:
                platform_output = connection.send_command(command)
        self._audit("device_login", device, [command], platform_output)
        token = secrets.token_urlsafe(32)
        expires_at = time.time() + SESSION_TTL_SECONDS
        with self._lock:
            self._purge_sessions()
            self._sessions[token] = {
                "device_id": device["id"],
                "user_id": str(user_id),
                "credentials": credentials,
                "expires_at": expires_at,
            }
        return {
            "verified": True,
            "session_token": token,
            "expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
            "platform": device.get("operating_system") or (
                "VyOS" if device["device_type"] == "router" else "Linux"
            ),
            "device_type": device["device_type"],
            "platform_output": str(platform_output or "")[:1000],
        }

    def _purge_sessions(self):
        now = time.time()
        for token in [key for key, row in self._sessions.items() if row["expires_at"] <= now]:
            self._sessions.pop(token, None)

    def _session_credentials(self, device, token, user_id):
        with self._lock:
            self._purge_sessions()
            session = self._sessions.get(str(token or ""))
            if not session or session["device_id"] != device["id"] or session["user_id"] != str(user_id):
                raise ForbiddenError("Log in to this device again; the device session is missing or expired.")
            return dict(session["credentials"])

    def _snapshot(self, device, content, commands):
        if not isinstance(content, str) or not content.strip():
            raise ExternalServiceError("The device returned an empty configuration snapshot.")
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
        row = self.repo.insert_backup({
            "device_id": device["id"],
            "configuration": content,
            "backup_type": "manual",
            "status": "success",
            "checksum": checksum,
            "created_at": now_iso(),
            "completed_at": now_iso(),
            "metadata": {"source": "device_config_service", "commands": commands},
        })
        return row

    @staticmethod
    def _safe_output(output):
        text = str(output or "")[:4000]
        text = re.sub(
            r"(?im)^(.{0,200}\b(?:password|passwd|secret|private-key|psk|community)\b\s*(?:[:=]\s*|\s+)).*$",
            r"\1[REDACTED]",
            text,
        )
        return text

    def _audit(self, action, device, commands, output):
        self.audit.record(
            action,
            "device_config",
            row={"id": device["id"], "device_id": device["id"]},
            after={
                "device_id": device["id"],
                "commands": [str(command)[:300] for command in commands][:30],
                "output": self._safe_output(output),
            },
        )

    def execute_read_commands(self, identifier, payload, user_id, session_token):
        device = resolve_device(self.repo, identifier)
        credentials = (
            self._session_credentials(device, session_token, user_id)
            if session_token else self.resolve_credentials(device, payload)
        )
        commands = payload.get("commands") if isinstance(payload, dict) else None
        if not isinstance(commands, list) or not 1 <= len(commands) <= 10:
            raise ValidationError("commands must be a list containing between 1 and 10 commands.")
        approved = ROUTER_READ_COMMANDS if device["device_type"] == "router" else LINUX_READ_COMMANDS
        clean_commands = []
        for command in commands:
            if not isinstance(command, str) or len(command) > 200 or "\n" in command or "\r" in command:
                raise ValidationError("Each command must be a single line of at most 200 characters.")
            value = command.strip()
            if DESTRUCTIVE_COMMAND_RE.search(value):
                raise ValidationError("Destructive shell commands are not allowed.")
            if value not in approved:
                raise ValidationError(
                    "Only approved read-only diagnostics are available in the CLI. "
                    "Use the structured DHCP/DNS, ACL, and VLAN controls to make changes."
                )
            clean_commands.append(value)
        if payload.get("save_config") is True:
            raise ValidationError("The CLI accepts read-only diagnostics; configuration changes use structured controls.")
        output = []
        with self._device_lock(device["id"]):
            with self._connection(device, credentials) as connection:
                for command in clean_commands:
                    output.append(f"$ {command}\n{connection.send_command(command) or ''}")
        result = self._safe_output("\n\n".join(output))
        self._audit("cli_read", device, clean_commands, result)
        return {"commands": clean_commands, "output": result, "backup_created": False}

    def _ensure_server(self, device):
        if device["device_type"] != "server" or device["hostname"].casefold() != "main-server":
            raise ValidationError("DHCP and DNS management is restricted to MAIN-SERVER.")

    def _ensure_router(self, device):
        if device["device_type"] != "router" or device["hostname"].casefold() != "main-rtr":
            raise ValidationError("Firewall and VLAN management is restricted to main-rtr.")

    @staticmethod
    def _parse_dhcp_ranges(config_text):
        pools = []
        tagged_gateways = {}
        for line in config_text.splitlines():
            gateway_match = re.match(
                r"^\s*dhcp-option=tag:([A-Za-z0-9_-]+),option:router,([0-9.]+)\s*$", line
            )
            if gateway_match:
                tagged_gateways[gateway_match.group(1)] = gateway_match.group(2)
        for line in config_text.splitlines():
            match = re.match(r"^\s*dhcp-range=(.*)$", line)
            if not match:
                continue
            fields = match.group(1).split(",")
            tag = fields[0][4:] if fields[0].startswith("set:") else None
            values = fields[1:] if tag else fields
            if len(values) < 2:
                continue
            if len(values) == 2:
                netmask = None
                lease_time = None
            elif re.fullmatch(r"[1-9][0-9]{0,4}[smhdw]", values[2]):
                netmask = None
                lease_time = values[2]
            else:
                netmask = values[2]
                lease_time = values[3] if len(values) > 3 else None
            try:
                subnet = str(ipaddress.ip_network(f"{values[0]}/{netmask}", strict=False)) if netmask else None
            except ValueError:
                subnet = None
            pools.append({
                "tag": tag,
                "start_ip": values[0],
                "end_ip": values[1],
                "netmask": netmask,
                "subnet": subnet,
                "lease_time": lease_time,
                "gateway_ip": tagged_gateways.get(tag),
            })
        return pools

    @staticmethod
    def _parse_dns_records(config_text):
        records = []
        for line in config_text.splitlines():
            match = re.match(r"^\s*address=/([^/]+)/([0-9.]+)\s*$", line)
            if match:
                records.append({"hostname": match.group(1), "ip_address": match.group(2)})
        return records

    @staticmethod
    def _parse_leases(lease_text):
        leases = []
        for line in lease_text.splitlines():
            fields = line.split()
            if len(fields) < 4:
                continue
            try:
                expiry = int(fields[0])
                ip_address = str(_ipv4(fields[2], "lease IP address"))
            except (ValueError, ValidationError):
                continue
            if expiry and expiry <= int(time.time()):
                continue
            leases.append({
                "expires_at": (
                    datetime.fromtimestamp(expiry, timezone.utc).isoformat() if expiry else None
                ),
                "mac_address": fields[1],
                "ip_address": ip_address,
                "hostname": fields[3] if fields[3] != "*" else "",
                "client_id": fields[4] if len(fields) > 4 and fields[4] != "*" else "",
            })
        return leases

    def dhcp_dns(self, identifier, operation, payload, user_id, session_token):
        device = resolve_device(self.repo, identifier)
        self._ensure_server(device)
        credentials = self._session_credentials(device, session_token, user_id)
        with self._device_lock(device["id"]):
            with self._connection(device, credentials) as connection:
                config_text = connection.send_command("cat /etc/dnsmasq.conf") or ""
                if operation == "get":
                    lease_text = connection.send_command("cat /var/lib/misc/dnsmasq.leases") or ""
                    return {
                        "pools": self._parse_dhcp_ranges(config_text),
                        "dns_records": self._parse_dns_records(config_text),
                        "leases": self._parse_leases(lease_text),
                    }
                if operation != "post":
                    raise ValidationError("Unsupported DHCP/DNS operation.")
                if len(config_text.encode("utf-8")) > MAX_CONFIG_BYTES:
                    raise ValidationError("The dnsmasq configuration exceeds the supported size.")
                updated_config = self._update_dnsmasq_config(config_text, payload)
                backup = self._snapshot(device, config_text, ["cat /etc/dnsmasq.conf"])
                self._write_dnsmasq_config(connection, updated_config)
                output = "dnsmasq configuration validated and restarted."
        change = [
            f"{payload['resource']}:{payload['operation']}",
            "write validated /etc/dnsmasq.conf",
            "dnsmasq --test",
            "systemctl restart dnsmasq",
        ]
        if payload["resource"] == "pool":
            change.extend(
                f"{key}={payload[key]}" for key in
                ("start_ip", "end_ip", "netmask", "gateway_ip", "lease_time") if payload.get(key)
            )
        else:
            change.extend(f"{key}={payload[key]}" for key in ("hostname", "ip_address") if payload.get(key))
        self._audit("dhcp_dns_update", device, change, output)
        return {"updated": True, "backup": {"id": backup.get("id"), "created_at": backup.get("created_at")}}

    def _update_dnsmasq_config(self, config_text, payload):
        if not isinstance(payload, dict):
            raise ValidationError("Request body must be a JSON object.")
        resource = payload.get("resource")
        operation = payload.get("operation")
        if resource not in ("pool", "dns") or operation not in ("add", "update", "delete"):
            raise ValidationError("resource must be pool or dns and operation must be add, update, or delete.")
        lines = config_text.splitlines()
        additions = []
        if resource == "pool":
            start = str(_ipv4(payload.get("start_ip"), "start_ip"))
            match_start = str(_ipv4(payload.get("original_start_ip", start), "original_start_ip"))
            matches = []
            retained = []
            for line in lines:
                if line.startswith("dhcp-range=") and match_start in line.split("=")[1].split(","):
                    matches.append(line)
                else:
                    retained.append(line)
            if operation in ("update", "delete") and not matches:
                raise NotFoundError("The DHCP pool was not found.")
            lines = retained
            old_tags = {
                line.split("=", 1)[1].split(",", 1)[0][4:]
                for line in matches
                if line.split("=", 1)[1].split(",", 1)[0].startswith("set:")
            }
            tag = f"netops360_{start.replace('.', '_')}"
            lines = [
                line for line in lines
                if not any(
                    line.startswith(f"dhcp-option=tag:{old_tag},option:router,")
                    for old_tag in old_tags | {tag}
                )
            ]
            if operation != "delete":
                end = str(_ipv4(payload.get("end_ip"), "end_ip"))
                netmask = str(_ipv4(payload.get("netmask"), "netmask"))
                network = _ipv4_network(f"{start}/{netmask}", "netmask")
                end_address = _ipv4(end, "end_ip")
                start_address = ipaddress.ip_address(start)
                if end_address not in network or end_address < start_address:
                    raise ValidationError("start_ip and end_ip must be inside the same subnet.")
                if (start_address in (network.network_address, network.broadcast_address)
                        or end_address in (network.network_address, network.broadcast_address)):
                    raise ValidationError("DHCP pool bounds must be usable host addresses.")
                lease_time = payload.get("lease_time")
                if not isinstance(lease_time, str) or not re.fullmatch(r"[1-9][0-9]{0,4}[smhdw]", lease_time):
                    raise ValidationError("lease_time must be a positive dnsmasq duration such as 12h.")
                gateway = str(_ipv4(payload.get("gateway_ip"), "gateway_ip"))
                gateway_address = ipaddress.ip_address(gateway)
                if (gateway_address not in network
                        or gateway_address in (network.network_address, network.broadcast_address)
                        or start_address <= gateway_address <= end_address):
                    raise ValidationError("gateway_ip must belong to the DHCP pool subnet.")
                additions.extend([
                    f"dhcp-range=set:{tag},{start},{end},{netmask},{lease_time}",
                    f"dhcp-option=tag:{tag},option:router,{gateway}",
                ])
        else:
            hostname = payload.get("hostname")
            if not isinstance(hostname, str):
                raise ValidationError("hostname must be a valid netops360.local name.")
            hostname = hostname.strip().lower().rstrip(".")
            fqdn = hostname if hostname.endswith(".netops360.local") else f"{hostname}.netops360.local"
            if not HOSTNAME_RE.fullmatch(fqdn):
                raise ValidationError("hostname must be a valid *.netops360.local name.")
            target = f"address=/{fqdn}/"
            matches = [line for line in lines if line.startswith(target)]
            if operation in ("update", "delete") and not matches:
                raise NotFoundError("The DNS A-record was not found.")
            lines = [line for line in lines if not line.startswith(target)]
            if operation != "delete":
                address = str(_ipv4(payload.get("ip_address"), "ip_address"))
                additions.append(f"{target}{address}")
        result = "\n".join([*lines, *additions]).rstrip() + "\n"
        if len(result.encode("utf-8")) > MAX_CONFIG_BYTES:
            raise ValidationError("The updated dnsmasq configuration exceeds the supported size.")
        return result

    @staticmethod
    def _write_dnsmasq_config(connection, config_text):
        encoded = base64.b64encode(config_text.encode("utf-8")).decode("ascii")
        command = (
            f"printf '%s' '{encoded}' | base64 -d | sudo -n tee /run/netops360-dnsmasq.conf >/dev/null"
            " && sudo -n /usr/sbin/dnsmasq --test --conf-file=/run/netops360-dnsmasq.conf"
            " && sudo -n install -o root -g root -m 644 /run/netops360-dnsmasq.conf /etc/dnsmasq.conf"
            " && sudo -n systemctl restart dnsmasq"
        )
        result = connection.send_command(command, read_timeout=30)
        if DeviceConfigService._command_failed(result):
            raise ExternalServiceError("dnsmasq rejected the updated configuration.")

    @staticmethod
    def _command_failed(output):
        return bool(re.search(
            r"(?im)^\s*.*(?:\bfailed\b|\berror\b|permission denied|password is required|no row\b|not found).*$",
            str(output or ""),
        ))

    def acls(self, identifier, operation, payload, user_id, session_token):
        device = resolve_device(self.repo, identifier)
        self._ensure_router(device)
        credentials = self._session_credentials(device, session_token, user_id)
        with self._device_lock(device["id"]):
            with self._connection(device, credentials) as connection:
                if operation == "get":
                    text = connection.send_command('show configuration commands | match "firewall|vif"') or ""
                    return self._parse_vyos_config(text)
                if operation != "post":
                    raise ValidationError("Unsupported ACL operation.")
                commands = self._vyos_mutation_commands(payload)
                before = connection.send_command("show configuration commands") or ""
                backup = self._snapshot(device, before, ["show configuration commands"])
                output = connection.send_config_set([*commands, "commit", "save"])
                if self._command_failed(output) or re.search(
                    r"(?im)^\s*(?:invalid\b|configuration path:|commit failed\b|failed to commit\b)",
                    str(output or ""),
                ):
                    raise ExternalServiceError("VyOS rejected the firewall or VLAN configuration.")
        self._audit("router_acl_vlan_update", device, [*commands, "commit", "save"], output)
        return {"updated": True, "commands": commands, "output": self._safe_output(output),
                "backup": {"id": backup.get("id"), "created_at": backup.get("created_at")}}

    @staticmethod
    def _parse_vyos_config(text):
        rules = {}
        vlans = {}
        rule_re = re.compile(
            r"^\s*set firewall ipv4 (forward|input) filter ([A-Za-z0-9_-]+) rule (\d+) (.+?)\s*$"
        )
        vlan_re = re.compile(
            r"^\s*set interfaces ethernet (eth\d+) vif (\d+) address ['\"]?([^'\"]+)['\"]?\s*$"
        )
        for line in text.splitlines():
            match = rule_re.match(line)
            if match:
                chain, filter_name, number, field_value = match.groups()
                key = (chain, filter_name, number)
                row = rules.setdefault(key, {
                    "chain": chain, "filter_name": filter_name, "rule_number": int(number),
                    "action": None, "source_address": None, "destination_address": None,
                    "protocol": None, "destination_port": None,
                })
                if field_value.startswith("destination port "):
                    row["destination_port"] = field_value.removeprefix("destination port ").strip().strip("'\"")
                elif field_value.startswith("source address "):
                    row["source_address"] = field_value.removeprefix("source address ").strip().strip("'\"")
                elif field_value.startswith("destination address "):
                    row["destination_address"] = field_value.removeprefix("destination address ").strip().strip("'\"")
                elif field_value.startswith("action ") or field_value.startswith("protocol "):
                    field, _, value = field_value.partition(" ")
                    column = {
                        "source": "source_address",
                        "destination": "destination_address",
                    }.get(field, field)
                    row[column] = value.strip().strip("'\"")
            vlan_match = vlan_re.match(line)
            if vlan_match:
                interface, vlan_id, address = vlan_match.groups()
                vlans[f"{interface}.{vlan_id}"] = {
                    "interface": interface, "vlan_id": int(vlan_id), "address": address,
                }
        return {"rules": list(rules.values()), "vlans": list(vlans.values())}

    @staticmethod
    def _vyos_mutation_commands(payload):
        if not isinstance(payload, dict):
            raise ValidationError("Request body must be a JSON object.")
        operation = payload.get("operation")
        resource = payload.get("resource", "rule")
        if operation not in ("add", "update", "delete"):
            raise ValidationError("operation must be add, update, or delete.")
        if resource == "vlan":
            interface = payload.get("interface", "eth1")
            vlan_id = payload.get("vlan_id")
            if not isinstance(interface, str) or not re.fullmatch(r"eth[0-5]", interface):
                raise ValidationError("interface must be an ethernet interface from eth0 to eth5.")
            if isinstance(vlan_id, bool) or not isinstance(vlan_id, int) or not 1 <= vlan_id <= 4094:
                raise ValidationError("vlan_id must be between 1 and 4094.")
            base = f"interfaces ethernet {interface} vif {vlan_id}"
            if operation == "delete":
                return [f"delete {base}"]
            address = payload.get("address")
            try:
                parsed_address = ipaddress.ip_interface(str(address))
            except ValueError:
                raise ValidationError("address must be an IPv4 interface address with a prefix.") from None
            if parsed_address.version != 4:
                raise ValidationError("address must be an IPv4 interface address.")
            command = f"set {base} address '{parsed_address}'"
            return [f"delete {base}", command] if operation == "update" else [command]
        if resource != "rule":
            raise ValidationError("resource must be rule or vlan.")
        chain = payload.get("chain")
        if chain not in ("forward", "input"):
            raise ValidationError("chain must be forward or input.")
        rule_number = payload.get("rule_number")
        if isinstance(rule_number, bool) or not isinstance(rule_number, int) or not 1 <= rule_number <= 999999:
            raise ValidationError("rule_number must be an integer between 1 and 999999.")
        filter_name = payload.get("filter_name", "NETOPS360")
        if not isinstance(filter_name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", filter_name):
            raise ValidationError("filter_name contains unsupported characters.")
        base = f"firewall ipv4 {chain} filter {filter_name} rule {rule_number}"
        if operation == "delete":
            return [f"delete {base}"]
        action = payload.get("action")
        if action not in ("accept", "drop"):
            raise ValidationError("action must be accept or drop.")
        commands = [f"delete {base}", f"set {base} action {action}"] if operation == "update" else [f"set {base} action {action}"]
        for key, field in (
            ("source_address", "source address"),
            ("destination_address", "destination address"),
        ):
            value = payload.get(key)
            if value:
                commands.append(f"set {base} {field} '{_ipv4_network(value, key)}'")
        protocol = payload.get("protocol")
        if protocol:
            if protocol not in ("tcp", "udp", "icmp", "all"):
                raise ValidationError("protocol must be tcp, udp, icmp, or all.")
            commands.append(f"set {base} protocol {protocol}")
        port = payload.get("destination_port")
        if port not in (None, ""):
            try:
                number = int(port)
            except (TypeError, ValueError):
                raise ValidationError("destination_port must be between 1 and 65535.") from None
            if not 1 <= number <= 65535:
                raise ValidationError("destination_port must be between 1 and 65535.")
            commands.append(f"set {base} destination port '{number}'")
        return commands

    def switch_vlans(self, identifier, operation, payload, user_id, session_token):
        device = resolve_device(self.repo, identifier)
        if device["device_type"] != "switch":
            raise ValidationError("VLAN port management is only available for switches.")
        credentials = self._session_credentials(device, session_token, user_id)
        with self._device_lock(device["id"]):
            with self._connection(device, credentials) as connection:
                if operation == "get":
                    overview = connection.send_command("ovs-vsctl show") or ""
                    port_text = connection.send_command("ovs-vsctl list port") or ""
                    return {"bridges": overview, "ports": self._parse_ovs_ports(port_text)}
                if operation != "post":
                    raise ValidationError("Unsupported switch VLAN operation.")
                commands = self._ovs_mutation_commands(payload)
                ports = self._parse_ovs_ports(connection.send_command("ovs-vsctl list port") or "")
                if not any(item["name"] == payload["port"] for item in ports):
                    raise NotFoundError("The Open vSwitch port was not found.")
                before = connection.send_command("ovs-vsctl show") or ""
                interfaces = connection.send_command("cat /etc/network/interfaces") or ""
                backup = self._snapshot(
                    device,
                    f"$ ovs-vsctl show\n{before}\n\n$ cat /etc/network/interfaces\n{interfaces}",
                    ["ovs-vsctl show", "cat /etc/network/interfaces"],
                )
                output = connection.send_command(commands[0], read_timeout=20)
                if self._command_failed(output):
                    raise ExternalServiceError("Open vSwitch rejected the VLAN assignment.")
                updated_interfaces = self._update_ovs_interfaces(interfaces, commands[0])
                self._write_remote_interfaces(connection, updated_interfaces)
                output = f"{output}\n{updated_interfaces}"
        self._audit(
            "switch_vlan_update",
            device,
            [*commands, "persist VLAN state in /etc/network/interfaces"],
            output,
        )
        return {"updated": True, "commands": commands, "output": self._safe_output(output),
                "backup": {"id": backup.get("id"), "created_at": backup.get("created_at")}}

    @staticmethod
    def _parse_ovs_ports(text):
        ports = []
        for block in re.split(r"\n\s*\n", text.strip()):
            name_match = re.search(r"(?m)^\s*name\s*:\s*['\"]?([^'\"\n]+)", block)
            if not name_match:
                continue
            tag_match = re.search(r"(?m)^\s*tag\s*:\s*(\[[^\]]*\]|\d+)", block)
            trunks_match = re.search(r"(?m)^\s*trunks\s*:\s*(\[[^\]]*\])", block)
            tag_text = tag_match.group(1).strip() if tag_match else "[]"
            trunk_text = trunks_match.group(1).strip("[] ") if trunks_match else ""
            ports.append({
                "name": name_match.group(1).strip(),
                "tag": int(tag_text) if tag_text.isdigit() else None,
                "trunks": [int(item.strip()) for item in trunk_text.split(",") if item.strip().isdigit()],
            })
        return ports

    @staticmethod
    def _ovs_mutation_commands(payload):
        if not isinstance(payload, dict) or payload.get("operation") not in ("set", "update"):
            raise ValidationError("operation must be set or update.")
        port = payload.get("port")
        if not isinstance(port, str) or not PORT_NAME_RE.fullmatch(port):
            raise ValidationError("port contains unsupported characters.")
        if "tag" in payload:
            tag = payload["tag"]
            if isinstance(tag, bool) or not isinstance(tag, int) or not 1 <= tag <= 4094:
                raise ValidationError("tag must be a VLAN ID between 1 and 4094.")
            return [f"ovs-vsctl set port {port} tag={tag} trunks=[]"]
        trunks = payload.get("trunks")
        if not isinstance(trunks, list) or not trunks or len(trunks) > 64:
            raise ValidationError("trunks must contain between 1 and 64 VLAN IDs.")
        if any(isinstance(vlan, bool) or not isinstance(vlan, int) or not 1 <= vlan <= 4094 for vlan in trunks):
            raise ValidationError("Each trunk VLAN must be between 1 and 4094.")
        return [
            f"ovs-vsctl set port {port} trunks={','.join(str(vlan) for vlan in sorted(set(trunks)))} tag=[]"
        ]

    @staticmethod
    def _update_ovs_interfaces(content, command):
        begin = "# BEGIN NETOPS360 OVS PORT VLAN STATE"
        end = "# END NETOPS360 OVS PORT VLAN STATE"
        matcher = re.compile(
            rf"(?ms)^{re.escape(begin)}\n.*?^{re.escape(end)}(?:\n|$)"
        )
        previous = matcher.search(content)
        assignments = {}
        if previous:
            for existing in re.findall(r"(?m)^\s*up (ovs-vsctl set port [A-Za-z0-9_.-]+ .+)$", previous.group()):
                port_match = re.match(r"ovs-vsctl set port ([A-Za-z0-9_.-]+) ", existing)
                if port_match:
                    assignments[port_match.group(1)] = existing
            content = matcher.sub("", content).rstrip()
        port_match = re.match(r"ovs-vsctl set port ([A-Za-z0-9_.-]+) ", command)
        if not port_match:
            raise ValidationError("The switch port command is invalid.")
        assignments[port_match.group(1)] = command
        lines = [
            begin,
            "auto netops360-ovs-port-vlans",
            "iface netops360-ovs-port-vlans inet manual",
            *(f"    up {assignments[name]}" for name in sorted(assignments)),
            end,
        ]
        return f"{content}\n\n" + "\n".join(lines) + "\n"

    @staticmethod
    def _write_remote_interfaces(connection, content):
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        command = (
            f"printf '%s' '{encoded}' | base64 -d | sudo -n tee /run/netops360-interfaces >/dev/null"
            " && sudo -n install -o root -g root -m 644 /run/netops360-interfaces /etc/network/interfaces"
        )
        result = connection.send_command(command, read_timeout=30)
        if DeviceConfigService._command_failed(result):
            raise ExternalServiceError("The switch VLAN assignment could not be persisted.")

    def enrich_pc_devices(self, devices):
        pcs = [
            row for row in devices
            if str(row.get("device_type", "")).lower() in ("host", "pc", "workstation")
        ]
        if not pcs:
            return devices
        if self.config.testing:
            return self._enrich_pc_static(pcs, devices, [])
        now = time.time()
        with self._lock:
            should_refresh = now - self._lease_cache_at >= 15
            cached = self._lease_cache
        if should_refresh:
            try:
                servers = [row for row in self.repo.list_devices()
                           if row.get("hostname", "").casefold() == "main-server"
                           and row.get("device_type") == "server"]
                if servers:
                    credentials = self.saved_credentials(servers[0])
                    with self._device_lock(servers[0]["id"]):
                        with self._connection(servers[0], credentials) as connection:
                            lease_text = connection.send_command("cat /var/lib/misc/dnsmasq.leases") or ""
                    cached = self._parse_leases(lease_text)
                else:
                    cached = []
                with self._lock:
                    self._lease_cache = cached
                    self._lease_cache_at = now
            except Exception as exc:
                logger.warning("Could not enrich PC inventory with DHCP leases (%s)", type(exc).__name__)
                with self._lock:
                    self._lease_cache_at = now
                    cached = self._lease_cache or []
        leases_by_host = {
            str(lease.get("hostname", "")).casefold(): lease for lease in (cached or [])
            if lease.get("hostname")
        }
        leases_by_ip = {lease["ip_address"]: lease for lease in (cached or [])}
        return self._enrich_pc_static(pcs, devices, cached or [], leases_by_host, leases_by_ip)

    @staticmethod
    def _enrich_pc_static(pcs, devices, leases, leases_by_host=None, leases_by_ip=None):
        if leases_by_host is None:
            leases_by_host = {
                str(lease.get("hostname", "")).casefold(): lease for lease in leases
                if lease.get("hostname")
            }
        if leases_by_ip is None:
            leases_by_ip = {lease["ip_address"]: lease for lease in leases}
        for device in pcs:
            lease = leases_by_host.get(str(device.get("hostname", "")).casefold())
            if not lease:
                lease = leases_by_ip.get(str(device.get("ip_address", "")))
            address = lease["ip_address"] if lease else device.get("ip_address")
            try:
                network = ipaddress.ip_interface(f"{address}/24").network
                subnet = str(network)
                gateway = str(network.network_address + 1)
            except (ValueError, TypeError):
                subnet, gateway = None, None
            third_octet = address.split(".")[2] if isinstance(address, str) and address.count(".") == 3 else ""
            device.update({
                "ip_address": address,
                "subnet": subnet,
                "vlan": f"VLAN {third_octet}" if third_octet.isdigit() else None,
                "gateway": gateway,
                "address_assignment": "DHCP" if lease else "Static",
                "dhcp_lease": lease,
            })
        return devices
