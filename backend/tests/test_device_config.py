import time

import pytest

from app.models.rbac import ROLE_PERMISSIONS
from app.utils.exceptions import ValidationError


def test_device_configuration_permission_excludes_viewers():
    assert "devices.configure" in ROLE_PERMISSIONS["admin"]
    assert "devices.configure" in ROLE_PERMISSIONS["company_admin"]
    assert "devices.configure" in ROLE_PERMISSIONS["network_operator"]
    assert "devices.configure" not in ROLE_PERMISSIONS["viewer"]


def test_read_only_cli_rejects_shell_commands_before_connect(container, dev):
    def unexpected_connect(**kwargs):
        assert not kwargs
        raise AssertionError("Rejected commands must not open an SSH connection.")

    container.device_config._connect = unexpected_connect
    with pytest.raises(ValidationError):
        container.device_config.execute_read_commands(
            dev("main-rtr")["id"],
            {"commands": ["reboot"], "credentials": {"username": "admin", "password": "pw"}},
            "00000000-0000-4000-8000-000000000001",
            None,
        )


def test_dnsmasq_parser_returns_tagged_pool_and_gateway(container):
    result = container.device_config._parse_dhcp_ranges(
        "dhcp-range=set:netops360_192_168_10_10,192.168.10.10,192.168.10.90,"
        "255.255.255.0,12h\n"
        "dhcp-option=tag:netops360_192_168_10_10,option:router,192.168.10.1\n"
    )
    assert result == [{
        "tag": "netops360_192_168_10_10",
        "start_ip": "192.168.10.10",
        "end_ip": "192.168.10.90",
        "netmask": "255.255.255.0",
        "subnet": "192.168.10.0/24",
        "lease_time": "12h",
        "gateway_ip": "192.168.10.1",
    }]


def test_dhcp_lease_parser_returns_active_lease_fields(container):
    expiry = int(time.time()) + 600
    result = container.device_config._parse_leases(
        f"{expiry} aa:bb:cc:dd:ee:ff 192.168.10.11 PC1 client-1\n"
    )
    assert len(result) == 1
    assert result[0]["mac_address"] == "aa:bb:cc:dd:ee:ff"
    assert result[0]["ip_address"] == "192.168.10.11"
    assert result[0]["hostname"] == "PC1"
    assert result[0]["client_id"] == "client-1"
