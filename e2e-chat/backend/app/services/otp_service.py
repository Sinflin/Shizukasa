import hashlib
import hmac
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.logging_config import phone_hash
from app.models.otp import OTPRequest

log = logging.getLogger("chat")


class OTPLockedError(Exception):
    pass


def generate_otp() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(6))


def _hash_otp(phone_number: str, otp_code: str) -> str:
    # Bind OTP to phone number and server secret so leaked hashes cannot be cracked offline.
    msg = (otp_code + phone_number).encode("utf-8")
    return hmac.new(settings.secret_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _purge_expired_otps(db: Session, now: datetime) -> None:
    db.query(OTPRequest).filter(
        OTPRequest.expires_at < now,
        or_(OTPRequest.locked_until.is_(None), OTPRequest.locked_until < now),
    ).delete(synchronize_session=False)


def create_otp_record(db: Session, phone_number: str) -> str:
    now = datetime.now(timezone.utc)
    otp_code = generate_otp()
    expires_at = now + timedelta(minutes=settings.otp_expire_minutes)
    try:
        _purge_expired_otps(db, now)
        prior_unused = (
            db.query(OTPRequest)
            .filter(
                OTPRequest.phone_number == phone_number,
                OTPRequest.is_used.is_(False),
                OTPRequest.expires_at >= now,
            )
            .order_by(OTPRequest.id.desc())
            .first()
        )
        carried_attempts = prior_unused.attempts if prior_unused else 0
        # Invalidate all prior unused OTPs for this phone so only the newest code works.
        db.query(OTPRequest).filter(
            OTPRequest.phone_number == phone_number,
            OTPRequest.is_used.is_(False),
        ).update({"is_used": True}, synchronize_session=False)
        record = OTPRequest(
            phone_number=phone_number,
            otp_hash=_hash_otp(phone_number, otp_code),
            expires_at=expires_at,
            attempts=carried_attempts,
        )
        db.add(record)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("otp_create_failed", extra={"event": "otp_create_failed", "user": phone_hash(phone_number)})
        raise
    return otp_code


def verify_otp(db: Session, phone_number: str, otp_code: str) -> bool:
    now = datetime.now(timezone.utc)
    try:
        _purge_expired_otps(db, now)

        locked_row = (
            db.query(OTPRequest)
            .filter(
                OTPRequest.phone_number == phone_number,
                OTPRequest.locked_until.is_not(None),
            )
            .order_by(OTPRequest.locked_until.desc())
            .first()
        )
        if locked_row is not None and _as_utc(locked_row.locked_until) > now:
            db.commit()
            raise OTPLockedError()

        record = (
            db.query(OTPRequest)
            .filter(
                OTPRequest.phone_number == phone_number,
                OTPRequest.is_used.is_(False),
            )
            .order_by(OTPRequest.id.desc())
            .first()
        )
        if not record:
            db.commit()
            return False

        if _as_utc(record.expires_at) < now:
            db.commit()
            return False

        expected = _hash_otp(phone_number, otp_code)
        if not hmac.compare_digest(record.otp_hash, expected):
            record.attempts += 1
            if record.attempts >= settings.otp_max_attempts:
                record.is_used = True
                record.locked_until = now + timedelta(minutes=settings.otp_lockout_minutes)
            db.commit()
            return False

        record.is_used = True
        db.commit()
        return True
    except OTPLockedError:
        raise
    except SQLAlchemyError:
        db.rollback()
        log.exception("otp_verify_failed", extra={"event": "otp_verify_failed", "user": phone_hash(phone_number)})
        raise
