from __future__ import annotations

import time
from threading import Lock
from typing import Callable

_QUEUE_DEPTH_TTL = 30.0

_lock = Lock()
_counters: dict[str, int] = {
    "auth_failures": 0,
    "ws_connections": 0,
    "ws_rate_limited": 0,
    "messages_rejected": 0,
    "messages_accepted": 0,
    "messages_delivered": 0,
    "messages_undecryptable": 0,
    "purge_rows": 0,
    "push_failures": 0,
    "presence_events_sent": 0,
    "typing_dropped": 0,
}
_depth_cache: tuple[int, float] | None = None


def inc(name: str, amount: int = 1) -> None:
    with _lock:
        _counters[name] = _counters.get(name, 0) + amount


def get_queue_depth(fetcher: Callable[[], int]) -> int:
    global _depth_cache
    now = time.monotonic()
    with _lock:
        if _depth_cache is not None and (now - _depth_cache[1]) < _QUEUE_DEPTH_TTL:
            return _depth_cache[0]
    val = fetcher()
    with _lock:
        _depth_cache = (val, time.monotonic())
        return val


def snapshot(depth_fetcher: Callable[[], int] | None = None) -> dict[str, int]:
    with _lock:
        data = dict(_counters)
        cached = _depth_cache
    if depth_fetcher is not None:
        data["queue_depth"] = get_queue_depth(depth_fetcher)
    elif cached is not None:
        data["queue_depth"] = cached[0]
    else:
        data["queue_depth"] = 0
    return data


def reset() -> None:
    global _depth_cache
    with _lock:
        for k in _counters:
            _counters[k] = 0
        _depth_cache = None
