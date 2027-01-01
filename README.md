# Shizukasa (静かな会話) — E2E Encrypted Chat App

A security-focused, one-on-one encrypted messaging web app with a Japanese
ink-wash aesthetic. Built as a from-scratch exploration of real-time delivery,
WebSocket architecture, and end-to-end encryption — not a WhatsApp clone, but
inspired by the same core problems (delivery guarantees, presence, multi-device
sync) at a much smaller scale.

> The separate marketing/landing site for Shizukasa also lives in this
> repository under `shizukasa-website/`. It is a standalone TanStack Start +
> React + Tailwind CSS app with its own build toolchain.

---

## Screenshots

![Landing page with the Shizukasa title over an ink-wash background](docs/screenshots/landing.png)

![Chat between two contacts, with delivery ticks and an unread count in the sidebar](docs/screenshots/chat.png)

| Compare safety numbers | Sign in with a phone number | On a phone |
| :---: | :---: | :---: |
| <img src="docs/screenshots/verify.png" alt="Dialog showing a 60-digit safety number to compare" width="360"> | <img src="docs/screenshots/login.png" alt="Sign-in form asking for a phone number with country code" width="360"> | <img src="docs/screenshots/chat-phone.png" alt="A chat on a phone-sized screen" width="180"> |

---

## Quick start

You need Python (tested with 3.12). No SMS account is needed: with `ENV=dev`, login codes are
shown on the page.

1. Install and start the backend:

   ```bash
   cd e2e-chat
   pip install -r requirements.txt
   cd backend
   cp .env.example .env      # first time only: this would overwrite an existing .env
   uvicorn app.main:app --reload
   ```

2. In a second terminal, serve the frontend:

   ```bash
   cd e2e-chat/frontend
   python -m http.server 3000
   ```

3. Open `http://localhost:3000` in two browser windows and sign in with two
   different numbers, such as `+15555550101` and `+15555550102`.
4. Add one number from the other window, accept the request, and start chatting.

To text real codes or put it online, see [Sending real login codes](#sending-real-login-codes-any-country)
and [Deploying](#deploying).

---

## Status

- **Phase 1 — Bare-bones WebSocket messaging:** ✅ Complete
- **Phase 2 (2a–2d) — OTP auth, contacts, frontend wiring & security hardening:** ✅ Complete
- **Phase 3 — End-to-end encryption (ECDH P-256 + HKDF + AES-256-GCM symmetric ratchet):** ✅ Complete
- **Phase 4 — Reliable delivery, offline queue & delivery receipts:** ✅ Complete
- **Phase 5 — Minimal privacy-aware presence & typing indicators:** ✅ Complete

The app supports end-to-end encrypted 1-on-1 messaging over WebSockets with
contact-gated delivery, persistent offline queueing (`queued_messages` deleted
only upon recipient `ack`), delivery receipts (`sent` / `delivered` UI ticks and
offline `receipts` table), privacy-aware online/last-seen/typing indicators,
OTP phone-number authentication with lockout and rate limiting, rotating refresh
tokens with reuse detection, CSP-protected frontend UI, and automated
`pytest` + `node --test` suites. Login codes are texted worldwide through Twilio
Verify; with `ENV=dev` and no provider configured they are shown in the browser
instead.

---

## By design

- **One-on-one only:** there are no group chats.
- **Chats are not saved:** messages are held in the open page only, so refreshing or closing it clears them. The server keeps a message, encrypted, only until it is delivered (30 days at most).
- **What the server does store:** phone numbers, contacts, public keys, last-seen times, and undelivered encrypted messages.
- **One active connection per account:** signing in elsewhere disconnects the older session.

## Features

### Authentication & Sessions
- **OTP-based phone-number login** (`/auth/request-otp`, `/auth/verify-otp`)
  - Phone numbers must include a country code and are stored as E.164 (`+919876543210`); spaces, dashes, dots, a leading `00` and non-Latin digits are accepted on input
  - Codes are sent and checked by Twilio Verify (`SMS_PROVIDER=twilio_verify`), so they never exist on this server. In dev without a provider, codes are generated locally and stored as HMAC-SHA256 digests
  - Prior unused OTPs are invalidated when a new OTP is issued; expired OTPs are purged opportunistically
  - Account lockout after `otp_max_attempts` (5) failed attempts for `otp_lockout_minutes` (15)
  - Sliding-window rate limiting on OTP requests (3/phone/15 min, 20/IP/hour) and checks (60/IP/15 min) -> HTTP `429`; IPv6 callers are counted per /64
  - `otp_dev_only` is returned only with `ENV=dev` and no SMS provider
  - The code screen shows which number was used and allows a resend after 30 seconds
- **JWT access & rotating refresh tokens** (`/auth/refresh`, `/auth/logout`)
  - Access and refresh tokens include `jti` and `iat` claims, pin `HS256`, and require `exp`, `iat`, and `jti` on decode
  - Refresh tokens are tracked in `refresh_tokens` (`jti` PK, `revoked`); rotating revokes the prior `jti` and reuse of a revoked `jti` revokes all refresh tokens for that user
  - `/auth/refresh` verifies the user still exists; `/auth/logout` revokes the presented refresh token
- **Fail-closed configuration** — non-`dev` startup fails unless `SECRET_KEY` is set to at least 32 characters and is not the dev sentinel

### Contacts, E2EE, Messaging & Presence
- **Contact management** (`/contacts/add`, `/contacts/`, `/contacts/requests`)
  - Both people must agree: adding someone sends a request, and messaging, keys and presence unlock only once it is accepted. Declining also blocks later requests from that number
  - Removing a contact removes it for both sides and deletes undelivered messages between them
  - Enforces DB uniqueness (`uq_owner_contact`), non-self constraint (`ck_no_self_contact`), SQLite foreign keys (`PRAGMA foreign_keys=ON`), and a limit of `200` accepted contacts, past which a user can't add or accept more (pending requests don't count, as that would reveal who is registered)
  - `/contacts/add` gives the same `202` reply for new, duplicate, unknown, blocked and own numbers, so it can't be used to look up who is registered
  - Rate-limited to 10 adds per minute and 50 per day per user
- **Public key directory & settings (`/users/*`)**
  - `PUT /users/me/key` validates uncompressed 65-byte P-256 public keys (`0x04` prefix, canonical base64, 5/hour rate limit) and bumps `key_version` on change
  - `GET /users/{phone}/key` returns `{public_key, key_version}` only to mutual contacts, returning generic `404` otherwise
  - `GET /users/me/settings` and `PATCH /users/me/settings` manage `presence_visibility` (`"contacts"` or `"nobody"`)
- **Hardened WebSocket transport (`/ws` in `app/websocket/chat_socket.py`)**
  - Origin header validated against `settings.allowed_origins` (closes `4003` on mismatch)
  - 10s auth handshake timeout (`asyncio.wait_for`, closes `4001` on failure/timeout)
  - 8 KB maximum frame size (closes `1009`) and strict Pydantic discriminated union validation (`WSAuthPayload`, `WSSendFrame`, `WSAckFrame`, `WSTypingFrame`, `WSPresenceSubFrame`)
  - Per-connection `TokenBucket` rate limit (20 messages burst, 2/sec refill; typing frames count at `0.5` weight); drops excess with `{"type": "error", "code": "rate_limited"}` and closes (`1008`) after 5 consecutive violations
  - Closes with `4001` when the access token expires; the client refreshes and reconnects
  - Contact-gated delivery: allowed only between mutual contacts (`{"type": "error", "code": "not_permitted", "msg_id": ...}` regardless of whether recipient exists)
  - Privacy-aware presence & ephemeral typing: only mutual contacts with `presence_visibility="contacts"` receive `online`, 5-minute-rounded `last_seen`, or `typing` frames (`"nobody"` is symmetric; non-permitted/offline typing frames are dropped silently)
  - Targeted 1-on-1 delivery via `ConnectionManager` (behind `MessageBroker` ABC) with stale-socket cleanup (`disconnect(user_id, websocket)` only removes the matching socket; duplicate logins close old socket with `4002`)
- **Reliable delivery, offline queue & receipts (`message_queue.py`, `routers/chat.py`)**
  - Undelivered opaque payloads persist in `queued_messages` (`MAX_QUEUE_PER_RECIPIENT = 1000`, `MAX_QUEUE_PER_SENDER = 250`, 30-day TTL, idempotent on `(sender_phone, msg_id)`) and are deleted only when the recipient sends an `ack` frame (scoped to recipient)
  - Server replies `sent` on DB persistence, forwards `message` to an online recipient or drains via keyset pagination (`BATCH_SIZE = 50`) on reconnect, and relays `delivered` receipts live or via the `receipts` table (30-day TTL) when the sender is offline. An `ack` with `status: "failed"` (message could not be decrypted) is relayed as `failed` instead, via `failed_receipts`
  - Pushes `contacts_changed` (request received, accepted or contact removed) and `key_changed` (a contact's public key changed) to online users
  - Background hourly asyncio purge loop (`PURGE_BATCH_SIZE = 500`) cleans expired rows from `queued_messages`, `receipts` and `failed_receipts`
  - `GET /chat/pending-count` returns the authenticated user's queued message count

### Observability & Security Headers
- Structured JSON logs (`logging_config.py`) logging truncated keyed HMAC-SHA256 digests (`phone_hash()`) instead of raw phone numbers, OTPs, tokens, or message ciphertexts
- `GET /health` verifies the background purge task is still running and probes DB readiness (`SELECT 1`), returning `503` if either fails
- `GET /metrics` exposes in-memory counters (`auth_failures`, `ws_connections`, `ws_rate_limited`, `messages_rejected`, `messages_accepted`, `messages_delivered`, `messages_undecryptable`, `purge_rows`, `push_failures`, `presence_events_sent`, `typing_dropped`) and a 30s TTL-cached `queue_depth`, enabled only when `ENV=dev` (`404` otherwise)
- HTTP security headers middleware: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, a deny-all `Content-Security-Policy` on API responses, HSTS outside dev, and `Cache-Control: no-store` on `/auth/*`; CORS restricted to `settings.allowed_origins`
- API docs (`/docs`, `/redoc`, `/openapi.json`) are served only when `ENV=dev`

### Frontend (`e2e-chat/frontend/`)
- 2-panel chat UI (sidebar + thread, collapses under 760px) with warm paper-and-ink-brown styling and ink-wash SVG/image motifs
- Content Security Policy `<meta>` tag in `index.html` (`default-src 'self'`, strict `connect-src`, `style-src`, `font-src`, `img-src`, `script-src`)
- End-to-end encryption (`crypto.js`, `keystore.js`): non-extractable ECDH P-256 identity keys in per-account IndexedDB, HKDF-SHA256 root + per-epoch directional chain keys, AES-256-GCM encryption (`version | epoch | counter | iv | ciphertext+tag`), out-of-order skipped-key cache (cap 100) + replay protection, TOFU key-change blocking banner, 60-digit safety-number Verify dialog, and Reset keys control (replaces this device's identity but keeps contacts' pinned keys, so a swapped key is still caught)
- Reliable client delivery in `websocket.js`: client-generated `crypto.randomUUID()` `msg_id`, `pendingResend` buffer (max 100) re-sent on reconnect/token refresh, automatic `ack` emission on `message` frames, and at-least-once deduplication (`seenIds`, max 500)
- Delivery & presence UI (`ui.js`, `style.css`): pending/sent/delivered ticks or "Not delivered", `"Online"` / `"Last seen"` / `"typing…"` (5s auto-clear, 3s throttled input), sidebar online dots, a `Presence: Contacts / Nobody` toggle, and an offline status when the connection drops
- Contact requests, removals and key changes appear live; each chat keeps its own unsent draft and unread count (also shown in the tab title)
- Resetting keys and removing a contact ask for confirmation; contacts can be opened from the keyboard
- Safe DOM rendering via `textContent` (never `innerHTML`), toast notifications (`showToast()`) for non-fatal errors without dropping the socket
- Sidebar **Logout** button calling `/auth/logout` and clearing `sessionStorage` while retaining IndexedDB device keys
- Exponential-backoff WS reconnect skipping terminal close codes `4001`, `4002`, `4003`, and `1009`
- Automatic `401` token refresh in `authedFetch()` and readable `429` handling in `auth.js`

---

## Architecture

### Backend (`e2e-chat/backend/`)

- **Framework:** Python, FastAPI
- **Transport:** WebSockets (`fastapi.WebSocket`)
- **Database:** SQLite via SQLAlchemy (`PRAGMA foreign_keys=ON`)
- **Auth:** Phone number + OTP → JWT access & rotating refresh tokens
- **Structure:**
  - `app/main.py` — FastAPI app, hourly lifespan purge loop, CORS + security headers middleware, `/health`, `/metrics`, router & `/ws` wiring
  - `app/config.py` — `pydantic-settings` config (`env`, `secret_key` and SMS provider validators, `allowed_origins`, OTP limits)
  - `app/database.py` — SQLAlchemy engine, SQLite FK listener, session factory, `Base`
  - `app/dependencies.py` — `get_current_user` Bearer dependency
  - `app/logging_config.py` — JSON formatter and `phone_hash()` helper
  - `app/metrics.py` — thread-safe in-memory counters and 30s TTL-cached queue depth
  - `app/rate_limit.py` — `SlidingWindowLimiter` and `TokenBucket`
  - `app/models/` — `User` (`users`), `OTPRequest` (`otp_requests`), `RefreshToken` (`refresh_tokens`), `Contact` (`contacts`), `QueuedMessage` (`queued_messages`), `Receipt` (`receipts`), `FailedReceipt` (`failed_receipts`)
  - `app/schemas/` — Pydantic validation models for `auth.py`, `contact.py`, and typed WS frames in `message.py`
  - `app/services/` — `jwt_handler.py`, `otp_service.py`, `sms_service.py` (Twilio Verify client), `contacts.py` (mutual-contact and block checks), `message_queue.py`
  - `app/routers/` — `auth.py`, `contact.py`, `chat.py` (`/chat/pending-count`), `users.py` (`/users/me/key`, `/users/{phone}/key`, `/users/me/settings`)
  - `app/websocket/` — `connection_manager.py` (`MessageBroker` ABC, `ConnectionManager`), `chat_socket.py` (`/ws` endpoint, keyset drain, send/ack/typing/presence handlers, live contact and key updates)
  - `tests/` — `pytest` suite: one file per phase (`test_phase*.py`), plus contact consent, live updates, OTP delivery, phone numbers and security hardening

### Frontend (`e2e-chat/frontend/`)

- **Stack:** Vanilla HTML/CSS/ES modules (no framework)
- **Structure:**
  - `frontend/index.html` — CSP meta tag, sidebar with search, add-contact form, footer controls, thread panel, Verify and confirm dialogs, login overlay
  - `frontend/css/style.css` — design tokens, responsive layout, toast/warning banners, Verify dialog, presence dot, and tick styles
  - `frontend/js/auth.js` — `/auth/*` requests, `logout()`, `429` handling, `sessionStorage` tokens, `authedFetch()`
  - `frontend/js/contacts.js` — `/contacts/*` REST helpers
  - `frontend/js/users.js` — `/users/*` public key & presence settings helpers
  - `frontend/js/crypto.js` — Web Crypto ECDH P-256, HKDF symmetric ratchet, AES-256-GCM, fingerprints & safety numbers
  - `frontend/js/keystore.js` — per-account IndexedDB stores (`identity`, `peers`, `sessions`)
  - `frontend/js/session.js` — stored-session upgrades, per-contact locking, reconnect after token expiry
  - `frontend/js/api-base.js` — backend URLs: port 8000 on localhost, the page's own origin elsewhere
  - `frontend/js/phone.js` — phone number and code clean-up, readable API errors
  - `frontend/js/*.test.mjs` — `node:test` suites for crypto, sessions, sockets, auth, phone input and API URLs
  - `frontend/js/main.js` — UI/socket/crypto orchestrator, in-memory `messageStore`, drafts and unread counts, TOFU/Verify/Reset wiring, presence & typing
  - `frontend/js/ui.js` — pure DOM rendering (`renderMessage()`, `updateMessageStatus()`, `showToast()`, presence/Verify/banner helpers)
  - `frontend/js/websocket.js` — `ChatSocket` lifecycle, typed frame routing, `pendingResend`, auto-`ack`, `seenIds` deduplication, typing & presence frames
  - `frontend/assets/` — `Chat-bg.png`, `branch.svg`, `mountains.svg`

### Landing / Marketing Site (`shizukasa-website/`)

- **Stack:** TanStack Start, React, TypeScript, Tailwind CSS v4, shadcn/ui (Radix primitives), Vite, Bun
- Single-page design with ink-wash hero, CTA, contact footer, `IntersectionObserver` scroll reveals, and live JST clock

### Message flow

```
Client A ──(WS: {token: "..."})────────────────→ /ws (Origin + 10s auth timeout)
                                                       │
                                            _authenticate_socket() → user_id
                                                       │
                                            register() + flush pending queue & receipts
                                                       │
Client A ──(WS: send {msg_id, to, ciphertext})→ /ws (<= 8 KB, TokenBucket, Contact check)
                                                       │
                                            message_queue.enqueue() (idempotent)
                                            Client A ←(WS: sent {msg_id})
                                                       │
                                      ┌────────────────┴────────────────┐
                                      ▼ online                          ▼ offline
                           manager.send_to_user()             stays in queued_messages
                                      │                                 │
                                      └──────────→ Client B ←(WS: message) on connect
                                                       │
Client B ──(WS: ack {msg_id, from})────────────→ mq.ack() deletes row
                                                       │
                                      ┌────────────────┴────────────────┐
                                      ▼ sender online                   ▼ sender offline
                           Client A ←(WS: delivered)          stored in receipts table
```

If Client B can't decrypt the message, its `ack` carries `status: "failed"` and
Client A gets `failed` instead of `delivered`, shown as "Not delivered".

### Auth flow

```
Client ──POST /auth/request-otp──→ Server (3/phone/15m, 20/IP/h, HMAC-SHA256 otp_hash)
Client ──POST /auth/verify-otp───→ Server (lockout check, verifies OTP, creates User + RefreshToken,
                                           returns access + refresh JWT)
Client ──POST /auth/refresh──────→ Server (rotates jti, revokes family on reuse, verifies User exists)
Client ──POST /auth/logout───────→ Server (revokes refresh token)
Client ──GET  /contacts/ ────────→ Server (Bearer access token required)
```

---

## Getting Started

### Prerequisites & Environment

Tested with Python 3.12. Install Python dependencies from `e2e-chat/requirements.txt`:

```bash
cd e2e-chat
pip install -r requirements.txt
```

For local development, set `ENV=dev` (for example in `e2e-chat/backend/.env`):

```env
ENV=dev
SECRET_KEY=dev-only-secret-change-me
```

`e2e-chat/backend/.env.example` lists every setting.

### Sending real login codes (any country)

1. In the [Twilio Console](https://console.twilio.com), create a **Verify** service and copy its SID (`VA...`).
2. Under **Verify > Settings > Geo permissions**, enable the countries you want to serve.
3. Create an API key and fill in `e2e-chat/backend/.env`:

   ```env
   SMS_PROVIDER=twilio_verify
   TWILIO_VERIFY_SERVICE_SID=VA...
   TWILIO_API_KEY_SID=SK...
   TWILIO_API_KEY_SECRET=...
   ```

4. Restart the backend. Codes are now texted and no longer shown in the browser.

Trial accounts can only text numbers you have verified with Twilio; upgrade to
reach everyone. Some countries require sender registration first. If codes don't
arrive, look for `sms_provider_error` in the backend log: it holds Twilio's
[error code](https://www.twilio.com/docs/verify/api/error-codes).

### Deploying

- Set `ENV=prod`, a random `SECRET_KEY` of 32+ characters, and `ALLOWED_ORIGINS=["https://your-domain"]`.
- Serve everything over HTTPS on one domain: the landing site at `/`, `e2e-chat/frontend/` at `/chat/` (its "Start Chatting" button links there), and reverse-proxy `/auth`, `/contacts`, `/users`, `/ws` and exactly `/chat/pending-count` to the backend. Redirect `/chat` to `/chat/`, or the frontend's relative paths break. Off localhost, the frontend calls its own origin.
- Run a single worker (connections and rate limits are held in memory), and let uvicorn see real client IPs, or everyone shares the proxy's rate limit:

  ```bash
  uvicorn app.main:app --proxy-headers --forwarded-allow-ips=<proxy ip> --ws-max-size 16384
  ```

### Local development notes

> In non-`dev` environments (`ENV=prod`), startup fails unless `SECRET_KEY` is at least 32 characters and not the dev default. New tables are created automatically at startup, but existing ones are never altered. If a very old `e2e-chat/backend/chat_app.db` fails with missing columns, delete it to start fresh; that erases its accounts and contacts.

### Backend

```bash
cd e2e-chat/backend
uvicorn app.main:app --reload
```

Server runs at `http://localhost:8000`:
- Health check: `GET http://localhost:8000/health`
- Dev metrics (`ENV=dev` only): `GET http://localhost:8000/metrics`
- API docs (`ENV=dev` only): `http://localhost:8000/docs`
- WebSocket endpoint: `ws://localhost:8000/ws` (first frame must be `{"token": "<access_token>"}`)

### Frontend

Serve `e2e-chat/frontend/` on an allowed origin such as port `3000`:

```bash
cd e2e-chat/frontend
python -m http.server 3000
```

Open `http://localhost:3000` in two browser windows/tabs, sign in with two phone numbers (e.g. `+15555550101` and `+15555550102`), add one as a contact of the other, accept the request, and start messaging.

### Tests

Run the backend security and integration test suite (`pytest` + FastAPI `TestClient`):

```bash
cd e2e-chat/backend
pytest tests -v
```

Run the frontend unit tests (`Node.js` 22+):

```bash
cd e2e-chat/frontend
node --test js/*.test.mjs
```

### Landing Site

```bash
cd shizukasa-website
bun install          # or npm install
bun run dev          # or npm run dev; opens on http://localhost:8080
```

In development, "Start Chatting" opens `http://localhost:3000/`, so serve the
chat frontend there.

`bun run build` targets Cloudflare Workers. `bun run preview` does not work with
that output; to try a production build locally, build it for Node instead:

```bash
NITRO_PRESET=node-server bun run build
node .output/server/index.mjs
```

---

## Roadmap

| Phase | Scope                                                       | Status  |
| ----- | ----------------------------------------------------------- | ------- |
| 1     | Bare-bones WebSocket send/receive                           | ✅ Done |
| 2a    | OTP auth + JWT tokens + contact management                  | ✅ Done |
| 2b    | Gate WebSocket endpoint behind auth                         | ✅ Done |
| 2c    | Wire frontend to auth endpoints + login UI                  | ✅ Done |
| 2d    | Security hardening & pytest suite                           | ✅ Done |
| 3     | End-to-end encryption (ECDH + HKDF symmetric ratchet + GCM) | ✅ Done |
| 4     | Reliable delivery, offline queue, receipts & UI ticks       | ✅ Done |
| 5     | Minimal privacy-aware presence & typing indicators          | ✅ Done |
| 6     | Multi-device sync                                           | Planned |
| 7     | Redis pub/sub `MessageBroker` & horizontal scaling          | Planned |

**Near-term to-dos:**

- Swap `ConnectionManager` (`MessageBroker`) for a Redis pub/sub backend when scaling across workers

---

## Security Notes

- Private identity keys (`ECDH P-256`, non-extractable) and ratchet chain state live in per-account IndexedDB; the server only ever holds public keys and opaque ciphertext.
- Used message keys are discarded and the root key is a non-extractable `CryptoKey`, but the identity key exchange is static (no prekeys or DH ratchet): someone who obtains an identity private key can derive past and future session keys, and there is no post-compromise recovery.
- `textContent` (not `innerHTML`) and a strict CSP `<meta>` tag are used to mitigate XSS in the frontend.
- `send_to_user()` delivers 1-on-1 strictly between verified contacts (`owner ↔ contact`), rejecting unauthorized recipients uniformly with `not_permitted`.
- Sender identity on `/ws` is always derived from the verified access JWT, never from client-supplied fields.
- Logs emit JSON lines with truncated keyed hashes (`phone_hash`) and never record raw phone numbers, OTPs, tokens, or message content. SQL error parameters are hidden, and phone numbers in Uvicorn's access log paths are replaced by the same hash; a reverse proxy in front needs its own redaction.
- In production, set `ENV=prod`, supply a cryptographically random 32+ character `SECRET_KEY`, and configure `ALLOWED_ORIGINS` explicitly.

---

## Tech Stack

- **Backend:** Python, FastAPI, WebSockets, SQLAlchemy, Pydantic, pydantic-settings, python-jose, Uvicorn, pytest, httpx
- **Frontend:** HTML, CSS, Vanilla ES Modules, Google Fonts
- **Landing Site:** TanStack Start, React, TypeScript, Tailwind CSS v4, shadcn/ui, Vite, Bun
- **Security:** Web Crypto API (ECDH P-256, HKDF-SHA256, AES-256-GCM), IndexedDB

---

## License

Released under the [MIT License](LICENSE).
