from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_SECRET_SENTINEL = "dev-only-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "prod"
    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    otp_expire_minutes: int = 5
    otp_max_attempts: int = 5
    otp_lockout_minutes: int = 15
    # Production SMS delivery seam (see app/services/sms_service.py). Empty in dev.
    sms_provider: str = ""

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


settings = Settings()
