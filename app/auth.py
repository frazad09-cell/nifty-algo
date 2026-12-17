"""Owner login: PBKDF2 password hash from the environment, server-side sessions, CSRF tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta

from .clock import Clock, from_iso, to_iso
from .db import Database

COOKIE = "na_session"
ITERATIONS = 390_000


def hash_password(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(
        iterations, base64.b64encode(salt).decode(), base64.b64encode(dk).decode()
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), base64.b64decode(salt_b64), int(iterations)
        )
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except (ValueError, TypeError):
        return False


class SessionStore:
    def __init__(self, db: Database, clock: Clock, hours: int) -> None:
        self.db = db
        self.clock = clock
        self.hours = hours

    def create(self) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = self.clock.now()
        self.db.execute(
            "INSERT INTO sessions(token, csrf, created_at, expires_at) VALUES (?,?,?,?)",
            (token, csrf, to_iso(now), to_iso(now + timedelta(hours=self.hours))),
        )
        self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (to_iso(now),))
        return token, csrf

    def get(self, token: str | None) -> dict | None:
        if not token:
            return None
        row = self.db.one("SELECT * FROM sessions WHERE token=?", (token,))
        if row is None or from_iso(row["expires_at"]) < self.clock.now():
            return None
        return row

    def delete(self, token: str | None) -> None:
        if token:
            self.db.execute("DELETE FROM sessions WHERE token=?", (token,))


class LoginThrottle:
    """At most 5 failed logins per client IP in 5 minutes."""

    def __init__(self, limit: int = 5, window: float = 300) -> None:
        self.limit = limit
        self.window = window
        self.failures: dict[str, deque] = defaultdict(deque)

    def blocked(self, ip: str) -> bool:
        q = self.failures[ip]
        now = time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        return len(q) >= self.limit

    def fail(self, ip: str) -> None:
        self.failures[ip].append(time.monotonic())

    def reset(self, ip: str) -> None:
        self.failures.pop(ip, None)
