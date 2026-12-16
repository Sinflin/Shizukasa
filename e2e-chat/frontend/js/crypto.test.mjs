import test from "node:test";
import assert from "node:assert/strict";

import {
  classifyDecryptError,
  decryptMessage,
  deriveSession,
  encryptMessage,
  exportPublic,
  fingerprint,
  generateIdentity,
  importPeerPublic,
  safetyNumber,
} from "./crypto.js";

const ALICE = "+1111111111";
const BOB = "+2222222222";

async function setupPair() {
  const idA = await generateIdentity();
  const idB = await generateIdentity();
  const pubAB64 = await exportPublic(idA.publicKey);
  const pubBB64 = await exportPublic(idB.publicKey);
  const peerBForA = await importPeerPublic(pubBB64);
  const peerAForB = await importPeerPublic(pubAB64);
  const sessA = await deriveSession(idA.privateKey, peerBForA, ALICE, BOB);
  const sessB = await deriveSession(idB.privateKey, peerAForB, BOB, ALICE);
  return { idA, idB, pubAB64, pubBB64, sessA, sessB };
}

test("both sides derive matching directional chain keys and non-extractable private keys", async () => {
  const { idA, sessA, sessB } = await setupPair();
  assert.equal(idA.privateKey.extractable, false);
  assert.deepEqual(sessA.sendChain, sessB.recvChain);
  assert.deepEqual(sessA.recvChain, sessB.sendChain);
});

test("encrypt/decrypt roundtrip and bidirectional ratchet", async () => {
  let { sessA, sessB } = await setupPair();

  const e1 = await encryptMessage(sessA, "hello bob", ALICE, BOB);
  sessA = e1.nextSession;
  const d1 = await decryptMessage(sessB, e1.ciphertext, ALICE, BOB);
  sessB = d1.nextSession;
  assert.equal(d1.plaintext, "hello bob");

  const e2 = await encryptMessage(sessB, "hi alice", BOB, ALICE);
  sessB = e2.nextSession;
  const d2 = await decryptMessage(sessA, e2.ciphertext, BOB, ALICE);
  sessA = d2.nextSession;
  assert.equal(d2.plaintext, "hi alice");
});

test("out-of-order delivery within skip cap and replay rejection", async () => {
  let { sessA, sessB } = await setupPair();

  const e0 = await encryptMessage(sessA, "m0", ALICE, BOB);
  sessA = e0.nextSession;
  const e1 = await encryptMessage(sessA, "m1", ALICE, BOB);
  sessA = e1.nextSession;
  const e2 = await encryptMessage(sessA, "m2", ALICE, BOB);
  sessA = e2.nextSession;

  // Deliver m2 first, then m0, then m1.
  const d2 = await decryptMessage(sessB, e2.ciphertext, ALICE, BOB);
  sessB = d2.nextSession;
  assert.equal(d2.plaintext, "m2");

  const d0 = await decryptMessage(sessB, e0.ciphertext, ALICE, BOB);
  sessB = d0.nextSession;
  assert.equal(d0.plaintext, "m0");

  // Replaying m0 must fail once consumed from skipped cache.
  await assert.rejects(() => decryptMessage(sessB, e0.ciphertext, ALICE, BOB));

  const d1 = await decryptMessage(sessB, e1.ciphertext, ALICE, BOB);
  sessB = d1.nextSession;
  assert.equal(d1.plaintext, "m1");

  // Replaying m2 (< recvCounter and not in skipped cache) must also fail.
  await assert.rejects(() => decryptMessage(sessB, e2.ciphertext, ALICE, BOB));
});

test("tampered ciphertext and AAD mismatch fail AES-GCM without advancing chain", async () => {
  let { sessA, sessB } = await setupPair();

  const e0 = await encryptMessage(sessA, "secret", ALICE, BOB);
  sessA = e0.nextSession;

  const bytes = Buffer.from(e0.ciphertext, "base64");
  bytes[bytes.length - 1] ^= 0xff;
  const tampered = bytes.toString("base64");

  await assert.rejects(() => decryptMessage(sessB, tampered, ALICE, BOB));
  await assert.rejects(() => decryptMessage(sessB, e0.ciphertext, "+3333333333", BOB));

  // Valid message still decrypts because failed GCM calls did not mutate sessB.
  const d0 = await decryptMessage(sessB, e0.ciphertext, ALICE, BOB);
  assert.equal(d0.plaintext, "secret");
});

test("classifyDecryptError: the four explicit protocol failures are permanent", () => {
  assert.equal(classifyDecryptError(new Error("Encrypted payload too short")), "permanent_fail");
  assert.equal(classifyDecryptError(new Error("Unsupported payload version")), "permanent_fail");
  assert.equal(classifyDecryptError(new Error("Replayed or expired counter")), "permanent_fail");
  assert.equal(classifyDecryptError(new Error("Message counter gap too large")), "permanent_fail");
});

test("classifyDecryptError: GCM auth failures (OperationError) are permanent", () => {
  // Cross-realm-safe: matched by the string name, not instanceof.
  assert.equal(classifyDecryptError({ name: "OperationError" }), "permanent_fail");
  assert.equal(
    classifyDecryptError({ name: "OperationError", message: "The operation failed for an operation-specific reason" }),
    "permanent_fail"
  );
  if (typeof DOMException === "function") {
    assert.equal(classifyDecryptError(new DOMException("bad GCM tag", "OperationError")), "permanent_fail");
  }
});

test("classifyDecryptError: real tampered-ciphertext decrypt failures classify as permanent", async () => {
  const { sessA, sessB } = await setupPair();
  const e0 = await encryptMessage(sessA, "secret", ALICE, BOB);

  const bytes = Buffer.from(e0.ciphertext, "base64");
  bytes[bytes.length - 1] ^= 0xff;

  await assert.rejects(
    () => decryptMessage(sessB, bytes.toString("base64"), ALICE, BOB),
    (err) => classifyDecryptError(err) === "permanent_fail"
  );
});

test("classifyDecryptError: storage and network style failures are retryable", () => {
  assert.equal(classifyDecryptError(new Error("IndexedDB transaction aborted")), "retry");
  assert.equal(classifyDecryptError(new TypeError("fetch failed")), "retry");
  assert.equal(classifyDecryptError(new Error("Failed to fetch")), "retry");
});

test("classifyDecryptError: other DOMException names are retryable", () => {
  if (typeof DOMException === "function") {
    assert.equal(classifyDecryptError(new DOMException("store closed", "InvalidStateError")), "retry");
  } else {
    assert.equal(classifyDecryptError({ name: "InvalidStateError", message: "store closed" }), "retry");
  }
  assert.equal(classifyDecryptError({ name: "DataError", message: "quota exceeded" }), "retry");
});

test("classifyDecryptError: permanent messages must match exactly", () => {
  assert.equal(classifyDecryptError(new Error("Encrypted payload too short!")), "retry");
  assert.equal(classifyDecryptError(new Error("unsupported payload version")), "retry");
  assert.equal(classifyDecryptError(new Error("Message counter gap too large (overflow)")), "retry");
  assert.equal(classifyDecryptError(new Error("")), "retry");
});

test("classifyDecryptError: null and undefined are retryable, not crashes", () => {
  assert.equal(classifyDecryptError(null), "retry");
  assert.equal(classifyDecryptError(undefined), "retry");
  assert.equal(classifyDecryptError({}), "retry");
});

test("fingerprint and safety number are deterministic and symmetric", async () => {
  const { pubAB64, pubBB64 } = await setupPair();
  const fpA = await fingerprint(pubAB64);
  assert.equal(fpA.length, 40);
  const sn1 = await safetyNumber(ALICE, pubAB64, BOB, pubBB64);
  const sn2 = await safetyNumber(BOB, pubBB64, ALICE, pubAB64);
  assert.equal(sn1.length, 60);
  assert.equal(sn1, sn2);
});
