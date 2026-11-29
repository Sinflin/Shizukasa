from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from jose import JWTError
from pydantic import ValidationError
from sqlalchemy import or_, text
from sqlalchemy.exc import SQLAlchemyError

import app.database as database
import app.metrics as metrics
from app.config import settings
from app.database import Base, engine
from app.logging_config import configure_logging, phone_hash
from app.models import contact as _contact_models, message as _message_models, otp as _otp_models, token as _token_models, user as _user_models  # noqa: F401
from app.models.contact import Contact
from app.models.user import User
from app.rate_limit import TokenBucket
from app.routers import auth, contact
from app.schemas.message import WSAuthPayload, WSMessagePayload
from app.services import message_queue as mq
from app.services.jwt_handler import decode_token
from app.websocket.connection_manager import ConnectionManager

configure_logging()
log = logging.getLogger("chat")

Base.metadata.create_all(bind=engine)

MAX_WS_FRAME_BYTES = 8192
AUTH_TIMEOUT_SEC = 10
RATE_LIMIT_CAPACITY = 20
RATE_LIMIT_REFILL = 2.0
MAX_CONSECUTIVE_VIOLATIONS = 5


async def _purge_loop() -> None:
    while True:
        try:
            m, r = await run_in_threadpool(mq.purge_expired)
            log.info("purge", extra={"event": "purge", "messages": m, "receipts": r})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("purge_failed", extra={"event": "purge_failed"})
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_purge_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="E2E Chat Application",
    description="End to End Chatting Website using WebSocket and FastAPI.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(contact.router)

manager = ConnectionManager()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/auth"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health():
    try:
        db = database.SessionLocal()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
    except Exception:
        log.exception("health_check_failed", extra={"event": "health_check_failed"})
        return JSONResponse({"status": "unhealthy"}, status_code=503)
    return {"status": "ok"}


@app.get("/metrics")
def get_metrics():
    if settings.env != "dev":
        return JSONResponse({"detail": "not found"}, status_code=404)
    return metrics.snapshot()


@app.get("/")
def root():
    return {"message": "Server is running!"}


def _user_exists(phone_number: str) -> bool:
    db = database.SessionLocal()
    try:
        return db.get(User, phone_number) is not None
    finally:
        db.close()


def _contact_exists(sender: str, recipient: str) -> bool:
    db = database.SessionLocal()
    try:
        return (
            db.query(Contact)
            .filter(
                or_(
                    (Contact.owner_phone == sender) & (Contact.contact_phone == recipient),
                    (Contact.owner_phone == recipient) & (Contact.contact_phone == sender),
                )
            )
            .first()
            is not None
        )
    finally:
        db.close()


async def _authenticate_socket(websocket: WebSocket) -> str | None:
    try:
        raw = await websocket.receive_text()
        if len(raw.encode("utf-8")) > MAX_WS_FRAME_BYTES:
            await websocket.send_text(json.dumps({"error": "message_too_large"}))
            await websocket.close(code=1009)
            return None
        payload = WSAuthPayload.model_validate_json(raw)
    except WebSocketDisconnect:
        return None
    except (ValidationError, ValueError):
        await websocket.send_text(json.dumps({"error": "invalid_auth"}))
        await websocket.close(code=4001)
        return None

    try:
        user_id = decode_token(payload.token, expected_type="access")
    except JWTError:
        await websocket.send_text(json.dumps({"error": "invalid_token"}))
        await websocket.close(code=4001)
        return None

    try:
        exists = await run_in_threadpool(_user_exists, user_id)
    except SQLAlchemyError:
        log.exception("ws_auth_db_failed", extra={"event": "ws_auth_db_failed"})
        await websocket.send_text(json.dumps({"error": "service_unavailable"}))
        await websocket.close(code=4001)
        return None

    if not exists:
        await websocket.send_text(json.dumps({"error": "invalid_token"}))
        await websocket.close(code=4001)
        return None

    log.info("ws_auth", extra={"event": "ws_auth", "user": phone_hash(user_id)})
    await websocket.send_text(json.dumps({"message": "authenticated"}))
    return user_id


async def _drain_pending(user_id: str, websocket: WebSocket) -> None:
    try:
        pending = await run_in_threadpool(mq.pending_for, user_id)
    except Exception:
        log.exception("ws_drain_query_failed", extra={"event": "ws_drain_query_failed", "user": phone_hash(user_id)})
        return
    for sender, msg_id, payload in pending:
        try:
            await websocket.send_text(json.dumps({"from": sender, "id": msg_id, "message": payload}))
        except Exception:
            log.warning("ws_drain_send_failed", extra={"event": "ws_drain_send_failed", "user": phone_hash(user_id)})
            break
        await run_in_threadpool(mq.ack, user_id, sender, msg_id)


def _check_origin(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    # Non-browser clients omit Origin; browsers always supply it on WS upgrades.
    if origin is None:
        return True
    return origin in settings.allowed_origins


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    if not _check_origin(websocket):
        await websocket.close(code=4003)
        return

    try:
        user_id = await asyncio.wait_for(_authenticate_socket(websocket), timeout=AUTH_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        try:
            await websocket.send_text(json.dumps({"error": "auth_timeout"}))
            await websocket.close(code=4001)
        except Exception:
            pass
        metrics.inc("auth_failures")
        return

    if user_id is None:
        metrics.inc("auth_failures")
        return

    metrics.inc("ws_connections")
    bucket = TokenBucket(capacity=RATE_LIMIT_CAPACITY, refill_per_sec=RATE_LIMIT_REFILL)
    consecutive_violations = 0

    await manager.register(user_id, websocket)
    try:
        await _drain_pending(user_id, websocket)
        while True:
            raw = await websocket.receive_text()

            if len(raw.encode("utf-8")) > MAX_WS_FRAME_BYTES:
                metrics.inc("messages_rejected")
                await websocket.send_text(json.dumps({"error": "message_too_large"}))
                await websocket.close(code=1009)
                return

            if not bucket.consume():
                consecutive_violations += 1
                metrics.inc("ws_rate_limited")
                await websocket.send_text(json.dumps({"error": "rate_limited"}))
                if consecutive_violations >= MAX_CONSECUTIVE_VIOLATIONS:
                    await websocket.close(code=1008)
                    return
                continue
            consecutive_violations = 0

            try:
                msg = WSMessagePayload.model_validate_json(raw)
            except (ValidationError, ValueError):
                metrics.inc("messages_rejected")
                await websocket.send_text(json.dumps({"error": "invalid_message"}))
                continue

            try:
                permitted = await run_in_threadpool(_contact_exists, user_id, msg.to)
            except SQLAlchemyError:
                log.exception("ws_contact_check_failed", extra={"event": "ws_contact_check_failed"})
                await websocket.send_text(json.dumps({"error": "service_unavailable"}))
                continue

            if not permitted:
                metrics.inc("messages_rejected")
                await websocket.send_text(json.dumps({"error": "not_permitted"}))
                continue

            msg_id = msg.id or str(uuid.uuid4())
            # Sender identity always comes from verified JWT, never client input.
            wire = json.dumps({"from": user_id, "id": msg_id, "message": msg.message})
            delivered = await manager.send_to_user(msg.to, wire)
            if not delivered:
                try:
                    await run_in_threadpool(mq.enqueue, user_id, msg.to, msg_id, msg.message)
                except mq.QueueError as exc:
                    metrics.inc("messages_rejected")
                    log.warning(
                        "ws_enqueue_rejected",
                        extra={"event": "ws_enqueue_rejected", "code": exc.code, "user": phone_hash(user_id)},
                    )
                    await websocket.send_text(json.dumps({"error": exc.code}))
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(user_id, websocket)
