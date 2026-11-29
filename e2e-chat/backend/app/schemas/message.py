from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import PHONE_PATTERN

MSG_ID_PATTERN = r"^[A-Za-z0-9_-]+$"


class WSAuthPayload(BaseModel):
    token: str = Field(..., min_length=1, max_length=2048)


class WSSendFrame(BaseModel):
    type: Literal["send"]
    msg_id: str = Field(..., min_length=1, max_length=36, pattern=MSG_ID_PATTERN)
    to: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)
    ciphertext: str = Field(..., min_length=1, max_length=4096)


class WSAckFrame(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: Literal["ack"]
    msg_id: str = Field(..., min_length=1, max_length=36, pattern=MSG_ID_PATTERN)
    from_: str = Field(..., alias="from", min_length=4, max_length=15, pattern=PHONE_PATTERN)


WSClientFrame = Annotated[WSSendFrame | WSAckFrame, Field(discriminator="type")]


class WSServerMessageFrame(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: Literal["message"] = "message"
    msg_id: str
    from_: str = Field(..., alias="from")
    ciphertext: str
    ts: str


class WSServerSentFrame(BaseModel):
    type: Literal["sent"] = "sent"
    msg_id: str


class WSServerDeliveredFrame(BaseModel):
    type: Literal["delivered"] = "delivered"
    msg_id: str
    to: str


class WSServerErrorFrame(BaseModel):
    type: Literal["error"] = "error"
    code: str
    msg_id: str | None = None
