import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.logging_config import phone_hash
from app.models.contact import Contact
from app.models.user import User
from app.rate_limit import SlidingWindowLimiter
from app.schemas.contact import AddContactRequest, ContactResponse

router = APIRouter(prefix="/contacts", tags=["contacts"])
log = logging.getLogger("chat")

MAX_CONTACTS_PER_USER = 200
_add_contact_limiter = SlidingWindowLimiter(limit=10, window_seconds=60)


@router.post("/add", response_model=ContactResponse, status_code=status.HTTP_201_CREATED)
def add_contact(
    payload: AddContactRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not _add_contact_limiter.allow(current_user.phone_number):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many contact requests; try again later")

    # Generic 404 matches unknown numbers to prevent phone-number enumeration.
    if payload.contact_phone_number == current_user.phone_number:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cannot add contact")

    try:
        # Cap per-user contacts to bound O(deg) presence fan-out on connect/disconnect.
        existing_count = (
            db.query(func.count(Contact.id))
            .filter(Contact.owner_phone == current_user.phone_number)
            .scalar()
        ) or 0
    except SQLAlchemyError:
        log.exception("contact_count_failed", extra={"event": "contact_count_failed", "user": phone_hash(current_user.phone_number)})
        raise HTTPException(status_code=500, detail="Failed to add contact")

    if existing_count >= MAX_CONTACTS_PER_USER:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Contact limit reached")

    contact_id = f"{current_user.phone_number}:{payload.contact_phone_number}"
    contact = Contact(
        id=contact_id,
        owner_phone=current_user.phone_number,
        contact_phone=payload.contact_phone_number,
    )
    try:
        db.add(contact)
        db.commit()
        db.refresh(contact)
    except IntegrityError:
        db.rollback()
        try:
            target = db.get(User, payload.contact_phone_number)
        except SQLAlchemyError:
            log.exception("contact_lookup_failed", extra={"event": "contact_lookup_failed"})
            raise HTTPException(status_code=500, detail="Failed to add contact")
        if target is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cannot add contact")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Contact already added")
    except SQLAlchemyError:
        db.rollback()
        log.exception(
            "contact_add_failed",
            extra={"event": "contact_add_failed", "user": phone_hash(current_user.phone_number)},
        )
        raise HTTPException(status_code=500, detail="Failed to add contact")

    log.info("contact_added", extra={"event": "contact_added", "user": phone_hash(current_user.phone_number)})
    return ContactResponse(contact_phone_number=contact.contact_phone, added_at=contact.added_at)


@router.get("/", response_model=list[ContactResponse])
def list_contacts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        contacts = db.query(Contact).filter(Contact.owner_phone == current_user.phone_number).all()
    except SQLAlchemyError:
        log.exception(
            "contact_list_failed",
            extra={"event": "contact_list_failed", "user": phone_hash(current_user.phone_number)},
        )
        raise HTTPException(status_code=500, detail="Failed to load contacts")

    return [
        ContactResponse(contact_phone_number=c.contact_phone, added_at=c.added_at)
        for c in contacts
    ]
