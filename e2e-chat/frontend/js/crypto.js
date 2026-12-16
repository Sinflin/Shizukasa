const MAX_SKIPPED_KEYS = 100;
const MAX_COUNTER_GAP = 1000;
const PAYLOAD_VERSION = 1;
const SAFETY_ITERATIONS = 512;

const PERMANENT_DECRYPT_MESSAGES = new Set([
  "Encrypted payload too short",
  "Unsupported payload version",
  "Replayed or expired counter",
  "Message counter gap too large",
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

async function hkdfBits(keyBytes, salt, infoStr, bitLength = 256) {
  const baseKey = await webCrypto().subtle.importKey("raw", keyBytes, "HKDF", false, ["deriveBits"]);
  const derived = await webCrypto().subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt, info: utf8(infoStr) },
    baseKey,
    bitLength
  );
  return new Uint8Array(derived);
}

export async function deriveSession(myPrivateKey, peerPublicKey, myPhone, peerPhone) {
  const subtle = webCrypto().subtle;
  const sharedBits = new Uint8Array(
    await subtle.deriveBits({ name: "ECDH", public: peerPublicKey }, myPrivateKey, 256)
  );
  const phonesJoined = myPhone < peerPhone ? `${myPhone}|${peerPhone}` : `${peerPhone}|${myPhone}`;
  const salt = new Uint8Array(await subtle.digest("SHA-256", utf8(phonesJoined)));
  const rootKey = await hkdfBits(sharedBits, salt, "shizukasa-v1-root");
  sharedBits.fill(0);

  const zeroSalt = new Uint8Array(32);
  const sendChain = await hkdfBits(rootKey, zeroSalt, `send:${myPhone}->${peerPhone}`);
  const recvChain = await hkdfBits(rootKey, zeroSalt, `send:${peerPhone}->${myPhone}`);
  rootKey.fill(0);

  return {
    sendChain,
    recvChain,
    sendCounter: 0,
    recvCounter: 0,
    skippedKeys: {},
  };
}

async function ratchetStep(chainKeyBytes) {
  const zeroSalt = new Uint8Array(32);
  const messageKey = await hkdfBits(chainKeyBytes, zeroSalt, "msg");
  const nextChain = await hkdfBits(chainKeyBytes, zeroSalt, "chain");
  return { messageKey, nextChain };
}

function buildAad(senderPhone, recipientPhone, counter) {
  return utf8(`${senderPhone}||${recipientPhone}||${counter}`);
}

export async function encryptMessage(session, plaintext, senderPhone, recipientPhone) {
  const counter = session.sendCounter;
  const { messageKey, nextChain } = await ratchetStep(session.sendChain);
  const iv = webCrypto().getRandomValues(new Uint8Array(12));
  const aad = buildAad(senderPhone, recipientPhone, counter);

  let ctBytes;
  try {
    const aesKey = await webCrypto().subtle.importKey("raw", messageKey, { name: "AES-GCM" }, false, ["encrypt"]);
    ctBytes = new Uint8Array(
      await webCrypto().subtle.encrypt({ name: "AES-GCM", iv, additionalData: aad }, aesKey, utf8(plaintext))
    );
  } finally {
    messageKey.fill(0);
  }

  const header = new Uint8Array(5);
  header[0] = PAYLOAD_VERSION;
  new DataView(header.buffer).setUint32(1, counter, false);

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
  return td.decode(new Uint8Array(plainBuf));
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

export async function decryptMessage(session, payloadB64, senderPhone, recipientPhone) {
  const wire = base64ToBytes(payloadB64);
  if (wire.length < 1 + 4 + 12 + 16) {
    throw new Error("Encrypted payload too short");
  }
  if (wire[0] !== PAYLOAD_VERSION) {
    throw new Error("Unsupported payload version");
  }

  const counter = new DataView(wire.buffer, wire.byteOffset + 1, 4).getUint32(0, false);
  const iv = wire.subarray(5, 17);
  const ctBytes = wire.subarray(17);
  const aad = buildAad(senderPhone, recipientPhone, counter);
  const skipped = { ...(session.skippedKeys || {}) };
  const keySlot = String(counter);

  if (skipped[keySlot]) {
    const cachedKey = skipped[keySlot];
    try {
      const plaintext = await decryptWithKey(cachedKey, iv, ctBytes, aad);
      delete skipped[keySlot];
      return {
        plaintext,
        nextSession: {
          ...session,
          skippedKeys: skipped,
        },
      };
    } finally {
      if (cachedKey instanceof Uint8Array) cachedKey.fill(0);
    }
  }

  if (counter < session.recvCounter) {
    throw new Error("Replayed or expired counter");
  }

  if (counter - session.recvCounter > MAX_COUNTER_GAP) {
    throw new Error("Message counter gap too large");
  }

  let chain = new Uint8Array(session.recvChain);
  let targetKey = null;
  for (let i = session.recvCounter; i <= counter; i += 1) {
    const step = await ratchetStep(chain);
    chain.fill(0);
    chain = step.nextChain;
    if (i < counter) {
      skipped[String(i)] = step.messageKey;
      pruneSkippedCache(skipped);
    } else {
      targetKey = step.messageKey;
    }
  }

  try {
    const plaintext = await decryptWithKey(targetKey, iv, ctBytes, aad);
    return {
      plaintext,
      nextSession: {
        ...session,
        recvChain: chain,
        recvCounter: counter + 1,
        skippedKeys: skipped,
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
