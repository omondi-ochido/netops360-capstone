"""Abstract base class for multi-vendor network device drivers."""

from abc import ABC, abstractmethod


class DeviceDriver(ABC):
    """Interface for vendor-specific device operations.

    Concrete drivers implement backup collection and configuration push
    for a specific network operating system.
    """

    vendor = None
    device_types = ()
    netmiko_device_type = None

    @abstractmethod
    def collect_config(self, connection):
        """Return the full running configuration as a string."""
        raise NotImplementedError

    @abstractmethod
    def collect_interfaces(self, connection):
        """Return interface/state snapshot as a string, or None."""
        raise NotImplementedError

    @abstractmethod
    def push_config(self, connection, configuration):
        """Push configuration text to the device. Returns None."""
        raise NotImplementedError

    @abstractmethod
    def has_configuration(self, config_text):
        """Return True if the collected config text is non-empty and usable."""
        raise NotImplementedError

    def connect_kwargs(self, host, username, password, timeout):
        """Return Netmiko ConnectHandler kwargs for this driver."""
        return {
            "device_type": self.netmiko_device_type,
            "host": host,
            "username": username,
            "password": password,
            "timeout": timeout,
            "conn_timeout": timeout,
            "auth_timeout": timeout,
        }


class BaseDriver(DeviceDriver):
    """Shared helper methods for all drivers."""

    def has_configuration(self, config_text):
        return isinstance(config_text, str) and bool(config_text.strip())


class VyOSDriver(BaseDriver):
    """VyOS / Vyatta router driver."""

    vendor = "vyos"
    device_types = ("router",)
    netmiko_device_type = "vyos"

    CONFIG_COMMAND = "show configuration commands"
    INTERFACES_COMMAND = "show interfaces"

    def collect_config(self, connection):
        return connection.send_command(self.CONFIG_COMMAND)

    def collect_interfaces(self, connection):
        return connection.send_command(self.INTERFACES_COMMAND)

    def push_config(self, connection, configuration):
        lines = [line for line in configuration.splitlines() if line.strip()]
        if lines:
            connection.send_config_set(lines)


class CiscoIOSXEDriver(BaseDriver):
    """Cisco IOS / IOS-XE driver."""

    vendor = "cisco_ios"
    device_types = ("router", "switch", "firewall")
    netmiko_device_type = "cisco_ios"

    CONFIG_COMMAND = "show running-config"
    INTERFACES_COMMAND = "show ip interface brief"

    def collect_config(self, connection):
        return connection.send_command(self.CONFIG_COMMAND)

    def collect_interfaces(self, connection):
        return connection.send_command(self.INTERFACES_COMMAND)

    def push_config(self, connection, configuration):
        lines = [line for line in configuration.splitlines() if line.strip()]
        if lines:
            connection.send_config_set(lines)


class MikroTikDriver(BaseDriver):
    """MikroTik RouterOS driver."""

    vendor = "mikrotik"
    device_types = ("router", "switch", "firewall", "access_point")
    netmiko_device_type = "mikrotik_routeros"

    CONFIG_COMMAND = "/export"
    INTERFACES_COMMAND = "/interface print"

    def collect_config(self, connection):
        return connection.send_command(self.CONFIG_COMMAND)

    def collect_interfaces(self, connection):
        return connection.send_command(self.INTERFACES_COMMAND)

    def push_config(self, connection, configuration):
        lines = [line for line in configuration.splitlines() if line.strip()]
        if lines:
            connection.send_config_set(lines)


class JuniperDriver(BaseDriver):
    """Juniper JunOS driver."""

    vendor = "juniper"
    device_types = ("router", "switch", "firewall")
    netmiko_device_type = "juniper_junos"

    CONFIG_COMMAND = "show configuration"
    INTERFACES_COMMAND = "show interfaces terse"

    def collect_config(self, connection):
        return connection.send_command(self.CONFIG_COMMAND)

    def collect_interfaces(self, connection):
        return connection.send_command(self.INTERFACES_COMMAND)

    def push_config(self, connection, configuration):
        lines = [line for line in configuration.splitlines() if line.strip()]
        if lines:
            connection.load_config(set_mode=False, set=lines)
            connection.commit_config()


class LinuxDriver(BaseDriver):
    """Generic Linux host driver."""

    vendor = "linux"
    device_types = ("server", "host", "other")
    netmiko_device_type = "linux"

    SWITCH_COMMANDS = (
        ("=== INTERFACE & BRIDGE CONFIG ===", "cat /etc/network/interfaces"),
        ("=== ACTIVE PORTS ===", "brctl show 2>/dev/null || ovs-vsctl show 2>/dev/null"),
        ("=== IP ADDRESSES ===", "ip addr"),
        ("=== ROUTING TABLE ===", "ip route"),
    )

    def collect_config(self, connection):
        section_outputs = [
            (header, command, connection.send_command(command))
            for header, command in self.SWITCH_COMMANDS
        ]
        return "\n\n".join(
            f"{header}\n{output if isinstance(output, str) else ''}"
            for header, _, output in section_outputs
        )

    def collect_interfaces(self, connection):
        return connection.send_command("ip addr")

    def has_configuration(self, config_text):
        if not isinstance(config_text, str) or not config_text.strip():
            return False
        # Only interfaces file and bridge/OVS output constitute a real config;
        # ip addr and ip route are runtime diagnostics.
        for marker in ("=== INTERFACE & BRIDGE CONFIG ===", "=== ACTIVE PORTS ==="):
            idx = config_text.find(marker)
            if idx != -1:
                section = config_text[idx + len(marker):]
                for next_marker in ("=== INTERFACE & BRIDGE CONFIG ===",
                                    "=== ACTIVE PORTS ===", "=== IP ADDRESSES ===",
                                    "=== ROUTING TABLE ==="):
                    next_idx = section.find(next_marker)
                    if next_idx != -1:
                        section = section[:next_idx]
                        break
                if section.strip():
                    return True
        return False

    def push_config(self, connection, configuration):
        # Linux: apply config line by line via send_command.
        lines = [line for line in configuration.splitlines() if line.strip()]
        for line in lines:
            connection.send_command(line)


DRIVERS = {
    VyOSDriver.vendor: VyOSDriver,
    CiscoIOSXEDriver.vendor: CiscoIOSXEDriver,
    MikroTikDriver.vendor: MikroTikDriver,
    JuniperDriver.vendor: JuniperDriver,
    LinuxDriver.vendor: LinuxDriver,
}


def driver_for_device(device):
    """Select the best driver for a device row.

    Falls back to a default driver based on device_type when no explicit
    vendor is configured in monitoring_config.
    """
    mcfg = device.get("monitoring_config") if isinstance(device.get("monitoring_config"), dict) else {}
    vendor = str(mcfg.get("vendor") or "").strip().lower()
    if vendor and vendor in DRIVERS:
        return DRIVERS[vendor]()

    device_type = str(device.get("device_type", "")).lower()
    if device_type == "router":
        return VyOSDriver()
    if device_type == "switch":
        return LinuxDriver()
    if device_type in ("server", "host", "other"):
        return LinuxDriver()
    if device_type == "firewall":
        return CiscoIOSXEDriver()
    if device_type == "access_point":
        return MikroTikDriver()
    return VyOSDriver()


def driver_for_vendor(vendor):
    """Return a driver instance by vendor name."""
    if vendor not in DRIVERS:
        raise ValueError(f"Unknown device vendor: {vendor}")
    return DRIVERS[vendor]()
