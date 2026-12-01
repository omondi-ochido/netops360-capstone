import { useEffect, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import Layout from "./components/layout/Layout";
import Login from "./pages/Login";
import SignUp from "./pages/SignUp";
import AuthCallback from "./pages/AuthCallback";
import ForgotPassword from "./pages/ForgotPassword";
import ResetPassword from "./pages/ResetPassword";
import AcceptInvite from "./pages/AcceptInvite";
import CompanyOnboarding from "./pages/CompanyOnboarding";
import Dashboard from "./pages/Dashboard";
import DeviceManagement from "./pages/DeviceManagement";
import DeviceDetails from "./pages/DeviceDetails";
import Topology from "./pages/Topology";
import AlertsAndIncidents from "./pages/AlertsAndIncidents";
import MonitoringRules from "./pages/MonitoringRules";
import AutomationManagement from "./pages/AutomationManagement";
import UserManagement from "./pages/UserManagement";
import SecurityCenter from "./pages/SecurityCenter";
import { AuthProvider, useAuth } from "./context/AuthContext";

function ProtectedApp() {
  const { user, roles, permissions, loading, onboardingRequired, invitationRequired, mfaRequired, hasPermission, logout } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const [activePage, setActivePage] = useState(() => location.pathname === "/topology" ? "topology" : "dashboard");
  const [selectedDevice, setSelectedDevice] = useState(null);
  const [previousPage, setPreviousPage] = useState("devices");
  useEffect(() => {
    if (location.pathname === "/topology") setActivePage("topology");
    else setActivePage((current) => current === "topology" ? "dashboard" : current);
  }, [location.pathname]);
  const signOutPendingCompany = async () => {
    try { await logout(); } catch { /* leave the blocked company session and return to login */ }
    navigate("/login", { replace: true });
  };
  if (loading && !user) return <div className="login-page" role="status">Loading your account…</div>;
  if (!user) return <Navigate to="/login" replace />;
  if (onboardingRequired) return <Navigate to="/company-onboarding" replace />;
  if (invitationRequired) return <Navigate to="/accept-invite" replace />;
  if (mfaRequired) return <Navigate to="/security" replace />;
  if (roles.includes("company_admin") && permissions.length === 0) {
    return <main className="login-page"><section className="login-card" role="status">
      <h1>Company registered</h1>
      <p>Your Company Admin account is ready. Workspace access will be enabled after company-scoped permissions are configured.</p>
      <button type="button" className="secondary-button" onClick={() => void signOutPendingCompany()}>Sign out</button>
    </section></main>;
  }
  const openDevice = (device) => {
    setPreviousPage(activePage);
    setSelectedDevice(device);
    setActivePage("device-details");
  };
  const titleMap = { dashboard: "Dashboard", topology: "Network Topology", devices: "Device Management", "device-details": "Device Details", alerts: "Alerts & Incidents", monitoring: "Monitoring Rules", automation: "Automation Management", users: "User Management", security: "Security" };
  const allowed = { topology: "devices.read", devices: "devices.read", alerts: "incidents.read", monitoring: "rules.read", automation: "automation.read", users: "users.read" };
  const navigateToPage = (page) => {
    if (allowed[page] && !hasPermission(allowed[page])) return;
    if (page === "topology") {
      navigate("/topology");
      setActivePage("topology");
      return;
    }
    if (location.pathname === "/topology") navigate("/", { replace: true });
    setActivePage(page);
  };
  const visiblePage = allowed[activePage] && !hasPermission(allowed[activePage]) ? "dashboard" : activePage;
  const render = () => {
    if (visiblePage === "dashboard") return <Dashboard onViewDevice={openDevice} onNavigate={navigateToPage} />;
    if (visiblePage === "topology") return <Topology onViewDevice={openDevice} />;
    if (visiblePage === "devices") return <DeviceManagement onViewDevice={openDevice} />;
    if (visiblePage === "device-details") return <DeviceDetails deviceId={selectedDevice?.id} device={selectedDevice} onBack={() => setActivePage(previousPage)} backLabel={previousPage === "topology" ? "Back to topology" : previousPage === "dashboard" ? "Back to dashboard" : "Back to inventory"} />;
    if (visiblePage === "alerts") return <AlertsAndIncidents />;
    if (visiblePage === "monitoring") return <MonitoringRules />;
    if (visiblePage === "automation") return <AutomationManagement />;
    if (visiblePage === "users") return <UserManagement />;
    if (visiblePage === "security") return <SecurityCenter embedded />;
    return <Dashboard onViewDevice={openDevice} onNavigate={navigateToPage} />;
  };
  return <Layout title={titleMap[visiblePage] || "Dashboard"} activePage={visiblePage === "device-details" ? previousPage : visiblePage} onNavigate={navigateToPage} onLogout={async () => { await logout(); navigate("/login", { replace: true }); }}>{render()}</Layout>;
}

function AppRoutes() {
  const { user, loading, onboardingRequired, mfaRequired } = useAuth();
  const authenticatedHome = onboardingRequired ? "/company-onboarding" : mfaRequired ? "/security" : "/";
  return <Routes>
    <Route path="/login" element={user ? <Navigate to={authenticatedHome} replace /> : <Login />} />
    <Route path="/signup" element={user ? <Navigate to={authenticatedHome} replace /> : <SignUp />} />
    <Route path="/auth/callback" element={<AuthCallback />} />
    <Route path="/forgot-password" element={<ForgotPassword />} />
    <Route path="/reset-password" element={<ResetPassword />} />
    <Route path="/accept-invite" element={<AcceptInvite />} />
    <Route path="/security" element={loading && !user ? <div className="login-page" role="status">Loading your account…</div> : user ? <SecurityCenter /> : <Navigate to="/login" replace />} />
    <Route path="/company-onboarding" element={loading && !user ? <div className="login-page" role="status">Loading your account…</div> : user && onboardingRequired ? <CompanyOnboarding /> : user ? <Navigate to="/" replace /> : <Navigate to="/login" replace />} />
    <Route path="/*" element={loading && !user ? <div className="login-page" role="status">Loading your account…</div> : user ? <ProtectedApp /> : <Navigate to="/login" replace />} />
  </Routes>;
}

export default function App() { return <BrowserRouter><AuthProvider><AppRoutes /></AuthProvider></BrowserRouter>; }
