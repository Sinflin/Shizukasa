from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.database import Base


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class QueuedMessage(Base):
    """Undelivered messages only. Row is deleted when the recipient acks."""

    __tablename__ = "queued_messages"
    __table_args__ = (
        UniqueConstraint("sender_phone", "msg_id", name="uq_sender_msg_id"),
        CheckConstraint("length(ciphertext) <= 8192", name="ck_ciphertext_size"),
        Index("ix_queue_recipient_created", "recipient_phone", "created_at", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    msg_id = Column(String(36), nullable=False)
    sender_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    recipient_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    ciphertext = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utc_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class Receipt(Base):
    """Delivered notice waiting for an offline sender. Deleted once forwarded."""

    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("sender_phone", "msg_id", name="uq_receipt_sender_msg"),
        CheckConstraint("status = 'delivered'", name="ck_receipt_status"),
        Index("ix_receipt_sender_created", "sender_phone", "created_at", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    msg_id = Column(String(36), nullable=False)
    sender_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    recipient_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    status = Column(String(16), nullable=False, default="delivered")
    created_at = Column(DateTime(timezone=True), default=_utc_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class FailedReceipt(Base):
    """Like Receipt, for messages the recipient could not decrypt.

    A separate table because existing databases carry ck_receipt_status, which only
    allows 'delivered'; create_all() adds tables but never alters them.
    """

    __tablename__ = "failed_receipts"
    __table_args__ = (
        UniqueConstraint("sender_phone", "msg_id", name="uq_failed_receipt_sender_msg"),
        Index("ix_failed_receipt_sender_created", "sender_phone", "created_at", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    msg_id = Column(String(36), nullable=False)
    sender_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    recipient_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utc_now, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
