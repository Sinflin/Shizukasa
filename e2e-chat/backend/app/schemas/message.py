from pydantic import BaseModel, Field

from app.schemas.auth import PHONE_PATTERN


class WSAuthPayload(BaseModel):
    token: str = Field(..., min_length=1, max_length=2048)


class WSMessagePayload(BaseModel):
    to: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)
    message: str = Field(..., min_length=1, max_length=4096)
    id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
