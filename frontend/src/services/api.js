import { getSupabaseClient } from "./supabaseClient.js";

const VITE_ENV = import.meta.env || {};
const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "::1"]);
const API_REQUEST_TIMEOUT_MS = 20000;
let verifiedAccessToken = "";
let refreshSessionPromise = null;

function tokenAssuranceLevel(accessToken) {
  try {
    const payload = accessToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = payload.padEnd(Math.ceil(payload.length / 4) * 4, "=");
    return JSON.parse(atob(padded)).aal || "aal1";
  } catch {
    return "aal1";
  }
}

export function setVerifiedAccessToken(token = "") {
  verifiedAccessToken = typeof token === "string" ? token : "";
}

function preferredAal2Token(...tokens) {
  return tokens.find((token) => token && tokenAssuranceLevel(token) === "aal2") || "";
}

function refreshSupabaseSession(client) {
  if (!refreshSessionPromise) {
    refreshSessionPromise = client.auth.refreshSession().finally(() => {
      refreshSessionPromise = null;
    });
  }
  return refreshSessionPromise;
}

function resolveApiBaseUrl() {
  const configuredUrl = VITE_ENV.VITE_API_BASE_URL || "http://localhost:5050";
  if (typeof window === "undefined") return configuredUrl.replace(/\/+$/, "");

  const browserHostname = window.location.hostname.toLowerCase();
  const configuredLocalHost = /^https?:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:[/?#]|$)/i
    .test(configuredUrl);
  if (configuredLocalHost && !LOCAL_HOSTS.has(browserHostname)) {
    const urlHostname = browserHostname.includes(":") && !browserHostname.startsWith("[")
      ? `[${browserHostname}]`
      : browserHostname;
    return `http://${urlHostname}:5050`;
  }

  return configuredUrl.replace(/\/+$/, "");
}

const API_BASE_URL = resolveApiBaseUrl();

function apiError(payload, status) {
  const error = new Error(payload.error?.message || payload.error || payload.message || `Request failed (${status})`);
  error.status = status;
  error.code = payload.error?.code;
  return error;
}

export function getAuthHeaders(options = {}, accessToken = "") {
  const headers = new Headers(options.headers || {});
  if (options.body !== undefined) headers.set("Content-Type", "application/json");
  const token = accessToken || verifiedAccessToken;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (!headers.has("X-Request-ID") && globalThis.crypto?.randomUUID) {
    headers.set("X-Request-ID", globalThis.crypto.randomUUID());
  }
  return headers;
}

async function send(path, options, accessToken, signal) {
  const {
    accessToken: _ignoredAccessToken,
    timeoutMs: _ignoredTimeoutMs,
    ...fetchOptions
  } = options;
  const headers = getAuthHeaders(fetchOptions, accessToken);
  try {
    return await fetch(`${API_BASE_URL}${path}`, { ...fetchOptions, headers, signal });
  } catch (requestError) {
    if (signal.aborted || !(requestError instanceof TypeError)) throw requestError;
    const networkError = new Error(`Backend API is unreachable at ${API_BASE_URL}: ${requestError.message}`);
    networkError.code = "network_error";
    throw networkError;
  }
}

export async function apiRequest(path, options = {}) {
  const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
    ? Math.min(options.timeoutMs, 120000)
    : API_REQUEST_TIMEOUT_MS;
  const controller = new AbortController();
  const externalSignal = options.signal;
  const abortFromExternalSignal = () => controller.abort(externalSignal.reason);
  if (externalSignal?.aborted) controller.abort(externalSignal.reason);
  else externalSignal?.addEventListener("abort", abortFromExternalSignal, { once: true });

  let timeoutId;
  let timedOut = false;
  const request = async () => {
    const client = getSupabaseClient();
    const knownAal2Token = preferredAal2Token(options.accessToken, verifiedAccessToken);
    let sessionToken = "";
    try {
      const { data, error: sessionError } = await client.auth.getSession();
      if (sessionError) {
        if (!knownAal2Token) {
          throw new Error(sessionError.message || "Could not restore the Supabase session.");
        }
      } else {
        sessionToken = data?.session?.access_token || "";
      }
    } catch (sessionError) {
      if (!knownAal2Token) throw sessionError;
    }
    const accessToken = preferredAal2Token(
      sessionToken,
      options.accessToken,
      verifiedAccessToken,
    ) || options.accessToken || sessionToken || verifiedAccessToken;
    if (!accessToken) {
      const error = new Error("Sign in to continue.");
      error.status = 401; error.code = "missing_session";
      throw error;
    }

    let response;
    try {
      response = await send(path, options, accessToken, controller.signal);
    } catch (requestError) {
      if (requestError?.code !== "network_error" || controller.signal.aborted) throw requestError;
      const { data: activeData, error: activeSessionError } = await client.auth.getSession();
      const activeToken = activeData?.session?.access_token || "";
      const retryToken = preferredAal2Token(activeToken, verifiedAccessToken, accessToken)
        || activeToken || verifiedAccessToken || accessToken;
      if (activeSessionError && !retryToken) throw requestError;
      response = await send(path, options, retryToken, controller.signal);
    }

    if (response.status === 401) {
      const { data: currentData } = await client.auth.getSession();
      const currentToken = currentData?.session?.access_token || "";
      let retryToken = preferredAal2Token(currentToken, verifiedAccessToken, accessToken);
      if (!retryToken) retryToken = currentToken;
      if (!retryToken || retryToken === accessToken) {
        const refreshed = await refreshSupabaseSession(client);
        const refreshedToken = !refreshed.error ? refreshed.data?.session?.access_token : "";
        retryToken = preferredAal2Token(refreshedToken, verifiedAccessToken, accessToken)
          || refreshedToken;
      }
      if (!retryToken) {
        const { data: activeData } = await client.auth.getSession();
        const sessionToken = activeData?.session?.access_token || "";
        retryToken = preferredAal2Token(sessionToken, verifiedAccessToken, accessToken)
          || sessionToken || verifiedAccessToken;
      }
      if (!retryToken) {
        throw apiError({ error: { code: "session_expired", message: "Your session expired. Sign in again." } }, 401);
      }
      if (tokenAssuranceLevel(retryToken) === "aal2") verifiedAccessToken = retryToken;
      response = await send(path, options, retryToken, controller.signal);
    }

    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw apiError(payload, response.status);
    return payload;
  };

  const timeout = new Promise((_, reject) => {
    timeoutId = setTimeout(() => {
      timedOut = true;
      controller.abort();
      reject(new Error(`Backend API request timed out after ${timeoutMs}ms.`));
    }, timeoutMs);
  });

  try {
    return await Promise.race([request(), timeout]);
  } catch (requestError) {
    if (timedOut) throw new Error(`Backend API request timed out after ${timeoutMs}ms.`);
    throw requestError;
  } finally {
    clearTimeout(timeoutId);
    externalSignal?.removeEventListener("abort", abortFromExternalSignal);
  }
}

export function listData(payload) {
  if (Array.isArray(payload.data)) return payload.data;
  if (Array.isArray(payload.devices)) return payload.devices;
  throw new Error("The API response did not contain a list.");
}

export function resourceData(payload) {
  return payload.data;
}

export function queryString(values = {}) {
  const params = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") params.set(key, value);
  });
  const query = params.toString();
  return query ? `?${query}` : "";
}
