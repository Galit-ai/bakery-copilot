"""Security events as one JSON line each on stdout, where Railway collects logs (`railway logs --service web`).

What is written: what happened, from which address, and for signed-in callers the user number.
What is never written: passwords, cookies, message text, or the name typed at the login form
(anyone can type someone else's name, and a name is personal data we have no need to keep in logs).
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger("bakery.security")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)

# A flood must not become a flood of log lines: the same kind from the same address is written at most
# once per THROTTLE_SECONDS. Failed sign-ins are never throttled (the sign-in limiter already caps them at 5 a minute).
THROTTLE_SECONDS = 30
_NEVER_THROTTLED = {"login_failed"}
clock = time.monotonic
_last: dict[tuple[str, str], float] = {}
_lock = threading.Lock()


def event(kind: str, ip: str | None = None, user_id: int | None = None, path: str | None = None) -> None:
    key = (kind, ip or "")
    if kind not in _NEVER_THROTTLED:
        now = clock()
        with _lock:
            if len(_last) > 10_000:
                _last.clear()
            if now - _last.get(key, -THROTTLE_SECONDS) < THROTTLE_SECONDS:
                return
            _last[key] = now
    record = {"security_event": kind, "ip": ip, "user_id": user_id, "path": path,
              "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    logger.warning(json.dumps({k: v for k, v in record.items() if v is not None}))


def reset() -> None:
    with _lock:
        _last.clear()
