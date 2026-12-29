from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

import app.database as database
from app.logging_config import phone_hash
from app.models.message import FailedReceipt, QueuedMessage, Receipt
from app.models.user import User

TTL = timedelta(days=30)
MAX_QUEUE_PER_RECIPIENT = 1000
# One contact must not be able to fill an inbox and lock out everybody else.
MAX_QUEUE_PER_SENDER = 250
MAX_CIPHERTEXT_CHARS = 8192
BATCH_SIZE = 50
PURGE_BATCH_SIZE = 500

log = logging.getLogger("chat")


class QueueError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class QueuedItem:
    id: int
    msg_id: str
    sender_phone: str
    ciphertext: str
    created_at: datetime


@dataclass(frozen=True)
class ReceiptItem:
    id: int
    msg_id: str
    recipient_phone: str
    created_at: datetime


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue(sender: str, recipient: str, msg_id: str, ciphertext: str) -> tuple[bool, datetime]:
    """Persist an undelivered message. Returns (inserted, created_at); duplicates return (False, ts)."""
    if len(ciphertext) > MAX_CIPHERTEXT_CHARS:
        raise QueueError("too_large")
    now = _now()
    db = database.SessionLocal()
    try:
        queued = db.query(func.count(QueuedMessage.id)).filter(QueuedMessage.recipient_phone == recipient)
        depth = queued.scalar() or 0
        from_sender = queued.filter(QueuedMessage.sender_phone == sender).scalar() or 0
        if depth >= MAX_QUEUE_PER_RECIPIENT or from_sender >= MAX_QUEUE_PER_SENDER:
            existing = (
                db.query(QueuedMessage)
                .filter(QueuedMessage.sender_phone == sender, QueuedMessage.msg_id == msg_id)
                .first()
            )
            if existing is not None:
                return False, existing.created_at
            raise QueueError("recipient_queue_full")

        row = QueuedMessage(
            msg_id=msg_id,
            sender_phone=sender,
            recipient_phone=recipient,
            ciphertext=ciphertext,
            created_at=now,
            expires_at=now + TTL,
        )
        db.add(row)
        db.commit()
        return True, row.created_at
    except IntegrityError:
        db.rollback()
        existing = (
            db.query(QueuedMessage)
            .filter(QueuedMessage.sender_phone == sender, QueuedMessage.msg_id == msg_id)
            .first()
        )
        if existing is not None:
            return False, existing.created_at
        if db.get(User, recipient) is None:
            raise QueueError("unknown_recipient")
        if db.get(User, sender) is None:
            raise QueueError("unknown_sender")
        raise QueueError("queue_unavailable")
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


def pending_batch(
    recipient: str,
    after: tuple[datetime, int] | None = None,
    limit: int = BATCH_SIZE,
) -> list[QueuedItem]:
    """Keyset-paginated slice of undelivered messages in created_at order."""
    db = database.SessionLocal()
    try:
        q = db.query(QueuedMessage).filter(QueuedMessage.recipient_phone == recipient)
        if after is not None:
            last_ts, last_id = after
            q = q.filter(
                or_(
                    QueuedMessage.created_at > last_ts,
                    and_(QueuedMessage.created_at == last_ts, QueuedMessage.id > last_id),
                )
            )
        rows = q.order_by(QueuedMessage.created_at.asc(), QueuedMessage.id.asc()).limit(limit).all()
        return [
            QueuedItem(
                id=r.id,
                msg_id=r.msg_id,
                sender_phone=r.sender_phone,
                ciphertext=r.ciphertext,
                created_at=r.created_at,
            )
            for r in rows
        ]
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
                QueuedMessage.msg_id == msg_id,
            )
            .delete(synchronize_session=False)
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


def delete_between(db: Session, a: str, b: str) -> None:
    """Drop undelivered messages between two users, in the caller's transaction.

    Once they are no longer mutual contacts neither side can fetch the other's key, so
    these rows would only be redelivered and fail until they expire.
    """
    db.query(QueuedMessage).filter(
        or_(
            and_(QueuedMessage.sender_phone == a, QueuedMessage.recipient_phone == b),
            and_(QueuedMessage.sender_phone == b, QueuedMessage.recipient_phone == a),
        )
    ).delete(synchronize_session=False)


def add_receipt(sender: str, recipient: str, msg_id: str, *, failed: bool = False) -> None:
    model = FailedReceipt if failed else Receipt
    now = _now()
    db = database.SessionLocal()
    try:
        db.add(
            model(
                msg_id=msg_id,
                sender_phone=sender,
                recipient_phone=recipient,
                created_at=now,
                expires_at=now + TTL,
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.get(User, sender) is None or db.get(User, recipient) is None:
            raise QueueError("unknown_user")
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "receipt_add_failed",
            extra={"event": "receipt_add_failed", "user": phone_hash(sender)},
        )
        raise QueueError("queue_unavailable")
    finally:
        db.close()


def receipts_batch(
    sender: str,
    after: tuple[datetime, int] | None = None,
    limit: int = BATCH_SIZE,
    *,
    failed: bool = False,
) -> list[ReceiptItem]:
    model = FailedReceipt if failed else Receipt
    db = database.SessionLocal()
    try:
        q = db.query(model).filter(model.sender_phone == sender)
        if after is not None:
            last_ts, last_id = after
            q = q.filter(
                or_(
                    model.created_at > last_ts,
                    and_(model.created_at == last_ts, model.id > last_id),
                )
            )
        rows = q.order_by(model.created_at.asc(), model.id.asc()).limit(limit).all()
        return [
            ReceiptItem(
                id=r.id,
                msg_id=r.msg_id,
                recipient_phone=r.recipient_phone,
                created_at=r.created_at,
            )
            for r in rows
        ]
    except SQLAlchemyError:
        log.exception(
            "receipt_fetch_failed",
            extra={"event": "receipt_fetch_failed", "user": phone_hash(sender)},
        )
        return []
    finally:
        db.close()


def delete_receipts_by_ids(sender: str, receipt_ids: list[int], *, failed: bool = False) -> int:
    model = FailedReceipt if failed else Receipt
    if not receipt_ids:
        return 0
    db = database.SessionLocal()
    try:
        n = (
            db.query(model)
            .filter(model.sender_phone == sender, model.id.in_(receipt_ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        return n
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "receipt_delete_failed",
            extra={"event": "receipt_delete_failed", "user": phone_hash(sender)},
        )
        return 0
    finally:
        db.close()


def _delete_expired_batches(db: Session, model, now: datetime, batch_size: int) -> int:
    total = 0
    while True:
        ids = [
            row[0]
            for row in db.query(model.id).filter(model.expires_at < now).limit(batch_size).all()
        ]
        if not ids:
            break
        deleted = db.query(model).filter(model.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
        total += deleted
        if len(ids) < batch_size:
            break
    return total


def purge_expired(batch_size: int = PURGE_BATCH_SIZE) -> tuple[int, int]:
    db = database.SessionLocal()
    try:
        now = _now()
        m = _delete_expired_batches(db, QueuedMessage, now, batch_size)
        r = _delete_expired_batches(db, Receipt, now, batch_size)
        r += _delete_expired_batches(db, FailedReceipt, now, batch_size)
        return m, r
    except SQLAlchemyError:
        db.rollback()
        log.exception("queue_purge_failed", extra={"event": "queue_purge_failed"})
        return 0, 0
    finally:
        db.close()


def queue_depth(recipient: str | None = None) -> int:
    db = database.SessionLocal()
    try:
        q = db.query(func.count(QueuedMessage.id))
        if recipient is not None:
            q = q.filter(QueuedMessage.recipient_phone == recipient)
        return q.scalar() or 0
    except SQLAlchemyError:
        log.exception("queue_depth_failed", extra={"event": "queue_depth_failed"})
        return 0
    finally:
        db.close()
