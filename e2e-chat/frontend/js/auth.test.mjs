import test, { beforeEach } from "node:test";
import assert from "node:assert/strict";

const store = new Map();
globalThis.sessionStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
globalThis.location = new URL("http://127.0.0.1:3000/");

const { requestOtp, verifyOtp, refreshAccessToken, authedFetch, logout, isLoggedIn, getAccessToken } =
  await import("./auth.js");

const json = (status, body) => new Response(JSON.stringify(body), { status });
const pair = (n) => ({ access_token: `a${n}`, refresh_token: `r${n}`, token_type: "bearer" });
const refreshOf = () => store.get("shizukasa_refresh_token");
let calls;

function mockFetch(handler) {
  calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const call = {
      path: new URL(url).pathname,
      url,
      body: options.body ? JSON.parse(options.body) : null,
      auth: options.headers?.Authorization,
    };
    calls.push(call);
    return handler(call);
  };
}

function signIn(n = 1) {
  store.set("shizukasa_access_token", `a${n}`);
  store.set("shizukasa_refresh_token", `r${n}`);
  store.set("shizukasa_phone", "+919876543210");
}

beforeEach(() => store.clear());

test("requestOtp and verifyOtp send canonical values to the page's loopback host", async () => {
  mockFetch(({ path }) => json(200, path === "/auth/verify-otp" ? pair(1) : { message: "ok" }));
  await requestOtp("+91 98765 43210");
  await verifyOtp("+91 98765 43210", "123 456");
  assert.equal(calls[0].url, "http://127.0.0.1:8000/auth/request-otp");
  assert.deepEqual(calls[0].body, { phone_number: "+919876543210" });
  assert.deepEqual(calls[1].body, { phone_number: "+919876543210", otp: "123456" });
  assert.equal(store.get("shizukasa_phone"), "+919876543210");
});

test("OTP errors show the server's own explanation", async () => {
  for (const status of [400, 429, 503]) {
    mockFetch(() => json(status, { detail: `reason ${status}` }));
    await assert.rejects(() => requestOtp("+919876543210"), { message: `reason ${status}` });
    await assert.rejects(() => verifyOtp("+919876543210", "123456"), { message: `reason ${status}` });
  }
});

test("a failed connection gives a readable message", async () => {
  mockFetch(() => {
    throw new TypeError("Failed to fetch");
  });
  await assert.rejects(() => requestOtp("+919876543210"), /Can't reach the server/);
});

test("refresh clears the session only when the server rejects the token", async () => {
  signIn();
  mockFetch(() => json(503, { detail: "Service unavailable" }));
  await assert.rejects(refreshAccessToken, (err) => !err.sessionInvalid);
  assert.ok(isLoggedIn());

  mockFetch(() => {
    throw new TypeError("Failed to fetch");
  });
  await assert.rejects(refreshAccessToken, (err) => !err.sessionInvalid);
  assert.ok(isLoggedIn());

  mockFetch(() => json(401, { detail: "Invalid refresh token" }));
  await assert.rejects(refreshAccessToken, (err) => err.sessionInvalid === true);
  assert.ok(!isLoggedIn());
});

test("concurrent refreshes, direct and via authedFetch, use the refresh token once", async () => {
  signIn();
  mockFetch(({ path, auth }) => {
    if (path === "/auth/refresh") return json(200, pair(2));
    return json(auth === "Bearer a2" ? 200 : 401, {});
  });
  const [r1, r2] = await Promise.all([
    authedFetch("http://127.0.0.1:8000/contacts/"),
    authedFetch("http://127.0.0.1:8000/users/me/settings"),
    refreshAccessToken(),
  ]);
  assert.equal(r1.status, 200);
  assert.equal(r2.status, 200);
  assert.equal(calls.filter((c) => c.path === "/auth/refresh").length, 1);
});

test("a late 401 for an already replaced access token retries without another refresh", async () => {
  signIn();
  mockFetch(({ auth }) => {
    if (auth === "Bearer a1") {
      signIn(2); // another request finished refreshing meanwhile
      return json(401, {});
    }
    return json(200, {});
  });
  assert.equal((await authedFetch("http://127.0.0.1:8000/contacts/")).status, 200);
  assert.equal(calls.filter((c) => c.path === "/auth/refresh").length, 0);
});

test("a refresh finishing after logout does not sign the user back in, and its token is revoked", async () => {
  signIn();
  let release;
  const gate = new Promise((resolve) => (release = resolve));
  mockFetch(async ({ path }) => {
    if (path === "/auth/refresh") {
      await gate;
      return json(200, pair(2));
    }
    return json(200, {});
  });
  const refreshing = refreshAccessToken();
  await logout();
  release();
  await assert.rejects(refreshing, (err) => !err.sessionInvalid);
  assert.equal(getAccessToken(), null);
  const revoked = calls.filter((c) => c.path === "/auth/logout").map((c) => c.body.refresh_token);
  assert.deepEqual(revoked.sort(), ["r1", "r2"]);
});

test("a refresh rejected after a new login leaves the new session alone", async () => {
  signIn();
  mockFetch(() => {
    signIn(5);
    return json(401, {});
  });
  await assert.rejects(refreshAccessToken, (err) => !err.sessionInvalid);
  assert.equal(refreshOf(), "r5");
});

test("logout clears the local session even when the server is unreachable", async () => {
  signIn();
  mockFetch(() => {
    throw new TypeError("Failed to fetch");
  });
  await logout();
  assert.ok(!isLoggedIn());
});

test("authedFetch says the session expired only when it did", async () => {
  signIn();
  mockFetch(({ path }) => json(path === "/auth/refresh" ? 503 : 401, {}));
  await assert.rejects(
    () => authedFetch("http://127.0.0.1:8000/contacts/"),
    (err) => !err.message.startsWith("Session expired")
  );
  assert.ok(isLoggedIn());

  mockFetch(() => json(401, {}));
  await assert.rejects(
    () => authedFetch("http://127.0.0.1:8000/contacts/"),
    (err) => err.message.startsWith("Session expired") && err.sessionInvalid === true
  );
});
