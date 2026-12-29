from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from jose import JWTError
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

import app.database as database
import app.metrics as metrics
from app.config import settings
from app.logging_config import phone_hash
from app.models.contact import Contact
from app.models.user import User
from app.rate_limit import TokenBucket
from app.schemas.message import (
    WSAckFrame,
    WSAuthPayload,
    WSClientFrame,
    WSPresenceSubFrame,
    WSSendFrame,
    WSServerContactsChangedFrame,
    WSServerDeliveredFrame,
    WSServerErrorFrame,
    WSServerFailedFrame,
    WSServerKeyChangedFrame,
    WSServerMessageFrame,
    WSServerPresenceFrame,
    WSServerSentFrame,
    WSServerTypingFrame,
    WSTypingFrame,
)
from app.services import message_queue as mq
from app.services.contacts import are_mutual_contacts
from app.services.jwt_handler import decode_token_claims
from app.websocket.connection_manager import ConnectionManager

log = logging.getLogger("chat")

MAX_WS_FRAME_BYTES = 8192
AUTH_TIMEOUT_SEC = 10
RATE_LIMIT_CAPACITY = 20
RATE_LIMIT_REFILL = 2.0
MAX_CONSECUTIVE_VIOLATIONS = 5

_CLIENT_FRAME_ADAPTER = TypeAdapter(WSClientFrame)
manager = ConnectionManager()
_last_seen_mem: dict[str, datetime] = {}


def _user_exists(phone_number: str) -> bool:
    db = database.SessionLocal()
    try:
        return db.get(User, phone_number) is not None
    finally:
        db.close()


def _contact_exists(sender: str, recipient: str) -> bool:
    db = database.SessionLocal()
    try:
        return are_mutual_contacts(db, sender, recipient)
    finally:
        db.close()


def _get_presence_context(user_id: str) -> tuple[str | None, list[tuple[str, str, datetime | None]]]:
    db = database.SessionLocal()
    try:
        me = db.get(User, user_id)
        if me is None or me.presence_visibility != "contacts":
            return (me.presence_visibility if me else None), []
        c1 = aliased(Contact)
        c2 = aliased(Contact)
        rows = (
            db.query(User.phone_number, User.presence_visibility, User.last_seen)
            .join(c1, c1.contact_phone == User.phone_number)
            .join(c2, (c2.owner_phone == User.phone_number) & (c2.contact_phone == user_id))
            .filter(c1.owner_phone == user_id)
            .all()
        )
        return me.presence_visibility, [(p, v, ls) for p, v, ls in rows]
    except SQLAlchemyError:
        log.exception("presence_context_failed", extra={"event": "presence_context_failed", "user": phone_hash(user_id)})
        return None, []
    finally:
        db.close()


def _get_mutual_contact_peers(user_id: str) -> list[tuple[str, str]]:
    db = database.SessionLocal()
    try:
        c1 = aliased(Contact)
        c2 = aliased(Contact)
        rows = (
            db.query(User.phone_number, User.presence_visibility)
            .join(c1, c1.contact_phone == User.phone_number)
            .join(c2, (c2.owner_phone == User.phone_number) & (c2.contact_phone == user_id))
            .filter(c1.owner_phone == user_id)
            .all()
        )
        return [(p, v) for p, v in rows]
    except SQLAlchemyError:
        log.exception("presence_peers_failed", extra={"event": "presence_peers_failed", "user": phone_hash(user_id)})
        return []
    finally:
        db.close()


def _can_relay_typing(sender: str, recipient: str) -> bool:
    db = database.SessionLocal()
    try:
        if not are_mutual_contacts(db, sender, recipient):
            return False
        users = (
            db.query(User.phone_number, User.presence_visibility)
            .filter(User.phone_number.in_([sender, recipient]))
            .all()
        )
        return len(users) == 2 and all(vis == "contacts" for _, vis in users)
    except SQLAlchemyError:
        log.exception("typing_perm_failed", extra={"event": "typing_perm_failed", "user": phone_hash(sender)})
        return False
    finally:
        db.close()


def _record_disconnect_and_get_peers(user_id: str, now: datetime) -> tuple[str | None, list[tuple[str, str]]]:
    db = database.SessionLocal()
    try:
        me = db.get(User, user_id)
        if me is None:
            return None, []
        me.last_seen = now
        vis = me.presence_visibility
        peers: list[tuple[str, str]] = []
        if vis == "contacts":
            c1 = aliased(Contact)
            c2 = aliased(Contact)
            rows = (
                db.query(User.phone_number, User.presence_visibility)
                .join(c1, c1.contact_phone == User.phone_number)
                .join(c2, (c2.owner_phone == User.phone_number) & (c2.contact_phone == user_id))
                .filter(c1.owner_phone == user_id)
                .all()
            )
            peers = [(p, v) for p, v in rows]
        db.commit()
        return vis, peers
    except SQLAlchemyError:
        db.rollback()
        log.exception("last_seen_update_failed", extra={"event": "last_seen_update_failed", "user": phone_hash(user_id)})
        return None, []
    finally:
        db.close()


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _round_5min(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = int(dt.timestamp())
    # Round to nearest 300s boundary so last_seen exposes coarse intervals only.
    rounded = ((epoch + 150) // 300) * 300
    return datetime.fromtimestamp(rounded, tz=timezone.utc)


async def _send_error(websocket: WebSocket, code: str, msg_id: str | None = None) -> None:
    payload = WSServerErrorFrame(code=code, msg_id=msg_id).model_dump_json(exclude_none=True)
    try:
        await websocket.send_text(payload)
    except Exception:
        log.warning("ws_error_send_failed", extra={"event": "ws_error_send_failed", "code": code})


async def _authenticate_socket(websocket: WebSocket) -> tuple[str, float] | None:
    """Return (user_id, access-token expiry as a unix timestamp), or None once rejected."""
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
        claims = decode_token_claims(payload.token, expected_type="access")
        user_id, expires_at = claims["sub"], float(claims["exp"])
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
    return user_id, expires_at


async def _flush_receipts(user_id: str, websocket: WebSocket, *, failed: bool) -> bool:
    frame_type = WSServerFailedFrame if failed else WSServerDeliveredFrame
    cursor = None
    while True:
        receipts = await run_in_threadpool(mq.receipts_batch, user_id, cursor, mq.BATCH_SIZE, failed=failed)
        if not receipts:
            return True
        pushed_ids: list[int] = []
        push_failed = False
        for item in receipts:
            wire = frame_type(msg_id=item.msg_id, to=item.recipient_phone).model_dump_json()
            try:
                await websocket.send_text(wire)
            except Exception:
                metrics.inc("push_failures")
                log.warning(
                    "ws_receipt_push_failed",
                    extra={"event": "ws_receipt_push_failed", "user": phone_hash(user_id)},
                )
                push_failed = True
                break
            pushed_ids.append(item.id)
        if pushed_ids:
            await run_in_threadpool(mq.delete_receipts_by_ids, user_id, pushed_ids, failed=failed)
        if push_failed:
            return False
        if len(receipts) < mq.BATCH_SIZE:
            return True
        last = receipts[-1]
        cursor = (last.created_at, last.id)


async def _flush_pending(user_id: str, websocket: WebSocket) -> bool:
    cursor = None
    while True:
        rows = await run_in_threadpool(mq.pending_batch, user_id, cursor, mq.BATCH_SIZE)
        if not rows:
            break
        for row in rows:
            wire = WSServerMessageFrame(
                msg_id=row.msg_id,
                from_=row.sender_phone,
                ciphertext=row.ciphertext,
                ts=_iso_utc(row.created_at),
            ).model_dump_json(by_alias=True)
            try:
                await websocket.send_text(wire)
            except Exception:
                metrics.inc("push_failures")
                log.warning(
                    "ws_flush_push_failed",
                    extra={"event": "ws_flush_push_failed", "user": phone_hash(user_id)},
                )
                return False
        if len(rows) < mq.BATCH_SIZE:
            break
        last = rows[-1]
        cursor = (last.created_at, last.id)

    return await _flush_receipts(user_id, websocket, failed=False) and await _flush_receipts(
        user_id, websocket, failed=True
    )


async def _send_presence_snapshot(user_id: str, websocket: WebSocket) -> bool:
    self_vis, peers = await run_in_threadpool(_get_presence_context, user_id)
    if self_vis != "contacts":
        return True
    for peer_phone, peer_vis, db_last_seen in peers:
        if peer_vis != "contacts":
            continue
        if manager.is_online(peer_phone):
            wire = WSServerPresenceFrame(user=peer_phone, online=True).model_dump_json(exclude_none=True)
        else:
            ls = _last_seen_mem.get(peer_phone) or db_last_seen
            ls_iso = _iso_utc(_round_5min(ls)) if ls is not None else None
            wire = WSServerPresenceFrame(user=peer_phone, online=False, last_seen=ls_iso).model_dump_json(
                exclude_none=True
            )
        try:
            await websocket.send_text(wire)
            metrics.inc("presence_events_sent")
        except Exception:
            log.warning("ws_presence_snap_failed", extra={"event": "ws_presence_snap_failed", "user": phone_hash(user_id)})
            return False
    return True


async def _broadcast_presence(user_id: str, online: bool, last_seen: datetime | None = None) -> None:
    self_vis, peers = await run_in_threadpool(_get_presence_context, user_id)
    if self_vis != "contacts":
        return
    ls_iso = _iso_utc(_round_5min(last_seen)) if (not online and last_seen is not None) else None
    wire = WSServerPresenceFrame(user=user_id, online=online, last_seen=ls_iso).model_dump_json(exclude_none=True)
    for peer_phone, peer_vis, _ in peers:
        if peer_vis == "contacts" and manager.is_online(peer_phone):
            if await manager.send_to_user(peer_phone, wire):
                metrics.inc("presence_events_sent")


async def notify_visibility_change(user_id: str, new_visibility: str) -> None:
    if new_visibility == "nobody":
        peers = await run_in_threadpool(_get_mutual_contact_peers, user_id)
        wire = WSServerPresenceFrame(user=user_id, online=False).model_dump_json(exclude_none=True)
        for peer_phone, peer_vis in peers:
            if peer_vis == "contacts" and manager.is_online(peer_phone):
                if await manager.send_to_user(peer_phone, wire):
                    metrics.inc("presence_events_sent")
    elif manager.is_online(user_id):
        await _broadcast_presence(user_id, online=True)
        ws = manager.active_connections.get(user_id)
        if ws is not None:
            await _send_presence_snapshot(user_id, ws)


async def notify_contacts_changed(user_id: str) -> None:
    await manager.send_to_user(user_id, WSServerContactsChangedFrame().model_dump_json())


async def notify_key_changed(user_id: str) -> None:
    """Tell online contacts to drop their cached key, so they stop encrypting to the old one."""
    peers = await run_in_threadpool(_get_mutual_contact_peers, user_id)
    wire = WSServerKeyChangedFrame(user=user_id).model_dump_json()
    for peer_phone, _ in peers:
        await manager.send_to_user(peer_phone, wire)


async def _handle_send(user_id: str, frame: WSSendFrame, websocket: WebSocket) -> None:
    try:
        permitted = await run_in_threadpool(_contact_exists, user_id, frame.to)
    except SQLAlchemyError:
        log.exception("ws_contact_check_failed", extra={"event": "ws_contact_check_failed"})
        await _send_error(websocket, "service_unavailable", frame.msg_id)
        return

    if not permitted:
        metrics.inc("messages_rejected")
        await _send_error(websocket, "not_permitted", frame.msg_id)
        return

    try:
        # Sender identity always comes from verified JWT, never client input.
        inserted, created_at = await run_in_threadpool(
            mq.enqueue, user_id, frame.to, frame.msg_id, frame.ciphertext
        )
    except mq.QueueError as exc:
        metrics.inc("messages_rejected")
        log.warning(
            "ws_enqueue_rejected",
            extra={"event": "ws_enqueue_rejected", "code": exc.code, "user": phone_hash(user_id)},
        )
        await _send_error(websocket, exc.code, frame.msg_id)
        return

    try:
        await websocket.send_text(WSServerSentFrame(msg_id=frame.msg_id).model_dump_json())
    except Exception:
        log.warning("ws_sent_ack_failed", extra={"event": "ws_sent_ack_failed", "user": phone_hash(user_id)})
    if not inserted:
        return

    metrics.inc("messages_accepted")
    wire = WSServerMessageFrame(
        msg_id=frame.msg_id,
        from_=user_id,
        ciphertext=frame.ciphertext,
        ts=_iso_utc(created_at),
    ).model_dump_json(by_alias=True)
    await manager.send_to_user(frame.to, wire)


async def _handle_ack(user_id: str, frame: WSAckFrame) -> None:
    deleted = await run_in_threadpool(mq.ack, user_id, frame.from_, frame.msg_id)
    if not deleted:
        return

    failed = frame.status == "failed"
    metrics.inc("messages_undecryptable" if failed else "messages_delivered")
    frame_type = WSServerFailedFrame if failed else WSServerDeliveredFrame
    receipt_wire = frame_type(msg_id=frame.msg_id, to=user_id).model_dump_json()
    sent_live = await manager.send_to_user(frame.from_, receipt_wire)
    if not sent_live:
        try:
            await run_in_threadpool(mq.add_receipt, frame.from_, user_id, frame.msg_id, failed=failed)
        except mq.QueueError as exc:
            log.warning(
                "ws_receipt_store_failed",
                extra={"event": "ws_receipt_store_failed", "code": exc.code, "user": phone_hash(frame.from_)},
            )


async def _handle_typing(user_id: str, frame: WSTypingFrame) -> None:
    if not manager.is_online(frame.to):
        metrics.inc("typing_dropped")
        return
    allowed = await run_in_threadpool(_can_relay_typing, user_id, frame.to)
    if not allowed:
        metrics.inc("typing_dropped")
        return
    wire = WSServerTypingFrame(from_=user_id, state=frame.state).model_dump_json(by_alias=True)
    if not await manager.send_to_user(frame.to, wire):
        metrics.inc("typing_dropped")


def _check_origin(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    # Non-browser clients omit Origin; browsers always supply it on WS upgrades.
    if origin is None:
        return True
    return origin in settings.allowed_origins


async def websocket_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    if not _check_origin(websocket):
        await websocket.close(code=4003)
        return

    try:
        auth = await asyncio.wait_for(_authenticate_socket(websocket), timeout=AUTH_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        try:
            await websocket.send_text(json.dumps({"error": "auth_timeout"}))
            await websocket.close(code=4001)
        except Exception:
            pass
        metrics.inc("auth_failures")
        return

    if auth is None:
        metrics.inc("auth_failures")
        return
    user_id, expires_at = auth

    metrics.inc("ws_connections")
    bucket = TokenBucket(capacity=RATE_LIMIT_CAPACITY, refill_per_sec=RATE_LIMIT_REFILL)
    consecutive_violations = 0

    await manager.register(user_id, websocket)
    try:
        flushed = await _flush_pending(user_id, websocket)
        if not flushed:
            return
        await _send_presence_snapshot(user_id, websocket)
        await _broadcast_presence(user_id, online=True)

        while True:
            # The session ends with its access token; clients refresh and reconnect on 4001.
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=max(0.0, expires_at - time.time()))
            except asyncio.TimeoutError:
                await websocket.close(code=4001)
                return

            if not manager.is_current(user_id, websocket):
                # 4002: replaced by a newer login. 1011: dropped after a failed push, so reconnect.
                await websocket.close(code=4002 if manager.is_online(user_id) else 1011)
                return

            if len(raw.encode("utf-8")) > MAX_WS_FRAME_BYTES:
                metrics.inc("messages_rejected")
                await _send_error(websocket, "message_too_large")
                await websocket.close(code=1009)
                return

            try:
                frame = _CLIENT_FRAME_ADAPTER.validate_json(raw)
                cost = 0.5 if isinstance(frame, WSTypingFrame) else 1.0
            except (ValidationError, ValueError):
                frame = None
                cost = 1.0

            if not bucket.consume(cost):
                consecutive_violations += 1
                metrics.inc("ws_rate_limited")
                await _send_error(websocket, "rate_limited")
                if consecutive_violations >= MAX_CONSECUTIVE_VIOLATIONS:
                    await websocket.close(code=1008)
                    return
                continue
            consecutive_violations = 0

            if frame is None:
                metrics.inc("messages_rejected")
                await _send_error(websocket, "invalid_message")
                continue

            if isinstance(frame, WSSendFrame):
                await _handle_send(user_id, frame, websocket)
            elif isinstance(frame, WSAckFrame):
                await _handle_ack(user_id, frame)
            elif isinstance(frame, WSTypingFrame):
                await _handle_typing(user_id, frame)
            elif isinstance(frame, WSPresenceSubFrame):
                await _send_presence_snapshot(user_id, websocket)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if manager.disconnect(user_id, websocket):
            now = datetime.now(timezone.utc)
            _last_seen_mem[user_id] = now
            self_vis, peers = await run_in_threadpool(_record_disconnect_and_get_peers, user_id, now)
            if self_vis == "contacts":
                wire = WSServerPresenceFrame(
                    user=user_id, online=False, last_seen=_iso_utc(_round_5min(now))
                ).model_dump_json(exclude_none=True)
                for peer_phone, peer_vis in peers:
                    if peer_vis == "contacts" and manager.is_online(peer_phone):
                        if await manager.send_to_user(peer_phone, wire):
                            metrics.inc("presence_events_sent")
