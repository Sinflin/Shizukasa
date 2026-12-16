import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from jose import JWTError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import metrics
from app.config import settings
from app.database import get_db
from app.logging_config import phone_hash
from app.models.token import RefreshToken
from app.models.user import User
from app.rate_limit import SlidingWindowLimiter
from app.schemas.auth import (
    RefreshRequest,
    RequestOTPRequest,
    RequestOTPResponse,
    TokenResponse,
    VerifyOTPRequest,
)
from app.services.jwt_handler import (
    create_access_token,
    create_refresh_token_with_meta,
    decode_token_claims,
)
from app.services import sms_service
from app.services.otp_service import OTPLockedError, create_otp_record, verify_otp

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger("chat")

_phone_otp_limiter = SlidingWindowLimiter(limit=3, window_seconds=900)
_ip_otp_limiter = SlidingWindowLimiter(limit=20, window_seconds=3600)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


@router.post("/request-otp", response_model=RequestOTPResponse, response_model_exclude_none=True)
def request_otp(payload: RequestOTPRequest, request: Request, db: Session = Depends(get_db)):
    client_ip = request.client.host if request.client else "unknown"
    if not _ip_otp_limiter.allow(client_ip) or not _phone_otp_limiter.allow(payload.phone_number):
        log.warning("otp_rate_limited", extra={"event": "otp_rate_limited", "user": phone_hash(payload.phone_number)})
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many OTP requests; try again later")

    try:
        otp_code = create_otp_record(db, payload.phone_number)
    except SQLAlchemyError:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not create OTP")

    try:
        sms_service.send(payload.phone_number, otp_code)
    except NotImplementedError:
        log.warning(
            "sms_not_configured",
            extra={"event": "sms_not_configured", "user": phone_hash(payload.phone_number)},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SMS delivery is not configured on this server; contact the administrator",
        )

    log.info("otp_requested", extra={"event": "otp_requested", "user": phone_hash(payload.phone_number)})
    return RequestOTPResponse(
        message="OTP generated.",
        otp_dev_only=otp_code if settings.env == "dev" else None,
    )


@router.post("/verify-otp", response_model=TokenResponse)
def verify_otp_and_login(payload: VerifyOTPRequest, db: Session = Depends(get_db)):
    try:
        valid = verify_otp(db, payload.phone_number, payload.otp)
    except OTPLockedError:
        metrics.inc("auth_failures")
        log.warning("otp_locked", extra={"event": "otp_locked", "user": phone_hash(payload.phone_number)})
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many failed attempts; try again later")
    except SQLAlchemyError:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Verification failed")

    if not valid:
        metrics.inc("auth_failures")
        log.warning("otp_invalid", extra={"event": "otp_invalid", "user": phone_hash(payload.phone_number)})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OTP")

    try:
        db.add(User(phone_number=payload.phone_number))
        db.commit()
    except IntegrityError:
        db.rollback()
    except SQLAlchemyError:
        db.rollback()
        log.exception("user_upsert_failed", extra={"event": "user_upsert_failed", "user": phone_hash(payload.phone_number)})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Login failed")

    refresh_token, jti, refresh_exp = create_refresh_token_with_meta(payload.phone_number)
    try:
        db.add(RefreshToken(jti=jti, phone_number=payload.phone_number, expires_at=refresh_exp))
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("refresh_store_failed", extra={"event": "refresh_store_failed", "user": phone_hash(payload.phone_number)})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Login failed")

    log.info("otp_verified", extra={"event": "otp_verified", "user": phone_hash(payload.phone_number)})
    return TokenResponse(
        access_token=create_access_token(payload.phone_number),
        refresh_token=refresh_token,
    )


@router.post("/refresh", response_model=TokenResponse)
def refresh_access_token(payload: RefreshRequest, db: Session = Depends(get_db)):
    try:
        claims = decode_token_claims(payload.refresh_token, expected_type="refresh")
    except JWTError:
        metrics.inc("auth_failures")
        log.warning("refresh_invalid", extra={"event": "refresh_invalid"})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    phone_number = claims["sub"]
    jti = claims["jti"]
    now = datetime.now(timezone.utc)

    try:
        user = db.get(User, phone_number)
        if user is None:
            metrics.inc("auth_failures")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

        rt = db.get(RefreshToken, jti)
        if rt is None:
            metrics.inc("auth_failures")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

        if rt.revoked:
            # Reuse of a rotated refresh token signals theft — revoke the entire token family.
            db.query(RefreshToken).filter(RefreshToken.phone_number == phone_number).update(
                {"revoked": True}, synchronize_session=False
            )
            db.commit()
            metrics.inc("auth_failures")
            log.warning("refresh_reuse_detected", extra={"event": "refresh_reuse_detected", "user": phone_hash(phone_number)})
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

        if _as_utc(rt.expires_at) < now:
            metrics.inc("auth_failures")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

        rt.revoked = True
        new_refresh, new_jti, new_exp = create_refresh_token_with_meta(phone_number)
        db.add(RefreshToken(jti=new_jti, phone_number=phone_number, expires_at=new_exp))
        db.commit()
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        log.exception("refresh_failed", extra={"event": "refresh_failed", "user": phone_hash(phone_number)})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable")

    log.info("token_refreshed", extra={"event": "token_refreshed", "user": phone_hash(phone_number)})
    return TokenResponse(
        access_token=create_access_token(phone_number),
        refresh_token=new_refresh,
    )


@router.post("/logout")
def logout(payload: RefreshRequest, db: Session = Depends(get_db)):
    try:
        claims = decode_token_claims(payload.refresh_token, expected_type="refresh")
    except JWTError:
        metrics.inc("auth_failures")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    try:
        rt = db.get(RefreshToken, claims["jti"])
        if rt is not None:
            rt.revoked = True
            db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("logout_failed", extra={"event": "logout_failed", "user": phone_hash(claims["sub"])})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Logout failed")

    log.info("logged_out", extra={"event": "logged_out", "user": phone_hash(claims["sub"])})
    return {"message": "Logged out"}
