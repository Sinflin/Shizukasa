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

## Status

- **Phase 1 — Bare-bones WebSocket messaging:** ✅ Complete
- **Phase 2 (2a–2c) — OTP auth, contacts & frontend wiring:** ✅ Complete
- **Offline Queue — Persistent undelivered message queue & receipts:** ✅ Complete
- **Phase 2d — Security hardening & test suite:** ✅ Complete

The app supports authenticated 1-on-1 text messaging over WebSockets with
contact-gated delivery, offline message queueing and drain-on-connect, OTP
phone-number authentication with lockout and rate limiting, rotating refresh
tokens with reuse detection, CSP-protected frontend UI, and an automated
`pytest` security test suite. The OTP service currently echoes `otp_dev_only`
only when `ENV=dev` pending a real SMS provider.

---

## Features (planned, per project spec)

- End-to-end encryption (client-side, private keys never leave the device)
- One-on-one messaging only (no group chat, by design)
- Reliable message delivery over a persistent WebSocket connection
- Multi-device sync and horizontal scaling via a `MessageBroker` pub/sub backend

## Features (currently implemented)

### Authentication & Sessions
- **OTP-based phone-number login** (`/auth/request-otp`, `/auth/verify-otp`)
  - 6-digit OTPs generated with `secrets.choice` and stored as HMAC-SHA256 digests (`otp_hash`), verified with `hmac.compare_digest`
  - Prior unused OTPs are invalidated when a new OTP is issued; expired OTPs are purged opportunistically
  - Account lockout after `otp_max_attempts` (5) failed attempts for `otp_lockout_minutes` (15)
  - Sliding-window rate limiting on OTP requests (3/phone/15 min, 20/IP/hour -> HTTP `429`)
  - `otp_dev_only` is omitted unless `ENV=dev`
- **JWT access & rotating refresh tokens** (`/auth/refresh`, `/auth/logout`)
  - Access and refresh tokens include `jti` and `iat` claims, pin `HS256`, and require `exp`, `iat`, and `jti` on decode
  - Refresh tokens are tracked in `refresh_tokens` (`jti` PK, `revoked`); rotating revokes the prior `jti` and reuse of a revoked `jti` revokes all refresh tokens for that user
  - `/auth/refresh` verifies the user still exists; `/auth/logout` revokes the presented refresh token
- **Fail-closed configuration** — non-`dev` startup fails unless `SECRET_KEY` is set to at least 32 characters and is not the dev sentinel

### Contacts & Messaging
- **Contact management** (`/contacts/add`, `/contacts/`)
  - Enforces DB uniqueness (`uq_owner_contact`), non-self constraint (`ck_no_self_contact`), and SQLite foreign keys (`PRAGMA foreign_keys=ON`)
  - Catches `IntegrityError` (`409` duplicate, generic `404` for unknown numbers and self-add to prevent enumeration)
  - Rate-limited to 10 adds per minute per user
- **Hardened WebSocket transport (`/ws`)**
  - Origin header validated against `settings.allowed_origins` (closes `4003` on mismatch)
  - 10s auth handshake timeout (`asyncio.wait_for`, closes `4001` on failure/timeout)
  - 8 KB maximum frame size (closes `1009`) and strict Pydantic frame validation (`WSAuthPayload`, `WSMessagePayload`)
  - Per-connection `TokenBucket` rate limit (20 messages burst, 2/sec refill); drops excess with `{"error": "rate_limited"}` and closes (`1008`) after 5 consecutive violations
  - Contact-gated delivery: allowed only if sender added recipient OR recipient added sender (`{"error": "not_permitted"}` regardless of whether recipient exists)
  - Targeted 1-on-1 delivery via `ConnectionManager` (behind `MessageBroker` ABC) with stale-socket cleanup (`disconnect(user_id, websocket)` only removes the matching socket; duplicate logins close old socket with `4002`)
- **Offline message queue & receipts (`message_queue.py`)**
  - Undelivered messages persist in `queued_messages` (max 1000/recipient, 30-day TTL, idempotent on `(sender_phone, id)`) and drain in order upon recipient reconnect
  - Supports `pending_receipts` and an hourly background purge task for expired records

### Observability & Security Headers
- Structured JSON logs (`logging_config.py`) logging truncated SHA-256 digests (`phone_hash()`) instead of raw phone numbers, OTPs, tokens, or message bodies
- `GET /health` database readiness probe (`SELECT 1`, returns `503` on failure)
- `GET /metrics` in-memory counters (`auth_failures`, `ws_connections`, `ws_rate_limited`, `messages_rejected`), exposed only when `ENV=dev` (`404` otherwise)
- HTTP security headers middleware: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` on `/auth/*`; CORS restricted to `settings.allowed_origins`

### Frontend (`e2e-chat/frontend/`)
- 2-panel chat UI (sidebar + thread, collapses under 760px) with warm paper-and-ink-brown styling and ink-wash SVG/image motifs
- Content Security Policy `<meta>` tag in `index.html` (`default-src 'self'`, strict `connect-src`, `style-src`, `font-src`, `img-src`, `script-src`)
- Safe DOM rendering via `textContent` (never `innerHTML`), toast notifications (`showToast()`) for non-fatal errors (`rate_limited`, `not_permitted`) without dropping the socket
- Sidebar **Logout** button calling `/auth/logout` and clearing `sessionStorage`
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
  - `app/main.py` — FastAPI app, lifespan purge task, CORS + security headers middleware, `/health`, `/metrics`, hardened `/ws` endpoint
  - `app/config.py` — `pydantic-settings` config (`env`, `secret_key` validator, `allowed_origins`, OTP limits)
  - `app/database.py` — SQLAlchemy engine, SQLite FK listener, session factory, `Base`
  - `app/dependencies.py` — `get_current_user` Bearer dependency
  - `app/logging_config.py` — JSON formatter and `phone_hash()` helper
  - `app/metrics.py` — thread-safe in-memory counters
  - `app/rate_limit.py` — `SlidingWindowLimiter` and `TokenBucket`
  - `app/models/` — `User` (`users`), `OTPRequest` (`otp_requests`), `RefreshToken` (`refresh_tokens`), `Contact` (`contacts`), `QueuedMessage` (`queued_messages`), `PendingReceipt` (`pending_receipts`)
  - `app/schemas/` — Pydantic validation models for `auth.py`, `contact.py`, and `message.py`
  - `app/services/` — `jwt_handler.py`, `otp_service.py`, `message_queue.py`
  - `app/routers/` — `auth.py`, `contact.py`
  - `app/websocket/connection_manager.py` — `MessageBroker` ABC and `ConnectionManager`
  - `tests/` — `conftest.py`, `test_phase1_ws.py`, `test_phase2_auth_contacts.py`, `test_phase2d_security.py`

### Frontend (`e2e-chat/frontend/`)

- **Stack:** Vanilla HTML/CSS/ES modules (no framework)
- **Structure:**
  - `frontend/index.html` — CSP meta tag, sidebar with search, add-contact form, logout button, thread panel, login overlay
  - `frontend/css/style.css` — design tokens, responsive layout, logout button, toast banner styles
  - `frontend/js/auth.js` — `/auth/*` requests, `logout()`, `429` handling, `sessionStorage` tokens, `authedFetch()`
  - `frontend/js/contacts.js` — `/contacts/*` REST helpers
  - `frontend/js/main.js` — UI/socket orchestrator, in-memory `messageStore`, login/logout wiring
  - `frontend/js/ui.js` — pure DOM rendering (`renderMessage()`, `showToast()`, contact list & status helpers)
  - `frontend/js/websocket.js` — `ChatSocket` lifecycle, auth handshake, non-fatal error handling, backoff/close code handling
  - `frontend/assets/` — `Chat-bg.png`, `branch.svg`, `mountains.svg`

### Landing / Marketing Site (`shizukasa-website/`)

- **Stack:** TanStack Start, React, TypeScript, Tailwind CSS v4, shadcn/ui (Radix primitives), Vite, Bun
- Single-page design with ink-wash hero, CTA, contact footer, `IntersectionObserver` scroll reveals, and live JST clock

### Message flow

```
Client A ──(WS: {token: "..."})──→ FastAPI /ws (Origin + 10s auth timeout)
                                       │
                            _authenticate_socket() → decode JWT → user_id
                                       │
                            ConnectionManager.register(user_id, ws) + drain queue
                                       │
Client A ──(WS: {to, message})───→ /ws (<= 8 KB, TokenBucket, Contact check)
                                       │
                        ┌──────────────┴──────────────┐
                        ▼ online                      ▼ offline
         ConnectionManager.send_to_user()     message_queue.enqueue()
                        │                             │
                        ▼                             ▼
         Client B ←(WS: {from, id, message})   drained on Client B connect
```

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

Install Python dependencies from `e2e-chat/requirements.txt`:

```bash
cd e2e-chat
pip install -r requirements.txt
```

For local development, set `ENV=dev` (for example in `e2e-chat/backend/.env`):

```env
ENV=dev
SECRET_KEY=dev-only-secret-change-me
```

> In non-`dev` environments (`ENV=prod`), startup fails unless `SECRET_KEY` is at least 32 characters and not the dev default. If upgrading from a pre-Phase 2d SQLite database, remove the old `e2e-chat/backend/chat_app.db` so updated tables are created cleanly.

### Backend

```bash
cd e2e-chat/backend
uvicorn app.main:app --reload
```

Server runs at `http://localhost:8000`:
- Health check: `GET http://localhost:8000/health`
- Dev metrics (`ENV=dev` only): `GET http://localhost:8000/metrics`
- API docs: `http://localhost:8000/docs`
- WebSocket endpoint: `ws://localhost:8000/ws` (first frame must be `{"token": "<access_token>"}`)

### Frontend

Serve `e2e-chat/frontend/` on an allowed origin such as port `3000`:

```bash
cd e2e-chat/frontend
python -m http.server 3000
```

Open `http://localhost:3000` in two browser windows/tabs, sign in with two phone numbers (e.g. `+1111111111` and `+2222222222`), add one as a contact of the other, and start messaging.

### Tests

Run the backend security and integration test suite (`pytest` + FastAPI `TestClient`):

```bash
cd e2e-chat/backend
pytest tests -v
```

### Landing Site

```bash
cd shizukasa-website
bun install          # or npm install
bun run dev          # or npm run dev
```

---

## Roadmap

| Phase | Scope                                                       | Status        |
| ----- | ----------------------------------------------------------- | ------------- |
| 1     | Bare-bones WebSocket send/receive                           | ✅ Done       |
| 2a    | OTP auth + JWT tokens + contact management                  | ✅ Done       |
| 2b    | Gate WebSocket endpoint behind auth                         | ✅ Done       |
| 2c    | Wire frontend to auth endpoints + login UI                  | ✅ Done       |
| 2d    | Security hardening, offline queue & pytest suite            | ✅ Done       |
| 3     | End-to-end encryption (HKDF-based ratchet, forward secrecy) | Planned       |
| 4     | Minimized server-side metadata & full receipt flow          | Planned       |
| 5     | Presence (online/offline, last seen)                        | Planned       |
| 6     | Multi-device sync                                           | Planned       |
| 7     | Redis pub/sub `MessageBroker` & horizontal scaling          | Planned       |

**Near-term to-dos:**

- Client-side key generation & storage via Web Crypto API and IndexedDB (non-extractable keys)
- End-to-end encryption handshake and message payload encryption/decryption in frontend
- Replace dev-only OTP echo with a real SMS provider (e.g. Twilio)
- Swap `ConnectionManager` (`MessageBroker`) for a Redis pub/sub backend when scaling across workers
- Wire WebSocket delivery receipt acks between clients and `pending_receipts`

---

## Security Notes

- Private keys are intended to stay client-side only; the server only ever relays payloads and (in Phase 3+) public keys.
- `textContent` (not `innerHTML`) and a strict CSP `<meta>` tag are used to mitigate XSS in the frontend.
- `send_to_user()` delivers 1-on-1 strictly between verified contacts (`owner ↔ contact`), rejecting unauthorized recipients uniformly with `not_permitted`.
- Sender identity on `/ws` is always derived from the verified access JWT, never from client-supplied fields.
- Logs emit JSON lines with truncated SHA-256 hashes (`phone_hash`) and never record raw phone numbers, OTPs, tokens, or message content.
- In production, set `ENV=prod`, supply a cryptographically random 32+ character `SECRET_KEY`, and configure `ALLOWED_ORIGINS` explicitly.

---

## Tech Stack

- **Backend:** Python, FastAPI, WebSockets, SQLAlchemy, Pydantic, pydantic-settings, python-jose, Uvicorn, pytest, httpx
- **Frontend:** HTML, CSS, Vanilla ES Modules, Google Fonts
- **Landing Site:** TanStack Start, React, TypeScript, Tailwind CSS v4, shadcn/ui, Vite, Bun
- **Security (planned):** Web Crypto API, HKDF ratchet, IndexedDB

---

## License

_Not yet decided._
