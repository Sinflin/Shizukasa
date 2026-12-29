const MAX_SKIPPED_KEYS = 100;
const MAX_COUNTER_GAP = 1000;
const MAX_RECV_EPOCHS = 5;
const EPOCH_BYTES = 16;
const PAYLOAD_VERSION = 2;
const SAFETY_ITERATIONS = 512;

const PERMANENT_DECRYPT_MESSAGES = new Set([
  "Encrypted payload too short",
  "Unsupported payload version",
  "Replayed or expired counter",
  "Message counter gap too large",
  "Malformed encrypted payload",
  "Retired epoch",
]);

const te = new TextEncoder();
const td = new TextDecoder("utf-8", { fatal: true });

function webCrypto() {
  return globalThis.crypto;
}

function utf8(str) {
  return te.encode(str);
}

function concatBytes(...arrays) {
  const total = arrays.reduce((acc, a) => acc + a.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const a of arrays) {
    out.set(a, offset);
    offset += a.length;
  }
  return out;
}

export function bytesToBase64(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export function base64ToBytes(b64) {
  const binary = atob(b64);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export async function generateIdentity() {
  return webCrypto().subtle.generateKey({ name: "ECDH", namedCurve: "P-256" }, false, ["deriveBits"]);
}

export async function exportPublic(publicKey) {
  const raw = new Uint8Array(await webCrypto().subtle.exportKey("raw", publicKey));
  return bytesToBase64(raw);
}

export async function importPeerPublic(b64) {
  const bytes = base64ToBytes(b64);
  if (bytes.length !== 65 || bytes[0] !== 0x04) {
    throw new Error("Invalid peer P-256 public key");
  }
  return webCrypto().subtle.importKey("raw", bytes, { name: "ECDH", namedCurve: "P-256" }, true, []);
}

// Imports root key bytes as a non-extractable HKDF key. IndexedDB can store the
// CryptoKey itself, so script reading the session record never sees the secret
// that every past and future epoch chain is derived from.
export async function importRootKey(keyBytes) {
  return webCrypto().subtle.importKey("raw", keyBytes, "HKDF", false, ["deriveBits"]);
}

async function hkdfBits(keyOrBytes, salt, infoStr, bitLength = 256) {
  const baseKey = keyOrBytes instanceof Uint8Array ? await importRootKey(keyOrBytes) : keyOrBytes;
  const derived = await webCrypto().subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt, info: utf8(infoStr) },
    baseKey,
    bitLength
  );
  return new Uint8Array(derived);
}

function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export async function deriveChainKey(rootKey, epochBytes, senderPhone, recipientPhone) {
  return hkdfBits(rootKey, epochBytes, `send:${senderPhone}->${recipientPhone}`);
}

export async function deriveSession(myPrivateKey, peerPublicKey, myPhone, peerPhone) {
  const subtle = webCrypto().subtle;
  const sharedBits = new Uint8Array(
    await subtle.deriveBits({ name: "ECDH", public: peerPublicKey }, myPrivateKey, 256)
  );
  const phonesJoined = myPhone < peerPhone ? `${myPhone}|${peerPhone}` : `${peerPhone}|${myPhone}`;
  const salt = new Uint8Array(await subtle.digest("SHA-256", utf8(phonesJoined)));
  const rootBytes = await hkdfBits(sharedBits, salt, "shizukasa-v1-root");
  sharedBits.fill(0);
  const rootKey = await importRootKey(rootBytes);
  rootBytes.fill(0);

  const sendEpoch = webCrypto().getRandomValues(new Uint8Array(EPOCH_BYTES));
  const sendChain = await deriveChainKey(rootKey, sendEpoch, myPhone, peerPhone);

  return {
    rootKey,
    sendEpoch,
    sendChain,
    sendCounter: 0,
    recvEpochs: {},
    retiredEpochs: [],
    epochSeq: 0,
  };
}

async function ratchetStep(chainKeyBytes) {
  const zeroSalt = new Uint8Array(32);
  const messageKey = await hkdfBits(chainKeyBytes, zeroSalt, "msg");
  const nextChain = await hkdfBits(chainKeyBytes, zeroSalt, "chain");
  return { messageKey, nextChain };
}

function buildAad(senderPhone, recipientPhone, epochHex, counter) {
  return utf8(`${senderPhone}||${recipientPhone}||${epochHex}||${counter}`);
}

export async function encryptMessage(session, plaintext, senderPhone, recipientPhone) {
  const counter = session.sendCounter;
  const epochBytes = session.sendEpoch;
  const epochHex = bytesToHex(epochBytes);
  const { messageKey, nextChain } = await ratchetStep(session.sendChain);
  const iv = webCrypto().getRandomValues(new Uint8Array(12));
  const aad = buildAad(senderPhone, recipientPhone, epochHex, counter);

  let ctBytes;
  try {
    const aesKey = await webCrypto().subtle.importKey("raw", messageKey, { name: "AES-GCM" }, false, ["encrypt"]);
    ctBytes = new Uint8Array(
      await webCrypto().subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, aesKey, utf8(plaintext))
    );
  } finally {
    messageKey.fill(0);
  }

  const header = new Uint8Array(1 + EPOCH_BYTES + 4);
  header[0] = PAYLOAD_VERSION;
  header.set(epochBytes, 1);
  new DataView(header.buffer).setUint32(1 + EPOCH_BYTES, counter, false);

  const wire = concatBytes(header, iv, ctBytes);
  return {
    ciphertext: bytesToBase64(wire),
    nextSession: {
      ...session,
      sendChain: nextChain,
      sendCounter: counter + 1,
    },
  };
}

async function decryptWithKey(messageKey, iv, ctBytes, aad) {
  const aesKey = await webCrypto().subtle.importKey("raw", messageKey, { name: "AES-GCM" }, false, ["decrypt"]);
  const plainBuf = await webCrypto().subtle.decrypt({ name: "AES-GCM", iv, additionalData: aad }, aesKey, ctBytes);
  try {
    return td.decode(new Uint8Array(plainBuf));
  } catch {
    // Authentic but not UTF-8: redelivery can never succeed.
    throw new Error("Malformed encrypted payload");
  }
}

function pruneSkippedCache(skipped) {
  const keys = Object.keys(skipped);
  if (keys.length <= MAX_SKIPPED_KEYS) return;
  keys.sort((a, b) => Number(a) - Number(b));
  while (keys.length > MAX_SKIPPED_KEYS) {
    const oldest = keys.shift();
    if (skipped[oldest] instanceof Uint8Array) skipped[oldest].fill(0);
    delete skipped[oldest];
  }
}

// Evicts least-recently-used epochs and returns the updated retired list. The
// chain state is gone after eviction, so the ID must be remembered: otherwise the
// epoch would be re-derived from counter 0 and its old messages accepted again.
// Only epochs that decrypted something reach recvEpochs, so forgeries can't grow it.
function pruneRecvEpochs(recvEpochs, retiredEpochs) {
  const ids = Object.keys(recvEpochs);
  const retired = [...(retiredEpochs || [])];
  if (ids.length <= MAX_RECV_EPOCHS) return retired;
  ids.sort((a, b) => (recvEpochs[a].lastUsed || 0) - (recvEpochs[b].lastUsed || 0));
  while (ids.length > MAX_RECV_EPOCHS) {
    const oldest = ids.shift();
    delete recvEpochs[oldest];
    retired.push(oldest);
  }
  return retired;
}

// Decryption works on a private copy so a rejected message can neither advance
// nor zero key material that still belongs to the caller's session.
function copySkippedKeys(skipped) {
  return Object.fromEntries(Object.entries(skipped || {}).map(([n, key]) => [n, new Uint8Array(key)]));
}

export async function decryptMessage(session, payloadB64, senderPhone, recipientPhone) {
  let wire;
  try {
    wire = base64ToBytes(payloadB64);
  } catch {
    throw new Error("Malformed encrypted payload");
  }
  if (wire.length < 1) {
    throw new Error("Encrypted payload too short");
  }
  if (wire[0] !== PAYLOAD_VERSION) {
    throw new Error("Unsupported payload version");
  }
  if (wire.length < 1 + EPOCH_BYTES + 4 + 12 + 16) {
    throw new Error("Encrypted payload too short");
  }

  const epochBytes = wire.subarray(1, 1 + EPOCH_BYTES);
  const epochHex = bytesToHex(epochBytes);
  const counterOffset = 1 + EPOCH_BYTES;
  const counter = new DataView(wire.buffer, wire.byteOffset + counterOffset, 4).getUint32(0, false);
  const ivStart = counterOffset + 4;
  const iv = wire.subarray(ivStart, ivStart + 12);
  const ctBytes = wire.subarray(ivStart + 12);
  const aad = buildAad(senderPhone, recipientPhone, epochHex, counter);

  if (session.retiredEpochs?.includes(epochHex)) {
    throw new Error("Retired epoch");
  }

  const recvEpochs = { ...(session.recvEpochs || {}) };
  const existing = recvEpochs[epochHex];
  const epochState = existing
    ? {
        recvChain: new Uint8Array(existing.recvChain),
        recvCounter: existing.recvCounter,
        skippedKeys: copySkippedKeys(existing.skippedKeys),
      }
    : {
        recvChain: await deriveChainKey(session.rootKey, epochBytes, senderPhone, recipientPhone),
        recvCounter: 0,
        skippedKeys: {},
      };

  const nextSeq = (session.epochSeq || 0) + 1;
  const keySlot = String(counter);

  if (epochState.skippedKeys[keySlot]) {
    const cachedKey = epochState.skippedKeys[keySlot];
    try {
      const plaintext = await decryptWithKey(cachedKey, iv, ctBytes, aad);
      delete epochState.skippedKeys[keySlot];
      recvEpochs[epochHex] = { ...epochState, lastUsed: nextSeq };
      const retiredEpochs = pruneRecvEpochs(recvEpochs, session.retiredEpochs);
      return {
        plaintext,
        nextSession: {
          ...session,
          recvEpochs,
          retiredEpochs,
          epochSeq: nextSeq,
        },
      };
    } finally {
      if (cachedKey instanceof Uint8Array) cachedKey.fill(0);
    }
  }

  if (counter < epochState.recvCounter) {
    throw new Error("Replayed or expired counter");
  }

  if (counter - epochState.recvCounter > MAX_COUNTER_GAP) {
    throw new Error("Message counter gap too large");
  }

  let chain = epochState.recvChain;
  let targetKey = null;
  for (let i = epochState.recvCounter; i <= counter; i += 1) {
    const step = await ratchetStep(chain);
    chain.fill(0);
    chain = step.nextChain;
    if (i < counter) {
      epochState.skippedKeys[String(i)] = step.messageKey;
      pruneSkippedCache(epochState.skippedKeys);
    } else {
      targetKey = step.messageKey;
    }
  }

  try {
    const plaintext = await decryptWithKey(targetKey, iv, ctBytes, aad);
    recvEpochs[epochHex] = {
      recvChain: chain,
      recvCounter: counter + 1,
      skippedKeys: epochState.skippedKeys,
      lastUsed: nextSeq,
    };
    const retiredEpochs = pruneRecvEpochs(recvEpochs, session.retiredEpochs);
    return {
      plaintext,
      nextSession: {
        ...session,
        recvEpochs,
        retiredEpochs,
        epochSeq: nextSeq,
      },
    };
  } finally {
    if (targetKey instanceof Uint8Array) targetKey.fill(0);
  }
}

// Pure decision helper for the ack-before-decrypt flow: returns "permanent_fail"
// when re-delivering the same ciphertext can never succeed, and "retry" when a
// later redelivery might (storage/network/TOFU hiccups — the server keeps the
// queued row and resends on the next connect). AES-GCM auth failures surface
// as a DOMException with name "OperationError". Deliberately string-compares
// instead of using instanceof so it works cross-realm and under node:test.
export function classifyDecryptError(err) {
  if (!err) return "retry";
  if (err.name === "OperationError") return "permanent_fail";
  if (typeof err.message === "string" && PERMANENT_DECRYPT_MESSAGES.has(err.message)) {
    return "permanent_fail";
  }
  return "retry";
}

// A counter that was already used: normally a message this device decrypted before
// but whose ack never reached the server.
export function isReplayError(err) {
  return err?.message === "Replayed or expired counter";
}

export async function fingerprint(pubB64OrBytes) {
  const bytes = typeof pubB64OrBytes === "string" ? base64ToBytes(pubB64OrBytes) : pubB64OrBytes;
  const digest = new Uint8Array(await webCrypto().subtle.digest("SHA-256", bytes));
  return Array.from(digest.subarray(0, 20), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function sideSafetyDigits(phone, pubB64OrBytes) {
  const pubBytes = typeof pubB64OrBytes === "string" ? base64ToBytes(pubB64OrBytes) : pubB64OrBytes;
  let hash = new Uint8Array(
    await webCrypto().subtle.digest("SHA-256", concatBytes(utf8(phone), new Uint8Array([0]), pubBytes))
  );
  for (let i = 0; i < SAFETY_ITERATIONS; i += 1) {
    hash = new Uint8Array(await webCrypto().subtle.digest("SHA-256", concatBytes(hash, pubBytes)));
  }

  let digits = "";
  for (let c = 0; c < 6; c += 1) {
    const base = c * 5;
    // Combine 5 bytes (40 bits, safe within JS 53-bit integer precision) -> 5 decimal digits.
    const val =
      hash[base] * 0x100000000 +
      ((hash[base + 1] << 24) >>> 0) +
      (hash[base + 2] << 16) +
      (hash[base + 3] << 8) +
      hash[base + 4];
    digits += String(val % 100000).padStart(5, "0");
  }
  return digits;
}

export async function safetyNumber(phoneA, pubA, phoneB, pubB) {
  const [first, second] =
    phoneA <= phoneB
      ? [
          { phone: phoneA, pub: pubA },
          { phone: phoneB, pub: pubB },
        ]
      : [
          { phone: phoneB, pub: pubB },
          { phone: phoneA, pub: pubA },
        ];
  const d1 = await sideSafetyDigits(first.phone, first.pub);
  const d2 = await sideSafetyDigits(second.phone, second.pub);
  return `${d1}${d2}`;
}
