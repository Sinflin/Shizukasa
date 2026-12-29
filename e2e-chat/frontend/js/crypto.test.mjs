import test from "node:test";
import assert from "node:assert/strict";

import {
  classifyDecryptError,
  decryptMessage,
  deriveChainKey,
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

test("both sides derive matching root key, per-epoch chain key, and non-extractable private keys", async () => {
  const { idA, sessA, sessB } = await setupPair();
  assert.equal(idA.privateKey.extractable, false);
  assert.equal(sessA.sendEpoch.length, 16);
  // Root keys are opaque CryptoKeys, so compare what they derive instead of raw bytes.
  const derivedByA = await deriveChainKey(sessA.rootKey, sessB.sendEpoch, BOB, ALICE);
  assert.deepEqual(sessB.sendChain, derivedByA);
  const derivedRecv = await deriveChainKey(sessB.rootKey, sessA.sendEpoch, ALICE, BOB);
  assert.deepEqual(sessA.sendChain, derivedRecv);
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

test("v2 epochs: session reset on sender, cross-epoch delivery, and 5-epoch retention cap", async () => {
  const { idA, pubBB64, sessB: initialB } = await setupPair();
  const peerBForA = await importPeerPublic(pubBB64);
  let sessB = initialB;

  const senders = [];
  for (let i = 0; i < 6; i += 1) {
    senders.push(await deriveSession(idA.privateKey, peerBForA, ALICE, BOB));
  }

  // Send m0 from epoch 0, then deliver epoch 0 after epochs 1..4 arrive.
  const e0a = await encryptMessage(senders[0], "epoch0-first", ALICE, BOB);
  senders[0] = e0a.nextSession;
  const e0b = await encryptMessage(senders[0], "epoch0-second", ALICE, BOB);
  senders[0] = e0b.nextSession;

  const d0a = await decryptMessage(sessB, e0a.ciphertext, ALICE, BOB);
  sessB = d0a.nextSession;
  assert.equal(d0a.plaintext, "epoch0-first");

  // Deliver messages from epochs 1..4 (total 5 retained epochs).
  for (let i = 1; i <= 4; i += 1) {
    const enc = await encryptMessage(senders[i], `epoch${i}`, ALICE, BOB);
    senders[i] = enc.nextSession;
    const dec = await decryptMessage(sessB, enc.ciphertext, ALICE, BOB);
    sessB = dec.nextSession;
    assert.equal(dec.plaintext, `epoch${i}`);
  }
  assert.equal(Object.keys(sessB.recvEpochs).length, 5);

  // Epoch 0 is still retained so its next message decrypts cleanly.
  const d0b = await decryptMessage(sessB, e0b.ciphertext, ALICE, BOB);
  sessB = d0b.nextSession;
  assert.equal(d0b.plaintext, "epoch0-second");

  // Delivering epoch 5 evicts the least-recently-used epoch (epoch 1), keeping cap at 5.
  const e5 = await encryptMessage(senders[5], "epoch5", ALICE, BOB);
  const d5 = await decryptMessage(sessB, e5.ciphertext, ALICE, BOB);
  sessB = d5.nextSession;
  assert.equal(d5.plaintext, "epoch5");
  assert.equal(Object.keys(sessB.recvEpochs).length, 5);
});

test("v2 rejects legacy v1 payloads as permanent_fail and tampered epochs do not pollute recvEpochs", async () => {
  const { sessA, sessB } = await setupPair();
  const enc = await encryptMessage(sessA, "hello", ALICE, BOB);

  const v1Bytes = Buffer.from(enc.ciphertext, "base64");
  v1Bytes[0] = 1;
  await assert.rejects(
    () => decryptMessage(sessB, v1Bytes.toString("base64"), ALICE, BOB),
    (err) => err.message === "Unsupported payload version" && classifyDecryptError(err) === "permanent_fail"
  );

  const badEpoch = Buffer.from(enc.ciphertext, "base64");
  badEpoch[1] ^= 0x01;
  await assert.rejects(
    () => decryptMessage(sessB, badEpoch.toString("base64"), ALICE, BOB),
    (err) => classifyDecryptError(err) === "permanent_fail"
  );
  assert.equal(Object.keys(sessB.recvEpochs).length, 0);
});

test("root key is held as a non-extractable CryptoKey so past epoch chains cannot be exported", async () => {
  const { sessA } = await setupPair();
  assert.equal(sessA.rootKey instanceof Uint8Array, false);
  assert.equal(sessA.rootKey.algorithm.name, "HKDF");
  assert.equal(sessA.rootKey.extractable, false);
  await assert.rejects(() => crypto.subtle.exportKey("raw", sessA.rootKey));
  // IndexedDB stores records by structured clone; the key must survive that.
  const cloned = structuredClone(sessA);
  await encryptMessage(cloned, "still works", ALICE, BOB);
});

test("messages from an evicted epoch cannot be replayed", async () => {
  const { idA, pubBB64, sessB: initialB } = await setupPair();
  const peerBForA = await importPeerPublic(pubBB64);
  let sessB = initialB;
  const wires = [];
  for (let i = 0; i < 7; i += 1) {
    const sender = await deriveSession(idA.privateKey, peerBForA, ALICE, BOB);
    const enc = await encryptMessage(sender, `epoch${i}`, ALICE, BOB);
    wires.push(enc.ciphertext);
    sessB = (await decryptMessage(sessB, enc.ciphertext, ALICE, BOB)).nextSession;
  }
  assert.equal(Object.keys(sessB.recvEpochs).length, 5);
  for (const wire of wires) {
    await assert.rejects(
      () => decryptMessage(sessB, wire, ALICE, BOB),
      (err) => classifyDecryptError(err) === "permanent_fail"
    );
  }
  assert.equal(sessB.retiredEpochs.length, 2);

  // Forged epochs never authenticate, so they must not enter either record.
  const forged = Buffer.from(wires[6], "base64");
  forged[3] ^= 0xff;
  await assert.rejects(() => decryptMessage(sessB, forged.toString("base64"), ALICE, BOB));
  assert.equal(sessB.retiredEpochs.length, 2);
  assert.equal(Object.keys(sessB.recvEpochs).length, 5);
});

test("a failed decrypt leaves the input session untouched, including cached skipped keys", async () => {
  const { sessA, sessB } = await setupPair();
  const m0 = await encryptMessage(sessA, "zero", ALICE, BOB);
  const m1 = await encryptMessage(m0.nextSession, "one", ALICE, BOB);
  const afterM1 = (await decryptMessage(sessB, m1.ciphertext, ALICE, BOB)).nextSession;

  const tampered = Buffer.from(m0.ciphertext, "base64");
  tampered[tampered.length - 1] ^= 0x01;
  const before = structuredClone(afterM1.recvEpochs);
  await assert.rejects(() => decryptMessage(afterM1, tampered.toString("base64"), ALICE, BOB));
  assert.deepEqual(afterM1.recvEpochs, before);
  assert.equal((await decryptMessage(afterM1, m0.ciphertext, ALICE, BOB)).plaintext, "zero");
});

test("a failed decrypt that overflows the skipped-key cache does not wipe the caller's keys", async () => {
  const { sessA, sessB } = await setupPair();
  let sender = sessA;
  const wires = [];
  for (let i = 0; i < 160; i += 1) {
    const enc = await encryptMessage(sender, `m${i}`, ALICE, BOB);
    sender = enc.nextSession;
    wires.push(enc.ciphertext);
  }
  const state = (await decryptMessage(sessB, wires[50], ALICE, BOB)).nextSession;
  const tampered = Buffer.from(wires[159], "base64");
  tampered[tampered.length - 1] ^= 0x01;
  await assert.rejects(() => decryptMessage(state, tampered.toString("base64"), ALICE, BOB));
  assert.equal((await decryptMessage(state, wires[0], ALICE, BOB)).plaintext, "m0");
});

test("payloads that are not valid base64 fail permanently instead of being redelivered forever", async () => {
  const { sessB } = await setupPair();
  await assert.rejects(
    () => decryptMessage(sessB, "not*base64*", ALICE, BOB),
    (err) => classifyDecryptError(err) === "permanent_fail"
  );
});
