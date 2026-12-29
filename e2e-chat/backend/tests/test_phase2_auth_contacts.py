import logging
from datetime import datetime, timedelta, timezone

import app.database as database
from app.models.otp import OTPRequest


def _login(client, phone: str) -> tuple[str, str]:
    r = client.post("/auth/request-otp", json={"phone_number": phone})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    v = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
    assert v.status_code == 200
    data = v.json()
    return data["access_token"], data["refresh_token"]


def test_auth_validation_and_otp_failures(client):
    assert client.post("/auth/request-otp", json={"phone_number": "abc"}).status_code == 422
    assert client.post("/auth/request-otp", json={"phone_number": "123"}).status_code == 422

    r = client.post("/auth/request-otp", json={"phone_number": "+1111111111"})
    otp = r.json()["otp_dev_only"]

    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": "123"}).status_code == 422
    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": "000000" if otp != "000000" else "999999"}).status_code == 400

    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": otp}).status_code == 200
    # Replay of same OTP fails closed.
    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": otp}).status_code == 400

    # Expired OTP fails closed.
    r2 = client.post("/auth/request-otp", json={"phone_number": "+1111111111"})
    otp2 = r2.json()["otp_dev_only"]
    db = database.SessionLocal()
    try:
        rec = db.query(OTPRequest).order_by(OTPRequest.id.desc()).first()
        rec.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": otp2}).status_code == 400


def test_token_type_confusion_and_contacts_errors(client):
    access, refresh = _login(client, "+1111111111")
    _login(client, "+2222222222")

    assert client.get("/contacts/").status_code == 401
    assert client.get("/contacts/", headers={"Authorization": f"Bearer {refresh}"}).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": access}).status_code == 401

    headers = {"Authorization": f"Bearer {access}"}
    assert client.post("/contacts/add", json={"contact_phone_number": "bad"}, headers=headers).status_code == 422
    # Uniform 202 prevents enumerating self, unknown, or already-requested numbers.
    r_self = client.post("/contacts/add", json={"contact_phone_number": "+1111111111"}, headers=headers)
    r_unknown = client.post("/contacts/add", json={"contact_phone_number": "+9999999999"}, headers=headers)
    r_new = client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=headers)
    r_dup = client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=headers)
    assert [r_self.status_code, r_unknown.status_code, r_new.status_code, r_dup.status_code] == [202, 202, 202, 202]
    assert r_self.json() == r_unknown.json() == r_new.json() == r_dup.json()


def test_logs_never_leak_sensitive_data(client, caplog):
    phone = "+19876543210"
    with caplog.at_level(logging.INFO, logger="chat"):
        r = client.post("/auth/request-otp", json={"phone_number": phone})
        otp = r.json()["otp_dev_only"]
        v = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
        tok = v.json()["access_token"]

    joined = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert phone not in joined
    assert otp not in joined
    assert tok not in joined
