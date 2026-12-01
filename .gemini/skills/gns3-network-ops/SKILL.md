---
name: gns3-network-ops
description: Provides exact topology, IP addressing, VyOS CLI, Alpine Open vSwitch, and ICMP/TCP/SNMP telemetry context for the NetOps360 GNS3 lab.
---
# NetOps360 GNS3 Lab Context
- Host bridge `mgmt0` (`192.168.100.1/24`) + `tap0` (`gns3/start_mgmt_bridge.sh`), routing `192.168.10.0/24` via `192.168.100.10`.
- Devices: `MANAGEMENT-SW` (`192.168.100.2`), `main-rtr` (`192.168.100.10` / `192.168.10.1`, VyOS), `SW1` (`192.168.10.2`), `SW2` (`192.168.10.3`), `MAIN-SERVER` (`192.168.10.100`), `PC1`–`PC4` (`192.168.10.11`–`.14`).
- Protocols: `ICMP` ping, `TCP` port `22`, `SNMPv2c` (`community: netops360`, OIDs `1.3.6.1.2.1.1.3.0` & `1.3.6.1.2.1.1.5.0`).
