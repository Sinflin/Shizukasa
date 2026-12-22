"""Issue 0: phone-number normalization + readable 422s + SMS delivery stub."""

import logging
import re

import app.services.sms_service as sms_service
import app.database as database
from app.models.user import User
from app.schemas.auth import LOOSE_PHONE_PATTERN, normalize_phone


def _login(client, phone: str) -> tuple[str, str]:
    r = client.post("/auth/request-otp", json={"phone_number": phone})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    v = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
    assert v.status_code == 200
    data = v.json()
    return data["access_token"], data["refresh_token"]


def test_request_and_verify_otp_accept_spaced_phones(client):
    # The login placeholder format ("+1 555 555 5555") previously failed 422.
    r = client.post("/auth/request-otp", json={"phone_number": "+1 555 555 5555"})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    assert otp  # dev echo

    # Same spaced input verifies — normalization is identical on both endpoints.
    v = client.post("/auth/verify-otp", json={"phone_number": "+1 555 555 5555", "otp": otp})
    assert v.status_code == 200


def test_separators_normalize_to_same_identity_across_endpoints(client):
    r = client.post("/auth/request-otp", json={"phone_number": "+1-555-555-5555"})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]

    # Different separators, same canonical number → same OTP identity.
    v = client.post("/auth/verify-otp", json={"phone_number": "+1 (555) 555 5555", "otp": otp})
    assert v.status_code == 200

    # The user row is stored under the strict normalized form.
    session = database.SessionLocal()
    try:
        assert session.get(User, "+15555555555") is not None
    finally:
        session.close()


def test_contacts_add_normalizes_phone(client):
    access, _ = _login(client, "+111-111-1111")
    _login(client, "+222 (222) 2222")
    headers = {"Authorization": f"Bearer {access}"}

    # Mixed separators resolve to the same registered target and return uniform 202.
    r = client.post("/contacts/add", json={"contact_phone_number": "+222 222-2222"}, headers=headers)
    assert r.status_code == 202

    # Pending request appears on the recipient side with normalized phone number.
    tok_b = client.post(
        "/auth/verify-otp",
        json={
            "phone_number": "+2222222222",
            "otp": client.post("/auth/request-otp", json={"phone_number": "+2222222222"}).json()["otp_dev_only"],
        },
    ).json()["access_token"]
    reqs = client.get("/contacts/requests", headers={"Authorization": f"Bearer {tok_b}"}).json()
    assert [req["from_phone_number"] for req in reqs] == ["+1111111111"]


def test_invalid_phones_still_rejected(client):
    for bad in ("abc", "123", "1 2 3", "++15555555555", "5555 5555 5555 5555", ""):
        r = client.post("/auth/request-otp", json={"phone_number": bad})
        assert r.status_code == 422, f"expected 422 for {bad!r}, got {r.status_code}"
        # 422 detail is an array; at least one readable msg must be present.
        detail = r.json()["detail"]
        assert isinstance(detail, list) and len(detail) > 0


def test_normalize_phone_helper_contract():
    assert normalize_phone("+1 555 555 5555") == "+15555555555"
    assert normalize_phone("+1-555-555-5555") == "+15555555555"
    assert normalize_phone("+1 (555) 555 5555") == "+15555555555"
    assert normalize_phone("+919876543210") == "+919876543210"
    assert normalize_phone("5551234567") == "5551234567"
    # Issue-specified loose pattern requires an optional leading '+' then a digit,
    # so paren-leading input like "(555) 123-4567" is rejected with a readable error.
    for bad in ("abc", "123", "+", "1234@", "++1234", "(555) 123-4567", 1234, None):
        try:
            normalize_phone(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"normalize_phone({bad!r}) should raise")
    assert re.fullmatch(LOOSE_PHONE_PATTERN, "+1 555 555 5555")
    assert re.fullmatch(LOOSE_PHONE_PATTERN, "+1 (555) 555-5555")
    assert not re.fullmatch(LOOSE_PHONE_PATTERN, "(555) 123-4567")


def test_sms_stub_called_in_dev(client, monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(sms_service, "send", lambda phone, code: calls.append((phone, code)))

    r = client.post("/auth/request-otp", json={"phone_number": "+3333333333"})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    assert calls == [("+3333333333", otp)]


def test_sms_stub_does_not_log_otp_code(client, caplog):
    # Real (unpatched) stub: the OTP code and raw phone must never reach the logs.
    with caplog.at_level(logging.INFO, logger="chat"):
        r = client.post("/auth/request-otp", json={"phone_number": "+4444444444"})
        assert r.status_code == 200
    otp = r.json()["otp_dev_only"]

    joined = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert otp not in joined
    assert "+4444444444" not in joined
    assert "sms_delivery_stub" in joined  # delivery event logged with hashed phone only
