from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String
from app.database import Base


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    jti = Column(String(64), primary_key=True)
    phone_number = Column(String(15), ForeignKey("users.phone_number"), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
