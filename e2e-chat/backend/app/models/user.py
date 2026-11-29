from sqlalchemy import Column, String, DateTime, func
from app.database import Base


class User(Base):
    __tablename__ = "users"

    phone_number = Column(String(16), primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
