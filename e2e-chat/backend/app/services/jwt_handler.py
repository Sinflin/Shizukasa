from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt

from app.config import settings


def _create_token(phone_number: str, expires_delta: timedelta, token_type: str) -> tuple[str, str, datetime]:
    now = datetime.now(timezone.utc)
    exp = now + expires_delta
    jti = str(uuid.uuid4())
    payload = {
        "sub": phone_number,
        "type": token_type,
        "jti": jti,
        "iat": int(now.timestamp()),
        "exp": exp,
    }
    token = jwt.encode(payload, settings.secret_key, algorithm="HS256")
    return token, jti, exp


def create_access_token(phone_number: str) -> str:
    token, _, _ = _create_token(phone_number, timedelta(minutes=settings.access_token_expire_minutes), "access")
    return token


def create_refresh_token(phone_number: str) -> str:
    token, _, _ = _create_token(phone_number, timedelta(days=settings.refresh_token_expire_days), "refresh")
    return token


def create_refresh_token_with_meta(phone_number: str) -> tuple[str, str, datetime]:
    return _create_token(phone_number, timedelta(days=settings.refresh_token_expire_days), "refresh")


def decode_token_claims(token: str, expected_type: str) -> dict:
    # Pin HS256 to prevent alg=none or key-confusion attacks.
    payload = jwt.decode(
        token,
        settings.secret_key,
        algorithms=["HS256"],
        options={"require_exp": True, "require_iat": True, "require_jti": True},
    )
    if payload.get("type") != expected_type:
        raise JWTError(f"expected {expected_type} token")
    sub = payload.get("sub")
    jti = payload.get("jti")
    if not isinstance(sub, str) or not sub or not isinstance(jti, str) or not jti:
        raise JWTError("missing required claims")
    return payload


def decode_token(token: str, expected_type: str) -> str:
    return decode_token_claims(token, expected_type)["sub"]
