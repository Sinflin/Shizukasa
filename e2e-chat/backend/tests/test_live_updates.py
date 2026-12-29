import base64
import json

import app.services.message_queue as mq

A, B, C = "+1111111111", "+2222222222", "+3333333333"


def _login(client, phone: str) -> dict:
    otp = client.post("/auth/request-otp", json={"phone_number": phone}).json()["otp_dev_only"]
    res = client.post("/auth/verify-otp", json={"phone_number": phone, "otp": otp})
    assert res.status_code == 200
    return {"token": res.json()["access_token"], "headers": {"Authorization": f"Bearer {res.json()['access_token']}"}}


def _add(client, user: dict, phone: str) -> None:
    res = client.post("/contacts/add", json={"contact_phone_number": phone}, headers=user["headers"])
    assert res.status_code == 202


def _auth(ws, user: dict) -> None:
    ws.send_text(json.dumps({"token": user["token"]}))
    assert json.loads(ws.receive_text()) == {"message": "authenticated"}


def _sync(ws) -> list[dict]:
    """Everything received so far, except presence. The bad frame's error marks the end."""
    ws.send_text("{}")
    frames = []
    while True:
        data = json.loads(ws.receive_text())
        if data.get("code") == "invalid_message":
            return frames
        if data["type"] != "presence":
            frames.append(data)


def _key(fill: int) -> dict:
    return {"public_key": base64.b64encode(bytes([4]) + bytes([fill] * 64)).decode()}


def test_undecryptable_message_is_reported_as_failed(client):
    a, b = _login(client, A), _login(client, B)
    _add(client, a, B)
    _add(client, b, A)

    with client.websocket_connect("/ws") as ws_b:
        _auth(ws_b, b)
        with client.websocket_connect("/ws") as ws_a:
            _auth(ws_a, a)
            for mid in ("live", "offline"):
                ws_a.send_text(json.dumps({"type": "send", "msg_id": mid, "to": B, "ciphertext": "x"}))
            assert [f["type"] for f in _sync(ws_a)] == ["sent", "sent"]

            ws_b.send_text(json.dumps({"type": "ack", "msg_id": "live", "from": A, "status": "failed"}))
            _sync(ws_b)
            assert _sync(ws_a) == [{"type": "failed", "msg_id": "live", "to": B}]

        # Sender gone: the failure waits for them, and is sent once.
        ws_b.send_text(json.dumps({"type": "ack", "msg_id": "offline", "from": A, "status": "failed"}))
        _sync(ws_b)

    assert mq.queue_depth(B) == 0
    assert mq.receipts_batch(A) == []
    with client.websocket_connect("/ws") as ws_a:
        _auth(ws_a, a)
        assert _sync(ws_a) == [{"type": "failed", "msg_id": "offline", "to": B}]
    assert mq.receipts_batch(A, failed=True) == []


def test_contact_changes_are_pushed_to_the_other_user(client):
    a, b = _login(client, A), _login(client, B)
    changed = [{"type": "contacts_changed"}]

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        _auth(ws_a, a)
        _auth(ws_b, b)

        _add(client, a, B)
        assert _sync(ws_b) == changed
        _add(client, a, B)  # duplicate request: nothing new to show
        assert _sync(ws_b) == []

        assert client.post(f"/contacts/requests/{A}/accept", headers=b["headers"]).status_code == 200
        assert _sync(ws_a) == changed

        assert client.delete(f"/contacts/{B}", headers=a["headers"]).status_code == 200
        assert _sync(ws_b) == changed

        # A decline stays private, and later requests from that person are dropped silently.
        _add(client, a, B)
        _sync(ws_b)
        assert client.post(f"/contacts/requests/{A}/decline", headers=b["headers"]).status_code == 200
        _add(client, a, B)
        assert _sync(ws_a) == []
        assert _sync(ws_b) == []


def test_key_change_is_pushed_to_mutual_contacts_only(client):
    a, b, c = _login(client, A), _login(client, B), _login(client, C)
    _add(client, a, B)
    _add(client, b, A)
    _add(client, c, B)  # one-way request, never accepted

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_c:
        _auth(ws_a, a)
        _auth(ws_c, c)
        assert client.put("/users/me/key", json=_key(1), headers=b["headers"]).status_code == 200
        assert client.put("/users/me/key", json=_key(1), headers=b["headers"]).status_code == 200  # unchanged
        assert _sync(ws_a) == [{"type": "key_changed", "user": B}]
        assert _sync(ws_c) == []
