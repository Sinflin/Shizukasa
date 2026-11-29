import logging

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import metrics
from app.database import get_db
from app.models.user import User
from app.services.jwt_handler import decode_token

log = logging.getLogger("chat")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/verify-otp")


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        phone_number = decode_token(token, expected_type="access")
    except JWTError:
        metrics.inc("auth_failures")
        raise credentials_exception

    try:
        user = db.query(User).filter(User.phone_number == phone_number).first()
    except SQLAlchemyError:
        log.exception("auth_user_lookup_failed", extra={"event": "auth_user_lookup_failed"})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable")

    if user is None:
        metrics.inc("auth_failures")
        raise credentials_exception
    return user
