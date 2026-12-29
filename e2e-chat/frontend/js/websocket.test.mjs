import test from "node:test";
import assert from "node:assert/strict";

import { ChatSocket } from "./websocket.js";

// Node 24 exposes the WebSocket global, so ChatSocket can be exercised without
// a real server: we stub the raw socket object with an OPEN readyState and a
// capturing send(), then drive _routeFrame directly.

function makeSocket(callbacks = {}) {
  const sent = [];
  const sock = new ChatSocket(() => "token", {
    onMessage: () => "ok",
    ...callbacks,
  });
  sock.authenticated = true;
  sock.socket = {
    readyState: WebSocket.OPEN,
    send: (s) => sent.push(JSON.parse(s)),
  };
  return { sock, sent };
}

function messageFrame(msgId, from = "+1111111111") {
  return { type: "message", msg_id: msgId, from, ciphertext: "x", ts: 0 };
}

// Flushes the deferred ack promise chain deterministically.
const tick = () => new Promise((r) => setTimeout(r, 0));

test("acks only after onMessage reports ok, then dedups repeat deliveries", async () => {
  const received = [];
  const { sock, sent } = makeSocket({
    onMessage: (data) => {
      received.push(data);
      return "ok";
    },
  });
  const frame = messageFrame("m1");

  sock._routeFrame(frame);
  assert.equal(sent.length, 0); // ack is deferred while the handler is pending

  await tick();
  assert.equal(received.length, 1);
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0], { type: "ack", msg_id: "m1", from: "+1111111111" });

  // Duplicate delivery after completion is suppressed via seenIds.
  sock._routeFrame(frame);
  await tick();
  assert.equal(received.length, 1);
  assert.equal(sent.length, 1);
  assert.ok(sock.seenIds.has("m1"));
});

test("permanent_fail acks the frame so the server queue is not poisoned", async () => {
  const received = [];
  const { sock, sent } = makeSocket({
    onMessage: (data) => {
      received.push(data);
      return "permanent_fail";
    },
  });

  sock._routeFrame(messageFrame("m2", "+2222222222"));
  await tick();

  assert.equal(received.length, 1);
  // Marked failed, so the sender is not shown "delivered" for an unreadable message.
  assert.deepEqual(sent, [{ type: "ack", msg_id: "m2", from: "+2222222222", status: "failed" }]);
  assert.ok(sock.seenIds.has("m2"));
});

test("retry does not ack or remember the frame, so it is redelivered", async () => {
  const received = [];
  const { sock, sent } = makeSocket({
    onMessage: (data) => {
      received.push(data);
      return "retry";
    },
  });
  const frame = messageFrame("m3");

  sock._routeFrame(frame);
  await tick();
  assert.equal(received.length, 1);
  assert.equal(sent.length, 0);
  assert.ok(!sock.seenIds.has("m3"));
  assert.equal(sock.inFlight.size, 0); // in-flight entry released either way

  // No seenIds entry means the server can redeliver and we process it again.
  sock._routeFrame(frame);
  await tick();
  assert.equal(received.length, 2);
  assert.equal(sent.length, 0);
});

test("a duplicate frame arriving while the first is still in flight is suppressed", async () => {
  const received = [];
  let resolveHandler;
  const { sock, sent } = makeSocket({
    onMessage: (data) => {
      received.push(data);
      return new Promise((r) => {
        resolveHandler = r;
      });
    },
  });
  const frame = messageFrame("m4");

  sock._routeFrame(frame);
  await tick(); // handler invoked; its returned promise is still pending
  assert.equal(received.length, 1);
  assert.equal(sent.length, 0);
  assert.equal(sock.inFlight.size, 1);

  sock._routeFrame(frame); // concurrent duplicate while first is pending
  assert.equal(received.length, 1); // duplicate never reached the handler
  assert.equal(sock.inFlight.size, 1);

  resolveHandler("ok");
  await tick();

  assert.equal(received.length, 1);
  assert.deepEqual(sent, [{ type: "ack", msg_id: "m4", from: "+1111111111" }]);
  assert.equal(sock.inFlight.size, 0);
});

test("a handler that throws is treated as retryable and not acked", async () => {
  const received = [];
  const { sock, sent } = makeSocket({
    onMessage: (data) => {
      received.push(data);
      throw new Error("IndexedDB exploded");
    },
  });
  const frame = messageFrame("m5");

  sock._routeFrame(frame);
  await tick();
  assert.equal(received.length, 1);
  assert.equal(sent.length, 0);
  assert.ok(!sock.seenIds.has("m5"));

  // Redelivery reaches the handler again.
  sock._routeFrame(frame);
  await tick();
  assert.equal(received.length, 2);
});

test("an unexpected outcome string is not acked either", async () => {
  const { sock, sent } = makeSocket({ onMessage: () => undefined });
  sock._routeFrame(messageFrame("m6"));
  await tick();
  assert.equal(sent.length, 0);
  assert.ok(!sock.seenIds.has("m6"));
});

test("non-message frames are unaffected by ack gating", async () => {
  const seen = [];
  const { sock, sent } = makeSocket({
    onSent: (id) => seen.push(["sent", id]),
    onDelivered: (id) => seen.push(["delivered", id]),
    onTyping: (d) => seen.push(["typing", d.from]),
    onPresence: (d) => seen.push(["presence", d.user]),
  });

  sock._routeFrame({ type: "sent", msg_id: "s1" });
  sock._routeFrame({ type: "delivered", msg_id: "s1", to: "+2222222222" });
  sock._routeFrame({ type: "typing", from: "+2222222222", state: "start" });
  sock._routeFrame({ type: "presence", user: "+2222222222", online: true });
  await tick();

  assert.deepEqual(seen, [
    ["sent", "s1"],
    ["delivered", "s1"],
    ["typing", "+2222222222"],
    ["presence", "+2222222222"],
  ]);
  assert.equal(sent.length, 0); // no acks, no wires written
  assert.equal(sock.seenIds.size, 0);
});

// ---------- Connection lifecycle, driven through a fake WebSocket ----------

function lifecycle(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const RealWebSocket = globalThis.WebSocket;
  const realLocation = globalThis.location;
  const opened = [];
  globalThis.location = new URL("http://127.0.0.1:3000/");
  globalThis.WebSocket = class {
    static OPEN = 1;
    readyState = 1;
    constructor(url) {
      this.url = url;
      opened.push(this);
    }
    send() {}
    close() {
      this.readyState = 2;
    }
    reply(data) {
      this.onmessage({ data: JSON.stringify(data) });
    }
  };
  t.after(() => {
    globalThis.WebSocket = RealWebSocket;
    globalThis.location = realLocation;
  });
  const authFailures = [];
  const statuses = [];
  const chat = new ChatSocket(() => "token", {
    onAuthFailure: (e) => authFailures.push(e),
    onStatusChange: (s) => statuses.push(s),
  });
  chat.connect();
  return { chat, opened, authFailures, statuses };
}

test("connects to the page's own loopback host", (t) => {
  const { opened } = lifecycle(t);
  assert.equal(opened[0].url, "ws://127.0.0.1:8000/ws");
});

test("a server outage during the handshake reconnects instead of signing out", (t) => {
  for (const error of ["service_unavailable", "auth_timeout"]) {
    t.mock.timers.reset();
    const { opened, authFailures } = lifecycle(t);
    opened[0].reply({ error });
    opened[0].onclose({ code: 4001 });
    assert.deepEqual(authFailures, []);
    t.mock.timers.tick(1000);
    assert.equal(opened.length, 2);
  }
});

test("a rejected token reports one auth failure and does not reconnect", (t) => {
  const { opened, authFailures } = lifecycle(t);
  opened[0].reply({ error: "invalid_token" });
  opened[0].onclose({ code: 4001 });
  t.mock.timers.tick(60000);
  assert.deepEqual(authFailures, ["invalid_token"]);
  assert.equal(opened.length, 1);
});

test("a 4001 close on a live socket (token expired) reports one auth failure", (t) => {
  const { opened, authFailures } = lifecycle(t);
  opened[0].reply({ message: "authenticated" });
  opened[0].onclose({ code: 4001 });
  t.mock.timers.tick(60000);
  assert.equal(authFailures.length, 1);
  assert.equal(opened.length, 1);
});

test("disconnect cancels a pending reconnect and silences the old socket", (t) => {
  const { chat, opened, statuses } = lifecycle(t);
  opened[0].onclose({ code: 1006 });
  chat.disconnect();
  t.mock.timers.tick(60000);
  assert.equal(opened.length, 1);

  const second = lifecycleSocket(chat);
  const seen = statuses.length;
  chat.disconnect();
  assert.equal(statuses.at(-1), "offline");
  second.onclose({ code: 1000 }); // arrives late, after a replacement may be online
  assert.equal(statuses.length, seen + 1);
});

function lifecycleSocket(chat) {
  chat.stopped = false;
  chat.connect();
  return chat.socket;
}

test("failure and live-update frames reach their handlers", () => {
  const calls = [];
  const log = (name) => (...args) => calls.push([name, ...args]);
  const { sock } = makeSocket({
    onFailed: log("failed"),
    onContactsChanged: log("contacts"),
    onKeyChanged: log("key"),
    onError: log("error"),
  });
  sock.pendingResend.set("f1", {});
  sock.pendingResend.set("f2", {});
  sock.pendingResend.set("f3", {});

  sock._routeFrame({ type: "failed", msg_id: "f1", to: "+2222222222" });
  sock._routeFrame({ type: "contacts_changed" });
  sock._routeFrame({ type: "key_changed", user: "+2222222222" });
  sock._routeFrame({ type: "error", code: "not_permitted", msg_id: "f2" });
  sock._routeFrame({ type: "error", code: "service_unavailable", msg_id: "f3" }); // temporary: resent later

  assert.deepEqual(calls.slice(0, 4), [
    ["failed", "f1", "+2222222222"],
    ["contacts"],
    ["key", "+2222222222"],
    ["failed", "f2", null],
  ]);
  assert.equal(calls.filter(([name]) => name === "failed").length, 2);
  assert.deepEqual([...sock.pendingResend.keys()], ["f3"]);
});
