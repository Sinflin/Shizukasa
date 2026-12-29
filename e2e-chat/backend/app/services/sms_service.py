"""OTP delivery through Twilio Verify.

Verify generates, sends and checks the code itself, using sender IDs and
templates it maintains per country, so the code never exists on this server.
Without a provider configured, `is_configured()` is False and the caller must
fail closed (or, with ENV=dev only, fall back to the local dev echo).

Only HTTP statuses and Twilio error codes are logged: response bodies and
exceptions can contain the phone number.
"""

import logging

import httpx

from app.config import settings
from app.logging_config import phone_hash

log = logging.getLogger("chat")

_BASE_URL = "https://verify.twilio.com/v2/Services"
_TIMEOUT = httpx.Timeout(10.0)
_transport: httpx.BaseTransport | None = None  # replaced in tests

# https://www.twilio.com/docs/verify/api/error-codes
_INVALID_NUMBER_CODES = {60200, 60205, 60436}
_BLOCKED_CODES = {60605, 60410, 60412, 60238}
_RATE_LIMIT_CODES = {60202, 60203, 60207, 60212, 60626}


class DeliveryError(Exception):
    """Base class for provider failures."""


class InvalidNumberError(DeliveryError):
    pass


class RegionBlockedError(DeliveryError):
    pass


class ProviderRateLimitedError(DeliveryError):
    pass


class ProviderUnavailableError(DeliveryError):
    """Outage, bad credentials or anything unrecognised; the code was not checked."""


def is_configured() -> bool:
    return bool(settings.sms_provider)


def _credentials() -> tuple[str, str]:
    if settings.twilio_api_key_sid:
        return settings.twilio_api_key_sid, settings.twilio_api_key_secret.get_secret_value()
    return settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value()


def _post(resource: str, phone_number: str, form: dict[str, str]) -> httpx.Response:
    if not is_configured():
        raise ProviderUnavailableError()
    url = f"{_BASE_URL}/{settings.twilio_verify_service_sid}/{resource}"
    try:
        with httpx.Client(auth=_credentials(), timeout=_TIMEOUT, transport=_transport) as client:
            return client.post(url, data={"To": phone_number, **form})
    except httpx.HTTPError as exc:
        log.error(
            "sms_provider_unreachable",
            extra={
                "event": "sms_provider_unreachable",
                "user": phone_hash(phone_number),
                "error": type(exc).__name__,
            },
        )
    # Raised outside the except block so the original exception is not chained into logs.
    raise ProviderUnavailableError()


def _body(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_for(response: httpx.Response, phone_number: str) -> DeliveryError:
    code = _body(response).get("code")
    code = code if isinstance(code, int) else None
    log.warning(
        "sms_provider_error",
        extra={
            "event": "sms_provider_error",
            "user": phone_hash(phone_number),
            "http_status": response.status_code,
            "provider_code": code,
        },
    )
    if code in _INVALID_NUMBER_CODES:
        return InvalidNumberError()
    if code in _BLOCKED_CODES:
        return RegionBlockedError()
    if response.status_code == 429 or code in _RATE_LIMIT_CODES:
        return ProviderRateLimitedError()
    return ProviderUnavailableError()


def start_verification(phone_number: str) -> None:
    """Text a code to the number. Returns only if the provider accepted it."""
    response = _post("Verifications", phone_number, {"Channel": "sms"})
    if not response.is_success or _body(response).get("status") != "pending":
        raise _error_for(response, phone_number)


def check_verification(phone_number: str, code: str) -> bool:
    response = _post("VerificationCheck", phone_number, {"Code": code})
    if response.status_code == 404:
        return False  # expired, already approved, or never started
    if not response.is_success:
        raise _error_for(response, phone_number)
    return _body(response).get("status") == "approved"
