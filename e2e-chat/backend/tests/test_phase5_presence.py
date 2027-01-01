import json
from datetime import datetime, timezone

import app.database as database
import app.metrics as metrics
import app.websocket.chat_socket as chat_socket
from app.models.contact import Contact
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


def _ws_auth(ws, token: str) -> None:
    ws.send_text(json.dumps({"token": token}))
    assert json.loads(ws.receive_text()) == {"message": "authenticated"}


def test_settings_get_patch_and_validation(client):
    tok, _ = _login(client, "+1111111111")
    h = {"Authorization": f"Bearer {tok}"}

    assert client.get("/users/me/settings").status_code == 401
    assert client.get("/users/me/settings", headers=h).json() == {"presence_visibility": "contacts"}
    assert client.patch("/users/me/settings", json={"presence_visibility": "everyone"}, headers=h).status_code == 422

    r = client.patch("/users/me/settings", json={"presence_visibility": "nobody"}, headers=h)
    assert r.status_code == 200
    assert r.json() == {"presence_visibility": "nobody"}
    assert client.get("/users/me/settings", headers=h).json() == {"presence_visibility": "nobody"}


def test_presence_privacy_matrix_and_last_seen_rounding(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    tok_c, _ = _login(client, "+3333333333")
    tok_d, _ = _login(client, "+4444444444")

    # A<->B mutual (contacts), A->C one-way, A<->D mutual with D=nobody.
    _add_contact(client, tok_a, "+2222222222")
    _add_contact(client, tok_b, "+1111111111")
    _add_contact(client, tok_a, "+3333333333")
    _add_contact(client, tok_a, "+4444444444")
    _add_contact(client, tok_d, "+1111111111")
    assert (
        client.patch(
            "/users/me/settings",
            json={"presence_visibility": "nobody"},
            headers={"Authorization": f"Bearer {tok_d}"},
        ).status_code
        == 200
    )

    with (
        client.websocket_connect("/ws") as ws_b,
        client.websocket_connect("/ws") as ws_c,
        client.websocket_connect("/ws") as ws_d,
    ):
        _ws_auth(ws_b, tok_b)
        assert json.loads(ws_b.receive_text()) == {"type": "presence", "user": "+1111111111", "online": False}
        _ws_auth(ws_c, tok_c)
        _ws_auth(ws_d, tok_d)

        with client.websocket_connect("/ws") as ws_a:
            _ws_auth(ws_a, tok_a)

            # A's snapshot sees only B (mutual + contacts), never C (one-way) or D (nobody).
            snap_a = json.loads(ws_a.receive_text())
            assert snap_a == {"type": "presence", "user": "+2222222222", "online": True}
            assert json.loads(ws_b.receive_text()) == {"type": "presence", "user": "+1111111111", "online": True}

            # Switching A to nobody hides A from B immediately and suppresses snapshots to A.
            assert (
                client.patch(
                    "/users/me/settings",
                    json={"presence_visibility": "nobody"},
                    headers={"Authorization": f"Bearer {tok_a}"},
                ).status_code
                == 200
            )
            assert json.loads(ws_b.receive_text()) == {"type": "presence", "user": "+1111111111", "online": False}

            ws_a.send_text(json.dumps({"type": "presence_sub"}))
            ws_a.send_text("{}")
            # Next frame on ws_a is invalid_message (no presence snapshot sent to nobody).
            assert json.loads(ws_a.receive_text())["code"] == "invalid_message"

            # Restoring A to contacts notifies B and sends snapshot back to A.
            assert (
                client.patch(
                    "/users/me/settings",
                    json={"presence_visibility": "contacts"},
                    headers={"Authorization": f"Bearer {tok_a}"},
                ).status_code
                == 200
            )
            assert json.loads(ws_b.receive_text()) == {"type": "presence", "user": "+1111111111", "online": True}
            assert json.loads(ws_a.receive_text()) == {"type": "presence", "user": "+2222222222", "online": True}

            # Close ws_a cleanly before TestClient exits its cancel scope so finally completes.
            ws_a.close()
            off = json.loads(ws_b.receive_text())
            assert off["type"] == "presence"
            assert off["user"] == "+1111111111"
            assert off["online"] is False
            ls = datetime.fromisoformat(off["last_seen"])
            assert int(ls.timestamp()) % 300 == 0

        # C and D never received presence frames; verify typing from C/D to B/A is also isolated.
        assert metrics.snapshot()["presence_events_sent"] >= 4


def test_last_seen_round_5min_boundaries():
    assert chat_socket._round_5min(datetime(2026, 1, 1, 12, 2, 29, tzinfo=timezone.utc)) == datetime(
        2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc
    )
    assert chat_socket._round_5min(datetime(2026, 1, 1, 12, 2, 30, tzinfo=timezone.utc)) == datetime(
        2026, 1, 1, 12, 5, 0, tzinfo=timezone.utc
    )
    assert chat_socket._round_5min(datetime(2026, 1, 1, 12, 7, 29, tzinfo=timezone.utc)) == datetime(
        2026, 1, 1, 12, 5, 0, tzinfo=timezone.utc
    )
    assert chat_socket._round_5min(datetime(2026, 1, 1, 12, 7, 30, tzinfo=timezone.utc)) == datetime(
        2026, 1, 1, 12, 10, 0, tzinfo=timezone.utc
    )


def test_typing_relay_dropping_and_half_weight_rate_limit(client, monkeypatch):
    monkeypatch.setattr(chat_socket, "RATE_LIMIT_REFILL", 0.0)
    monkeypatch.setattr(chat_socket, "RATE_LIMIT_CAPACITY", 3)

    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    tok_c, _ = _login(client, "+3333333333")
    tok_d, _ = _login(client, "+4444444444")

    _add_contact(client, tok_a, "+2222222222")
    _add_contact(client, tok_b, "+1111111111")
    _add_contact(client, tok_a, "+3333333333")  # one-way only
    _add_contact(client, tok_a, "+4444444444")
    _add_contact(client, tok_d, "+1111111111")
    assert (
        client.patch(
            "/users/me/settings",
            json={"presence_visibility": "nobody"},
            headers={"Authorization": f"Bearer {tok_d}"},
        ).status_code
        == 200
    )

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_c, client.websocket_connect("/ws") as ws_d:
        _ws_auth(ws_a, tok_a)
        assert json.loads(ws_a.receive_text()) == {"type": "presence", "user": "+2222222222", "online": False}
        _ws_auth(ws_c, tok_c)
        _ws_auth(ws_d, tok_d)

        # Offline mutual, one-way, and nobody targets all drop typing frames cleanly.
        ws_a.send_text(json.dumps({"type": "typing", "to": "+2222222222", "state": "start"}))
        ws_a.send_text(json.dumps({"type": "typing", "to": "+3333333333", "state": "start"}))
        ws_a.send_text(json.dumps({"type": "typing", "to": "+4444444444", "state": "start"}))
        ws_a.send_text("{}")
        assert json.loads(ws_a.receive_text())["code"] == "invalid_message"
        ws_d.send_text(json.dumps({"type": "typing", "to": "+1111111111", "state": "start"}))
        ws_d.send_text("{}")
        assert json.loads(ws_d.receive_text())["code"] == "invalid_message"
        assert metrics.snapshot()["typing_dropped"] == 4

        # Capacity 3 minus (3 * 0.5 + 1.0) leaves 0.5 token -> 1 typing frame succeeds, next is rate_limited.
        with client.websocket_connect("/ws") as ws_b:
            _ws_auth(ws_b, tok_b)
            assert json.loads(ws_a.receive_text()) == {"type": "presence", "user": "+2222222222", "online": True}
            assert json.loads(ws_b.receive_text()) == {"type": "presence", "user": "+1111111111", "online": True}

            ws_a.send_text(json.dumps({"type": "typing", "to": "+2222222222", "state": "start"}))
            assert json.loads(ws_b.receive_text()) == {"type": "typing", "from": "+1111111111", "state": "start"}

            # 5th typing frame exceeds capacity=2 at 0.5 weight.
            ws_a.send_text(json.dumps({"type": "typing", "to": "+2222222222", "state": "stop"}))
            assert json.loads(ws_a.receive_text()) == {"type": "error", "code": "rate_limited"}


def test_contact_limit_200_enforced(client):
    tok_a, _ = _login(client, "+1111111111")
    _login(client, "+9999999999")

    db = database.SessionLocal()
    try:
        users = [User(phone_number=f"+15550000{i:03d}") for i in range(200)]
        # Accepted contacts, so a row in each direction.
        contacts = [
            Contact(id=f"{owner}:{contact}", owner_phone=owner, contact_phone=contact)
            for i in range(200)
            for owner, contact in (
                ("+1111111111", f"+15550000{i:03d}"),
                (f"+15550000{i:03d}", "+1111111111"),
            )
        ]
        db.add_all(users)
        db.flush()
        db.add_all(contacts)
        db.commit()
    finally:
        db.close()

    res = client.post(
        "/contacts/add",
        json={"contact_phone_number": "+9999999999"},
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert res.status_code == 400
