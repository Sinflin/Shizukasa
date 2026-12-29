import hashlib
import hmac
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.logging_config import phone_hash
from app.models.otp import OTPRequest
from app.services import sms_service

log = logging.getLogger("chat")

# Stored in otp_hash when the SMS provider owns the code. Not a valid hex digest,
# so it can never equal a locally computed hash.
_PROVIDER_MANAGED = "provider-managed"
_PROVIDER_CODE_TTL = timedelta(minutes=10)  # Twilio Verify's default lifetime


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


def _raise_if_locked(db: Session, phone_number: str, now: datetime) -> None:
    locked_until = (
        db.query(func.max(OTPRequest.locked_until)).filter(OTPRequest.phone_number == phone_number).scalar()
    )
    if locked_until is not None and _as_utc(locked_until) > now:
        raise OTPLockedError()


def _store_record(db: Session, phone_number: str, otp_hash: str, ttl: timedelta) -> None:
    now = datetime.now(timezone.utc)
    _purge_expired_otps(db, now)
    # Invalidate all prior unused OTPs for this phone so only the newest code works.
    db.query(OTPRequest).filter(
        OTPRequest.phone_number == phone_number,
        OTPRequest.is_used.is_(False),
    ).update({"is_used": True}, synchronize_session=False)
    # Failed guesses carry over, so asking for a new code never buys extra guesses.
    # A successful login zeroes the count; an elapsed lock no longer counts.
    carried = (
        db.query(func.max(OTPRequest.attempts))
        .filter(
            OTPRequest.phone_number == phone_number,
            OTPRequest.expires_at >= now,
            OTPRequest.locked_until.is_(None),
        )
        .scalar()
    ) or 0
    exhausted = carried >= settings.otp_max_attempts
    db.add(
        OTPRequest(
            phone_number=phone_number,
            otp_hash=otp_hash,
            expires_at=now + ttl,
            attempts=carried,
            is_used=exhausted,
            locked_until=now + timedelta(minutes=settings.otp_lockout_minutes) if exhausted else None,
        )
    )
    db.commit()
    if exhausted:
        raise OTPLockedError()


def request_otp(db: Session, phone_number: str) -> str | None:
    """Issue a code. Returns it only for the local dev echo, None once a provider has sent it.

    Raises OTPLockedError or sms_service.DeliveryError. A record is stored only
    after the provider accepted the message, so a failed send changes nothing.
    """
    provider = sms_service.is_configured()
    if not provider and settings.env != "dev":
        raise sms_service.ProviderUnavailableError()
    try:
        _raise_if_locked(db, phone_number, datetime.now(timezone.utc))
        db.commit()  # never hold a transaction open across the HTTP call
        if provider:
            sms_service.start_verification(phone_number)
            _store_record(db, phone_number, _PROVIDER_MANAGED, _PROVIDER_CODE_TTL)
            return None
        code = generate_otp()
        _store_record(
            db, phone_number, _hash_otp(phone_number, code), timedelta(minutes=settings.otp_expire_minutes)
        )
        return code
    except SQLAlchemyError:
        db.rollback()
        log.exception("otp_create_failed", extra={"event": "otp_create_failed", "user": phone_hash(phone_number)})
        raise


def verify_otp(db: Session, phone_number: str, otp_code: str) -> bool:
    """Check a code. Every state change is a conditional UPDATE, so parallel
    requests cannot exceed the attempt limit or redeem a code twice."""
    try:
        now = datetime.now(timezone.utc)
        _purge_expired_otps(db, now)
        db.commit()
        _raise_if_locked(db, phone_number, now)

        record = (
            db.query(OTPRequest.id, OTPRequest.otp_hash)
            .filter(
                OTPRequest.phone_number == phone_number,
                OTPRequest.is_used.is_(False),
                OTPRequest.expires_at >= now,
            )
            .order_by(OTPRequest.id.desc())
            .first()
        )
        if record is None:
            return False
        row = db.query(OTPRequest).filter(OTPRequest.id == record.id)

        # Pay for the attempt before learning whether the guess was right.
        reserved = row.filter(
            OTPRequest.is_used.is_(False), OTPRequest.attempts < settings.otp_max_attempts
        ).update({"attempts": OTPRequest.attempts + 1}, synchronize_session=False)
        db.commit()
        if not reserved:
            return False

        if record.otp_hash == _PROVIDER_MANAGED:
            try:
                correct = sms_service.check_verification(phone_number, otp_code)
            except sms_service.ProviderUnavailableError:
                # The guess was never judged, so do not charge the user for our outage.
                row.update(
                    {"attempts": case((OTPRequest.attempts > 0, OTPRequest.attempts - 1), else_=0)},
                    synchronize_session=False,
                )
                db.commit()
                raise
        else:
            correct = hmac.compare_digest(record.otp_hash, _hash_otp(phone_number, otp_code))

        if correct:
            redeemed = row.filter(OTPRequest.is_used.is_(False)).update(
                {"is_used": True}, synchronize_session=False
            )
            if redeemed:
                db.query(OTPRequest).filter(OTPRequest.phone_number == phone_number).update(
                    {"attempts": 0}, synchronize_session=False
                )
            db.commit()
            return redeemed == 1

        row.filter(OTPRequest.is_used.is_(False), OTPRequest.attempts >= settings.otp_max_attempts).update(
            {
                "is_used": True,
                "locked_until": datetime.now(timezone.utc) + timedelta(minutes=settings.otp_lockout_minutes),
            },
            synchronize_session=False,
        )
        db.commit()
        return False
    except SQLAlchemyError:
        db.rollback()
        log.exception("otp_verify_failed", extra={"event": "otp_verify_failed", "user": phone_hash(phone_number)})
        raise
