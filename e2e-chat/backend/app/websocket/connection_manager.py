from __future__ import annotations

import abc
import asyncio
import logging

from fastapi import WebSocket

import app.metrics as metrics
from app.logging_config import phone_hash

log = logging.getLogger("chat")

# A client that stops reading must not stall whoever is messaging it.
SEND_TIMEOUT_SEC = 5.0


class MessageBroker(abc.ABC):
    """Thin interface so ConnectionManager can be swapped for Redis pub/sub."""

    @abc.abstractmethod
    async def register(self, user_id: str, websocket: WebSocket) -> None: ...

    @abc.abstractmethod
    def disconnect(self, user_id: str, websocket: WebSocket) -> bool: ...

    @abc.abstractmethod
    def is_current(self, user_id: str, websocket: WebSocket) -> bool: ...

    @abc.abstractmethod
    def is_online(self, user_id: str) -> bool: ...

    @abc.abstractmethod
    async def send_to_user(self, user_id: str, message: str) -> bool: ...


class ConnectionManager(MessageBroker):
    def __init__(self) -> None:
        self.active_connections: dict[str, WebSocket] = {}

    async def register(self, user_id: str, websocket: WebSocket) -> None:
        # Swap before awaiting: a concurrent login must see this socket so it can close it.
        old = self.active_connections.get(user_id)
        self.active_connections[user_id] = websocket
        if old is not None and old is not websocket:
            try:
                await asyncio.wait_for(old.close(code=4002), timeout=SEND_TIMEOUT_SEC)
            except Exception:
                pass

    def disconnect(self, user_id: str, websocket: WebSocket) -> bool:
        # Only remove OUR socket — a newer login may already have replaced it.
        if self.active_connections.get(user_id) is websocket:
            del self.active_connections[user_id]
            return True
        return False

    def is_current(self, user_id: str, websocket: WebSocket) -> bool:
        return self.active_connections.get(user_id) is websocket

    def is_online(self, user_id: str) -> bool:
        return user_id in self.active_connections

    async def send_to_user(self, user_id: str, message: str) -> bool:
        ws = self.active_connections.get(user_id)
        if ws is None:
            return False
        try:
            await asyncio.wait_for(ws.send_text(message), timeout=SEND_TIMEOUT_SEC)
            return True
        except Exception:
            metrics.inc("push_failures")
            log.warning("ws_push_failed", extra={"event": "ws_push_failed", "user": phone_hash(user_id)})
            self.disconnect(user_id, ws)
            return False
