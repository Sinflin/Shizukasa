// Client-side session plumbing with no DOM access, so it runs under node:test:
// stored-session migration, per-peer locking, and reconnect-after-expiry.

import { importRootKey } from "./crypto.js";

const RETRY_BASE_MS = 1000;
const RETRY_MAX_MS = 30000;

function isBytes(value, length) {
  return value instanceof Uint8Array && value.length === length;
}

// Validates a record loaded from IndexedDB. Returns null when it cannot be used
// (missing, v1 format, damaged) and the caller must derive a fresh session.
// Early v2 records held the root key as raw bytes; those are upgraded rather than
// re-derived, because dropping recvEpochs would let old messages be replayed.
export async function prepareStoredSession(stored) {
  if (
    !stored ||
    !isBytes(stored.sendEpoch, 16) ||
    !isBytes(stored.sendChain, 32) ||
    !Number.isInteger(stored.sendCounter) ||
    !stored.recvEpochs ||
    typeof stored.recvEpochs !== "object"
  ) {
    return null;
  }
  if (isBytes(stored.rootKey, 32)) {
    const rootKey = await importRootKey(stored.rootKey);
    return { session: { ...stored, rootKey }, upgraded: true };
  }
  if (stored.rootKey?.algorithm?.name !== "HKDF") return null;
  return { session: stored, upgraded: false };
}

// Serializes ratchet work per peer. runExclusive() additionally waits for every
// task already queued and holds back later ones, so a key reset can't interleave
// with an encrypt/decrypt that would write the old session back afterwards.
// Do not call either function from inside a locked task: it would wait on itself.
export function createPeerLocks() {
  const tails = new Map();
  let gate = Promise.resolve();

  function withPeerLock(peer, fn) {
    const next = Promise.all([gate, tails.get(peer)]).then(() => fn());
    tails.set(peer, next.catch(() => {}));
    return next;
  }

  function runExclusive(fn) {
    const next = Promise.all([gate, ...tails.values()]).then(() => fn());
    gate = next.catch(() => {});
    return next;
  }

  return { withPeerLock, runExclusive };
}

// Reconnects after the server rejects or expires the access token. Only a refresh
// token the server really refused ends the session; anything else is retried with
// backoff. At most one attempt is waiting or running at a time.
export function createAuthRecovery({
  refresh,
  connect,
  onSessionInvalid,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (t) => clearTimeout(t),
}) {
  let run = null; // identity of the active attempt; replaced by cancel()
  let timer = null;
  let failures = 0; // attempts since the socket last came online

  function recover() {
    if (run) return;
    const current = {};
    run = current;
    const delay = failures === 0 ? 0 : Math.min(RETRY_BASE_MS * 2 ** (failures - 1), RETRY_MAX_MS);
    failures += 1;
    timer = setTimer(async () => {
      timer = null;
      try {
        await refresh();
      } catch (err) {
        if (run !== current) return;
        run = null;
        if (err?.sessionInvalid === true) onSessionInvalid();
        else recover();
        return;
      }
      if (run !== current) return;
      run = null;
      connect();
    }, delay);
  }

  function cancel() {
    if (timer !== null) clearTimer(timer);
    timer = null;
    run = null;
    failures = 0;
  }

  function markOnline() {
    failures = 0;
  }

  return { recover, cancel, markOnline };
}
