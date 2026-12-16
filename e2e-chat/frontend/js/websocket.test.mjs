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
  assert.deepEqual(sent, [{ type: "ack", msg_id: "m2", from: "+2222222222" }]);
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
