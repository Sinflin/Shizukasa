from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, func

from app.database import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("public_key IS NULL OR length(public_key) = 88", name="ck_public_key_len"),
        CheckConstraint("presence_visibility IN ('contacts', 'nobody')", name="ck_presence_visibility"),
    )

    phone_number = Column(String(16), primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    public_key = Column(String(128), nullable=True)
    key_version = Column(Integer, default=1, server_default="1", nullable=False)
    key_updated_at = Column(DateTime(timezone=True), nullable=True)
    presence_visibility = Column(String(16), default="contacts", server_default="contacts", nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=True)
