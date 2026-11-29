from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import PHONE_PATTERN


class AddContactRequest(BaseModel):
    contact_phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    contact_phone_number: str
    added_at: datetime
