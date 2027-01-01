// Run with: node --test
import test from "node:test";
import assert from "node:assert/strict";
import { resetIdentity } from "./keystore.js";

// Just enough IndexedDB for one transaction over in-memory stores.
function fakeIndexedDb(stores) {
  const later = (target, handler) => queueMicrotask(() => target[handler]?.());
  const db = {
    close() {},
    transaction(names) {
      const tx = {
        objectStore(name) {
          assert.ok(names.includes(name), `${name} is not part of the transaction`);
          const { key, rows } = stores[name];
          return {
            clear: () => rows.clear(),
            put: (row) => rows.set(row[key], row),
            getAll() {
              const req = { result: [...rows.values()] };
              later(req, "onsuccess");
              return req;
            },
          };
        },
      };
      setTimeout(() => tx.oncomplete?.());
      return tx;
    },
  };
  return {
    open() {
      const req = { result: db };
      later(req, "onsuccess");
      return req;
    },
    deleteDatabase() {
      throw new Error("a reset must not delete the contacts' pinned keys");
    },
  };
}

test("resetting keys keeps contacts' pinned keys but asks to verify them again", async (t) => {
  const store = (key, ...rows) => ({ key, rows: new Map(rows.map((r) => [r[key], r])) });
  const stores = {
    identity: store("id", { id: "self" }),
    sessions: store("peer", { peer: "+15550000002" }),
    peers: store("phone", { phone: "+15550000002", fingerprint: "abc", publicB64: "key", keyVersion: 3, verified: true }),
  };
  globalThis.indexedDB = fakeIndexedDb(stores);
  t.after(() => delete globalThis.indexedDB);

  await resetIdentity("+15550000001");

  assert.equal(stores.identity.rows.size, 0);
  assert.equal(stores.sessions.rows.size, 0);
  assert.deepEqual(stores.peers.rows.get("+15550000002"), {
    phone: "+15550000002",
    fingerprint: "abc",
    publicB64: "key",
    keyVersion: 3,
    verified: false,
  });
});
