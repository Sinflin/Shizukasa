from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import app.database as database
from app.logging_config import phone_hash
from app.models.message import PendingReceipt, QueuedMessage
from app.models.user import User

TTL = timedelta(days=30)
MAX_QUEUE_PER_RECIPIENT = 1000
MAX_PAYLOAD_CHARS = 8192

log = logging.getLogger("chat")


class QueueError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue(sender: str, recipient: str, msg_id: str, payload: str) -> None:
    """Persist an undelivered message. Idempotent on (sender, msg_id)."""
    if len(payload) > MAX_PAYLOAD_CHARS:
        raise QueueError("too_large")
    db = database.SessionLocal()
    try:
        depth = (
            db.query(func.count())
            .select_from(QueuedMessage)
            .filter(QueuedMessage.recipient_phone == recipient)
            .scalar()
        )
        if depth is not None and depth >= MAX_QUEUE_PER_RECIPIENT:
            raise QueueError("recipient_queue_full")

        db.add(
            QueuedMessage(
                sender_phone=sender,
                id=msg_id,
                recipient_phone=recipient,
                payload=payload,
                expires_at=_now() + TTL,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        # Distinguish FK failure from idempotent replay without check-then-insert.
        if db.get(User, recipient) is None:
            raise QueueError("unknown_recipient")
        if db.get(User, sender) is None:
            raise QueueError("unknown_sender")
        return
    except QueueError:
        db.rollback()
        raise
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "queue_enqueue_failed",
            extra={"event": "queue_enqueue_failed", "to": phone_hash(recipient)},
        )
        raise QueueError("queue_unavailable")
    finally:
        db.close()


def pending_for(recipient: str, limit: int = 500) -> list[tuple[str, str, str]]:
    db = database.SessionLocal()
    try:
        rows = (
            db.query(QueuedMessage)
            .filter(QueuedMessage.recipient_phone == recipient)
            .order_by(QueuedMessage.created_at)
            .limit(limit)
            .all()
        )
        return [(r.sender_phone, r.id, r.payload) for r in rows]
    except SQLAlchemyError:
        log.exception(
            "queue_fetch_failed",
            extra={"event": "queue_fetch_failed", "user": phone_hash(recipient)},
        )
        return []
    finally:
        db.close()


def ack(recipient: str, sender: str, msg_id: str) -> bool:
    """Delete a delivered message. Scoped to recipient so callers cannot delete others' queues."""
    db = database.SessionLocal()
    try:
        n = (
            db.query(QueuedMessage)
            .filter(
                QueuedMessage.recipient_phone == recipient,
                QueuedMessage.sender_phone == sender,
                QueuedMessage.id == msg_id,
            )
            .delete()
        )
        db.commit()
        return n > 0
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "queue_ack_failed",
            extra={"event": "queue_ack_failed", "user": phone_hash(recipient)},
        )
        return False
    finally:
        db.close()


def add_receipt(sender: str, recipient: str, msg_id: str, payload: str = "{}") -> None:
    if len(payload) > MAX_PAYLOAD_CHARS:
        raise QueueError("too_large")
    db = database.SessionLocal()
    try:
        db.add(
            PendingReceipt(
                sender_phone=sender,
                id=msg_id,
                recipient_phone=recipient,
                payload=payload,
                expires_at=_now() + TTL,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.get(User, sender) is None or db.get(User, recipient) is None:
            raise QueueError("unknown_user")
        return
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "receipt_add_failed",
            extra={"event": "receipt_add_failed", "user": phone_hash(sender)},
        )
        raise QueueError("queue_unavailable")
    finally:
        db.close()


def receipts_for(sender: str) -> list[str]:
    db = database.SessionLocal()
    try:
        rows = (
            db.query(PendingReceipt)
            .filter(PendingReceipt.sender_phone == sender)
            .order_by(PendingReceipt.created_at)
            .all()
        )
        return [r.id for r in rows]
    except SQLAlchemyError:
        log.exception(
            "receipt_fetch_failed",
            extra={"event": "receipt_fetch_failed", "user": phone_hash(sender)},
        )
        return []
    finally:
        db.close()


def delete_receipt(sender: str, msg_id: str) -> bool:
    db = database.SessionLocal()
    try:
        n = (
            db.query(PendingReceipt)
            .filter(
                PendingReceipt.sender_phone == sender,
                PendingReceipt.id == msg_id,
            )
            .delete()
        )
        db.commit()
        return n > 0
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "receipt_delete_failed",
            extra={"event": "receipt_delete_failed", "user": phone_hash(sender)},
        )
        return False
    finally:
        db.close()


def purge_expired() -> tuple[int, int]:
    db = database.SessionLocal()
    try:
        now = _now()
        m = db.query(QueuedMessage).filter(QueuedMessage.expires_at < now).delete()
        r = db.query(PendingReceipt).filter(PendingReceipt.expires_at < now).delete()
        db.commit()
        return m, r
    except SQLAlchemyError:
        db.rollback()
        log.exception("queue_purge_failed", extra={"event": "queue_purge_failed"})
        return 0, 0
    finally:
        db.close()


def queue_depth() -> int:
    db = database.SessionLocal()
    try:
        return db.query(func.count()).select_from(QueuedMessage).scalar() or 0
    except SQLAlchemyError:
        log.exception("queue_depth_failed", extra={"event": "queue_depth_failed"})
        return 0
    finally:
        db.close()
