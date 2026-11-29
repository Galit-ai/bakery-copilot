"""The limits from architecture.md: failed logins per address, per user per hour,
per day in money, and the file size at the door. (The per-minute limit towards Anthropic is
handled by the SDK's retries plus the backoff in agent.py.)
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import securitylog
from .config import settings
from .db import Message, Run, utcnow


def local_day_start_utc(now_utc: datetime | None = None) -> datetime:
    """Midnight today in the business timezone, expressed in naive UTC (how we store)."""
    tz = ZoneInfo(settings.timezone)
    now_utc = now_utc or utcnow()
    local_now = now_utc.replace(tzinfo=timezone.utc).astimezone(tz)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def messages_last_hour(db: Session, user_id: int) -> int:
    since = utcnow() - timedelta(hours=1)
    return int(db.scalar(select(func.count()).select_from(Message)
                         .where(Message.user_id == user_id, Message.role == "user", Message.created_at >= since)) or 0)


def spend_today_usd(db: Session) -> float:
    return float(db.scalar(select(func.coalesce(func.sum(Run.cost_usd), 0.0)).where(Run.created_at >= local_day_start_utc())) or 0.0)


def check_rate_limit(db: Session, user_id: int) -> None:
    used = messages_last_hour(db, user_id)
    if used >= settings.rate_limit_per_hour:
        securitylog.event("rate_limited", user_id=user_id)
        raise HTTPException(429, f"You have sent {used} messages this hour; the limit is {settings.rate_limit_per_hour}. Try again later.")


def check_daily_cap(db: Session, user_id: int | None = None) -> None:
    spent = spend_today_usd(db)
    if spent >= settings.daily_cap_usd:
        securitylog.event("budget_exhausted", user_id=user_id)
        raise HTTPException(402, f"Today's budget (${settings.daily_cap_usd:.2f}) is used up. Back tomorrow.")


def check_upload_size(data_b64: str | None) -> None:
    if not data_b64:
        return
    approx_bytes = len(data_b64) * 3 // 4
    if approx_bytes > settings.max_upload_mb * 1024 * 1024:
        securitylog.event("image_too_large")
        raise HTTPException(413, f"Image is larger than {settings.max_upload_mb} MB.")


# ---------------------------------------------------------------------------
# Failed logins: the shared team password is the only lock on the whole app, so guessing it must be slow.
# Kept in memory: one web instance (architecture.md), and a restart only clears the counters.
# ---------------------------------------------------------------------------

class FailureLimiter:
    """Blocks an address after too many failures: `windows` is [(seconds, max_failures), ...]."""

    def __init__(self, windows=((60, 5), (3600, 20)), max_keys: int = 10_000):
        self.windows = windows
        self.max_keys = max_keys
        self.clock = time.monotonic
        self._failures: dict[str, deque] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()

    def retry_after(self, key: str) -> int:
        """Seconds until `key` may try again; 0 if it is not blocked."""
        now = self.clock()
        with self._lock:
            times = self._failures.get(key)
            if not times:
                return 0
            wait = 0.0
            for seconds, maximum in self.windows:
                recent = [t for t in times if now - t < seconds]
                if len(recent) >= maximum:
                    wait = max(wait, recent[-maximum] + seconds - now)
            return int(wait) + 1 if wait > 0 else 0

    def record(self, key: str) -> None:
        now = self.clock()
        horizon = max(seconds for seconds, _ in self.windows)
        with self._lock:
            if len(self._failures) >= self.max_keys:  # a flood of addresses must not grow memory without end
                self._failures = {k: v for k, v in self._failures.items() if v and now - v[-1] < horizon}
                if len(self._failures) >= self.max_keys:
                    self._failures.clear()
            times = self._failures.setdefault(key, deque())
            times.append(now)
            while times and now - times[0] >= horizon:
                times.popleft()


login_limiter = FailureLimiter()


def client_ip(request: Request) -> str:
    """The caller's address. Behind Railway's proxy the socket address is the proxy, so use the last
    X-Forwarded-For entry (the one our own proxy appended); the first entries are written by the caller."""
    forwarded = request.headers.get("x-forwarded-for", "")
    last = forwarded.split(",")[-1].strip()
    if last:
        return last
    return request.client.host if request.client else "unknown"


def check_login_allowed(ip: str) -> None:
    wait = login_limiter.retry_after(ip)
    if wait:
        securitylog.event("login_blocked", ip=ip)
        raise HTTPException(429, f"Too many failed sign-ins. Try again in {wait} seconds.", headers={"Retry-After": str(wait)})


# ---------------------------------------------------------------------------
# Request size. check_upload_size (above) gives the friendly 413 for a photo a bit over the limit, but only after
# the whole JSON body has been read and parsed. These caps stop a huge body before that: 3x the photo limit (as
# base64 text) plus room for the message. Enforced in app/main.py (BodyLimitMiddleware and ImageIn).
# ---------------------------------------------------------------------------

def max_image_chars() -> int:
    return settings.max_upload_mb * 1024 * 1024 * 4 // 3 * 3


def max_body_bytes() -> int:
    return max_image_chars() + 64 * 1024
