import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { clearPendingCompanyRegistration, getCurrentIdentity, revokeCurrentSession, signIn } from "../services/authService.js";
import { getSupabaseClient, supabaseConfigured } from "../services/supabaseClient.js";
import { apiRequest, resourceData, setVerifiedAccessToken } from "../services/api.js";

const AuthContext = createContext(null);

function tokenAssuranceLevel(accessToken) {
  try {
    const payload = accessToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = payload.padEnd(Math.ceil(payload.length / 4) * 4, "=");
    return JSON.parse(atob(padded)).aal || "aal1";
  } catch {
    return "aal1";
  }
}

export function AuthProvider({ children }) {
  const [identity, setIdentity] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const signOutEpoch = useRef(0);
  const auditedSessions = useRef(new Set());
  const inFlightIdentityRef = useRef(null);
  const inFlightTokenRef = useRef("");
  const resolvedTokenRef = useRef("");
  const resolvedIdentityRef = useRef(null);
  const verifiedSessionRef = useRef(null);
  const isLoggingInRef = useRef(false);
  const logoutRequestedRef = useRef(false);

  const clearIdentity = useCallback((message = "") => {
    signOutEpoch.current += 1;
    inFlightIdentityRef.current = null;
    inFlightTokenRef.current = "";
    resolvedTokenRef.current = "";
    resolvedIdentityRef.current = null;
    verifiedSessionRef.current = null;
    setVerifiedAccessToken("");
    setIdentity(null); setError(message); setLoading(false);
  }, []);

  const loadIdentity = useCallback((sessionOrOptions = null) => {
    const hasWrapper = Boolean(sessionOrOptions && typeof sessionOrOptions === "object" && ("force" in sessionOrOptions || "session" in sessionOrOptions));
    const force = hasWrapper ? Boolean(sessionOrOptions.force) : false;
    const targetSession = hasWrapper ? sessionOrOptions.session : sessionOrOptions;
    const token = typeof targetSession === "string"
      ? targetSession
      : targetSession?.access_token || targetSession?.token || "";
    const tokenAal = token ? tokenAssuranceLevel(token) : "";

    if (
      !isLoggingInRef.current
      && verifiedSessionRef.current?.aal === "aal2"
      && token
      && tokenAal !== "aal2"
      && resolvedIdentityRef.current?.user
    ) {
      return Promise.resolve(resolvedIdentityRef.current);
    }

    if (token && inFlightIdentityRef.current && inFlightTokenRef.current === token) {
      return inFlightIdentityRef.current;
    }
    if (!force && token) {
      if (resolvedTokenRef.current === token && resolvedIdentityRef.current?.user) {
        setIdentity(resolvedIdentityRef.current);
        setError("");
        setLoading(false);
        return Promise.resolve(resolvedIdentityRef.current);
      }
    } else if (!force && inFlightIdentityRef.current) {
      return inFlightIdentityRef.current;
    }

    const epochAtStart = signOutEpoch.current;
    let sharedRequest;
    sharedRequest = (async () => {
      try {
        const result = token
          ? resourceData(await apiRequest("/api/auth/me", { accessToken: token }))
          : await getCurrentIdentity();
        if (!result?.user) {
          throw new Error("The account information response was empty.");
        }
        if (
          !isLoggingInRef.current
          && verifiedSessionRef.current?.aal === "aal2"
          && result.mfa_required === true
          && resolvedIdentityRef.current?.user
        ) {
          return resolvedIdentityRef.current;
        }
        if (isLoggingInRef.current || signOutEpoch.current === epochAtStart) {
          resolvedTokenRef.current = token;
          resolvedIdentityRef.current = result;
          if (token) {
            setVerifiedAccessToken(token);
            verifiedSessionRef.current = {
              token,
              aal: tokenAal || "aal1",
              userId: result.user.id,
              mfaRequired: Boolean(result.mfa_required),
            };
          }
          setIdentity(result);
          if (!result?.onboarding_required) clearPendingCompanyRegistration();
          setError(""); setLoading(false);
        }
        return result;
      } catch (requestError) {
        if (isLoggingInRef.current || signOutEpoch.current === epochAtStart) {
          if (!isLoggingInRef.current && resolvedIdentityRef.current?.user) {
            setError(requestError.message || "Unable to refresh account details.");
            setLoading(false);
          } else {
            resolvedTokenRef.current = "";
            resolvedIdentityRef.current = null;
            verifiedSessionRef.current = null;
            setVerifiedAccessToken("");
            setIdentity(null);
            setError(requestError.message || "Unable to load account details.");
            setLoading(false);
          }
        }
        throw requestError;
      }
    })().finally(() => {
      if (inFlightIdentityRef.current === sharedRequest) {
        inFlightIdentityRef.current = null;
        inFlightTokenRef.current = "";
      }
    });
    inFlightIdentityRef.current = sharedRequest;
    inFlightTokenRef.current = token;
    return sharedRequest;
  }, []);

  useEffect(() => {
    if (!supabaseConfigured()) {
      clearIdentity("Authentication is not configured. Add the Supabase URL and publishable key.");
      return undefined;
    }
    let active = true;
    const pendingTimers = new Set();
    const client = getSupabaseClient();
    const { data: { subscription } } = client.auth.onAuthStateChange((event, session) => {
      if (!active) return;
      if (event === "SIGNED_OUT") {
        const timerId = window.setTimeout(() => {
          pendingTimers.delete(timerId);
          if (!active || isLoggingInRef.current) return;
          void client.auth.getSession().then(({ data, error: sessionError }) => {
            if (!active || isLoggingInRef.current) return;
            if (sessionError) {
              if (resolvedIdentityRef.current?.user) {
                setError(sessionError.message);
                setLoading(false);
              }
              return;
            }
            if (data.session) {
              logoutRequestedRef.current = false;
              void loadIdentity(data.session).catch(() => {});
              return;
            }
            const refreshTokenExpired = !logoutRequestedRef.current && !data.session;
            if (logoutRequestedRef.current || refreshTokenExpired) clearIdentity("");
          }).catch((sessionError) => {
            if (!active || isLoggingInRef.current || !resolvedIdentityRef.current?.user) return;
            setError(sessionError.message || "Unable to verify the current session.");
            setLoading(false);
          });
        }, 0);
        pendingTimers.add(timerId);
      } else if (!session) {
        if (
          !isLoggingInRef.current
          && !inFlightIdentityRef.current
          && !verifiedSessionRef.current
          && !resolvedIdentityRef.current?.user
        ) {
          clearIdentity("");
        }
      } else if ([
        "INITIAL_SESSION",
        "SIGNED_IN",
        "TOKEN_REFRESHED",
        "USER_UPDATED",
        "MFA_CHALLENGE_VERIFIED",
      ].includes(event)) {
        const token = session?.access_token || "";
        if (
          !isLoggingInRef.current
          && verifiedSessionRef.current?.aal === "aal2"
          && token
          && tokenAssuranceLevel(token) !== "aal2"
        ) {
          return;
        }
        let auditSessionId = "";
        if (event === "SIGNED_IN" && token) {
          try {
            auditSessionId = JSON.parse(atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))).session_id || "";
          } catch { /* malformed tokens are rejected by Flask */ }
          if (auditSessionId && !auditedSessions.current.has(auditSessionId)) {
            auditedSessions.current.add(auditSessionId);
          } else {
            auditSessionId = "";
          }
        }
        const alreadyTracked = Boolean(token) && (
          inFlightTokenRef.current === token || resolvedTokenRef.current === token
        );
        const hasAuthenticatedUser = Boolean(resolvedIdentityRef.current?.user);
        const keepCurrentView = event === "TOKEN_REFRESHED" || event === "MFA_CHALLENGE_VERIFIED";
        if (!alreadyTracked && !isLoggingInRef.current && !keepCurrentView && !hasAuthenticatedUser) {
          setLoading(true);
        }
        const timerId = window.setTimeout(() => {
          pendingTimers.delete(timerId);
          if (!active) return;
          const identityRequest = loadIdentity(session);
          if (auditSessionId) {
            void identityRequest.then((result) => result
              ? apiRequest("/api/auth/security-events", {
                method: "POST",
                accessToken: token,
                body: JSON.stringify({ event: "login_succeeded" }),
              })
              : undefined).catch(() => {});
          } else {
            void identityRequest.catch(() => {});
          }
        }, 0);
        pendingTimers.add(timerId);
      }
    });
    void client.auth.getSession().then(({ data, error: sessionError }) => {
      if (!active || isLoggingInRef.current) return;
      if (sessionError || !data.session) {
        if (!verifiedSessionRef.current) clearIdentity(sessionError?.message || "");
      } else {
        const sessionToken = data.session.access_token || "";
        if (
          verifiedSessionRef.current?.aal === "aal2"
          && sessionToken
          && tokenAssuranceLevel(sessionToken) !== "aal2"
        ) {
          return;
        }
        void loadIdentity(data.session).catch(() => {});
      }
    }).catch((sessionError) => {
      if (!active || isLoggingInRef.current || verifiedSessionRef.current) return;
      clearIdentity(sessionError.message);
    });
    return () => {
      active = false;
      pendingTimers.forEach((timerId) => window.clearTimeout(timerId));
      pendingTimers.clear();
      subscription.unsubscribe();
    };
  }, [clearIdentity, loadIdentity]);

  const login = useCallback(async (email, password) => {
    logoutRequestedRef.current = false;
    isLoggingInRef.current = true;
    setError(""); setLoading(true);
    try {
      const session = await signIn(email, password);
      const current = await loadIdentity(session);
      const accountStatus = current?.user?.account_status ?? current?.account_status;
      if (["suspended", "disabled"].includes(String(accountStatus).toLowerCase())) {
        clearIdentity("This account is not enabled for NetOps360. Contact an administrator.");
        try { await getSupabaseClient().auth.signOut({ scope: "local" }); } catch { /* local state is already cleared */ }
        throw new Error("This account is not enabled for NetOps360. Contact an administrator.");
      }
      if (!current?.user) throw new Error("The account information response was empty.");
      return current;
    } catch (loginError) {
      setError(loginError.message || "Sign-in failed."); setLoading(false);
      throw loginError;
    } finally {
      isLoggingInRef.current = false;
    }
  }, [clearIdentity, loadIdentity]);

  const refreshIdentity = useCallback(
    (explicitSession = null) => loadIdentity({ session: explicitSession, force: true }),
    [loadIdentity],
  );

  const logout = useCallback(async ({ revoke = true } = {}) => {
    isLoggingInRef.current = false;
    logoutRequestedRef.current = true;
    setError("");
    try {
      if (revoke) {
        await revokeCurrentSession();
      } else {
        const { error: signOutError } = await getSupabaseClient().auth.signOut({ scope: "local" });
        if (signOutError) throw new Error("The current Supabase session could not be cleared.");
      }
      clearIdentity("");
    }
    catch (logoutError) { clearIdentity(logoutError.message); throw logoutError; }
  }, [clearIdentity]);

  const permissions = identity?.permissions || [];
  const value = useMemo(() => ({
    user: identity?.user || null,
    onboardingRequired: Boolean(identity?.onboarding_required),
    invitationRequired: Boolean(identity?.invitation_required),
    mfaRequired: Boolean(identity?.mfa_required),
    roles: identity?.roles || [],
    permissions,
    loading,
    error,
    login,
    logout,
    hasPermission: (permission) => permissions.includes("*") || permissions.includes(permission),
    refreshIdentity,
  }), [identity, permissions, loading, error, login, logout, refreshIdentity]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used inside AuthProvider.");
  return value;
}
