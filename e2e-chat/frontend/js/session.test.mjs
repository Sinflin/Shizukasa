import test from "node:test";
import assert from "node:assert/strict";

import { decryptMessage, deriveSession, encryptMessage, exportPublic, generateIdentity, importPeerPublic } from "./crypto.js";
import { createAuthRecovery, createPeerLocks, prepareStoredSession } from "./session.js";

const ALICE = "+1111111111";
const BOB = "+2222222222";

async function pair() {
  const a = await generateIdentity();
  const b = await generateIdentity();
  const pubA = await importPeerPublic(await exportPublic(a.publicKey));
  const pubB = await importPeerPublic(await exportPublic(b.publicKey));
  return {
    sessA: await deriveSession(a.privateKey, pubB, ALICE, BOB),
    sessB: await deriveSession(b.privateKey, pubA, BOB, ALICE),
    a,
    pubB,
  };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// ---------- stored session migration ----------

test("v1 session records are rejected so the caller re-derives them", async () => {
  const v1 = {
    peer: BOB,
    sendChain: new Uint8Array(32),
    recvChain: new Uint8Array(32),
    sendCounter: 4,
    recvCounter: 2,
    skippedKeys: {},
  };
  assert.equal(await prepareStoredSession(v1), null);
  assert.equal(await prepareStoredSession(null), null);
  const { sessA } = await pair();
  for (const field of ["rootKey", "sendEpoch", "sendChain", "sendCounter", "recvEpochs"]) {
    const broken = { ...sessA };
    delete broken[field];
    assert.equal(await prepareStoredSession(broken), null, `missing ${field}`);
  }
});

test("a current session is returned unchanged", async () => {
  const { sessA } = await pair();
  const res = await prepareStoredSession({ peer: BOB, ...sessA });
  assert.equal(res.upgraded, false);
  assert.equal(res.session.rootKey, sessA.rootKey);
});

test("a session with a raw root key is upgraded in place and keeps replay protection", async () => {
  const rawRoot = crypto.getRandomValues(new Uint8Array(32));
  const { importRootKey, deriveChainKey } = await import("./crypto.js");
  const make = async (me, peer) => {
    const sendEpoch = crypto.getRandomValues(new Uint8Array(16));
    return {
      rootKey: new Uint8Array(rawRoot),
      sendEpoch,
      sendChain: await deriveChainKey(await importRootKey(rawRoot), sendEpoch, me, peer),
      sendCounter: 0,
      recvEpochs: {},
      epochSeq: 0,
    };
  };
  const enc = await encryptMessage(await make(ALICE, BOB), "hi", ALICE, BOB);
  const received = (await decryptMessage(await make(BOB, ALICE), enc.ciphertext, ALICE, BOB)).nextSession;
  assert.ok(received.rootKey instanceof Uint8Array);

  const res = await prepareStoredSession(received);
  assert.equal(res.upgraded, true);
  assert.equal(res.session.rootKey instanceof Uint8Array, false);
  assert.equal(res.session.rootKey.extractable, false);
  await assert.rejects(() => decryptMessage(res.session, enc.ciphertext, ALICE, BOB), /Replayed/);
  const next = await encryptMessage(enc.nextSession, "again", ALICE, BOB);
  assert.equal((await decryptMessage(res.session, next.ciphertext, ALICE, BOB)).plaintext, "again");
});

// ---------- locks ----------

test("peer locks serialize work per peer and survive a failing task", async () => {
  const locks = createPeerLocks();
  const order = [];
  const gate = deferred();
  const first = locks.withPeerLock("a", async () => {
    await gate.promise;
    order.push("a1");
    throw new Error("boom");
  });
  const second = locks.withPeerLock("a", async () => order.push("a2"));
  await locks.withPeerLock("b", async () => order.push("b1"));
  gate.resolve();
  await assert.rejects(first, /boom/);
  await second;
  assert.deepEqual(order, ["b1", "a1", "a2"]);
});

test("exclusive work waits for running peer tasks and holds back new ones", async () => {
  const locks = createPeerLocks();
  const order = [];
  const running = deferred();
  const reset = deferred();
  const p1 = locks.withPeerLock("a", async () => {
    await running.promise;
    order.push("before");
  });
  const p2 = locks.withPeerLock("a", async () => order.push("queued-before"));
  const ex = locks.runExclusive(async () => {
    order.push("reset-start");
    await reset.promise;
    order.push("reset-end");
  });
  const p3 = locks.withPeerLock("a", async () => order.push("after-a"));
  const p4 = locks.withPeerLock("new-peer", async () => order.push("after-new"));
  await tick();
  assert.deepEqual(order, []);
  running.resolve();
  await p1;
  await p2;
  await tick();
  assert.deepEqual(order, ["before", "queued-before", "reset-start"]);
  reset.resolve();
  await Promise.all([ex, p3, p4]);
  assert.deepEqual(order.slice(0, 4), ["before", "queued-before", "reset-start", "reset-end"]);
  assert.deepEqual(order.slice(4).sort(), ["after-a", "after-new"]);
});

test("a failing exclusive task releases the gate", async () => {
  const locks = createPeerLocks();
  await assert.rejects(locks.runExclusive(async () => { throw new Error("nope"); }), /nope/);
  assert.equal(await locks.withPeerLock("a", async () => "ran"), "ran");
});

// ---------- auth recovery ----------

function harness(refresh) {
  const calls = { refresh: 0, connect: 0, invalid: 0, delays: [] };
  const timers = new Map();
  let id = 0;
  const recovery = createAuthRecovery({
    refresh: () => {
      calls.refresh += 1;
      return refresh(calls.refresh);
    },
    connect: () => { calls.connect += 1; },
    onSessionInvalid: () => { calls.invalid += 1; },
    setTimer: (fn, ms) => {
      calls.delays.push(ms);
      id += 1;
      timers.set(id, fn);
      return id;
    },
    clearTimer: (t) => timers.delete(t),
  });
  const fire = async () => {
    const fns = [...timers.values()];
    timers.clear();
    fns.forEach((fn) => fn());
    await tick();
    await tick();
  };
  return { recovery, calls, timers, fire };
}

const rejected = () => Promise.reject(Object.assign(new Error("Refresh failed"), { sessionInvalid: true }));
const offline = () => Promise.reject(new TypeError("Failed to fetch"));

test("token expiry refreshes immediately and reconnects", async () => {
  const h = harness(() => Promise.resolve());
  h.recovery.recover();
  await h.fire();
  assert.deepEqual([h.calls.refresh, h.calls.connect, h.calls.invalid], [1, 1, 0]);
  assert.equal(h.calls.delays[0], 0);
});

test("a rejected refresh token ends the session without retrying", async () => {
  const h = harness(rejected);
  h.recovery.recover();
  await h.fire();
  assert.deepEqual([h.calls.refresh, h.calls.connect, h.calls.invalid], [1, 0, 1]);
  assert.equal(h.timers.size, 0);
});

test("a network failure keeps the session and retries with capped backoff", async () => {
  const h = harness((n) => (n <= 8 ? offline() : Promise.resolve()));
  h.recovery.recover();
  for (let i = 0; i < 9; i += 1) await h.fire();
  assert.equal(h.calls.invalid, 0);
  assert.equal(h.calls.connect, 1);
  assert.deepEqual(h.calls.delays, [0, 1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
});

test("overlapping failures share one retry loop", async () => {
  const gate = deferred();
  const h = harness(() => gate.promise);
  h.recovery.recover();
  h.recovery.recover();
  assert.equal(h.timers.size, 1);
  await h.fire();
  h.recovery.recover();
  assert.equal(h.timers.size, 0);
  gate.resolve();
  await tick();
  await tick();
  assert.deepEqual([h.calls.refresh, h.calls.connect], [1, 1]);
});

test("a server that keeps closing after refresh is not hammered; coming online resets the delay", async () => {
  const h = harness(() => Promise.resolve());
  for (let i = 0; i < 3; i += 1) {
    h.recovery.recover();
    await h.fire();
  }
  assert.deepEqual(h.calls.delays, [0, 1000, 2000]);
  h.recovery.markOnline();
  h.recovery.recover();
  assert.equal(h.calls.delays.at(-1), 0);
});

test("logout cancels both a waiting retry and an in-flight refresh", async () => {
  const waiting = harness(offline);
  waiting.recovery.recover();
  await waiting.fire();
  waiting.recovery.cancel();
  await waiting.fire();
  assert.equal(waiting.calls.refresh, 1);

  for (const settle of ["resolve", "reject"]) {
    const gate = deferred();
    const h = harness(() => gate.promise);
    h.recovery.recover();
    await h.fire();
    h.recovery.cancel();
    gate[settle](Object.assign(new Error("late"), { sessionInvalid: true }));
    await tick();
    await tick();
    assert.deepEqual([h.calls.connect, h.calls.invalid, h.timers.size], [0, 0, 0]);
  }
});
