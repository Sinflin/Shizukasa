import json
from starlette.websockets import WebSocketDisconnect

from app.services import message_queue as mq
from app.services.jwt_handler import create_access_token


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
    assert res.status_code == 201


def test_ws_rejects_invalid_and_refresh_tokens(client):
    _login(client, "+1111111111")
    _, refresh = _login(client, "+2222222222")

    for bad_payload in [
        "not-json",
        json.dumps({"token": "bad.jwt.token"}),
        json.dumps({"token": refresh}),
        json.dumps({"token": create_access_token("+9999999999")}),
    ]:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(bad_payload)
            resp = json.loads(ws.receive_text())
            assert "error" in resp
            try:
                ws.receive_text()
                assert False, "expected close"
            except WebSocketDisconnect as exc:
                assert exc.code == 4001


def test_ws_duplicate_session_closes_old_with_4002(client):
    token, _ = _login(client, "+1111111111")
    with client.websocket_connect("/ws") as ws1:
        ws1.send_text(json.dumps({"token": token}))
        assert json.loads(ws1.receive_text()) == {"message": "authenticated"}

        with client.websocket_connect("/ws") as ws2:
            ws2.send_text(json.dumps({"token": token}))
            assert json.loads(ws2.receive_text()) == {"message": "authenticated"}
            try:
                ws1.receive_text()
                assert False, "expected old socket to close"
            except WebSocketDisconnect as exc:
                assert exc.code == 4002


def test_ws_sender_from_jwt_and_rejects_invalid_messages(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _add_contact(client, tok_a, "+2222222222")

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        ws_a.send_text(json.dumps({"token": tok_a}))
        ws_b.send_text(json.dumps({"token": tok_b}))
        assert json.loads(ws_a.receive_text())["message"] == "authenticated"
        assert json.loads(ws_b.receive_text())["message"] == "authenticated"

        ws_a.send_text(json.dumps({"to": "bad", "message": "hi"}))
        assert "error" in json.loads(ws_a.receive_text())

        ws_a.send_text(json.dumps({"to": "+2222222222", "from": "+9999999999", "message": "hello"}))
        delivered = json.loads(ws_b.receive_text())
        assert delivered["from"] == "+1111111111"
        assert delivered["message"] == "hello"

        ws_a.send_text(json.dumps({"to": "+3333333333", "message": "nobody"}))
        assert json.loads(ws_a.receive_text())["error"] == "not_permitted"


def test_offline_queue_drain_ack_and_receipts(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _add_contact(client, tok_a, "+2222222222")

    with client.websocket_connect("/ws") as ws_a:
        ws_a.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws_a.receive_text())["message"] == "authenticated"
        ws_a.send_text(json.dumps({"to": "+2222222222", "id": "m1", "message": "queued-msg"}))
        # Synchronize with server loop before TestClient tears down the socket.
        ws_a.send_text("{}")
        assert "error" in json.loads(ws_a.receive_text())

    assert mq.queue_depth() == 1
    assert mq.ack("+1111111111", "+1111111111", "m1") is False

    with client.websocket_connect("/ws") as ws_b:
        ws_b.send_text(json.dumps({"token": tok_b}))
        assert json.loads(ws_b.receive_text())["message"] == "authenticated"
        msg = json.loads(ws_b.receive_text())
        assert msg == {"from": "+1111111111", "id": "m1", "message": "queued-msg"}

    assert mq.queue_depth() == 0

    mq.add_receipt("+1111111111", "+2222222222", "m1", '{"status":"delivered"}')
    assert mq.receipts_for("+1111111111") == ["m1"]
    assert mq.delete_receipt("+1111111111", "m1") is True
    assert mq.receipts_for("+1111111111") == []
