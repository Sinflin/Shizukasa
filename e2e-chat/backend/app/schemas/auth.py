from pydantic import BaseModel, Field

PHONE_PATTERN = r"^\+?\d+$"


class RequestOTPRequest(BaseModel):
    phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)


class RequestOTPResponse(BaseModel):
    message: str
    otp_dev_only: str | None = None


class VerifyOTPRequest(BaseModel):
    phone_number: str = Field(..., min_length=4, max_length=15, pattern=PHONE_PATTERN)
    otp: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=2048)
