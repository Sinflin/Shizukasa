import base64
import json

import app.routers.users as users_router


def _login(client, phone: str) -> tuple[str, str]:
    r = client.post("/auth/request-otp", json={"phone_number": phone})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    v = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
    assert v.status_code == 200
    data = v.json()
    return data["access_token"], data["refresh_token"]


def _add_contact(client, token: str, phone: str) -> None:
    res = client.post(
        "/contacts/add",
        json={"contact_phone_number": phone},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 202


def _make_mutual(client, tok_a: str, phone_a: str, tok_b: str, phone_b: str) -> None:
    _add_contact(client, tok_a, phone_b)
    _add_contact(client, tok_b, phone_a)


def _make_p256_b64(fill: int) -> str:
    raw = bytes([0x04]) + bytes([fill] * 64)
    return base64.b64encode(raw).decode("ascii")


def test_key_upload_validation_version_bump_and_rate_limit(client):
    tok, _ = _login(client, "+1111111111")
    headers = {"Authorization": f"Bearer {tok}"}

    assert client.put("/users/me/key", json={"public_key": _make_p256_b64(1)}).status_code == 401
    assert client.put("/users/me/key", json={"public_key": "short"}, headers=headers).status_code == 422
    assert client.put("/users/me/key", json={"public_key": "!" * 88}, headers=headers).status_code == 422

    bad_prefix = base64.b64encode(bytes([0x02]) + bytes([1] * 64)).decode("ascii")
    assert client.put("/users/me/key", json={"public_key": bad_prefix}, headers=headers).status_code == 422

    # Non-canonical trailing padding bits on last base64 char before '='.
    non_canonical = _make_p256_b64(1)[:-2] + "B="
    assert client.put("/users/me/key", json={"public_key": non_canonical}, headers=headers).status_code == 422

    # Rate limit checks run on every attempt; reset before testing version bumps + 429.
    users_router._key_upload_limiter.reset()

    k1 = _make_p256_b64(1)
    r1 = client.put("/users/me/key", json={"public_key": k1}, headers=headers)
    assert r1.status_code == 200
    assert r1.json() == {"public_key": k1, "key_version": 1}

    # Re-uploading identical key must not bump key_version.
    r_same = client.put("/users/me/key", json={"public_key": k1}, headers=headers)
    assert r_same.status_code == 200
    assert r_same.json() == {"public_key": k1, "key_version": 1}

    k2 = _make_p256_b64(2)
    r2 = client.put("/users/me/key", json={"public_key": k2}, headers=headers)
    assert r2.status_code == 200
    assert r2.json() == {"public_key": k2, "key_version": 2}

    assert client.put("/users/me/key", json={"public_key": k2}, headers=headers).status_code == 200
    assert client.put("/users/me/key", json={"public_key": k2}, headers=headers).status_code == 200
    assert client.put("/users/me/key", json={"public_key": k2}, headers=headers).status_code == 429


def test_key_fetch_authorization_and_generic_404(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    assert client.get("/users/+2222222222/key").status_code == 401
    assert client.get("/users/+9999999999/key", headers=ha).status_code == 404
    assert client.get("/users/+2222222222/key", headers=ha).status_code == 404
    assert client.get("/users/+1111111111/key", headers=ha).status_code == 404

    _add_contact(client, tok_a, "+2222222222")
    # One-way edge alone does not authorize key fetch (mutual consent required).
    kb = _make_p256_b64(9)
    assert client.put("/users/me/key", json={"public_key": kb}, headers=hb).status_code == 200
    assert client.get("/users/+2222222222/key", headers=ha).status_code == 404

    ka = _make_p256_b64(8)
    assert client.put("/users/me/key", json={"public_key": ka}, headers=ha).status_code == 200
    assert client.get("/users/+1111111111/key", headers=hb).status_code == 404

    # Once B accepts A's request (mutual), both sides can fetch each other's public key.
    assert client.post("/contacts/requests/+1111111111/accept", headers=hb).status_code == 200
    res_b = client.get("/users/+2222222222/key", headers=ha)
    assert res_b.status_code == 200
    assert res_b.json() == {"public_key": kb, "key_version": 1}

    res_a = client.get("/users/+1111111111/key", headers=hb)
    assert res_a.status_code == 200
    assert res_a.json() == {"public_key": ka, "key_version": 1}


def test_ciphertext_cap_allows_encrypted_4096_payload(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    large_b64 = "A" * 5600  # Exceeds 4096 chars (base64 of 4KB plaintext + GCM overhead)
    with client.websocket_connect("/ws") as ws_a:
        ws_a.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws_a.receive_text()) == {"message": "authenticated"}
        assert json.loads(ws_a.receive_text())["type"] == "presence"
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "big1", "to": "+2222222222", "ciphertext": large_b64}))
        assert json.loads(ws_a.receive_text()) == {"type": "sent", "msg_id": "big1"}

        too_long = "A" * 7501
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "big2", "to": "+2222222222", "ciphertext": too_long}))
        assert json.loads(ws_a.receive_text()) == {"type": "error", "code": "invalid_message"}
