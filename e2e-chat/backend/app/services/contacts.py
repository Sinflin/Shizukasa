from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.contact import Contact, ContactBlock


def is_blocked(db: Session, a: str, b: str) -> bool:
    return (
        db.query(ContactBlock.id)
        .filter(
            or_(
                (ContactBlock.blocker_phone == a) & (ContactBlock.blocked_phone == b),
                (ContactBlock.blocker_phone == b) & (ContactBlock.blocked_phone == a),
            )
        )
        .first()
        is not None
    )


def are_mutual_contacts(db: Session, a: str, b: str) -> bool:
    """True only when both users added each other and neither has blocked the other."""
    if a == b:
        return False
    if is_blocked(db, a, b):
        return False
    ab = (
        db.query(Contact.id)
        .filter(Contact.owner_phone == a, Contact.contact_phone == b)
        .first()
    )
    if ab is None:
        return False
    ba = (
        db.query(Contact.id)
        .filter(Contact.owner_phone == b, Contact.contact_phone == a)
        .first()
    )
    return ba is not None
