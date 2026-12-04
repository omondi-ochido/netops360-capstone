import { useEffect, useMemo, useRef, useState } from "react";
import { fetchDevices } from "../services/deviceService";

const MAP_WIDTH = 1200;
const MAP_HEIGHT = 850;

const fixedNodes = [
  {
    id: "host-gateway", hostname: "Host Gateway", ipAddress: "192.168.100.1",
    kind: "gateway", matchNames: ["host gateway"], matchIps: ["192.168.100.1"],
    x: 600, top: 18,
  },
  {
    id: "management-switch", hostname: "MANAGEMENT-SW", ipAddress: "192.168.100.2",
    kind: "switch", matchNames: ["management-sw"], matchIps: ["192.168.100.2"],
    x: 600, top: 178,
  },
  {
    id: "main-router", hostname: "main-rtr", ipAddress: "192.168.100.10 / 192.168.10.1",
    kind: "router", matchNames: ["main-rtr"], matchIps: ["192.168.100.10", "192.168.10.1"],
    x: 600, top: 338,
  },
  {
    id: "sw1", hostname: "SW1", ipAddress: "192.168.10.2",
    kind: "switch", matchNames: ["sw1"], matchIps: ["192.168.10.2"],
    x: 400, top: 500,
  },
  {
    id: "sw2", hostname: "SW2", ipAddress: "192.168.10.3",
    kind: "switch", matchNames: ["sw2"], matchIps: ["192.168.10.3"],
    x: 800, top: 500,
  },
  {
    id: "main-server", hostname: "MAIN-SERVER", ipAddress: "192.168.10.100",
    kind: "server", matchNames: ["main-server"], matchIps: ["192.168.10.100"],
    x: 200, top: 690,
  },
  {
    id: "pc1", hostname: "PC1", ipAddress: "192.168.10.11",
    kind: "host", matchNames: ["pc1"], matchIps: ["192.168.10.11"],
    x: 400, top: 690,
  },
  {
    id: "pc2", hostname: "PC2", ipAddress: "192.168.10.12",
    kind: "host", matchNames: ["pc2"], matchIps: ["192.168.10.12"],
    x: 600, top: 690,
  },
  {
    id: "pc3", hostname: "PC3", ipAddress: "192.168.10.13",
    kind: "host", matchNames: ["pc3"], matchIps: ["192.168.10.13"],
    x: 760, top: 690,
  },
  {
    id: "pc4", hostname: "PC4", ipAddress: "192.168.10.14",
    kind: "host", matchNames: ["pc4"], matchIps: ["192.168.10.14"],
    x: 1000, top: 690,
  },
];

const connections = [
  { from: "host-gateway", to: "management-switch", path: "M 600 150 V 178" },
  { from: "management-switch", to: "main-router", path: "M 600 310 V 338" },
  { from: "main-router", to: "sw1", path: "M 600 470 V 485 H 400 V 500" },
  { from: "sw1", to: "sw2", path: "M 500 566 H 700" },
  { from: "sw1", to: "main-server", path: "M 400 632 V 660 H 200 V 690" },
  { from: "sw1", to: "pc1", path: "M 400 632 V 690" },
  { from: "sw1", to: "pc2", path: "M 400 632 V 660 H 600 V 690" },
  { from: "sw2", to: "pc3", path: "M 800 632 V 660 H 760 V 690" },
  { from: "sw2", to: "pc4", path: "M 800 632 V 660 H 1000 V 690" },
];

function DeviceGlyph({ kind }) {
  if (kind === "router" || kind === "gateway") {
    return (
      <svg viewBox="0 0 32 32" aria-hidden="true">
        <path d="M7 16h18M16 7v18M7 16l4-4M7 16l4 4M25 16l-4-4M25 16l-4 4M16 7l-4 4M16 7l4 4M16 25l-4-4M16 25l4-4" />
      </svg>
    );
  }
  if (kind === "switch") {
    return (
      <svg viewBox="0 0 32 32" aria-hidden="true">
        <rect x="4" y="8" width="24" height="16" rx="3" />
        <path d="M9 13h2M14 13h2M19 13h2M9 19h2M14 19h2M19 19h2" />
      </svg>
    );
  }
  if (kind === "server") {
    return (
      <svg viewBox="0 0 32 32" aria-hidden="true">
        <rect x="7" y="4" width="18" height="24" rx="3" />
        <path d="M11 10h10M11 16h10M11 22h7" />
        <circle cx="21" cy="22" r="1" />
      </svg>
    );
  }
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true">
      <rect x="4" y="5" width="24" height="17" rx="2" />
      <path d="M12 27h8M16 22v5" />
    </svg>
  );
}

function deviceStatus(device) {
  const status = device?.status || "Unknown";
  const normalized = status.toLowerCase();
  const tone = ["online", "offline", "warning"].includes(normalized) ? normalized : "unknown";
  return { status, tone };
}

function TopologyNode({ node, onViewDevice, positioned = false }) {
  const device = node.device === undefined ? node : node.device;
  const hasDevice = Boolean(device?.id);
  const Card = hasDevice ? "button" : "div";
  const status = deviceStatus(device);
  const protocol = device?.monitoringMethod?.toUpperCase();
  const latency = Number.isFinite(device?.latencyMs) ? `${device.latencyMs.toFixed(2)} ms` : "N/A";
  const nodeIpAddress = device?.addressAssignment ? device.ipAddress : node.ipAddress || device?.ipAddress;
  const style = positioned
    ? { left: `${(node.x / MAP_WIDTH) * 100}%`, top: `${node.top}px` }
    : undefined;

  return (
    <Card
      {...(hasDevice ? { type: "button", onClick: () => onViewDevice?.(device) } : {})}
      className={`topology-node ${positioned ? "topology-node-positioned" : ""} ${status.tone}`}
      style={style}
      aria-label={`${node.hostname || device?.hostname}, ${nodeIpAddress}, ${status.status}`}
    >
      <div className="topology-node-heading">
        <span className="topology-device-icon"><DeviceGlyph kind={node.kind || device?.deviceType?.toLowerCase()} /></span>
        <span className="topology-node-name">{node.hostname || device?.hostname}</span>
        <span className={`topology-status-dot ${status.tone}`} title={status.status} />
      </div>
      <span className="topology-node-ip">{nodeIpAddress}</span>
      {device?.addressAssignment && (
        <span className="topology-node-address-meta">
          {device.subnet || "Subnet unknown"}{device.vlan ? ` · ${device.vlan}` : ""}
          <span className={`status-badge ${device.addressAssignment === "DHCP" ? "device-session-badge" : "neutral"}`}>{device.addressAssignment}</span>
        </span>
      )}
      <div className="topology-node-meta">
        <span className="topology-type-label">{node.kind || device?.deviceType || "Device"}</span>
        <span className="status-badge neutral topology-protocol">{protocol && protocol !== "NONE" ? protocol : "—"}</span>
      </div>
      <div className="topology-node-footer">
        <span className={`status-tag topology-status-text ${status.tone}`}>{status.status}</span>
        <span className="topology-latency">{latency}</span>
      </div>
    </Card>
  );
}

function connectionStatus(connection, nodesById) {
  const statuses = [nodesById[connection.from], nodesById[connection.to]]
    .map((node) => (node?.device?.status || "Unknown").toLowerCase());
  if (statuses.includes("offline")) return "offline";
  if (statuses.every((status) => status === "online")) return "online";
  return "unknown";
}

export default function Topology({ onViewDevice }) {
  const [devices, setDevices] = useState([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState("");
  const [lastUpdated, setLastUpdated] = useState(null);
  const refreshInProgress = useRef(false);

  useEffect(() => {
    let isMounted = true;
    const refresh = async () => {
      if (refreshInProgress.current) return;
      refreshInProgress.current = true;
      try {
        const result = await fetchDevices();
        if (isMounted) {
          setDevices(result.devices);
          setLastUpdated(new Date());
          setError("");
        }
      } catch (requestError) {
        if (isMounted) setError(requestError.message || "Could not refresh the device inventory.");
      } finally {
        refreshInProgress.current = false;
        if (isMounted) setIsLoading(false);
      }
    };

    void refresh();
    const intervalId = window.setInterval(refresh, 3000);
    return () => {
      isMounted = false;
      window.clearInterval(intervalId);
    };
  }, []);

  const topologyNodes = useMemo(() => fixedNodes.map((node) => {
    const matchingDevice = devices.find((device) =>
      node.matchNames.includes(String(device.hostname || "").toLowerCase())
      || node.matchIps.includes(device.ipAddress),
    );
    return { ...node, device: matchingDevice || null };
  }), [devices]);
  const nodesById = Object.fromEntries(topologyNodes.map((node) => [node.id, node]));
  const fixedDeviceIds = new Set(topologyNodes.map((node) => node.device?.id).filter(Boolean));
  const additionalDevices = devices.filter((device) => !fixedDeviceIds.has(device.id));

  return (
    <div className="page-stack topology-page">
      <section className="page-header-row">
        <div>
          <h2>Network Topology</h2>
          <p>Live GNS3 device relationships and monitoring status.</p>
        </div>
        <div className="topology-live-state">
          <span className={`topology-status-dot ${error ? "offline" : "online"}`} />
          <span>{error ? "Refresh issue" : "Live inventory"}</span>
          <small>{lastUpdated ? `Updated ${lastUpdated.toLocaleTimeString()}` : isLoading ? "Loading…" : "Waiting for telemetry"}</small>
        </div>
      </section>

      {error && <p className="configuration-pending" role="alert">{error} Existing topology data is retained.</p>}

      <section className="panel-card">
        <div className="panel-header-row">
          <div>
            <span className="eyebrow-text">GNS3 fabric</span>
            <h3>Managed network map</h3>
          </div>
          <div className="topology-legend" aria-label="Connection status legend">
            <span><i className="online" /> Online</span>
            <span><i className="offline" /> Offline</span>
            <span><i className="unknown" /> Unknown</span>
          </div>
        </div>
        <div className="topology-map-scroll" tabIndex={0} aria-label="Scrollable network topology map">
          <div className="topology-map">
            <svg
              className="topology-connections"
              viewBox={`0 0 ${MAP_WIDTH} ${MAP_HEIGHT}`}
              preserveAspectRatio="none"
              role="img"
              aria-label="Network connections between gateway, switches, router, servers, and hosts"
            >
              {connections.map((connection) => (
                <path
                  key={`${connection.from}-${connection.to}`}
                  className={`topology-connection ${connectionStatus(connection, nodesById)}`}
                  d={connection.path}
                />
              ))}
            </svg>
            <span className="topology-tier-label tier-one">Tier 1 · Gateway / Management</span>
            <span className="topology-tier-label tier-two">Tier 2 · Core Routing</span>
            <span className="topology-tier-label tier-three">Tier 3 · Distribution &amp; Access</span>
            <span className="topology-tier-label tier-four">Tier 4 · Servers &amp; End Hosts</span>
            {topologyNodes.map((node) => (
              <TopologyNode key={node.id} node={node} onViewDevice={onViewDevice} positioned />
            ))}
          </div>
        </div>
      </section>

      <section className="panel-card">
        <div className="panel-header-row">
          <div>
            <span className="eyebrow-text">Inventory</span>
            <h3>Additional Managed Nodes</h3>
          </div>
          <span className="status-badge neutral">{additionalDevices.length} devices</span>
        </div>
        {additionalDevices.length ? (
          <div className="topology-additional-grid">
            {additionalDevices.map((device) => (
              <TopologyNode key={device.id} node={device} onViewDevice={onViewDevice} />
            ))}
          </div>
        ) : (
          <p>No additional managed devices.</p>
        )}
      </section>
    </div>
  );
}
