"""Regression tests for the security review of everything outside /auth."""

import asyncio
import hashlib
import json
import time
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.database as database
import app.main as main_mod
import app.rate_limit as rate_limit
import app.websocket.chat_socket as chat_socket
import app.websocket.connection_manager as cm
from app.logging_config import phone_hash
from app.models.message import QueuedMessage
from app.models.user import User
from app.services import message_queue as mq
from app.services.jwt_handler import _create_token, create_access_token
from app.websocket.connection_manager import ConnectionManager

A, B, C = "+1111111111", "+2222222222", "+3333333333"


def _seed_users(*phones: str) -> None:
    db = database.SessionLocal()
    try:
        db.add_all([User(phone_number=p) for p in phones])
        db.commit()
    finally:
        db.close()


def _headers(phone: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(phone)}"}


def _make_mutual(client, a: str, b: str) -> None:
    for me, other in ((a, b), (b, a)):
        r = client.post("/contacts/add", json={"contact_phone_number": other}, headers=_headers(me))
        assert r.status_code == 202


def _short_token(phone: str, seconds: float) -> str:
    return _create_token(phone, timedelta(seconds=seconds), "access")[0]


def _recv_until_close(ws) -> int:
    for _ in range(200):
        try:
            ws.receive_text()
        except WebSocketDisconnect as exc:
            return exc.code
    raise AssertionError("socket was never closed")


# ---------- WebSocket session lifetime ----------


def test_idle_socket_closes_4001_when_token_expires(client):
    _seed_users(A)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"token": _short_token(A, 2)}))
        assert json.loads(ws.receive_text()) == {"message": "authenticated"}
        assert _recv_until_close(ws) == 4001


def test_busy_socket_closes_4001_when_token_expires(client):
    _seed_users(A)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"token": _short_token(A, 2)}))
        assert json.loads(ws.receive_text()) == {"message": "authenticated"}
        code = None
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            ws.send_text("{}")
            try:
                ws.receive_text()
            except WebSocketDisconnect as exc:
                code = exc.code
                break
            time.sleep(0.6)
        assert code == 4001


# ---------- Connection registry ----------


class _FakeSocket:
    def __init__(self, close_delay: float = 0.0, hang_send: bool = False) -> None:
        self.closed: int | None = None
        self.close_delay = close_delay
        self.hang_send = hang_send

    async def close(self, code: int = 1000) -> None:
        await asyncio.sleep(self.close_delay)
        self.closed = code

    async def send_text(self, _message: str) -> None:
        if self.hang_send:
            await asyncio.sleep(3600)


def test_concurrent_logins_never_orphan_a_live_socket():
    async def scenario():
        manager = ConnectionManager()
        sockets = [_FakeSocket(close_delay=0.01) for _ in range(4)]
        await manager.register(A, sockets[0])
        await asyncio.gather(*(manager.register(A, s) for s in sockets[1:]))
        live = [s for s in sockets if s.closed is None]
        assert live == [manager.active_connections[A]]

    asyncio.run(scenario())


def test_replaced_socket_cannot_keep_sending(client, monkeypatch):
    """Even when closing the old socket fails, its frames are no longer processed."""
    _seed_users(A, B)
    _make_mutual(client, A, B)
    with client.websocket_connect("/ws") as old:
        old.send_text(json.dumps({"token": create_access_token(A)}))
        assert json.loads(old.receive_text()) == {"message": "authenticated"}
        assert json.loads(old.receive_text())["type"] == "presence"

        chat_socket.manager.active_connections[A] = _FakeSocket()  # replaced; close never arrived
        old.send_text(json.dumps({"type": "send", "msg_id": "stale", "to": B, "ciphertext": "x"}))
        assert _recv_until_close(old) == 4002
        chat_socket.manager.active_connections.pop(A, None)
    assert mq.queue_depth(B) == 0


def test_stalled_recipient_does_not_block_sender(monkeypatch):
    monkeypatch.setattr(cm, "SEND_TIMEOUT_SEC", 0.05, raising=False)

    async def scenario():
        manager = ConnectionManager()
        await manager.register(A, _FakeSocket(hang_send=True))
        assert await asyncio.wait_for(manager.send_to_user(A, "hi"), timeout=2) is False
        assert not manager.is_online(A)

    asyncio.run(scenario())


# ---------- Logging & limiter ----------


def test_phone_hash_is_keyed():
    assert phone_hash(A) == phone_hash(A) != phone_hash(B)
    assert phone_hash(A) != hashlib.sha256(A.encode()).hexdigest()[:12]


def test_sliding_window_limiter_evicts_stale_keys(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = rate_limit.SlidingWindowLimiter(limit=2, window_seconds=60)
    for i in range(500):
        assert limiter.allow(f"ip-{i}")
    now[0] += 50
    assert limiter.allow("active") and limiter.allow("active")
    now[0] += 11
    # The active key keeps its history through the sweep that drops the stale ones.
    assert limiter.allow("active") is False
    assert set(limiter._hits) == {"active"}


# ---------- Queued messages after contact removal ----------


def _queued_ids() -> set[str]:
    db = database.SessionLocal()
    try:
        return {row[0] for row in db.query(QueuedMessage.msg_id).all()}
    finally:
        db.close()


@pytest.mark.parametrize("action", ["remove", "decline"])
def test_ending_contact_drops_only_that_pairs_queue(client, action):
    _seed_users(A, B, C)
    for sender, recipient in ((A, B), (B, A), (C, B), (A, C)):
        mq.enqueue(sender, recipient, f"{sender[1]}{recipient[1]}", "ct")
    _make_mutual(client, A, B)

    if action == "remove":
        r = client.delete(f"/contacts/{A}", headers=_headers(B))
    else:
        r = client.post(f"/contacts/requests/{A}/decline", headers=_headers(B))
    assert r.status_code == 200
    assert _queued_ids() == {"32", "13"}


def test_one_contact_cannot_fill_another_users_inbox(client, monkeypatch):
    monkeypatch.setattr(mq, "MAX_QUEUE_PER_SENDER", 2, raising=False)
    _seed_users(A, B, C)
    mq.enqueue(A, B, "a1", "ct")
    mq.enqueue(A, B, "a2", "ct")
    with pytest.raises(mq.QueueError) as exc:
        mq.enqueue(A, B, "a3", "ct")
    assert exc.value.code == "recipient_queue_full"
    assert mq.enqueue(A, B, "a2", "ct")[0] is False  # retries stay idempotent at the cap
    assert mq.enqueue(C, B, "c1", "ct")[0] is True


# ---------- HTTP surface ----------


def test_security_headers(client, monkeypatch):
    r = client.get("/health")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert "strict-transport-security" not in r.headers

    docs = client.get("/docs")
    assert docs.status_code == 200
    # Swagger UI loads CDN assets, which the API policy would block.
    assert "content-security-policy" not in docs.headers

    monkeypatch.setattr("app.main.settings.env", "prod")
    assert client.get("/health").headers["strict-transport-security"].startswith("max-age=")


def test_api_docs_not_served_outside_dev(client):
    paths = ("/docs", "/redoc", "/openapi.json")
    assert [client.get(p).status_code for p in paths] == [200, 200, 200]
    prod = TestClient(FastAPI(**main_mod.api_docs_urls("prod")))
    assert [prod.get(p).status_code for p in paths] == [404, 404, 404]


def test_phone_path_params_accept_longest_e164(client):
    _seed_users(A)
    longest = "+123456789012345"  # 15 digits, the E.164 maximum
    h = _headers(A)
    assert client.get(f"/users/{longest}/key", headers=h).status_code == 404
    assert client.post(f"/contacts/requests/{longest}/accept", headers=h).status_code == 404
    assert client.post(f"/contacts/requests/{longest}/decline", headers=h).status_code == 200
    assert client.delete(f"/contacts/{longest}", headers=h).status_code == 200
    assert client.get(f"/users/{longest}6/key", headers=h).status_code == 422
