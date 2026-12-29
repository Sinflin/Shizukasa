from datetime import datetime
from pydantic import BaseModel, ConfigDict

from app.schemas.auth import PhoneNumber


class AddContactRequest(BaseModel):
    contact_phone_number: PhoneNumber


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    contact_phone_number: str
    added_at: datetime


class ContactRequestResponse(BaseModel):
    from_phone_number: str
    created_at: datetime


class ContactActionResponse(BaseModel):
    message: str
