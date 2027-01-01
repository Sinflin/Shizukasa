function dbNameFor(phone) {
  return `shizukasa-e2ee-${phone}`;
}

export function openKeyStore(phone) {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(dbNameFor(phone), 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains("identity")) {
        db.createObjectStore("identity", { keyPath: "id" });
      }
      if (!db.objectStoreNames.contains("peers")) {
        db.createObjectStore("peers", { keyPath: "phone" });
      }
      if (!db.objectStoreNames.contains("sessions")) {
        db.createObjectStore("sessions", { keyPath: "peer" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function withStore(phone, storeName, mode, fn) {
  return openKeyStore(phone).then(
    (db) =>
      new Promise((resolve, reject) => {
        const tx = db.transaction(storeName, mode);
        const store = tx.objectStore(storeName);
        const req = fn(store);
        let result;
        req.onsuccess = () => {
          result = req.result;
        };
        tx.oncomplete = () => {
          db.close();
          resolve(result ?? null);
        };
        tx.onerror = () => {
          db.close();
          reject(tx.error);
        };
        tx.onabort = () => {
          db.close();
          reject(tx.error || new Error("IndexedDB transaction aborted"));
        };
      })
  );
}

export function getIdentity(phone) {
  return withStore(phone, "identity", "readonly", (s) => s.get("self"));
}

export function saveIdentity(phone, record) {
  return withStore(phone, "identity", "readwrite", (s) => s.put({ id: "self", ...record }));
}

export function getPeer(phone, peerPhone) {
  return withStore(phone, "peers", "readonly", (s) => s.get(peerPhone));
}

export function savePeer(phone, peerRecord) {
  return withStore(phone, "peers", "readwrite", (s) => s.put(peerRecord));
}

export function getSession(phone, peerPhone) {
  return withStore(phone, "sessions", "readonly", (s) => s.get(peerPhone));
}

export function saveSession(phone, sessionRecord) {
  return withStore(phone, "sessions", "readwrite", (s) => s.put(sessionRecord));
}

// Atomically updates peer TOFU fingerprint and clears old session chains on key acceptance.
export function acceptPeerKeyReset(phone, peerRecord) {
  return openKeyStore(phone).then(
    (db) =>
      new Promise((resolve, reject) => {
        const tx = db.transaction(["peers", "sessions"], "readwrite");
        tx.objectStore("peers").put(peerRecord);
        tx.objectStore("sessions").delete(peerRecord.phone);
        tx.oncomplete = () => {
          db.close();
          resolve();
        };
        tx.onerror = () => {
          db.close();
          reject(tx.error);
        };
      })
  );
}

// Forgets this device's identity and the sessions derived from it. Contacts' pinned
// keys must survive: without them the next key the server hands out would be trusted
// as if it were the first. They need comparing again, as safety numbers cover both keys.
export function resetIdentity(phone) {
  return openKeyStore(phone).then(
    (db) =>
      new Promise((resolve, reject) => {
        const tx = db.transaction(["identity", "sessions", "peers"], "readwrite");
        tx.objectStore("identity").clear();
        tx.objectStore("sessions").clear();
        const peers = tx.objectStore("peers");
        const req = peers.getAll();
        req.onsuccess = () => {
          for (const peer of req.result) peers.put({ ...peer, verified: false });
        };
        tx.oncomplete = () => {
          db.close();
          resolve();
        };
        tx.onerror = tx.onabort = () => {
          db.close();
          reject(tx.error || new Error("IndexedDB transaction aborted"));
        };
      })
  );
}
