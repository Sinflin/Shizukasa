from sqlalchemy import Column, Index, String, Text, DateTime, ForeignKey, CheckConstraint, func
from app.database import Base


class QueuedMessage(Base):
    """Undelivered messages only. Row is deleted when the recipient acks."""

    __tablename__ = "queued_messages"
    __table_args__ = (
        CheckConstraint("length(payload) <= 8192", name="ck_payload_size"),
        Index("ix_queue_recipient_created", "recipient_phone", "created_at"),
    )

    sender_phone = Column(String(16), ForeignKey("users.phone_number"), primary_key=True)
    id = Column(String(64), primary_key=True)
    recipient_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class PendingReceipt(Base):
    """Delivered notice waiting for an offline sender. Deleted when the sender acks."""

    __tablename__ = "pending_receipts"
    __table_args__ = (
        CheckConstraint("length(payload) <= 8192", name="ck_receipt_payload_size"),
        Index("ix_receipt_sender_created", "sender_phone", "created_at"),
    )

    sender_phone = Column(String(16), ForeignKey("users.phone_number"), primary_key=True)
    id = Column(String(64), primary_key=True)
    recipient_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
