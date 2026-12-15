"""
Lightweight thread-safe in-memory TTL cache for Neon Postgres read queries.

Eliminates redundant remote round-trips (200-400ms each to AWS Singapore Neon)
while guaranteeing instant write-through invalidation on every DB mutation.
"""
import copy
import threading
import time
from typing import Any, Optional

_LOCK = threading.Lock()
_STORE: dict[str, tuple[float, Any]] = {}


def cache_get(key: str) -> Optional[Any]:
    now = time.monotonic()
    with _LOCK:
        entry = _STORE.get(key)
        if not entry:
            return None
        expires_at, val = entry
        if now >= expires_at:
            _STORE.pop(key, None)
            return None
        return copy.deepcopy(val)


def cache_set(key: str, value: Any, ttl: float = 30.0) -> Any:
    with _LOCK:
        _STORE[key] = (time.monotonic() + ttl, copy.deepcopy(value))
    return value


def cache_invalidate(*prefixes: str) -> None:
    """Invalidates all keys matching any prefix, or clears the entire cache if none given."""
    with _LOCK:
        if not prefixes:
            _STORE.clear()
            return
        to_del = [k for k in _STORE if any(k.startswith(p) for p in prefixes)]
        for k in to_del:
            _STORE.pop(k, None)
