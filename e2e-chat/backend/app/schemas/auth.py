import re
import unicodedata
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field
from pydantic_core import PydanticCustomError

# E.164: "+", country code, subscriber number; 15 digits at most. The country code is
# required because national numbers cannot be routed and repeat across countries, so
# two people could otherwise share one account. [0-9], since \d also matches other scripts.
PHONE_PATTERN = r"^\+[1-9][0-9]{6,14}$"
PHONE_MAX_LENGTH = 16

_MAX_RAW_LENGTH = 64


def _ascii_digits(raw: str) -> str:
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in raw)


def _is_separator(ch: str) -> bool:
    # Pd: every kind of dash. Cf: invisible marks that come along when pasting
    # numbers from contact apps or right-to-left text.
    return ch.isspace() or ch in "()." or unicodedata.category(ch) in ("Pd", "Cf")


def normalize_phone(raw: str) -> str:
    """Reduce human-formatted international input to canonical E.164."""
    if not isinstance(raw, str) or len(raw) > _MAX_RAW_LENGTH:
        raise ValueError("Enter a valid phone number, e.g. +91 98765 43210")
    phone = "".join(ch for ch in _ascii_digits(raw).replace("\uff0b", "+") if not _is_separator(ch))
    if phone.startswith("00"):
        phone = "+" + phone[2:]
    if re.fullmatch(r"[0-9]+", phone):
        raise ValueError("Include your country code, e.g. +91 98765 43210")
    if not re.fullmatch(PHONE_PATTERN, phone):
        raise ValueError("Enter a valid phone number, e.g. +91 98765 43210")
    return phone


def _validate_phone(value: object) -> str:
    try:
        return normalize_phone(value)  # type: ignore[arg-type]
    except ValueError as exc:
        # A custom error keeps pydantic's "Value error, " prefix out of the UI.
        raise PydanticCustomError("phone_number", str(exc)) from None


def _normalize_otp(value: object) -> object:
    return "".join(_ascii_digits(value).split()) if isinstance(value, str) else value


PhoneNumber = Annotated[
    str, BeforeValidator(_validate_phone), Field(max_length=PHONE_MAX_LENGTH, pattern=PHONE_PATTERN)
]


class RequestOTPRequest(BaseModel):
    phone_number: PhoneNumber


class RequestOTPResponse(BaseModel):
    message: str
    otp_dev_only: str | None = None


class VerifyOTPRequest(BaseModel):
    phone_number: PhoneNumber
    otp: Annotated[str, BeforeValidator(_normalize_otp), Field(pattern=r"^[0-9]{6}$")]


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=2048)
