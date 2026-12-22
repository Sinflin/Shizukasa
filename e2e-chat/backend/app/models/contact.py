from sqlalchemy import Column, String, DateTime, ForeignKey, UniqueConstraint, CheckConstraint, func
from app.database import Base


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (
        UniqueConstraint("owner_phone", "contact_phone", name="uq_owner_contact"),
        CheckConstraint("owner_phone != contact_phone", name="ck_no_self_contact"),
    )

    id = Column(String, primary_key=True)
    owner_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False, index=True)
    contact_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False, index=True)
    added_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ContactBlock(Base):
    __tablename__ = "contact_blocks"
    __table_args__ = (
        UniqueConstraint("blocker_phone", "blocked_phone", name="uq_blocker_blocked"),
        CheckConstraint("blocker_phone != blocked_phone", name="ck_no_self_block"),
    )

    id = Column(String, primary_key=True)
    blocker_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False, index=True)
    blocked_phone = Column(String(16), ForeignKey("users.phone_number"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
