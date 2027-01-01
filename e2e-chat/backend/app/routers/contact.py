import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, status
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from app.database import get_db
from app.dependencies import get_current_user
from app.logging_config import phone_hash
from app.models.contact import Contact, ContactBlock
from app.models.user import User
from app.rate_limit import SlidingWindowLimiter
from app.schemas.auth import PHONE_PATTERN
from app.schemas.contact import (
    AddContactRequest,
    ContactActionResponse,
    ContactRequestResponse,
    ContactResponse,
)
from app.services import message_queue as mq
from app.services.contacts import is_blocked
from app.websocket.chat_socket import notify_contacts_changed

router = APIRouter(prefix="/contacts", tags=["contacts"])
log = logging.getLogger("chat")

MAX_CONTACTS_PER_USER = 200
_UNIFORM_ADD_MESSAGE = "If this number is registered, a contact request has been sent."
_add_contact_limiter = SlidingWindowLimiter(limit=10, window_seconds=60)
_daily_add_contact_limiter = SlidingWindowLimiter(limit=50, window_seconds=86400)


def _count_mutual_contacts(db: Session, phone: str) -> int:
    """Pending requests are left out on purpose: a row exists only if the target is
    registered, so a limit that counted them would reveal who has an account."""
    c1 = aliased(Contact)
    c2 = aliased(Contact)
    return (
        db.query(func.count(c1.id))
        .join(c2, (c2.owner_phone == c1.contact_phone) & (c2.contact_phone == phone))
        .filter(c1.owner_phone == phone)
        .scalar()
    ) or 0


@router.post("/add", response_model=ContactActionResponse, status_code=status.HTTP_202_ACCEPTED)
def add_contact(
    payload: AddContactRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    me = current_user.phone_number
    target = payload.contact_phone_number
    if not _add_contact_limiter.allow(me) or not _daily_add_contact_limiter.allow(me):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many contact requests; try again later",
        )

    # Always return uniform 202 for self, unknown, duplicate, or blocked targets to prevent enumeration.
    if target == me:
        return ContactActionResponse(message=_UNIFORM_ADD_MESSAGE)

    try:
        existing_count = _count_mutual_contacts(db, me)
    except SQLAlchemyError:
        log.exception("contact_count_failed", extra={"event": "contact_count_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to add contact")

    if existing_count >= MAX_CONTACTS_PER_USER:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Contact limit reached")

    try:
        if is_blocked(db, me, target):
            return ContactActionResponse(message=_UNIFORM_ADD_MESSAGE)
        contact = Contact(id=f"{me}:{target}", owner_phone=me, contact_phone=target)
        db.add(contact)
        db.commit()
    except IntegrityError:
        db.rollback()
        return ContactActionResponse(message=_UNIFORM_ADD_MESSAGE)
    except SQLAlchemyError:
        db.rollback()
        log.exception("contact_add_failed", extra={"event": "contact_add_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to add contact")

    # Runs after the response, so its timing doesn't reveal whether the target is registered.
    background_tasks.add_task(notify_contacts_changed, target)
    log.info("contact_request_sent", extra={"event": "contact_request_sent", "user": phone_hash(me)})
    return ContactActionResponse(message=_UNIFORM_ADD_MESSAGE)


@router.get("/", response_model=list[ContactResponse])
def list_contacts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    me = current_user.phone_number
    try:
        c1 = aliased(Contact)
        c2 = aliased(Contact)
        rows = (
            db.query(c1)
            .join(c2, (c2.owner_phone == c1.contact_phone) & (c2.contact_phone == me))
            .filter(c1.owner_phone == me)
            .all()
        )
        blocked_rows = (
            db.query(ContactBlock.blocker_phone, ContactBlock.blocked_phone)
            .filter(or_(ContactBlock.blocker_phone == me, ContactBlock.blocked_phone == me))
            .all()
        )
        blocked_peers = {b if a == me else a for a, b in blocked_rows}
    except SQLAlchemyError:
        log.exception("contact_list_failed", extra={"event": "contact_list_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to load contacts")

    return [
        ContactResponse(contact_phone_number=c.contact_phone, added_at=c.added_at)
        for c in rows
        if c.contact_phone not in blocked_peers
    ]


@router.get("/requests", response_model=list[ContactRequestResponse])
def list_contact_requests(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    me = current_user.phone_number
    try:
        incoming = db.query(Contact).filter(Contact.contact_phone == me).all()
        outgoing_phones = {
            row[0]
            for row in db.query(Contact.contact_phone).filter(Contact.owner_phone == me).all()
        }
        blocked_rows = (
            db.query(ContactBlock.blocker_phone, ContactBlock.blocked_phone)
            .filter(or_(ContactBlock.blocker_phone == me, ContactBlock.blocked_phone == me))
            .all()
        )
        blocked_peers = {b if a == me else a for a, b in blocked_rows}
    except SQLAlchemyError:
        log.exception("contact_requests_failed", extra={"event": "contact_requests_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to load contact requests")

    return [
        ContactRequestResponse(from_phone_number=c.owner_phone, created_at=c.added_at)
        for c in incoming
        if c.owner_phone not in outgoing_phones and c.owner_phone not in blocked_peers
    ]


@router.post("/requests/{phone}/accept", response_model=ContactResponse)
def accept_contact_request(
    background_tasks: BackgroundTasks,
    phone: str = Path(..., min_length=4, max_length=16, pattern=PHONE_PATTERN),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    me = current_user.phone_number
    try:
        if phone == me or is_blocked(db, me, phone):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
        incoming = (
            db.query(Contact)
            .filter(Contact.owner_phone == phone, Contact.contact_phone == me)
            .first()
        )
        if incoming is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
        if _count_mutual_contacts(db, me) >= MAX_CONTACTS_PER_USER:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Contact limit reached")

        reciprocal = Contact(id=f"{me}:{phone}", owner_phone=me, contact_phone=phone)
        try:
            db.add(reciprocal)
            db.commit()
            db.refresh(reciprocal)
        except IntegrityError:
            db.rollback()
            reciprocal = (
                db.query(Contact)
                .filter(Contact.owner_phone == me, Contact.contact_phone == phone)
                .first()
            )
            if reciprocal is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        log.exception("contact_accept_failed", extra={"event": "contact_accept_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to accept request")

    background_tasks.add_task(notify_contacts_changed, phone)
    log.info("contact_accepted", extra={"event": "contact_accepted", "user": phone_hash(me)})
    return ContactResponse(contact_phone_number=reciprocal.contact_phone, added_at=reciprocal.added_at)


@router.post("/requests/{phone}/decline", response_model=ContactActionResponse)
def decline_contact_request(
    phone: str = Path(..., min_length=4, max_length=16, pattern=PHONE_PATTERN),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    me = current_user.phone_number
    if phone == me:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found")
    try:
        db.query(Contact).filter(Contact.owner_phone == phone, Contact.contact_phone == me).delete(
            synchronize_session=False
        )
        mq.delete_between(db, me, phone)
        db.add(ContactBlock(id=f"{me}:{phone}", blocker_phone=me, blocked_phone=phone))
        db.commit()
    except IntegrityError:
        db.rollback()
        db.query(Contact).filter(Contact.owner_phone == phone, Contact.contact_phone == me).delete(
            synchronize_session=False
        )
        mq.delete_between(db, me, phone)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("contact_decline_failed", extra={"event": "contact_decline_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to decline request")

    log.info("contact_declined", extra={"event": "contact_declined", "user": phone_hash(me)})
    return ContactActionResponse(message="Request declined")


@router.delete("/{phone}", response_model=ContactActionResponse)
def remove_contact(
    background_tasks: BackgroundTasks,
    phone: str = Path(..., min_length=4, max_length=16, pattern=PHONE_PATTERN),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    me = current_user.phone_number
    try:
        db.query(Contact).filter(
            or_(
                (Contact.owner_phone == me) & (Contact.contact_phone == phone),
                (Contact.owner_phone == phone) & (Contact.contact_phone == me),
            )
        ).delete(synchronize_session=False)
        mq.delete_between(db, me, phone)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.exception("contact_remove_failed", extra={"event": "contact_remove_failed", "user": phone_hash(me)})
        raise HTTPException(status_code=500, detail="Failed to remove contact")

    background_tasks.add_task(notify_contacts_changed, phone)
    log.info("contact_removed", extra={"event": "contact_removed", "user": phone_hash(me)})
    return ContactActionResponse(message="Contact removed")
