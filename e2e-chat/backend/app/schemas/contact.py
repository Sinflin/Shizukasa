from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.auth import PHONE_PATTERN, normalize_phone


class AddContactRequest(BaseModel):
    contact_phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)

    @field_validator("contact_phone_number", mode="before")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        return normalize_phone(value)


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    contact_phone_number: str
    added_at: datetime


class ContactRequestResponse(BaseModel):
    from_phone_number: str
    created_at: datetime


class ContactActionResponse(BaseModel):
    message: str
