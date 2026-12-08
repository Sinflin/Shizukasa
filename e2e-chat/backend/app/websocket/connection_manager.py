from __future__ import annotations

import abc
import logging
from fastapi import WebSocket

import app.metrics as metrics
from app.logging_config import phone_hash

log = logging.getLogger("chat")


class MessageBroker(abc.ABC):
    """Thin interface so ConnectionManager can be swapped for Redis pub/sub."""

    @abc.abstractmethod
    async def register(self, user_id: str, websocket: WebSocket) -> None: ...

    @abc.abstractmethod
    def disconnect(self, user_id: str, websocket: WebSocket) -> bool: ...

    @abc.abstractmethod
    def is_online(self, user_id: str) -> bool: ...

    @abc.abstractmethod
    async def send_to_user(self, user_id: str, message: str) -> bool: ...


class ConnectionManager(MessageBroker):
    def __init__(self) -> None:
        self.active_connections: dict[str, WebSocket] = {}

    async def register(self, user_id: str, websocket: WebSocket) -> None:
        if user_id in self.active_connections:
            old = self.active_connections[user_id]
            try:
                await old.close(code=4002)
            except Exception:
                pass
        self.active_connections[user_id] = websocket

    def disconnect(self, user_id: str, websocket: WebSocket) -> bool:
        # Only remove OUR socket — a newer login may already have replaced it.
        if self.active_connections.get(user_id) is websocket:
            del self.active_connections[user_id]
            return True
        return False

    def is_online(self, user_id: str) -> bool:
        return user_id in self.active_connections

    async def send_to_user(self, user_id: str, message: str) -> bool:
        ws = self.active_connections.get(user_id)
        if ws is None:
            return False
        try:
            await ws.send_text(message)
            return True
        except Exception:
            metrics.inc("push_failures")
            log.warning("ws_push_failed", extra={"event": "ws_push_failed", "user": phone_hash(user_id)})
            self.disconnect(user_id, ws)
            return False
