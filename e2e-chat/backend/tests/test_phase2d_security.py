import json

import pytest
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

import app.database as database
import app.websocket.chat_socket as chat_socket
from app.config import Settings, _DEV_SECRET_SENTINEL
from app.models.user import User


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


def test_startup_fails_on_default_or_short_secret(monkeypatch):
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="prod", secret_key=_DEV_SECRET_SENTINEL)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="prod", secret_key="too-short")

    ok = Settings(_env_file=None, env="prod", secret_key="a" * 32)
    assert ok.secret_key == "a" * 32

    dev = Settings(_env_file=None, env="dev")
    assert dev.secret_key == _DEV_SECRET_SENTINEL


def test_stale_socket_cleanup_preserves_new_session(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    with client.websocket_connect("/ws") as ws1:
        ws1.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws1.receive_text())["message"] == "authenticated"
        assert json.loads(ws1.receive_text())["type"] == "presence"

        with client.websocket_connect("/ws") as ws2:
            ws2.send_text(json.dumps({"token": tok_a}))
            assert json.loads(ws2.receive_text())["message"] == "authenticated"
            assert json.loads(ws2.receive_text())["type"] == "presence"

            # Trigger old socket disconnect cleanup before testing delivery on ws2.
            try:
                ws1.receive_text()
            except WebSocketDisconnect as exc:
                assert exc.code == 4002

            with client.websocket_connect("/ws") as ws_b:
                ws_b.send_text(json.dumps({"token": tok_b}))
                assert json.loads(ws_b.receive_text())["message"] == "authenticated"
                assert json.loads(ws_b.receive_text())["type"] == "presence"
                assert json.loads(ws2.receive_text())["type"] == "presence"
                ws_b.send_text(
                    json.dumps({"type": "send", "msg_id": "m-alive", "to": "+1111111111", "ciphertext": "still-alive"})
                )
                assert json.loads(ws_b.receive_text()) == {"type": "sent", "msg_id": "m-alive"}
                delivered = json.loads(ws2.receive_text())
                assert delivered["from"] == "+2222222222"
                assert delivered["ciphertext"] == "still-alive"


def test_ws_handshake_timeout_closes_with_4001(client, monkeypatch):
    monkeypatch.setattr(chat_socket, "AUTH_TIMEOUT_SEC", 0.05)
    with client.websocket_connect("/ws") as ws:
        resp = json.loads(ws.receive_text())
        assert resp["error"] == "auth_timeout"
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 4001


def test_ws_origin_check_rejects_with_4003(client):
    with client.websocket_connect("/ws", headers={"origin": "https://evil.example"}) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 4003

    tok_a, _ = _login(client, "+1111111111")
    with client.websocket_connect("/ws", headers={"origin": "http://localhost:3000"}) as ws:
        ws.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws.receive_text())["message"] == "authenticated"


def test_ws_oversized_frame_closes_with_1009(client):
    tok_a, _ = _login(client, "+1111111111")
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"token": tok_a}))
        assert json.loads(ws.receive_text())["message"] == "authenticated"

        ws.send_text("x" * 8193)
        resp = json.loads(ws.receive_text())
        assert resp == {"type": "error", "code": "message_too_large"}
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1009


def _recv_non_presence(ws) -> dict:
    while True:
        data = json.loads(ws.receive_text())
        if data.get("type") != "presence":
            return data


def test_ws_rate_limit_drops_and_closes_after_5_violations(client, monkeypatch):
    monkeypatch.setattr(chat_socket, "RATE_LIMIT_REFILL", 0.0)
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        ws_a.send_text(json.dumps({"token": tok_a}))
        ws_b.send_text(json.dumps({"token": tok_b}))
        assert json.loads(ws_a.receive_text())["message"] == "authenticated"
        assert json.loads(ws_b.receive_text())["message"] == "authenticated"

        for i in range(chat_socket.RATE_LIMIT_CAPACITY):
            ws_a.send_text(
                json.dumps({"type": "send", "msg_id": f"m{i}", "to": "+2222222222", "ciphertext": f"m{i}"})
            )
            assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": f"m{i}"}
            assert _recv_non_presence(ws_b)["ciphertext"] == f"m{i}"

        for i in range(4):
            ws_a.send_text(
                json.dumps({"type": "send", "msg_id": f"ex{i}", "to": "+2222222222", "ciphertext": "excess"})
            )
            assert _recv_non_presence(ws_a) == {"type": "error", "code": "rate_limited"}

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "final", "to": "+2222222222", "ciphertext": "final"}))
        assert _recv_non_presence(ws_a) == {"type": "error", "code": "rate_limited"}
        with pytest.raises(WebSocketDisconnect) as exc:
            ws_a.receive_text()
        assert exc.value.code == 1008


def test_non_contact_send_rejected_without_enumeration(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        ws_a.send_text(json.dumps({"token": tok_a}))
        ws_b.send_text(json.dumps({"token": tok_b}))
        assert json.loads(ws_a.receive_text())["message"] == "authenticated"
        assert json.loads(ws_b.receive_text())["message"] == "authenticated"

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "nc1", "to": "+2222222222", "ciphertext": "hi-b"}))
        err_existing = json.loads(ws_a.receive_text())
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "nc2", "to": "+9999999999", "ciphertext": "hi-unknown"}))
        err_missing = json.loads(ws_a.receive_text())
        assert err_existing["code"] == "not_permitted"
        assert err_missing["code"] == "not_permitted"

        # One-way add is not enough; both sides must add each other (mutual consent).
        _add_contact(client, tok_b, "+1111111111")
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "nc-oneway", "to": "+2222222222", "ciphertext": "nope"}))
        assert json.loads(ws_a.receive_text())["code"] == "not_permitted"

        _add_contact(client, tok_a, "+2222222222")
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "nc3", "to": "+2222222222", "ciphertext": "now-ok"}))
        assert json.loads(ws_a.receive_text()) == {"type": "sent", "msg_id": "nc3"}
        assert json.loads(ws_b.receive_text())["ciphertext"] == "now-ok"


def test_otp_lockout_prior_invalidation_and_env_omission(client, monkeypatch):
    r1 = client.post("/auth/request-otp", json={"phone_number": "+1111111111"})
    otp1 = r1.json()["otp_dev_only"]
    r2 = client.post("/auth/request-otp", json={"phone_number": "+1111111111"})
    otp2 = r2.json()["otp_dev_only"]

    # Prior unused OTP is invalidated when a newer one is issued.
    assert client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": otp1}).status_code == 400

    wrong = "000000" if otp2 != "000000" else "999999"
    for _ in range(4):
        res = client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": wrong})
        assert res.status_code == 400

    # Even the valid OTP is rejected with 429 once locked out.
    locked = client.post("/auth/verify-otp", json={"phone_number": "+1111111111", "otp": otp2})
    assert locked.status_code == 429

    monkeypatch.setattr("app.routers.auth.settings.env", "prod")
    # In prod the OTP is no longer echoed and an SMS provider is required;
    # without SMS_PROVIDER configured the stub fails closed with 503.
    r_prod = client.post("/auth/request-otp", json={"phone_number": "+12223334444"})
    assert r_prod.status_code == 503
    assert "otp_dev_only" not in r_prod.json()

    # With a provider configured, the request succeeds and still omits the code.
    monkeypatch.setattr("app.routers.auth.settings.sms_provider", "stub")
    r_prod2 = client.post("/auth/request-otp", json={"phone_number": "+12223334444"})
    assert r_prod2.status_code == 200
    assert "otp_dev_only" not in r_prod2.json()


def test_otp_request_rate_limits(client):
    phone = "+15551234567"
    for _ in range(3):
        assert client.post("/auth/request-otp", json={"phone_number": phone}).status_code == 200
    r4 = client.post("/auth/request-otp", json={"phone_number": phone})
    assert r4.status_code == 429

    # Remaining IP quota (20 total per IP across all phones; 4 calls already made? Only allowed calls increment or all calls?)
    # Verify distinct phones hit the 20/hour IP ceiling.
    hit_429 = False
    for i in range(25):
        resp = client.post("/auth/request-otp", json={"phone_number": f"+166600000{i:02d}"})
        if resp.status_code == 429:
            hit_429 = True
            break
    assert hit_429


def test_refresh_rotation_reuse_revocation_and_logout(client):
    _, refresh1 = _login(client, "+1111111111")

    rot = client.post("/auth/refresh", json={"refresh_token": refresh1})
    assert rot.status_code == 200
    refresh2 = rot.json()["refresh_token"]
    assert refresh2 != refresh1

    # Reusing already-rotated refresh1 triggers family-wide revocation.
    assert client.post("/auth/refresh", json={"refresh_token": refresh1}).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": refresh2}).status_code == 401

    _, refresh3 = _login(client, "+1111111111")
    assert client.post("/auth/logout", json={"refresh_token": refresh3}).status_code == 200
    assert client.post("/auth/refresh", json={"refresh_token": refresh3}).status_code == 401

    _, refresh4 = _login(client, "+1222222222")
    db = database.SessionLocal()
    try:
        user = db.get(User, "+1222222222")
        # Delete refresh rows first due to FK, then delete user to verify user-existence check.
        from app.models.token import RefreshToken
        db.query(RefreshToken).filter(RefreshToken.phone_number == "+1222222222").delete()
        db.delete(user)
        db.commit()
    finally:
        db.close()
    assert client.post("/auth/refresh", json={"refresh_token": refresh4}).status_code == 401


def test_health_metrics_and_security_headers(client, monkeypatch):
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}
    assert h.headers.get("x-content-type-options") == "nosniff"
    assert h.headers.get("referrer-policy") == "no-referrer"

    otp_res = client.post("/auth/request-otp", json={"phone_number": "+19998887777"})
    assert otp_res.headers.get("cache-control") == "no-store"

    m = client.get("/metrics")
    assert m.status_code == 200
    assert set(m.json().keys()) >= {"auth_failures", "ws_connections", "ws_rate_limited", "messages_rejected"}

    monkeypatch.setattr("app.main.settings.env", "prod")
    assert client.get("/metrics").status_code == 404
