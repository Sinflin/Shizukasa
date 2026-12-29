// Single source for the backend's HTTP and WebSocket URLs.
//
// Local development: page and API run on different ports of the same loopback
// host, so keep that host and use port 8000. The CSP in index.html must list
// each of these URLs; api-base.test.mjs checks that it does.
// Anywhere else: the API is reverse-proxied on the page's own origin, which
// the CSP covers with 'self'.

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1"]);

export function apiBase(loc = globalThis.location) {
  if (loc.protocol === "file:" || !loc.hostname) return "http://localhost:8000";
  if (LOOPBACK_HOSTS.has(loc.hostname)) return `http://${loc.hostname}:8000`;
  return `${loc.protocol}//${loc.host}`;
}

export function wsUrl(loc = globalThis.location) {
  return `${apiBase(loc).replace(/^http/, "ws")}/ws`;
}
