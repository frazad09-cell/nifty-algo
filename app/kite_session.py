"""Daily Kite access token handling. The API key/secret and token stay on the server."""

from __future__ import annotations

import logging
from datetime import datetime

from .clock import Clock, ist
from .db import Database

log = logging.getLogger("nifty.kite")


class KiteSession:
    def __init__(self, db: Database, clock: Clock, api_key: str | None, api_secret: str | None,
                 env_token: str | None = None, kite_factory=None) -> None:
        self.db = db
        self.clock = clock
        self.api_key = api_key
        self.api_secret = api_secret
        self.env_token = env_token
        self._factory = kite_factory
        self._kite = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def kite(self):
        if self._kite is None:
            if self._factory is not None:
                self._kite = self._factory(self.api_key)
            else:
                from kiteconnect import KiteConnect

                self._kite = KiteConnect(api_key=self.api_key, timeout=10)
            token = self.access_token()
            if token:
                self._kite.set_access_token(token)
        return self._kite

    def access_token(self) -> str | None:
        stored = self.db.get_setting("kite_access_token")
        if stored and stored.get("day") == self.today():
            return stored["token"]
        return self.env_token

    def today(self) -> str:
        return ist(self.clock.now()).date().isoformat()

    def logged_in_today(self) -> bool:
        stored = self.db.get_setting("kite_access_token")
        return bool(stored and stored.get("day") == self.today()) or bool(self.env_token)

    def login_url(self) -> str:
        return f"https://kite.zerodha.com/connect/login?v=3&api_key={self.api_key}"

    def complete_login(self, request_token: str) -> dict:
        kite = self.kite()
        data = kite.generate_session(request_token, api_secret=self.api_secret)
        token = data["access_token"]
        kite.set_access_token(token)
        self.db.set_setting(
            "kite_access_token",
            {"token": token, "day": self.today(), "user_id": data.get("user_id"),
             "at": datetime.now().isoformat()},
        )
        log.info("kite login completed for user %s", data.get("user_id"))
        return {"user_id": data.get("user_id")}

    def user_id(self) -> str | None:
        stored = self.db.get_setting("kite_access_token")
        return stored.get("user_id") if stored and stored.get("day") == self.today() else None
