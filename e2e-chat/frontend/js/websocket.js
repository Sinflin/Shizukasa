// Handles the raw WebSocket connection to the backend.
// No UI logic lives here — this file only talks to the network.

import { wsUrl } from "./api-base.js";

const NO_RECONNECT_CODES = new Set([4001, 4002, 4003, 1009]);

// Handshake failures that say nothing about the token: retry with backoff.
const TRANSIENT_AUTH_ERRORS = new Set(["service_unavailable", "auth_timeout"]);

const PERMANENT_ERROR_CODES = new Set([
  "not_permitted",
  "invalid_message",
  "too_large",
  "recipient_queue_full",
  "unknown_recipient",
]);

const ERROR_MESSAGES = {
  rate_limited: "Sending too fast — slow down",
  not_permitted: "Cannot message this user — add as contact first",
  too_large: "Message too large",
  invalid_message: "Invalid message format",
  recipient_queue_full: "Recipient's inbox is full",
  unknown_recipient: "Recipient does not exist",
};

const MAX_PENDING = 100;
const MAX_SEEN = 500;

export class ChatSocket {
  constructor(
    getAccessToken,
    {
      onMessage,
      onSent,
      onDelivered,
      onFailed,
      onPresence,
      onTyping,
      onContactsChanged,
      onKeyChanged,
      onStatusChange,
      onAuthFailure,
      onError,
    }
  ) {
    this.getAccessToken = getAccessToken;
    this.onMessage = onMessage || (() => {});
    this.onSent = onSent || (() => {});
    this.onDelivered = onDelivered || (() => {});
    this.onFailed = onFailed || (() => {});
    this.onPresence = onPresence || (() => {});
    this.onTyping = onTyping || (() => {});
    this.onContactsChanged = onContactsChanged || (() => {});
    this.onKeyChanged = onKeyChanged || (() => {});
    this.onStatusChange = onStatusChange || (() => {});
    this.onAuthFailure = onAuthFailure || (() => {});
    this.onError = onError || (() => {});
    this.socket = null;
    this.reconnectAttempts = 0;
    this.reconnectTimer = null;
    this.authenticated = false;
    this.stopped = false;
    this.pendingResend = new Map();
    this.seenIds = new Set();
    this.inFlight = new Set(); // msg_ids currently being processed by onMessage
  }

  connect() {
    if (this.stopped) return;
    clearTimeout(this.reconnectTimer);
    this.onStatusChange("connecting");
    this.authenticated = false;

    const sock = new WebSocket(wsUrl());
    let transientAuthError = false;
    this.socket = sock;

    sock.onopen = () => {
      sock.send(JSON.stringify({ token: this.getAccessToken() }));
    };

    sock.onmessage = (event) => {
      if (this.socket !== sock) return;

      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        return;
      }

      if (!this.authenticated) {
        if (TRANSIENT_AUTH_ERRORS.has(data.error)) {
          console.warn("[websocket] handshake failed, will retry:", data.error);
          transientAuthError = true; // onclose schedules the reconnect
          sock.close();
          return;
        }
        if (data.error) {
          console.error("[websocket] auth failed:", data.error);
          this.stopped = true;
          sock.close();
          this.onAuthFailure(data.error);
          return;
        }
        this.authenticated = true;
        this.reconnectAttempts = 0;
        this.onStatusChange("online");
        this._flushPendingResends();
        return;
      }

      this._routeFrame(data);
    };

    sock.onclose = (event) => {
      if (this.socket !== sock) return;
      this.onStatusChange("offline");
      if (NO_RECONNECT_CODES.has(event.code) && !transientAuthError) {
        const wasStopped = this.stopped;
        this.stopped = true;
        console.warn(`[websocket] closed (${event.code}) — not reconnecting`);
        if (!wasStopped && event.code === 4001) {
          this.onAuthFailure("auth_closed");
        } else if (event.code === 4003) {
          this.onError("Connection rejected");
        } else if (event.code === 1009) {
          this.onError("Message too large — connection closed");
        }
        return;
      }
      if (!this.stopped) this.scheduleReconnect();
    };

    sock.onerror = (err) => {
      console.error("[websocket] error", err);
    };
  }

  _routeFrame(data) {
    switch (data.type) {
      case "message":
        if (this.seenIds.has(data.msg_id) || this.inFlight.has(data.msg_id)) return; // at-least-once dedup
        this.inFlight.add(data.msg_id);
        // The ack is deferred until onMessage reports the frame was fully
        // handled ("ok": decrypted AND persisted) or is permanently
        // undecryptable ("permanent_fail": render placeholder, ack as failed so
        // the queue is not poisoned and the sender is told). On "retry" — or a thrown error — nothing
        // is acked or remembered and the server redelivers on a later connect.
        // Invoking the handler inside the chain also converts synchronous
        // throws into rejections so inFlight is always cleaned up.
        Promise.resolve()
          .then(() => this.onMessage(data))
          .then((result) => {
            if (result === "ok" || result === "permanent_fail") {
              if (this.seenIds.size >= MAX_SEEN) this.seenIds.clear();
              this.seenIds.add(data.msg_id);
              this._sendAck(data.msg_id, data.from, result === "permanent_fail");
            }
          })
          .catch(() => {})
          .finally(() => this.inFlight.delete(data.msg_id));
        break;
      case "sent":
        this.pendingResend.delete(data.msg_id);
        this.onSent(data.msg_id);
        break;
      case "delivered":
        this.pendingResend.delete(data.msg_id);
        this.onDelivered(data.msg_id, data.to);
        break;
      case "failed":
        this.pendingResend.delete(data.msg_id);
        this.onFailed(data.msg_id, data.to);
        break;
      case "contacts_changed":
        this.onContactsChanged();
        break;
      case "key_changed":
        this.onKeyChanged(data.user);
        break;
      case "presence":
        this.onPresence(data);
        break;
      case "typing":
        this.onTyping(data);
        break;
      case "error":
        if (data.msg_id && PERMANENT_ERROR_CODES.has(data.code)) {
          this.pendingResend.delete(data.msg_id);
          this.onFailed(data.msg_id, null); // rejected by the server, onError says why
        }
        this.onError(ERROR_MESSAGES[data.code] || data.code);
        break;
      default:
        break;
    }
  }

  _sendAck(msgId, from, failed = false) {
    if (this.socket && this.socket.readyState === WebSocket.OPEN && this.authenticated) {
      this.socket.send(JSON.stringify({ type: "ack", msg_id: msgId, from, ...(failed && { status: "failed" }) }));
    }
  }

  _flushPendingResends() {
    for (const [msgId, { to, ciphertext }] of this.pendingResend) {
      if (this.socket && this.socket.readyState === WebSocket.OPEN) {
        this.socket.send(JSON.stringify({ type: "send", msg_id: msgId, to, ciphertext }));
      }
    }
  }

  sendTyping(to, state) {
    if (this.socket && this.socket.readyState === WebSocket.OPEN && this.authenticated) {
      this.socket.send(JSON.stringify({ type: "typing", to, state }));
    }
  }

  requestPresence() {
    if (this.socket && this.socket.readyState === WebSocket.OPEN && this.authenticated) {
      this.socket.send(JSON.stringify({ type: "presence_sub" }));
    }
  }

  scheduleReconnect() {
    const delay = Math.min(1000 * 2 ** this.reconnectAttempts, 10000);
    this.reconnectAttempts += 1;
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = setTimeout(() => this.connect(), delay);
  }

  disconnect() {
    this.stopped = true;
    clearTimeout(this.reconnectTimer);
    const sock = this.socket;
    // Detach first: a late close event must not mark a replacement as offline.
    this.socket = null;
    if (sock) {
      sock.close();
      this.onStatusChange("offline");
    }
  }

  send(to, ciphertext) {
    const msgId = crypto.randomUUID();
    if (this.pendingResend.size >= MAX_PENDING) {
      const oldest = this.pendingResend.keys().next().value;
      this.pendingResend.delete(oldest);
    }
    this.pendingResend.set(msgId, { to, ciphertext });

    if (this.socket && this.socket.readyState === WebSocket.OPEN && this.authenticated) {
      this.socket.send(JSON.stringify({ type: "send", msg_id: msgId, to, ciphertext }));
      return msgId;
    }
    console.warn("[websocket] cannot send — socket not authenticated/open");
    return msgId;
  }
}
