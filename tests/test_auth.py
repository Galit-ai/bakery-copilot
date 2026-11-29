"""Session tokens (app/auth.py): a token made at login must read back on the next request."""
import base64

from app import auth


def test_session_token_round_trips_for_every_second(monkeypatch):
    # The expiry is a whole second, so 1,000 consecutive seconds give 1,000 different
    # signatures; about one raw HMAC digest in nine contains the byte '|' (ticket 25).
    start = 1_800_000_000
    for offset in range(1000):
        monkeypatch.setattr(auth.time, "time", lambda: start + offset)
        assert auth.read_token(auth.make_token(1, "Dana")) == (1, "Dana"), f"rejected at second {offset}"


def test_tampered_token_is_rejected():
    payload, sig = base64.urlsafe_b64decode(auth.make_token(1, "Dana")).rsplit(b"|", 1)

    def encode(p: bytes, s: bytes) -> str:
        return base64.urlsafe_b64encode(p + b"|" + s).decode()

    other_user = payload.replace(b"1|", b"2|", 1)  # claims user 2 under user 1's signature
    flipped = sig[:-1] + (b"0" if sig[-1:] != b"0" else b"1")
    assert auth.read_token(encode(payload, sig)) == (1, "Dana")
    assert auth.read_token(encode(other_user, sig)) is None
    assert auth.read_token(encode(payload, flipped)) is None
    assert auth.read_token("not-a-token") is None


# ---- failed-login limit (security audit F-02) -------------------------------------------------------------

def _bad(client, ip="203.0.113.7"):
    return client.post("/api/login", json={"name": "Dana", "password": "wrong"}, headers={"X-Forwarded-For": ip})


def test_sixth_wrong_password_in_a_minute_is_blocked(client):
    assert [_bad(client).status_code for _ in range(5)] == [401] * 5
    blocked = _bad(client)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_right_password_is_refused_while_blocked(client):
    for _ in range(5):
        _bad(client)
    ok = client.post("/api/login", json={"name": "Dana", "password": "test-pass"}, headers={"X-Forwarded-For": "203.0.113.7"})
    assert ok.status_code == 429


def test_another_address_is_not_affected(client):
    for _ in range(6):
        _bad(client, "203.0.113.7")
    ok = client.post("/api/login", json={"name": "Dana", "password": "test-pass"}, headers={"X-Forwarded-For": "198.51.100.9"})
    assert ok.status_code == 200


def test_spoofed_first_forwarded_entry_does_not_dodge_the_limit(client):
    # The proxy appends the real address last; the caller can only write what comes before it.
    codes = [client.post("/api/login", json={"name": "Dana", "password": "wrong"},
                         headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"}).status_code for i in range(6)]
    assert codes == [401] * 5 + [429]


def test_block_lifts_after_the_minute(client):
    from app import limits

    now = [1000.0]
    limits.login_limiter.clock = lambda: now[0]
    try:
        for _ in range(5):
            _bad(client)
        assert _bad(client).status_code == 429
        now[0] += 61
        assert _bad(client).status_code == 401  # allowed to try again (and wrong again)
    finally:
        limits.login_limiter.clock = __import__("time").monotonic


def test_hourly_limit_holds_after_the_minute_window_passes(client):
    from app import limits

    now = [1000.0]
    limits.login_limiter.clock = lambda: now[0]
    try:
        for _ in range(20):          # 4 bursts of 5, spaced past the one-minute window
            for _ in range(5):
                if _bad(client).status_code == 429:
                    break
            now[0] += 61
        assert _bad(client).status_code == 429
    finally:
        limits.login_limiter.clock = __import__("time").monotonic


def test_digest_secret_check(client):
    assert client.post("/internal/digest").status_code == 401
    assert client.post("/internal/digest", headers={"X-Cron-Secret": "nope"}).status_code == 401
    assert client.post("/internal/digest", headers={"X-Cron-Secret": b"\xfc\xfc\xfc"}).status_code == 401  # non-ASCII must not crash


# ---- security log (security audit A09) ---------------------------------------------------------------------

import json  # noqa: E402
import logging  # noqa: E402


def _events(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "bakery.security"]


def test_failed_login_is_logged_without_secrets(client, caplog):
    with caplog.at_level(logging.INFO, logger="bakery.security"):
        client.post("/api/login", json={"name": "Someone Else", "password": "hunter2-guess"}, headers={"X-Forwarded-For": "203.0.113.7"})
    assert _events(caplog)[-1]["security_event"] == "login_failed"
    assert _events(caplog)[-1]["ip"] == "203.0.113.7"
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "hunter2-guess" not in text and "Someone Else" not in text


def test_block_and_unauthorized_are_logged(client, caplog):
    with caplog.at_level(logging.INFO, logger="bakery.security"):
        for _ in range(6):
            _bad(client)
        client.cookies.clear()
        assert client.get("/api/conversations").status_code == 401
    kinds = [e["security_event"] for e in _events(caplog)]
    assert kinds.count("login_failed") == 5
    assert "login_blocked" in kinds
    unauthorized = [e for e in _events(caplog) if e["security_event"] == "unauthorized"]
    assert unauthorized and unauthorized[0]["path"] == "/api/conversations"


def test_repeated_events_from_one_address_are_throttled(client, caplog):
    client.cookies.clear()
    with caplog.at_level(logging.INFO, logger="bakery.security"):
        for _ in range(5):
            client.get("/api/conversations")
    assert [e["security_event"] for e in _events(caplog)].count("unauthorized") == 1
