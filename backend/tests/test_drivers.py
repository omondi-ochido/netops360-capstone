"""Tests for the multi-vendor device driver layer."""
import pytest

from app.drivers import (
    CiscoIOSXEDriver, driver_for_device, driver_for_vendor,
    JuniperDriver, LinuxDriver, MikroTikDriver, VyOSDriver,
)


class FakeConnection:
    def __init__(self, outputs=None):
        self.outputs = outputs or {}
        self.config_set_calls = []
        self.load_config_calls = []
        self.commit_calls = 0
        self.disconnected = False
        self.commands = []

    def send_command(self, command):
        self.commands.append(command)
        return self.outputs.get(command, "")

    def send_config_set(self, commands):
        self.config_set_calls.append(list(commands))
        return ""

    def load_config(self, set_mode=False, set=None):
        self.load_config_calls.append((set_mode, list(set or [])))
        return ""

    def commit_config(self):
        self.commit_calls += 1
        return ""

    def disconnect(self):
        self.disconnected = True


def test_vyos_driver_collect_config_and_interfaces():
    driver = VyOSDriver()
    assert driver.vendor == "vyos"
    assert driver.netmiko_device_type == "vyos"
    assert "router" in driver.device_types

    conn = FakeConnection({
        "show configuration commands": "set system host-name 'r1'\n",
        "show interfaces": "eth0: UP\n",
    })
    config = driver.collect_config(conn)
    interfaces = driver.collect_interfaces(conn)
    assert config == "set system host-name 'r1'\n"
    assert interfaces == "eth0: UP\n"
    assert driver.has_configuration(config) is True
    assert driver.has_configuration("   \n") is False


def test_vyos_driver_push_config_uses_send_config_set():
    driver = VyOSDriver()
    conn = FakeConnection()
    driver.push_config(conn, "set system host-name 'r1'\nset interfaces ethernet eth0 address '1.1.1.1/24'\n")
    assert len(conn.config_set_calls) == 1
    assert "set system host-name 'r1'" in conn.config_set_calls[0]


def test_cisco_ios_driver():
    driver = CiscoIOSXEDriver()
    assert driver.vendor == "cisco_ios"
    assert driver.netmiko_device_type == "cisco_ios"
    assert "switch" in driver.device_types
    assert "firewall" in driver.device_types

    conn = FakeConnection({
        "show running-config": "hostname r1\ninterface Eth0\n",
        "show ip interface brief": "Eth0 up\n",
    })
    assert driver.collect_config(conn) == "hostname r1\ninterface Eth0\n"
    assert driver.collect_interfaces(conn) == "Eth0 up\n"
    assert driver.has_configuration("hostname r1\n") is True


def test_cisco_ios_driver_push_config():
    driver = CiscoIOSXEDriver()
    conn = FakeConnection()
    driver.push_config(conn, "hostname r1\ninterface Eth0\n ip address 1.1.1.1 255.255.255.0\n")
    assert len(conn.config_set_calls) == 1


def test_mikrotik_driver():
    driver = MikroTikDriver()
    assert driver.vendor == "mikrotik"
    assert driver.netmiko_device_type == "mikrotik_routeros"
    assert "access_point" in driver.device_types

    conn = FakeConnection({
        "/export": "interface ethernet\n",
        "/interface print": "0  ether1\n",
    })
    assert driver.collect_config(conn) == "interface ethernet\n"


def test_juniper_driver():
    driver = JuniperDriver()
    assert driver.vendor == "juniper"
    assert driver.netmiko_device_type == "juniper_junos"

    conn = FakeConnection({
        "show configuration": "system { host-name r1; }\n",
        "show interfaces terse": "ge-0/0/0  up\n",
    })
    assert driver.collect_config(conn) == "system { host-name r1; }\n"

    conn2 = FakeConnection()
    driver.push_config(conn2, "system { host-name r1; }\n")
    assert conn2.load_config_calls == [(False, ["system { host-name r1; }"])]
    assert conn2.commit_calls == 1


def test_linux_driver_collects_sections():
    driver = LinuxDriver()
    assert driver.vendor == "linux"
    assert driver.netmiko_device_type == "linux"
    assert "server" in driver.device_types
    assert "host" in driver.device_types

    outputs = {
        "cat /etc/network/interfaces": "auto eth0\niface eth0 inet static\n",
        "brctl show 2>/dev/null || ovs-vsctl show 2>/dev/null": "bridge name\nbr0\n",
        "ip addr": "1: lo\n2: eth0\n",
        "ip route": "default via 1.1.1.1\n",
    }
    conn = FakeConnection(outputs)
    config = driver.collect_config(conn)
    assert "auto eth0" in config
    iface = driver.collect_interfaces(conn)
    assert iface == "1: lo\n2: eth0\n"
    assert driver.has_configuration(config) is True


def test_linux_driver_has_configuration_requires_config_section():
    driver = LinuxDriver()
    # Only runtime diagnostics -> no real config
    outputs = {
        "cat /etc/network/interfaces": "",
        "brctl show 2>/dev/null || ovs-vsctl show 2>/dev/null": "",
        "ip addr": "eth0: inet 1.1.1.1/24\n",
        "ip route": "default via 1.1.1.1\n",
    }
    conn = FakeConnection(outputs)
    config = driver.collect_config(conn)
    assert driver.has_configuration(config) is False


def test_driver_for_vendor():
    assert isinstance(driver_for_vendor("vyos"), VyOSDriver)
    assert isinstance(driver_for_vendor("cisco_ios"), CiscoIOSXEDriver)
    assert isinstance(driver_for_vendor("mikrotik"), MikroTikDriver)
    assert isinstance(driver_for_vendor("juniper"), JuniperDriver)
    assert isinstance(driver_for_vendor("linux"), LinuxDriver)
    with pytest.raises(ValueError):
        driver_for_vendor("unknown_vendor")


def test_driver_for_device_router_defaults_to_vyos():
    device = {"device_type": "router", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, VyOSDriver)


def test_driver_for_device_switch_defaults_to_linux():
    device = {"device_type": "switch", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, LinuxDriver)


def test_driver_for_device_server_defaults_to_linux():
    device = {"device_type": "server", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, LinuxDriver)


def test_driver_for_device_firewall_defaults_to_cisco():
    device = {"device_type": "firewall", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, CiscoIOSXEDriver)


def test_driver_for_device_access_point_defaults_to_mikrotik():
    device = {"device_type": "access_point", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, MikroTikDriver)


def test_driver_for_device_uses_configured_vendor():
    device = {"device_type": "router", "monitoring_config": {"vendor": "juniper"}}
    driver = driver_for_device(device)
    assert isinstance(driver, JuniperDriver)


def test_driver_for_device_unknown_type_defaults_to_linux():
    device = {"device_type": "other", "monitoring_config": {}}
    driver = driver_for_device(device)
    assert isinstance(driver, LinuxDriver)
