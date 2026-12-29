import base64
import json

import app.routers.contact as contact_router


def _login(client, phone: str) -> str:
    r = client.post("/auth/request-otp", json={"phone_number": phone})
    assert r.status_code == 200
    otp = r.json()["otp_dev_only"]
    v = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
    assert v.status_code == 200
    return v.json()["access_token"]


def _make_p256_b64(fill: int) -> str:
    return base64.b64encode(bytes([0x04]) + bytes([fill] * 64)).decode("ascii")


def test_add_contact_returns_uniform_202_and_requires_mutual_consent(client):
    tok_a = _login(client, "+1111111111")
    tok_b = _login(client, "+2222222222")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    r_self = client.post("/contacts/add", json={"contact_phone_number": "+1111111111"}, headers=ha)
    r_unknown = client.post("/contacts/add", json={"contact_phone_number": "+9999999999"}, headers=ha)
    r_new = client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=ha)
    r_dup = client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=ha)
    for r in (r_self, r_unknown, r_new, r_dup):
        assert r.status_code == 202
        assert r.json() == r_new.json()

    # One-way request is visible to B in /contacts/requests, not in either /contacts/.
    assert client.get("/contacts/", headers=ha).json() == []
    assert client.get("/contacts/", headers=hb).json() == []
    reqs = client.get("/contacts/requests", headers=hb).json()
    assert [req["from_phone_number"] for req in reqs] == ["+1111111111"]

    # B accepts -> both see each other as mutual contacts and can fetch keys/message.
    assert client.put("/users/me/key", json={"public_key": _make_p256_b64(3)}, headers=hb).status_code == 200
    assert client.get("/users/+2222222222/key", headers=ha).status_code == 404
    assert client.post("/contacts/requests/+1111111111/accept", headers=hb).status_code == 200
    assert client.get("/contacts/requests", headers=hb).json() == []
    assert [c["contact_phone_number"] for c in client.get("/contacts/", headers=ha).json()] == ["+2222222222"]
    assert client.get("/users/+2222222222/key", headers=ha).status_code == 200


def test_decline_blocks_future_requests_and_delete_revokes_access(client):
    tok_a = _login(client, "+1111111111")
    tok_b = _login(client, "+2222222222")
    tok_c = _login(client, "+3333333333")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}
    hc = {"Authorization": f"Bearer {tok_c}"}

    assert client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=ha).status_code == 202
    assert client.post("/contacts/requests/+1111111111/decline", headers=hb).status_code == 200
    assert client.get("/contacts/requests", headers=hb).json() == []

    # Re-requesting after decline still returns 202 but is silently blocked.
    r_retry = client.post("/contacts/add", json={"contact_phone_number": "+2222222222"}, headers=ha)
    assert r_retry.status_code == 202
    assert client.get("/contacts/requests", headers=hb).json() == []

    # Mutual contact removal immediately revokes messaging and key fetch.
    assert client.post("/contacts/add", json={"contact_phone_number": "+3333333333"}, headers=ha).status_code == 202
    assert client.post("/contacts/requests/+1111111111/accept", headers=hc).status_code == 200
    assert client.put("/users/me/key", json={"public_key": _make_p256_b64(4)}, headers=hc).status_code == 200
    assert client.get("/users/+3333333333/key", headers=ha).status_code == 200

    assert client.delete("/contacts/+3333333333", headers=ha).status_code == 200
    assert client.get("/contacts/", headers=ha).json() == []
    assert client.get("/contacts/", headers=hc).json() == []
    assert client.get("/users/+3333333333/key", headers=ha).status_code == 404

    with client.websocket_connect("/ws") as ws_a:
        ws_a.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws_a.receive_text()) == {"message": "authenticated"}
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "rm-1", "to": "+3333333333", "ciphertext": "bye"}))
        assert json.loads(ws_a.receive_text())["code"] == "not_permitted"


def test_daily_add_contact_cap_returns_429(client, monkeypatch):
    tok_a = _login(client, "+1111111111")
    ha = {"Authorization": f"Bearer {tok_a}"}
    monkeypatch.setattr(contact_router._daily_add_contact_limiter, "limit", 2)
    contact_router._daily_add_contact_limiter.reset()

    assert client.post("/contacts/add", json={"contact_phone_number": "+9000000001"}, headers=ha).status_code == 202
    assert client.post("/contacts/add", json={"contact_phone_number": "+9000000002"}, headers=ha).status_code == 202
    assert client.post("/contacts/add", json={"contact_phone_number": "+9000000003"}, headers=ha).status_code == 429
