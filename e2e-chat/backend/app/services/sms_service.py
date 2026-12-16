"""SMS delivery seam for OTP codes.

No real SMS provider is wired in yet. This stub exists so the OTP request flow
already goes through a single delivery interface (`send`), and so production
fails loudly instead of silently pretending to deliver codes:

- dev (ENV=dev): the code is echoed back to the client via `otp_dev_only` in the
  HTTP response, so this stub only logs a delivery event. The raw code is
  deliberately NOT written to logs — the codebase policy is that OTP codes and
  raw phone numbers never appear in logs, and the dev response already exposes
  the code to the caller.
- production: raises NotImplementedError unless SMS_PROVIDER is set. Even with
  SMS_PROVIDER set, this stub only logs; a real provider integration (no new
  dependencies allowed) must replace the body of `send` before production use.
"""

import logging

from app.config import settings
from app.logging_config import phone_hash

log = logging.getLogger("chat")


def send(phone_number: str, otp_code: str) -> None:
    """Deliver an OTP code to a phone number.

    Raises NotImplementedError in production when no SMS provider is configured.
    """
    if settings.env != "dev" and not settings.sms_provider:
        raise NotImplementedError("SMS delivery is not configured: set SMS_PROVIDER")

    log.info(
        "sms_delivery_stub",
        extra={
            "event": "sms_delivery_stub",
            "user": phone_hash(phone_number),
            "provider": settings.sms_provider or "dev",
        },
    )
