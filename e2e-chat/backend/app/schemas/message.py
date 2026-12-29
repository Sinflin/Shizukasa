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
    to: str = Field(..., max_length=16, pattern=PHONE_PATTERN)
    ciphertext: str = Field(..., min_length=1, max_length=7500)


class WSAckFrame(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: Literal["ack"]
    msg_id: str = Field(..., min_length=1, max_length=36, pattern=MSG_ID_PATTERN)
    from_: str = Field(..., alias="from", max_length=16, pattern=PHONE_PATTERN)
    # "failed": received but undecryptable, so the sender must not be told it was delivered.
    status: Literal["delivered", "failed"] = "delivered"


class WSTypingFrame(BaseModel):
    type: Literal["typing"]
    to: str = Field(..., max_length=16, pattern=PHONE_PATTERN)
    state: Literal["start", "stop"]


class WSPresenceSubFrame(BaseModel):
    type: Literal["presence_sub"]


WSClientFrame = Annotated[
    WSSendFrame | WSAckFrame | WSTypingFrame | WSPresenceSubFrame,
    Field(discriminator="type"),
]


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


class WSServerFailedFrame(BaseModel):
    """The recipient got the message but could not decrypt it."""

    type: Literal["failed"] = "failed"
    msg_id: str
    to: str


class WSServerContactsChangedFrame(BaseModel):
    """Contacts or incoming requests changed; the client refetches both lists."""

    type: Literal["contacts_changed"] = "contacts_changed"


class WSServerKeyChangedFrame(BaseModel):
    type: Literal["key_changed"] = "key_changed"
    user: str


class WSServerPresenceFrame(BaseModel):
    type: Literal["presence"] = "presence"
    user: str
    online: bool
    last_seen: str | None = None


class WSServerTypingFrame(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: Literal["typing"] = "typing"
    from_: str = Field(..., alias="from")
    state: Literal["start", "stop"]


class WSServerErrorFrame(BaseModel):
    type: Literal["error"] = "error"
    code: str
    msg_id: str | None = None
