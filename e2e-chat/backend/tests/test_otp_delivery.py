"""OTP delivery via Twilio Verify, lockout, single-use and race behaviour."""

import logging
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr, ValidationError

import app.database as database
import app.routers.auth as auth_router
import app.services.otp_service as otp_service
import app.services.sms_service as sms_service
from app.config import Settings, settings
from app.models.otp import OTPRequest

PHONE = "+919876543210"
SERVICE_SID = "VA" + "0" * 32
KEY_SECRET = "api-key-secret-value"
GOOD_CODE = "123456"
BAD_CODE = "654321"


class FakeTwilio:
    """Records requests; `start` / `check` may be overridden per test."""

    def __init__(self):
        self.requests: list[tuple[str, dict[str, str], str]] = []
        self.start = lambda: httpx.Response(201, json={"status": "pending"})
        self.check = lambda code: httpx.Response(
            200, json={"status": "approved" if code == GOOD_CODE else "pending"}
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append((str(request.url), form, request.headers.get("authorization", "")))
        assert request.method == "POST"
        if request.url.path.endswith("/Verifications"):
            return self.start()
        assert request.url.path.endswith("/VerificationCheck")
        return self.check(form["Code"])


@pytest.fixture()
def twilio(client, monkeypatch):
    fake = FakeTwilio()
    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(settings, "sms_provider", "twilio_verify")
    monkeypatch.setattr(settings, "twilio_verify_service_sid", SERVICE_SID)
    monkeypatch.setattr(settings, "twilio_api_key_sid", "SKtest")
    monkeypatch.setattr(settings, "twilio_api_key_secret", SecretStr(KEY_SECRET))
    monkeypatch.setattr(sms_service, "_transport", httpx.MockTransport(fake))
    return fake


def _request(client, phone=PHONE):
    return client.post("/auth/request-otp", json={"phone_number": phone})


def _verify(client, code, phone=PHONE):
    return client.post("/auth/verify-otp", json={"phone_number": phone, "otp": code})


def _rows(phone=PHONE) -> list[OTPRequest]:
    db = database.SessionLocal()
    try:
        return db.query(OTPRequest).filter(OTPRequest.phone_number == phone).order_by(OTPRequest.id).all()
    finally:
        db.close()


def _twilio_error(status: int, code: int) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": f"details about {PHONE}", "status": status})


# ---------- configuration ----------


def _prod(**kw):
    return Settings(_env_file=None, env="prod", secret_key="a" * 32, **kw)


def test_provider_config_is_validated_at_startup():
    with pytest.raises(ValidationError):
        _prod(sms_provider="stub")
    with pytest.raises(ValidationError):
        _prod(sms_provider="twilio_verify")
    with pytest.raises(ValidationError):
        _prod(sms_provider="twilio_verify", twilio_verify_service_sid=SERVICE_SID)
    with pytest.raises(ValidationError):
        _prod(sms_provider="twilio_verify", twilio_api_key_sid="SK1", twilio_api_key_secret="s")
    with pytest.raises(ValidationError) as exc:
        _prod(sms_provider="twilio_verify", twilio_verify_service_sid=SERVICE_SID, twilio_auth_token="tok-secret")
    assert "tok-secret" not in str(exc.value)

    by_key = _prod(
        sms_provider="twilio_verify",
        twilio_verify_service_sid=SERVICE_SID,
        twilio_api_key_sid="SK1",
        twilio_api_key_secret=KEY_SECRET,
    )
    assert KEY_SECRET not in repr(by_key)
    _prod(
        sms_provider="twilio_verify",
        twilio_verify_service_sid=SERVICE_SID,
        twilio_account_sid="AC1",
        twilio_auth_token="tok",
    )


# ---------- delivery ----------


def test_code_is_sent_and_checked_by_provider(client, twilio):
    r = _request(client, "+91 98765 43210")
    assert r.status_code == 200
    assert "otp_dev_only" not in r.json()

    url, form, authz = twilio.requests[0]
    assert url == f"https://verify.twilio.com/v2/Services/{SERVICE_SID}/Verifications"
    assert form == {"To": PHONE, "Channel": "sms"}
    assert authz.startswith("Basic ")

    assert _verify(client, BAD_CODE).status_code == 400
    ok = _verify(client, GOOD_CODE)
    assert ok.status_code == 200
    assert ok.json()["access_token"]
    url, form, _ = twilio.requests[-1]
    assert url == f"https://verify.twilio.com/v2/Services/{SERVICE_SID}/VerificationCheck"
    assert form == {"To": PHONE, "Code": GOOD_CODE}

    # Redeemed once: a replay is refused locally even if the provider would approve again.
    assert _verify(client, GOOD_CODE).status_code == 400


def test_dev_with_provider_delivers_and_never_echoes(client, twilio, monkeypatch):
    monkeypatch.setattr(settings, "env", "dev")
    r = _request(client)
    assert r.status_code == 200
    assert "otp_dev_only" not in r.json()
    assert len(twilio.requests) == 1


def test_prod_without_provider_fails_closed(client, monkeypatch):
    monkeypatch.setattr(settings, "env", "prod")
    r = _request(client)
    assert r.status_code == 503
    assert _rows() == []


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (400, 60200, 400),
        (400, 60205, 400),
        (403, 60605, 400),
        (403, 60410, 400),
        (429, 60203, 429),
        (429, 20429, 429),
        (401, 20003, 503),
        (404, 20404, 503),
        (403, 21608, 503),
        (500, 0, 503),
    ],
)
def test_send_failures_are_reported_not_hidden(client, twilio, caplog, status, code, expected):
    twilio.start = lambda: _twilio_error(status, code)
    with caplog.at_level(logging.INFO, logger="chat"):
        r = _request(client)
    assert r.status_code == expected
    assert PHONE not in r.text
    assert _rows() == []  # nothing redeemable is left behind

    joined = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert PHONE not in joined and KEY_SECRET not in joined
    assert str(code) in joined


def test_send_network_error_and_unexpected_body_are_503(client, twilio):
    def boom():
        raise httpx.ConnectTimeout("timed out")

    twilio.start = boom
    assert _request(client).status_code == 503
    twilio.start = lambda: httpx.Response(200, text="<html>")
    assert _request(client).status_code == 503
    twilio.start = lambda: httpx.Response(201, json={"status": "failed"})
    assert _request(client).status_code == 503
    assert _rows() == []


def test_failed_resend_keeps_the_previous_code_working(client, twilio):
    assert _request(client).status_code == 200
    twilio.start = lambda: _twilio_error(500, 0)
    assert _request(client).status_code == 503
    assert _verify(client, GOOD_CODE).status_code == 200


# ---------- checking ----------


def test_expired_at_provider_is_invalid_code(client, twilio):
    assert _request(client).status_code == 200
    twilio.check = lambda code: _twilio_error(404, 20404)
    assert _verify(client, GOOD_CODE).status_code == 400


def test_only_approved_status_logs_in(client, twilio):
    assert _request(client).status_code == 200
    for body in ({"status": "pending", "valid": True}, {"valid": True}, {"status": "canceled"}):
        twilio.check = lambda code, body=body: httpx.Response(200, json=body)
        assert _verify(client, GOOD_CODE).status_code == 400


def test_provider_outage_refunds_the_attempt(client, twilio):
    assert _request(client).status_code == 200
    twilio.check = lambda code: _twilio_error(503, 0)
    for _ in range(settings.otp_max_attempts + 2):
        assert _verify(client, GOOD_CODE).status_code == 503
    assert _rows()[-1].attempts == 0
    twilio.check = lambda code: httpx.Response(200, json={"status": "approved"})
    assert _verify(client, GOOD_CODE).status_code == 200


def test_local_lockout_covers_provider_codes(client, twilio):
    assert _request(client).status_code == 200
    for _ in range(settings.otp_max_attempts):
        assert _verify(client, BAD_CODE).status_code == 400
    sent = len(twilio.requests)
    assert _verify(client, GOOD_CODE).status_code == 429
    # A new code neither escapes the lock nor costs an SMS.
    assert _request(client).status_code == 429
    assert len(twilio.requests) == sent


def test_new_code_carries_failed_attempts_until_a_success(client):
    assert _request(client).status_code == 200
    db = database.SessionLocal()
    try:
        db.query(OTPRequest).update({"attempts": 3})
        db.commit()
    finally:
        db.close()
    code = _request(client).json()["otp_dev_only"]
    assert _rows()[-1].attempts == 3
    assert _verify(client, code).status_code == 200
    assert _request(client).status_code == 200
    assert _rows()[-1].attempts == 0


def test_lock_expires(client):
    code = _request(client).json()["otp_dev_only"]
    wrong = "000000" if code != "000000" else "999999"
    for _ in range(settings.otp_max_attempts):
        assert _verify(client, wrong).status_code == 400
    assert _verify(client, code).status_code == 429
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    db = database.SessionLocal()
    try:
        db.query(OTPRequest).update({"locked_until": past})
        db.commit()
    finally:
        db.close()
    code = _request(client).json()["otp_dev_only"]
    assert _verify(client, code).status_code == 200


# ---------- races ----------


def _run_threads(n, fn):
    results = [None] * n

    def run(i):
        results[i] = fn()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _meet(barrier):
    # Lets every thread that got this far overlap; carry on if some never arrive.
    try:
        barrier.wait(timeout=1)
    except threading.BrokenBarrierError:
        pass


def _verify_in_own_session(code):
    db = database.SessionLocal()
    try:
        return otp_service.verify_otp(db, PHONE, code)
    except otp_service.OTPLockedError:
        return False
    finally:
        db.close()


def test_concurrent_verifies_redeem_a_code_once(client, monkeypatch):
    code = _request(client).json()["otp_dev_only"]
    barrier, real = threading.Barrier(2), otp_service._hash_otp

    def hashed(phone, otp):
        _meet(barrier)
        return real(phone, otp)

    monkeypatch.setattr(otp_service, "_hash_otp", hashed)
    assert sorted(_run_threads(2, lambda: _verify_in_own_session(code))) == [False, True]


def test_concurrent_guesses_cannot_exceed_attempt_limit(client, monkeypatch):
    code = _request(client).json()["otp_dev_only"]
    wrong = "000000" if code != "000000" else "999999"
    barrier, real, guesses = threading.Barrier(8), otp_service._hash_otp, []

    def hashed(phone, otp):
        guesses.append(otp)
        _meet(barrier)
        return real(phone, otp)

    monkeypatch.setattr(otp_service, "_hash_otp", hashed)
    assert not any(_run_threads(8, lambda: _verify_in_own_session(wrong)))
    assert len(guesses) <= settings.otp_max_attempts


def test_concurrent_refresh_rotates_once(client, monkeypatch):
    code = _request(client).json()["otp_dev_only"]
    refresh = _verify(client, code).json()["refresh_token"]
    barrier, real = threading.Barrier(2), auth_router.create_refresh_token_with_meta

    def create(phone):
        _meet(barrier)
        return real(phone)

    monkeypatch.setattr(auth_router, "create_refresh_token_with_meta", create)
    statuses = _run_threads(
        2, lambda: client.post("/auth/refresh", json={"refresh_token": refresh}).status_code
    )
    assert sorted(statuses) == [200, 401]


def test_verify_is_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(auth_router._ip_verify_limiter, "limit", 3)
    for i in range(3):
        assert _verify(client, GOOD_CODE, f"+1555000000{i}").status_code == 400
    assert _verify(client, GOOD_CODE, "+15550000009").status_code == 429


def test_ip_limits_group_ipv6_by_64_block():
    from types import SimpleNamespace

    from app.routers.auth import _client_ip

    def ip(host):
        return _client_ip(SimpleNamespace(client=SimpleNamespace(host=host)))

    # One subscriber controls a whole /64, so its addresses must share a quota.
    assert ip("2001:db8:1:2::1") == ip("2001:db8:1:2:ffff::9")
    assert ip("2001:db8:1:2::1") != ip("2001:db8:1:3::1")
    assert ip("::ffff:203.0.113.7") == ip("203.0.113.7") == "203.0.113.7"
    assert ip("testclient") == "testclient"
    assert _client_ip(SimpleNamespace(client=None)) == "unknown"
