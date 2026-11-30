import { useEffect, useState } from "react";
import NetOps360Logo from "../common/NetOps360Logo";
import { useAuth } from "../../context/AuthContext";

const navItems = [
  { id: "dashboard", label: "Dashboard" }, { id: "topology", label: "Network Topology", permission: "devices.read" },
  { id: "devices", label: "Devices", permission: "devices.read" },
  { id: "alerts", label: "Alerts & Incidents", permission: "incidents.read" }, { id: "monitoring", label: "Monitoring Rules", permission: "rules.read" },
  { id: "automation", label: "Automation", permission: "automation.read" }, { id: "users", label: "User management", permission: "users.read" }, { id: "security", label: "Security" },
];

export default function Layout({ activePage, onNavigate, onLogout, title, children }) {
  const { user, roles, hasPermission } = useAuth();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  useEffect(() => {
    const desktopViewport = window.matchMedia("(min-width: 1024px)");
    const closeOnDesktop = (event) => {
      if (event.matches) setMobileMenuOpen(false);
    };
    desktopViewport.addEventListener("change", closeOnDesktop);
    return () => desktopViewport.removeEventListener("change", closeOnDesktop);
  }, []);

  useEffect(() => {
    if (!mobileMenuOpen) return undefined;

    const previousOverflow = document.body.style.overflow;
    const closeOnEscape = (event) => {
      if (event.key === "Escape") setMobileMenuOpen(false);
    };
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", closeOnEscape);

    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("keydown", closeOnEscape);
    };
  }, [mobileMenuOpen]);

  const navigateFromSidebar = (page) => {
    setMobileMenuOpen(false);
    onNavigate(page);
  };

  return (
    <div className="app-shell">
      {mobileMenuOpen && (
        <button
          type="button"
          className="sidebar-backdrop"
          aria-label="Close navigation menu"
          onClick={() => setMobileMenuOpen(false)}
        />
      )}
      <aside
        id="primary-sidebar"
        className={`sidebar${mobileMenuOpen ? " mobile-open" : ""}`}
        aria-label="Primary navigation"
      >
        <div>
          <div className="brand-block"><NetOps360Logo size={38} variant="sidebar" /></div>
          <div className="nav-section-label">Network Core</div>
          <nav className="sidebar-nav" aria-label="Sidebar navigation">
            {navItems.filter((item) => !item.permission || hasPermission(item.permission)).map((item) => (
              <button
                key={item.id}
                type="button"
                className={`nav-button ${activePage === item.id ? "active" : ""}`}
                aria-current={activePage === item.id ? "page" : undefined}
                onClick={() => navigateFromSidebar(item.id)}
              >
                <span className="nav-swatch" />
                {item.label}
              </button>
            ))}
          </nav>
        </div>
        <div className="sidebar-footer">
          <div className="user-pill">
            <span className="user-avatar">{(user?.full_name || user?.email || "U").slice(0, 1).toUpperCase()}</span>
            <span><strong>{user?.full_name || user?.email}</strong><small>{roles.join(", ") || "NetOps360 user"}</small></span>
          </div>
          <button type="button" className="logout-button" onClick={onLogout}>Log out</button>
        </div>
      </aside>
      <main className="workspace-panel">
        <header className="workspace-header">
          <button
            type="button"
            className="mobile-menu-toggle"
            aria-label={mobileMenuOpen ? "Close navigation menu" : "Open navigation menu"}
            aria-expanded={mobileMenuOpen}
            aria-controls="primary-sidebar"
            onClick={() => setMobileMenuOpen((open) => !open)}
          >
            <span aria-hidden="true">☰</span>
          </button>
          <span className="mobile-header-brand">
            <span className="mobile-brand-mark" aria-hidden="true">N</span>
            <span>NetOps360</span>
          </span>
          <span className="mobile-page-title">{title}</span>
          <div className="crumbs-row desktop-header-title">
            <span className="crumb-label">NetOps360</span>
            <span className="crumb-separator">›</span>
            <span>{title}</span>
          </div>
          <div className="header-actions-right desktop-header-user">
            <span className="header-pill muted">{user?.email}</span>
          </div>
        </header>
        <div className="content-surface">{children}</div>
      </main>
    </div>
  );
}
