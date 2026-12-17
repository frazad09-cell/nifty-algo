"""SQLite storage in WAL mode. One process owns the database; every state change is a single
statement or a short transaction guarded by the expected current status, so a restart or two
events arriving together cannot reset a trail or close a position twice."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    indicator TEXT NOT NULL,
    side TEXT,
    received_at TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    last_duplicate_at TEXT,
    raw_payload TEXT NOT NULL,
    signal_time_raw TEXT,
    scan_name TEXT,
    alert_name TEXT,
    stocks TEXT,
    trigger_prices TEXT,
    status TEXT NOT NULL,          -- QUEUED | PROCESSING | DONE | REJECTED
    outcome TEXT,                  -- e.g. POSITION_CREATED, SKIPPED_ACTIVE_POSITION, BLOCKED_KILL_SWITCH
    error TEXT,
    position_id INTEGER,
    processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(status, id);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id),
    mode TEXT NOT NULL,                 -- paper | live
    source TEXT NOT NULL,
    indicator TEXT NOT NULL,
    exchange TEXT NOT NULL,
    tradingsymbol TEXT NOT NULL,
    instrument_token INTEGER NOT NULL,
    expiry TEXT NOT NULL,
    strike TEXT NOT NULL,
    option_type TEXT NOT NULL,
    lot_size INTEGER NOT NULL,
    tick_size TEXT NOT NULL,
    lots INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    spot_at_signal TEXT,
    status TEXT NOT NULL,               -- PENDING | OPEN | EXITING | CLOSED | FAILED
    entry_price TEXT,
    entry_time TEXT,
    ltp TEXT,
    ltp_time TEXT,
    peak_pnl TEXT NOT NULL DEFAULT '0',
    stop_price TEXT,
    stop_floor TEXT,
    display_target TEXT,
    exit_price TEXT,
    exit_time TEXT,
    exit_reason TEXT,
    realized_pnl TEXT,
    entry_order_id TEXT,
    sl_order_id TEXT,
    sl_order_stop TEXT,
    exit_order_id TEXT,
    needs_attention TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0
);
-- At most one pending/open position per strategy (indicator) and contract. Strategies are
-- independent paper books; live mode additionally allows only one position per contract.
DROP INDEX IF EXISTS uq_active_contract;
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_indicator_contract ON positions(indicator, instrument_token)
    WHERE status IN ('PENDING', 'OPEN', 'EXITING');
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);

CREATE TABLE IF NOT EXISTS position_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_position_log ON position_log(position_id, id);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        if path != ":memory:":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    # -- generic helpers -------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, tuple(params))

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        with self._lock:
            row = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def transaction(self):
        return _Tx(self)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -- settings --------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


class _Tx:
    def __init__(self, db: Database) -> None:
        self.db = db

    def __enter__(self) -> sqlite3.Connection:
        self.db._lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.db.conn.execute("COMMIT")
            else:
                self.db.conn.execute("ROLLBACK")
        finally:
            self.db._lock.release()
