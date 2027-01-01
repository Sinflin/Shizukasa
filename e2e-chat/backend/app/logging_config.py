from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timezone

from app.config import settings

_RESERVED_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
    "message",
    "asctime",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


_PHONE_IN_URL = re.compile(r"(?:\+|%2B)([1-9][0-9]{6,14})", re.IGNORECASE)


class RedactPhonesFilter(logging.Filter):
    """Uvicorn's access log records request paths, and some contain a phone number."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _PHONE_IN_URL.sub(lambda m: phone_hash("+" + m[1]), arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


_redact_phones = RedactPhonesFilter()


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger("chat")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    logging.getLogger("uvicorn.access").addFilter(_redact_phones)  # adding it twice is a no-op
    return logger


def phone_hash(phone: str) -> str:
    # Keyed, because a plain hash of a phone number is reversed by hashing every number.
    key = b"log-phone-hash:" + settings.secret_key.encode("utf-8")
    return hmac.new(key, phone.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
