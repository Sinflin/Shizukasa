"""Phone-number normalization + readable 422s + dev OTP echo."""

import logging

import pytest

import app.database as database
from app.models.user import User
from app.schemas.auth import normalize_phone
from app.schemas.message import WSSendFrame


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
    for bad in ("abc", "123", "1 2 3", "++15555555555", "5555 5555 5555 5555", "", "+0123456789", "+1234567890123456"):
        r = client.post("/auth/request-otp", json={"phone_number": bad})
        assert r.status_code == 422, f"expected 422 for {bad!r}, got {r.status_code}"
        # 422 detail is an array; at least one readable msg must be present.
        detail = r.json()["detail"]
        assert isinstance(detail, list) and len(detail) > 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+1 555 555 5555", "+15555555555"),
        ("+1-555-555-5555", "+15555555555"),
        ("+1 (555) 555 5555", "+15555555555"),
        ("+919876543210", "+919876543210"),
        ("00 44 20 7946 0958", "+442079460958"),
        ("+49.30.901820", "+4930901820"),
        ("\u202a+33\u00a06\u00a012\u00a034\u00a056\u00a078\u202c", "+33612345678"),
        ("+971 \u0665\u0660 \u0661\u0662\u0663 \u0664\u0665\u0666\u0667", "+971501234567"),
        ("\uff0b\uff18\uff11 90\u20111234\u20115678", "+819012345678"),
        ("+290 12345", "+29012345"),
        ("+123456789012345", "+123456789012345"),
    ],
)
def test_normalize_phone_accepts_worldwide_formats(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "bad", ["abc", "123", "+", "1234@", "++1234567", "+1555+5555555", "+0123456789", "+" + "1" * 16, "", 1234, None]
)
def test_normalize_phone_rejects_garbage(bad):
    with pytest.raises(ValueError):
        normalize_phone(bad)


def test_national_format_asks_for_country_code(client):
    # Unroutable, and the same digits belong to different people in different countries.
    for national in ("9876543210", "(555) 123-4567", "07911 123456"):
        r = client.post("/auth/request-otp", json={"phone_number": national})
        assert r.status_code == 422
        assert r.json()["detail"][0]["msg"].startswith("Include your country code")


def test_fifteen_digit_numbers_work_end_to_end(client):
    phone = "+123456789012345"  # E.164 maximum: 15 digits plus the "+"
    access, _ = _login(client, phone)
    assert access
    assert WSSendFrame(type="send", msg_id="m", to=phone, ciphertext="x").to == phone


def test_otp_accepts_non_latin_digits(client):
    otp = client.post("/auth/request-otp", json={"phone_number": "+971501234567"}).json()["otp_dev_only"]
    arabic = "".join(chr(0x0660 + int(d)) for d in otp)
    r = client.post("/auth/verify-otp", json={"phone_number": "+971501234567", "otp": arabic})
    assert r.status_code == 200


def test_dev_echo_does_not_log_otp_code(client, caplog):
    with caplog.at_level(logging.INFO, logger="chat"):
        r = client.post("/auth/request-otp", json={"phone_number": "+4444444444"})
        assert r.status_code == 200
    otp = r.json()["otp_dev_only"]

    joined = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert otp not in joined
    assert "+4444444444" not in joined
