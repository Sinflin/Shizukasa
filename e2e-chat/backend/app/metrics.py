from threading import Lock

_lock = Lock()
_counters: dict[str, int] = {
    "auth_failures": 0,
    "ws_connections": 0,
    "ws_rate_limited": 0,
    "messages_rejected": 0,
}


def inc(name: str, amount: int = 1) -> None:
    with _lock:
        _counters[name] = _counters.get(name, 0) + amount


def snapshot() -> dict[str, int]:
    with _lock:
        return dict(_counters)


def reset() -> None:
    with _lock:
        for k in _counters:
            _counters[k] = 0
