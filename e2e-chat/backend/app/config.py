from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_SECRET_SENTINEL = "dev-only-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,  # validation errors would otherwise print the secrets
    )

    env: str = "prod"
    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    otp_expire_minutes: int = 5
    otp_max_attempts: int = 5
    otp_lockout_minutes: int = 15
    # OTP delivery (see app/services/sms_service.py). Empty means no SMS: codes are
    # echoed when env is "dev", and login is refused otherwise.
    sms_provider: Literal["", "twilio_verify"] = ""
    twilio_verify_service_sid: str = ""
    # Either an API key pair (preferred, revocable) or the account SID + auth token.
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: SecretStr = SecretStr("")
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")

    database_url: str = "sqlite:///./chat_app.db"
    allowed_origins: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    ]

    @model_validator(mode="after")
    def _validate_secret_key(self) -> "Settings":
        if self.env == "dev":
            if not self.secret_key:
                self.secret_key = _DEV_SECRET_SENTINEL
            return self
        if not self.secret_key or len(self.secret_key) < 32 or self.secret_key == _DEV_SECRET_SENTINEL:
            raise ValueError("SECRET_KEY must be set to >= 32 characters and not the dev default")
        return self

    @model_validator(mode="after")
    def _validate_sms_provider(self) -> "Settings":
        if not self.sms_provider:
            return self
        if not self.twilio_verify_service_sid.startswith("VA"):
            raise ValueError("TWILIO_VERIFY_SERVICE_SID must be set to a Verify service SID (VA...)")
        api_key = self.twilio_api_key_sid and self.twilio_api_key_secret.get_secret_value()
        account = self.twilio_account_sid and self.twilio_auth_token.get_secret_value()
        # A half-filled API key pair would be picked over valid account credentials.
        if self.twilio_api_key_sid and not api_key:
            raise ValueError("TWILIO_API_KEY_SECRET must be set together with TWILIO_API_KEY_SID")
        if not api_key and not account:
            raise ValueError(
                "Twilio credentials missing: set TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET, "
                "or TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN"
            )
        return self


settings = Settings()
