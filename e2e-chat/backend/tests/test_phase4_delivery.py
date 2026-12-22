import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from starlette.websockets import WebSocketDisconnect

import app.database as database
import app.metrics as metrics
import app.websocket.chat_socket as chat_socket
from app.models.message import QueuedMessage, Receipt
from app.services import message_queue as mq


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


def _recv_non_presence(ws) -> dict:
    while True:
        data = json.loads(ws.receive_text())
        if data.get("type") != "presence":
            return data


def _ws_auth(ws, token: str, *, drain_presence: bool = True) -> None:
    ws.send_text(json.dumps({"token": token}))
    assert json.loads(ws.receive_text()) == {"message": "authenticated"}


def test_duplicate_msg_id_idempotent_and_queue_cap(client, monkeypatch):
    monkeypatch.setattr(mq, "MAX_QUEUE_PER_RECIPIENT", 2)
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    with client.websocket_connect("/ws") as ws_a:
        _ws_auth(ws_a, tok_a)
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "dup-1", "to": "+2222222222", "ciphertext": "c1"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "dup-1"}

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "dup-1", "to": "+2222222222", "ciphertext": "c1"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "dup-1"}
        assert mq.queue_depth("+2222222222") == 1

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "dup-2", "to": "+2222222222", "ciphertext": "c2"}))
        assert json.loads(ws_a.receive_text()) == {"type": "sent", "msg_id": "dup-2"}
        assert mq.queue_depth("+2222222222") == 2

        # Duplicate retry still succeeds even when queue is at capacity.
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "dup-1", "to": "+2222222222", "ciphertext": "c1"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "dup-1"}

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "overflow", "to": "+2222222222", "ciphertext": "c3"}))
        assert json.loads(ws_a.receive_text()) == {
            "type": "error",
            "code": "recipient_queue_full",
            "msg_id": "overflow",
        }


def test_offline_queue_order_pending_count_and_ack_required(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _login(client, "+3333333333")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    assert client.get("/chat/pending-count").status_code == 401

    with client.websocket_connect("/ws") as ws_a:
        _ws_auth(ws_a, tok_a)
        for mid in ["m1", "m2", "m3"]:
            ws_a.send_text(
                json.dumps({"type": "send", "msg_id": mid, "to": "+2222222222", "ciphertext": f"body-{mid}"})
            )
            assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": mid}

    cnt = client.get("/chat/pending-count", headers={"Authorization": f"Bearer {tok_b}"})
    assert cnt.status_code == 200
    assert cnt.json() == 3

    with client.websocket_connect("/ws") as ws_b:
        _ws_auth(ws_b, tok_b, drain_presence=False)
        received = [_recv_non_presence(ws_b) for _ in range(3)]
        assert [m["msg_id"] for m in received] == ["m1", "m2", "m3"]
        assert [m["ciphertext"] for m in received] == ["body-m1", "body-m2", "body-m3"]

        # Messages remain queued until the recipient explicitly acks them.
        assert mq.queue_depth("+2222222222") == 3
        assert mq.ack("+3333333333", "+1111111111", "m1") is False
        assert mq.queue_depth("+2222222222") == 3

        for mid in ["m1", "m2", "m3"]:
            ws_b.send_text(json.dumps({"type": "ack", "msg_id": mid, "from": "+1111111111"}))
        ws_b.send_text("{}")
        assert _recv_non_presence(ws_b)["code"] == "invalid_message"

    assert mq.queue_depth("+2222222222") == 0


def test_receipt_delivered_live_and_when_sender_offline(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    with client.websocket_connect("/ws") as ws_a:
        _ws_auth(ws_a, tok_a)
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "m-off", "to": "+2222222222", "ciphertext": "hey"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "m-off"}

    with client.websocket_connect("/ws") as ws_b:
        _ws_auth(ws_b, tok_b, drain_presence=False)
        msg = _recv_non_presence(ws_b)
        assert msg["msg_id"] == "m-off"
        ws_b.send_text(json.dumps({"type": "ack", "msg_id": "m-off", "from": "+1111111111"}))
        ws_b.send_text("{}")
        assert _recv_non_presence(ws_b)["code"] == "invalid_message"

    assert len(mq.receipts_batch("+1111111111")) == 1

    with client.websocket_connect("/ws") as ws_a:
        _ws_auth(ws_a, tok_a, drain_presence=False)
        receipt = _recv_non_presence(ws_a)
        assert receipt == {"type": "delivered", "msg_id": "m-off", "to": "+2222222222"}

    assert mq.receipts_batch("+1111111111") == []

    # Verify live receipt delivery when both peers remain connected.
    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        _ws_auth(ws_a, tok_a)
        _ws_auth(ws_b, tok_b)
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "m-live", "to": "+2222222222", "ciphertext": "live"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "m-live"}
        assert _recv_non_presence(ws_b)["msg_id"] == "m-live"
        ws_b.send_text(json.dumps({"type": "ack", "msg_id": "m-live", "from": "+1111111111"}))
        assert _recv_non_presence(ws_a) == {"type": "delivered", "msg_id": "m-live", "to": "+2222222222"}


def test_ttl_purge_deletes_only_expired_rows(client):
    _login(client, "+1111111111")
    _login(client, "+2222222222")

    now = datetime.now(timezone.utc)
    past = now - timedelta(days=1)
    future = now + timedelta(days=29)

    db = database.SessionLocal()
    try:
        db.add_all([
            QueuedMessage(
                msg_id="exp-1",
                sender_phone="+1111111111",
                recipient_phone="+2222222222",
                ciphertext="old1",
                created_at=past,
                expires_at=past,
            ),
            QueuedMessage(
                msg_id="exp-2",
                sender_phone="+1111111111",
                recipient_phone="+2222222222",
                ciphertext="old2",
                created_at=past,
                expires_at=past,
            ),
            QueuedMessage(
                msg_id="fresh-1",
                sender_phone="+1111111111",
                recipient_phone="+2222222222",
                ciphertext="new",
                created_at=now,
                expires_at=future,
            ),
            Receipt(
                msg_id="rexp-1",
                sender_phone="+1111111111",
                recipient_phone="+2222222222",
                status="delivered",
                created_at=past,
                expires_at=past,
            ),
            Receipt(
                msg_id="rfresh-1",
                sender_phone="+1111111111",
                recipient_phone="+2222222222",
                status="delivered",
                created_at=now,
                expires_at=future,
            ),
        ])
        db.commit()
    finally:
        db.close()

    deleted_m, deleted_r = mq.purge_expired(batch_size=1)
    assert deleted_m == 2
    assert deleted_r == 1
    assert [row.msg_id for row in mq.pending_batch("+2222222222")] == ["fresh-1"]
    assert [row.msg_id for row in mq.receipts_batch("+1111111111")] == ["rfresh-1"]


def test_non_contact_rejected_and_not_enqueued(client):
    tok_a, _ = _login(client, "+1111111111")
    _login(client, "+2222222222")

    with client.websocket_connect("/ws") as ws_a:
        _ws_auth(ws_a, tok_a, drain_presence=False)
        ws_a.send_text(json.dumps({"type": "send", "msg_id": "nc-1", "to": "+2222222222", "ciphertext": "nope"}))
        assert json.loads(ws_a.receive_text()) == {"type": "error", "code": "not_permitted", "msg_id": "nc-1"}

    assert mq.queue_depth() == 0


def test_push_failure_keeps_row_and_increments_metric(client):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    with client.websocket_connect("/ws") as ws_a, client.websocket_connect("/ws") as ws_b:
        _ws_auth(ws_a, tok_a)
        _ws_auth(ws_b, tok_b)
        assert json.loads(ws_a.receive_text())["type"] == "presence"

        server_ws = chat_socket.manager.active_connections["+2222222222"]

        async def broken_send(_text: str) -> None:
            raise RuntimeError("simulated dead socket")

        server_ws.send_text = broken_send  # type: ignore[method-assign]

        ws_a.send_text(json.dumps({"type": "send", "msg_id": "m-fail", "to": "+2222222222", "ciphertext": "keep-me"}))
        assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "m-fail"}

        assert "+2222222222" not in chat_socket.manager.active_connections
        assert metrics.snapshot()["push_failures"] == 1
        assert mq.queue_depth("+2222222222") == 1

    with client.websocket_connect("/ws") as ws_b2:
        _ws_auth(ws_b2, tok_b, drain_presence=False)
        recovered = json.loads(ws_b2.receive_text())
        assert recovered["msg_id"] == "m-fail"
        assert recovered["ciphertext"] == "keep-me"


def test_health_unhealthy_when_purge_stopped_and_logs_omit_ciphertext(client, caplog):
    tok_a, _ = _login(client, "+1111111111")
    tok_b, _ = _login(client, "+2222222222")
    _make_mutual(client, tok_a, "+1111111111", tok_b, "+2222222222")

    secret_body = "CIPHERTEXT_SECRET_MARKER_98765"
    with caplog.at_level(logging.INFO, logger="chat"):
        with client.websocket_connect("/ws") as ws_a:
            _ws_auth(ws_a, tok_a)
            ws_a.send_text(
                json.dumps({"type": "send", "msg_id": "log-1", "to": "+2222222222", "ciphertext": secret_body})
            )
            assert _recv_non_presence(ws_a) == {"type": "sent", "msg_id": "log-1"}

    joined = "\n".join(rec.getMessage() + str(rec.__dict__) for rec in caplog.records)
    assert secret_body not in joined
    assert "+1111111111" not in joined
    assert "+2222222222" not in joined

    m = client.get("/metrics").json()
    assert set(m.keys()) >= {"messages_accepted", "messages_delivered", "purge_rows", "push_failures", "queue_depth"}
    assert m["messages_accepted"] >= 1

    class _DoneTask:
        def done(self) -> bool:
            return True

    orig_task = client.app.state.purge_task
    client.app.state.purge_task = _DoneTask()
    try:
        resp = client.get("/health")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "purge_task_stopped"
    finally:
        client.app.state.purge_task = orig_task
