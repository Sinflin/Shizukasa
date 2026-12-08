from typing import Literal

from pydantic import BaseModel, Field


class PublicKeyUploadRequest(BaseModel):
    public_key: str = Field(..., min_length=88, max_length=88, pattern=r"^[A-Za-z0-9+/]+=*$")


class PublicKeyResponse(BaseModel):
    public_key: str
    key_version: int


class UserSettingsResponse(BaseModel):
    presence_visibility: Literal["contacts", "nobody"]


class UserSettingsUpdateRequest(BaseModel):
    presence_visibility: Literal["contacts", "nobody"]
