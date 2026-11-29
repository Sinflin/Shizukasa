import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.logging_config import phone_hash
from app.models.message import QueuedMessage
from app.models.user import User

router = APIRouter(prefix="/chat", tags=["chat"])
log = logging.getLogger("chat")


@router.get("/pending-count", response_model=int)
def pending_count(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> int:
    try:
        count = (
            db.query(func.count(QueuedMessage.id))
            .filter(QueuedMessage.recipient_phone == current_user.phone_number)
            .scalar()
        )
        return int(count or 0)
    except SQLAlchemyError:
        log.exception(
            "pending_count_failed",
            extra={"event": "pending_count_failed", "user": phone_hash(current_user.phone_number)},
        )
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable")
