import re

from pydantic import BaseModel, Field, field_validator

PHONE_PATTERN = r"^\+?\d+$"

# Raw user input may contain separators (spaces, dashes, parentheses) as long as
# it looks E.164-ish; a before-validator normalizes it before strict validation.
LOOSE_PHONE_PATTERN = r"^\+?[0-9][0-9\s\-()]{3,19}$"

_PHONE_SEPARATORS = re.compile(r"[\s\-()]")


def normalize_phone(raw: str) -> str:
    """Validate loose E.164-ish input and strip spaces/dashes/parentheses.

    Keeps an optional leading "+" so normalized numbers remain comparable with
    the strict PHONE_PATTERN used everywhere else (WS frames, path params, DB).
    """
    if not isinstance(raw, str) or not re.fullmatch(LOOSE_PHONE_PATTERN, raw):
        raise ValueError(
            "phone_number must be 4-20 digits optionally prefixed with '+' "
            "(spaces, dashes and parentheses are allowed)"
        )
    return _PHONE_SEPARATORS.sub("", raw)


class RequestOTPRequest(BaseModel):
    phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)

    @field_validator("phone_number", mode="before")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        return normalize_phone(value)


class RequestOTPResponse(BaseModel):
    message: str
    otp_dev_only: str | None = None


class VerifyOTPRequest(BaseModel):
    phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)
    otp: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")

    @field_validator("phone_number", mode="before")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        return normalize_phone(value)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=2048)
