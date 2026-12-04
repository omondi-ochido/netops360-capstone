import React, { useCallback, useEffect, useState } from "react";
import {
  fetchDeviceAcls,
  fetchDeviceDhcpDns,
  fetchDeviceVlans,
  loginDevice,
  runDeviceCommands,
  updateDeviceAcls,
  updateDeviceDhcpDns,
  updateDeviceVlans,
} from "../services/deviceService";
import { useAuth } from "../context/AuthContext";

const EMPTY_POOL = {
  start_ip: "", end_ip: "", netmask: "255.255.255.0", gateway_ip: "", lease_time: "12h",
};
const VLAN_OPTIONS = [10, 20, 30, 99];
const READ_COMMANDS = [
  "show configuration commands", "show interfaces", "show ip route", "show version",
  "ip addr", "ip route", "ovs-vsctl show", "ovs-vsctl list port",
  "cat /etc/network/interfaces", "cat /etc/dnsmasq.conf", "uname -a",
];

export default function DeviceControlCenter({ device }) {
  const { roles } = useAuth();
  const deviceType = String(device.deviceType || "").toLowerCase();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [useSavedCredentials, setUseSavedCredentials] = useState(false);
  const [session, setSession] = useState(null);
  const [controlData, setControlData] = useState({});
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [command, setCommand] = useState(() => deviceType === "router" ? "show version" : "uname -a");
  const [terminalOutput, setTerminalOutput] = useState("");
  const [pool, setPool] = useState(EMPTY_POOL);
  const [poolOperation, setPoolOperation] = useState("add");
  const [poolOriginalStart, setPoolOriginalStart] = useState("");
  const [dnsRecord, setDnsRecord] = useState({ hostname: "", ip_address: "" });
  const [acl, setAcl] = useState({
    chain: "forward", filter_name: "NETOPS360", rule_number: "", action: "accept",
    source_address: "", destination_address: "", protocol: "tcp", destination_port: "",
  });
  const [vlan, setVlan] = useState({ interface: "eth1", vlan_id: 10, address: "" });
  const [portAssignments, setPortAssignments] = useState({});
  const [portModes, setPortModes] = useState({});
  const [trunkAssignments, setTrunkAssignments] = useState({});
  const [backupSnapshot, setBackupSnapshot] = useState(null);

  const refreshControlData = useCallback(async (token = session?.session_token) => {
    if (!token) return;
    if (deviceType === "server") {
      setControlData(await fetchDeviceDhcpDns(device.id, token));
    } else if (deviceType === "router") {
      setControlData(await fetchDeviceAcls(device.id, token));
    } else if (deviceType === "switch") {
      setControlData(await fetchDeviceVlans(device.id, token));
    }
  }, [device.id, deviceType, session?.session_token]);

  useEffect(() => {
    if (!session?.session_token) return;
    let active = true;
    refreshControlData().catch((requestError) => {
      if (active) setError(requestError.message);
    });
    return () => { active = false; };
  }, [refreshControlData, session?.session_token]);

  const mayConfigure = roles.some((role) =>
    ["super_admin", "admin", "company_admin", "network_operator"].includes(role),
  );
  if (!mayConfigure || !["router", "switch", "server"].includes(deviceType)) return null;

  const perform = async (operation, successMessage) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await operation();
      if (result?.backup) setBackupSnapshot(result.backup);
      if (result?.output) setTerminalOutput(result.output);
      setNotice(successMessage);
      await refreshControlData();
    } catch (requestError) {
      setError(requestError.message || "Device operation failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleLogin = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const verifiedSession = await loginDevice(device.id, useSavedCredentials
        ? { use_saved_credentials: true }
        : { username: username.trim(), password });
      setSession(verifiedSession);
      setPassword("");
      setNotice(`SSH verified · ${verifiedSession.platform}`);
    } catch (requestError) {
      setError(requestError.message || "Device login failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleCommand = (event) => {
    event.preventDefault();
    if (!command.trim()) return;
    void perform(
      async () => {
        const result = await runDeviceCommands(device.id, [command.trim()], session.session_token);
        setTerminalOutput(result.output);
        return result;
      },
      "Diagnostic command completed.",
    );
  };

  const submitPool = (event) => {
    event.preventDefault();
    void perform(
      () => updateDeviceDhcpDns(device.id, {
        resource: "pool", operation: poolOperation,
        ...(poolOperation === "update" ? { original_start_ip: poolOriginalStart } : {}),
        ...pool,
      }, session.session_token),
      poolOperation === "add" ? "DHCP pool added and service restarted." : "DHCP pool updated and service restarted.",
    );
    setPool(EMPTY_POOL);
    setPoolOperation("add");
    setPoolOriginalStart("");
  };

  const deletePool = (currentPool) => perform(
    () => updateDeviceDhcpDns(device.id, {
      resource: "pool", operation: "delete", start_ip: currentPool.start_ip,
    }, session.session_token),
    "DHCP pool deleted and service restarted.",
  );

  const deleteRecord = (record) => perform(
    () => updateDeviceDhcpDns(device.id, {
      resource: "dns", operation: "delete", hostname: record.hostname,
    }, session.session_token),
    "DNS record deleted and service restarted.",
  );

  const submitDnsRecord = (event) => {
    event.preventDefault();
    void perform(
      () => updateDeviceDhcpDns(device.id, {
        resource: "dns", operation: "add", ...dnsRecord,
      }, session.session_token),
      "DNS record added and service restarted.",
    );
    setDnsRecord({ hostname: "", ip_address: "" });
  };

  const submitAcl = (event) => {
    event.preventDefault();
    void perform(
      () => updateDeviceAcls(device.id, {
        resource: "rule", operation: "add", ...acl,
        rule_number: Number(acl.rule_number),
        destination_port: acl.destination_port ? Number(acl.destination_port) : "",
      }, session.session_token),
      "ACL rule committed and saved.",
    );
    setAcl({ ...acl, rule_number: "", source_address: "", destination_address: "", destination_port: "" });
  };

  const deleteAcl = (rule) => perform(
    () => updateDeviceAcls(device.id, {
      resource: "rule", operation: "delete", chain: rule.chain,
      filter_name: rule.filter_name, rule_number: rule.rule_number,
    }, session.session_token),
    "ACL rule deleted, committed, and saved.",
  );

  const submitRouterVlan = (event) => {
    event.preventDefault();
    void perform(
      () => updateDeviceVlans(device.id, {
        resource: "vlan", operation: "add", ...vlan, vlan_id: Number(vlan.vlan_id),
      }, session.session_token),
      "Router VLAN subinterface committed and saved.",
    );
  };

  const deleteRouterVlan = (currentVlan) => perform(
    () => updateDeviceVlans(device.id, {
      resource: "vlan", operation: "delete", ...currentVlan,
    }, session.session_token),
    "Router VLAN subinterface deleted, committed, and saved.",
  );

  const updateSwitchPort = (currentPort, currentTag = 10, currentTrunks = "") => {
    if (portModes[currentPort] === "trunk") {
      const trunks = (trunkAssignments[currentPort] ?? currentTrunks)
        .split(",").map((item) => item.trim()).filter(Boolean).map(Number);
      return perform(
        () => updateDeviceVlans(device.id, {
          operation: "set", port: currentPort, trunks,
        }, session.session_token),
        `Trunk VLANs assigned to ${currentPort}.`,
      );
    }
    return perform(
      () => updateDeviceVlans(device.id, {
        operation: "set", port: currentPort, tag: Number(portAssignments[currentPort] || currentTag),
      }, session.session_token),
      `Access VLAN assigned to ${currentPort}.`,
    );
  };

  const isLoggedIn = Boolean(session?.session_token);

  return (
    <section className="panel-card device-control-center">
      <div className="panel-header-row">
        <div>
          <span className="eyebrow-text">Device access</span>
          <h3>Log In &amp; Configure Device</h3>
        </div>
        {isLoggedIn
          ? <span className="status-badge device-session-badge">SSH verified · expires {new Date(session.expires_at).toLocaleTimeString()}</span>
          : <span className="status-badge neutral">Login required</span>}
      </div>

      {!isLoggedIn ? (
        <form className="device-login-form" onSubmit={(event) => void handleLogin(event)}>
          <label className="device-saved-credentials">
            <input
              type="checkbox"
              checked={useSavedCredentials}
              onChange={(event) => setUseSavedCredentials(event.target.checked)}
            />
            <span>Use Lab Default Credentials</span>
          </label>
          {!useSavedCredentials && (
            <div className="device-form-grid">
              <label><span>SSH username</span><input autoComplete="username" value={username} onChange={(event) => setUsername(event.target.value)} required /></label>
              <label><span>SSH password</span><input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} required /></label>
            </div>
          )}
          <button type="submit" className="primary-button" disabled={busy}>
            {busy ? "Verifying SSH..." : "Log In & Configure Device"}
          </button>
        </form>
      ) : (
        <>
          {deviceType === "server" && (
            <div className="device-control-grid">
              <section className="device-control-card">
                <div className="panel-header-row"><h4>DHCP Pools</h4><span className="status-badge neutral">{controlData.pools?.length || 0} pools</span></div>
                <div className="table-scroll"><table className="data-table"><thead><tr><th>Start</th><th>End</th><th>Netmask</th><th>Gateway</th><th>Lease</th><th>Action</th></tr></thead>
                  <tbody>{(controlData.pools || []).map((currentPool) => <tr key={`${currentPool.start_ip}-${currentPool.end_ip}`}>
                    <td>{currentPool.start_ip}</td><td>{currentPool.end_ip}</td><td>{currentPool.netmask}</td><td>{currentPool.gateway_ip || "—"}</td><td>{currentPool.lease_time || "—"}</td>
                    <td className="action-cell">
                      <button type="button" className="secondary-button small-button" onClick={() => { setPool(currentPool); setPoolOriginalStart(currentPool.start_ip); setPoolOperation("update"); }}>Edit</button>
                      <button type="button" className="secondary-button small-button" disabled={busy} onClick={() => void deletePool(currentPool)}>Delete</button>
                    </td>
                  </tr>)}
                    {!controlData.pools?.length && <tr><td colSpan="6">No DHCP pools configured.</td></tr>}
                  </tbody>
                </table></div>
                <form className="device-form-grid" onSubmit={submitPool}>
                  <label><span>Start IP</span><input type="text" value={pool.start_ip} onChange={(event) => setPool({ ...pool, start_ip: event.target.value })} required /></label>
                  <label><span>End IP</span><input type="text" value={pool.end_ip} onChange={(event) => setPool({ ...pool, end_ip: event.target.value })} required /></label>
                  <label><span>Netmask</span><input type="text" value={pool.netmask || ""} onChange={(event) => setPool({ ...pool, netmask: event.target.value })} required /></label>
                  <label><span>Gateway</span><input type="text" value={pool.gateway_ip || ""} onChange={(event) => setPool({ ...pool, gateway_ip: event.target.value })} required /></label>
                  <label><span>Lease time</span><input value={pool.lease_time || ""} onChange={(event) => setPool({ ...pool, lease_time: event.target.value })} placeholder="12h" required /></label>
                  <button type="submit" className="primary-button" disabled={busy}>{poolOperation === "add" ? "Apply & Restart DHCP" : "Update Pool"}</button>
                </form>
              </section>

              <section className="device-control-card">
                <div className="panel-header-row"><h4>Active DHCP Leases</h4><span className="status-badge neutral">{controlData.leases?.length || 0} clients</span></div>
                <div className="table-scroll"><table className="data-table"><thead><tr><th>Hostname</th><th>Assigned IP</th><th>MAC</th><th>Lease Expiry</th></tr></thead>
                  <tbody>{(controlData.leases || []).map((lease) => <tr key={`${lease.mac_address}-${lease.ip_address}`}>
                    <td>{lease.hostname || "Unknown"}</td><td>{lease.ip_address}</td><td>{lease.mac_address}</td><td>{lease.expires_at ? new Date(lease.expires_at).toLocaleString() : "Never"}</td>
                  </tr>)}
                    {!controlData.leases?.length && <tr><td colSpan="4">No active leases reported.</td></tr>}
                  </tbody>
                </table></div>
              </section>

              <section className="device-control-card">
                <div className="panel-header-row"><h4>Local DNS Records</h4><span className="status-badge neutral">*.netops360.local</span></div>
                <div className="table-scroll"><table className="data-table"><thead><tr><th>Hostname</th><th>Address</th><th>Action</th></tr></thead>
                  <tbody>{(controlData.dns_records || []).map((record) => <tr key={`${record.hostname}-${record.ip_address}`}>
                    <td>{record.hostname}</td><td>{record.ip_address}</td><td><button type="button" className="secondary-button small-button" disabled={busy} onClick={() => void deleteRecord(record)}>Remove</button></td>
                  </tr>)}
                    {!controlData.dns_records?.length && <tr><td colSpan="3">No local DNS records configured.</td></tr>}
                  </tbody>
                </table></div>
                <form className="device-form-grid" onSubmit={submitDnsRecord}>
                  <label><span>Hostname</span><input value={dnsRecord.hostname} onChange={(event) => setDnsRecord({ ...dnsRecord, hostname: event.target.value })} placeholder="printer.netops360.local" required /></label>
                  <label><span>IP address</span><input value={dnsRecord.ip_address} onChange={(event) => setDnsRecord({ ...dnsRecord, ip_address: event.target.value })} required /></label>
                  <button type="submit" className="primary-button" disabled={busy}>Add DNS A-record</button>
                </form>
              </section>
            </div>
          )}

          {deviceType === "router" && (
            <div className="device-control-grid">
              <section className="device-control-card device-control-card-wide">
                <div className="panel-header-row"><h4>Firewall ACL Manager</h4><span className="status-badge neutral">{controlData.rules?.length || 0} rules</span></div>
                <div className="table-scroll"><table className="data-table"><thead><tr><th>Rule #</th><th>Filter</th><th>Chain</th><th>Action</th><th>Source</th><th>Destination</th><th>Protocol / Port</th><th>Action</th></tr></thead>
                  <tbody>{(controlData.rules || []).map((rule) => <tr key={`${rule.chain}-${rule.filter_name}-${rule.rule_number}`}>
                    <td>{rule.rule_number}</td><td>{rule.filter_name}</td><td>{rule.chain}</td><td><span className={`status-badge ${rule.action === "accept" ? "acl-accept" : "acl-drop"}`}>{rule.action?.toUpperCase() || "—"}</span></td>
                    <td>{rule.source_address || "Any"}</td><td>{rule.destination_address || "Any"}</td><td>{[rule.protocol, rule.destination_port].filter(Boolean).join(" / ") || "Any"}</td>
                    <td><button type="button" className="secondary-button small-button" disabled={busy} onClick={() => void deleteAcl(rule)}>Delete</button></td>
                  </tr>)}
                    {!controlData.rules?.length && <tr><td colSpan="8">No firewall ACL rules returned.</td></tr>}
                  </tbody>
                </table></div>
                <form className="device-form-grid" onSubmit={submitAcl}>
                  <label><span>Rule #</span><input type="number" min="1" max="999999" value={acl.rule_number} onChange={(event) => setAcl({ ...acl, rule_number: event.target.value })} required /></label>
                  <label><span>Firewall filter</span><input value={acl.filter_name} onChange={(event) => setAcl({ ...acl, filter_name: event.target.value })} required /></label>
                  <label><span>Chain</span><select value={acl.chain} onChange={(event) => setAcl({ ...acl, chain: event.target.value })}><option value="forward">Forward</option><option value="input">Input</option></select></label>
                  <label><span>Action</span><select value={acl.action} onChange={(event) => setAcl({ ...acl, action: event.target.value })}><option value="accept">Accept</option><option value="drop">Drop</option></select></label>
                  <label><span>Source subnet</span><input value={acl.source_address} onChange={(event) => setAcl({ ...acl, source_address: event.target.value })} placeholder="192.168.10.0/24" /></label>
                  <label><span>Destination subnet</span><input value={acl.destination_address} onChange={(event) => setAcl({ ...acl, destination_address: event.target.value })} placeholder="192.168.20.0/24" /></label>
                  <label><span>Protocol</span><select value={acl.protocol} onChange={(event) => setAcl({ ...acl, protocol: event.target.value })}><option value="all">Any</option><option value="tcp">TCP</option><option value="udp">UDP</option><option value="icmp">ICMP</option></select></label>
                  <label><span>Destination port</span><input type="number" min="1" max="65535" value={acl.destination_port} onChange={(event) => setAcl({ ...acl, destination_port: event.target.value })} /></label>
                  <button type="submit" className="primary-button" disabled={busy}>Add ACL Rule · Commit &amp; Save</button>
                </form>
              </section>
              <section className="device-control-card">
                <div className="panel-header-row"><h4>VLAN Subinterfaces</h4><span className="status-badge neutral">{controlData.vlans?.length || 0} interfaces</span></div>
                <ul className="device-simple-list">{(controlData.vlans || []).map((item) => <li key={`${item.interface}-${item.vlan_id}`}>
                  <span><strong>{item.interface}.{item.vlan_id}</strong><small>{item.address}</small></span>
                  <button type="button" className="secondary-button small-button" disabled={busy} onClick={() => void deleteRouterVlan(item)}>Delete</button>
                </li>)}
                  {!controlData.vlans?.length && <li>No VLAN subinterfaces found.</li>}
                </ul>
                <form className="device-form-grid" onSubmit={submitRouterVlan}>
                  <label><span>Parent interface</span><select value={vlan.interface} onChange={(event) => setVlan({ ...vlan, interface: event.target.value })}>{["eth0", "eth1", "eth2", "eth3", "eth4", "eth5"].map((item) => <option key={item}>{item}</option>)}</select></label>
                  <label><span>VLAN ID</span><input type="number" min="1" max="4094" value={vlan.vlan_id} onChange={(event) => setVlan({ ...vlan, vlan_id: event.target.value })} required /></label>
                  <label><span>IPv4 address / prefix</span><input value={vlan.address} onChange={(event) => setVlan({ ...vlan, address: event.target.value })} placeholder="192.168.20.1/24" required /></label>
                  <button type="submit" className="primary-button" disabled={busy}>Add VLAN · Commit &amp; Save</button>
                </form>
              </section>
            </div>
          )}

          {deviceType === "switch" && (
            <div className="device-control-grid">
              <section className="device-control-card device-control-card-wide">
                <div className="panel-header-row"><h4>Switch Ports &amp; VLAN Tagging</h4><span className="status-badge neutral">{controlData.ports?.length || 0} ports</span></div>
                <div className="table-scroll"><table className="data-table"><thead><tr><th>Port</th><th>Access VLAN Tag</th><th>Trunk VLANs</th><th>Assign access VLAN</th></tr></thead>
                  <tbody>{(controlData.ports || []).map((item) => <tr key={item.name}>
                    <td>{item.name}</td><td>{item.tag ?? "—"}</td><td>{item.trunks?.join(", ") || "—"}</td>
                    <td className="action-cell">
                      <select aria-label={`VLAN mode for ${item.name}`} value={portModes[item.name] || "access"} onChange={(event) => setPortModes({ ...portModes, [item.name]: event.target.value })}>
                        <option value="access">Access</option><option value="trunk">Trunk</option>
                      </select>
                      {(portModes[item.name] || "access") === "trunk"
                        ? <input aria-label={`Trunk VLANs for ${item.name}`} value={trunkAssignments[item.name] ?? item.trunks?.join(", ") ?? ""} onChange={(event) => setTrunkAssignments({ ...trunkAssignments, [item.name]: event.target.value })} placeholder="10,20,30" />
                        : <select aria-label={`Access VLAN for ${item.name}`} value={portAssignments[item.name] || item.tag || 10} onChange={(event) => setPortAssignments({ ...portAssignments, [item.name]: Number(event.target.value) })}>
                          {VLAN_OPTIONS.map((id) => <option key={id} value={id}>VLAN {id}</option>)}
                        </select>}
                      <button type="button" className="secondary-button small-button" disabled={busy} onClick={() => void updateSwitchPort(item.name, item.tag || 10, item.trunks?.join(", ") || "")}>Apply</button>
                    </td>
                  </tr>)}
                    {!controlData.ports?.length && <tr><td colSpan="4">No Open vSwitch ports were returned.</td></tr>}
                  </tbody>
                </table></div>
                <pre className="responsive-config">{controlData.bridges || "Bridge details unavailable."}</pre>
              </section>
            </div>
          )}

          <section className="device-terminal">
            <div className="panel-header-row">
              <div><span className="eyebrow-text">Interactive CLI</span><h4>Approved read-only diagnostics</h4></div>
              <span className="status-badge neutral">
                {deviceType === "router" ? "VyOS" : "Linux"} · {backupSnapshot
                  ? `Backup ${backupSnapshot.id || "captured"}`
                  : "pre-change backup enabled"}
              </span>
            </div>
            <form className="device-terminal-form" onSubmit={handleCommand}>
              <input aria-label="CLI command" list="approved-device-commands" value={command} onChange={(event) => setCommand(event.target.value)} placeholder="Enter an approved read-only command" />
              <datalist id="approved-device-commands">{READ_COMMANDS.map((item) => <option key={item} value={item} />)}</datalist>
              <button type="submit" className="primary-button" disabled={busy}>Run</button>
            </form>
            <p className="device-terminal-hint">Configuration changes are restricted to the validated management forms above; shell commands are not executed.</p>
            <pre className="responsive-config device-terminal-output">{terminalOutput || "Command output will appear here."}</pre>
          </section>
        </>
      )}
      {error && <p className="configuration-pending" role="alert">{error}</p>}
      {notice && <p className="device-operation-notice" role="status">{notice}</p>}
    </section>
  );
}
