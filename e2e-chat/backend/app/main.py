from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

import app.database as database
import app.metrics as metrics
from app.config import settings
from app.database import Base, engine
from app.logging_config import configure_logging
from app.models import contact as _contact_models, message as _message_models, otp as _otp_models, token as _token_models, user as _user_models  # noqa: F401
from app.routers import auth, chat, contact, users
from app.services import message_queue as mq
from app.websocket.chat_socket import manager, websocket_endpoint  # noqa: F401

configure_logging()
log = logging.getLogger("chat")

if settings.env == "dev":
    log.warning("dev mode: OTP codes are echoed to clients", extra={"event": "dev_otp_echo_enabled"})

Base.metadata.create_all(bind=engine)


async def _purge_loop() -> None:
    while True:
        started = time.monotonic()
        try:
            m, r = await run_in_threadpool(mq.purge_expired)
            rows = m + r
            metrics.inc("purge_rows", rows)
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log.info(
                "purge",
                extra={"event": "purge", "rows": rows, "messages": m, "receipts": r, "duration_ms": duration_ms},
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("purge_failed", extra={"event": "purge_failed"})
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_purge_loop())
    app.state.purge_task = task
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
app.include_router(chat.router)
app.include_router(users.router)
app.add_api_websocket_route("/ws", websocket_endpoint)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/auth"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health(request: Request):
    purge_task = getattr(request.app.state, "purge_task", None)
    if purge_task is not None and purge_task.done():
        return JSONResponse({"status": "unhealthy", "reason": "purge_task_stopped"}, status_code=503)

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
    return metrics.snapshot(depth_fetcher=mq.queue_depth)


@app.get("/")
def root():
    return {"message": "Server is running!"}
