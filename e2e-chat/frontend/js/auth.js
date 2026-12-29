// Talks to the /auth/* REST endpoints and manages token storage.
// No DOM, no WebSocket — pure network + storage logic.

import { apiBase } from "./api-base.js";
import { normalizeOtp, normalizePhone, extractErrorMessage } from "./phone.js";

export { apiBase };

// fetch() rejects with a bare TypeError ("Failed to fetch") when the server is
// down, or the request is blocked by CORS or the CSP.
async function request(url, options) {
  try {
    return await fetch(url, options);
  } catch (err) {
    if (err instanceof TypeError) {
      throw new Error("Can't reach the server — check your connection and try again");
    }
    throw err;
  }
}

function postAuth(path, body) {
  return request(`${apiBase()}/auth/${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

async function toError(res, fallback) {
  const err = await res.json().catch(() => ({}));
  return new Error(extractErrorMessage(err, fallback));
}

// ─── Auth endpoints ──────────────────────────────────────────

export async function requestOtp(phoneNumber) {
  const res = await postAuth("request-otp", { phone_number: normalizePhone(phoneNumber) });
  if (!res.ok) throw await toError(res, "Failed to request OTP");
  return res.json(); // { message, otp_dev_only }
}

export async function verifyOtp(phoneNumber, otp) {
  const phone = normalizePhone(phoneNumber);
  const res = await postAuth("verify-otp", { phone_number: phone, otp: normalizeOtp(otp) });
  if (!res.ok) throw await toError(res, "Invalid or expired OTP");
  const tokens = await res.json();
  storeTokens(tokens);
  // Store the normalized phone — WS frames and /users/{phone}/key expect the
  // strict backend format, and add-contact comparisons rely on a stable identity.
  sessionStorage.setItem("shizukasa_phone", phone);
  return tokens;
}

function sessionInvalidError(message) {
  const err = new Error(message);
  err.sessionInvalid = true;
  return err;
}

let refreshInFlight = null;

// Concurrent callers share one request: refresh tokens are single-use, and the
// server treats a second use as theft and revokes the whole session.
//
// Rejects with err.sessionInvalid === true only when the user has to sign in
// again. Any other rejection (offline, 5xx) leaves the session usable.
export function refreshAccessToken() {
  if (!refreshInFlight) {
    refreshInFlight = doRefresh().finally(() => {
      refreshInFlight = null;
    });
  }
  return refreshInFlight;
}

async function doRefresh() {
  const refreshToken = getRefreshToken();
  if (!refreshToken) throw sessionInvalidError("Not authenticated");

  const res = await postAuth("refresh", { refresh_token: refreshToken });
  const tokens = res.ok ? await res.json() : null;

  if (getRefreshToken() !== refreshToken) {
    // The user logged out or signed in again meanwhile; this result is stale.
    if (tokens) revoke(tokens.refresh_token);
    throw new Error("Session changed while refreshing");
  }
  if (res.status === 401) {
    clearSession();
    throw sessionInvalidError("Session expired — please log in again");
  }
  if (!tokens) throw await toError(res, "Could not refresh the session");

  storeTokens(tokens);
  return tokens;
}

async function revoke(refreshToken) {
  try {
    await postAuth("logout", { refresh_token: refreshToken });
  } catch {
    // Best effort: the local session is gone either way.
  }
}

export async function logout() {
  const refreshToken = getRefreshToken();
  // Clear first, so a refresh finishing during the request can't restore tokens.
  clearSession();
  if (refreshToken) await revoke(refreshToken);
}

// ─── Token storage ───────────────────────────────────────────
// Backend TokenResponse: { access_token, refresh_token, token_type }

function storeTokens({ access_token, refresh_token, token_type }) {
  sessionStorage.setItem("shizukasa_access_token", access_token);
  sessionStorage.setItem("shizukasa_refresh_token", refresh_token);
  if (token_type) {
    sessionStorage.setItem("shizukasa_token_type", token_type);
  }
}

export function getAccessToken() {
  return sessionStorage.getItem("shizukasa_access_token");
}

function getRefreshToken() {
  return sessionStorage.getItem("shizukasa_refresh_token");
}

export function getStoredPhoneNumber() {
  return sessionStorage.getItem("shizukasa_phone");
}

export function isLoggedIn() {
  return !!getAccessToken();
}

export function clearSession() {
  sessionStorage.removeItem("shizukasa_access_token");
  sessionStorage.removeItem("shizukasa_refresh_token");
  sessionStorage.removeItem("shizukasa_token_type");
  sessionStorage.removeItem("shizukasa_phone");
}

// ─── Authenticated fetch helper ──────────────────────────────
// Wraps fetch() with the Authorization: Bearer header that the
// backend's OAuth2PasswordBearer (dependencies.py) expects.
// Automatically retries once with a refreshed token on 401.

export async function authedFetch(url, options = {}) {
  const token = getAccessToken();
  if (!token) throw sessionInvalidError("Not authenticated");

  const send = (accessToken) =>
    request(url, { ...options, headers: { ...options.headers, Authorization: `Bearer ${accessToken}` } });

  const res = await send(token);
  if (res.status !== 401) return res;

  // Another request may already have replaced the token this one was sent with.
  if (getAccessToken() === token) await refreshAccessToken();
  const newToken = getAccessToken();
  if (!newToken) throw sessionInvalidError("Not authenticated");
  return send(newToken);
}
