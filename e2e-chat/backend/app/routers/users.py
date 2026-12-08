import base64
import binascii
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.logging_config import phone_hash
from app.models.contact import Contact
from app.models.user import User
from app.rate_limit import SlidingWindowLimiter
from app.schemas.auth import PHONE_PATTERN
from app.schemas.users import (
    PublicKeyResponse,
    PublicKeyUploadRequest,
    UserSettingsResponse,
    UserSettingsUpdateRequest,
)
from app.websocket.chat_socket import notify_visibility_change

router = APIRouter(prefix="/users", tags=["users"])
log = logging.getLogger("chat")

_key_upload_limiter = SlidingWindowLimiter(limit=5, window_seconds=3600)


def _validate_p256_uncompressed_b64(public_key_b64: str) -> str:
    try:
        raw = base64.b64decode(public_key_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="Invalid base64 public key")
    # Uncompressed NIST P-256 point: 0x04 || X(32B) || Y(32B).
    if len(raw) != 65 or raw[0] != 0x04 or base64.b64encode(raw).decode("ascii") != public_key_b64:
        raise HTTPException(status_code=422, detail="Invalid P-256 public key")
    return public_key_b64


@router.put("/me/key", response_model=PublicKeyResponse)
def upload_my_key(
    payload: PublicKeyUploadRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _key_upload_limiter.allow(current_user.phone_number):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many key updates; try again later")

    valid_b64 = _validate_p256_uncompressed_b64(payload.public_key)
    try:
        if current_user.public_key is not None and current_user.public_key != valid_b64:
            current_user.key_version += 1
        current_user.public_key = valid_b64
        current_user.key_updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(current_user)
    except SQLAlchemyError:
        db.rollback()
        log.exception("key_upload_failed", extra={"event": "key_upload_failed", "user": phone_hash(current_user.phone_number)})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to store public key")

    log.info(
        "key_updated",
        extra={"event": "key_updated", "user": phone_hash(current_user.phone_number), "key_version": current_user.key_version},
    )
    return PublicKeyResponse(public_key=current_user.public_key, key_version=current_user.key_version)


@router.get("/me/settings", response_model=UserSettingsResponse)
def get_my_settings(current_user: User = Depends(get_current_user)):
    return UserSettingsResponse(presence_visibility=current_user.presence_visibility)


@router.patch("/me/settings", response_model=UserSettingsResponse)
async def update_my_settings(
    payload: UserSettingsUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    changed = current_user.presence_visibility != payload.presence_visibility
    try:
        current_user.presence_visibility = payload.presence_visibility
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("settings_update_failed", extra={"event": "settings_update_failed", "user": phone_hash(current_user.phone_number)})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update settings")

    if changed:
        await notify_visibility_change(current_user.phone_number, payload.presence_visibility)
    return UserSettingsResponse(presence_visibility=current_user.presence_visibility)


@router.get("/{phone}/key", response_model=PublicKeyResponse)
def get_peer_key(
    phone: str = Path(..., min_length=4, max_length=15, pattern=PHONE_PATTERN),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        # Generic 404 hides both existence and missing keys from non-contacts.
        has_edge = (
            db.query(Contact.id)
            .filter(
                or_(
                    (Contact.owner_phone == current_user.phone_number) & (Contact.contact_phone == phone),
                    (Contact.owner_phone == phone) & (Contact.contact_phone == current_user.phone_number),
                )
            )
            .first()
            is not None
        )
        if not has_edge:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        target = db.get(User, phone)
        if target is None or target.public_key is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return PublicKeyResponse(public_key=target.public_key, key_version=target.key_version)
    except HTTPException:
        raise
    except SQLAlchemyError:
        log.exception("key_fetch_failed", extra={"event": "key_fetch_failed", "user": phone_hash(current_user.phone_number)})
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch public key")
