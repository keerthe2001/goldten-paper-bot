"""Everything the bot must remember, in one database (see bot/db.py).

Tables
  events              every trade event (entry, target, stop, rollover, gap, ...) per strategy
  equity_by_strategy  equity curve points
  kv                  current state: engine state, snapshots, saved daily highs/lows, sheet rows, heartbeat
  logs                every log line (90 days)              -> bot/dblog.py
  price_minutes       1-minute OHLC built from the live stream + exchange candles read (1 year)
                                                             -> bot/ticklog.py

Writes never stop the trading loop: if the database is unreachable the write is kept in memory,
retried on the next write, and `healthy` turns False (the bot alerts and /healthz reports it).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .db import DB, DBError

log = logging.getLogger("store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, kind TEXT, contract TEXT, side INTEGER, lots INTEGER,
    price REAL, pnl REAL, charges REAL, note TEXT, strategy TEXT
);
CREATE INDEX IF NOT EXISTS events_strategy ON events (strategy, id);
CREATE TABLE IF NOT EXISTS equity_by_strategy (
    strategy TEXT, ts TEXT, equity REAL, realized REAL, unrealized REAL, charges REAL,
    PRIMARY KEY (strategy, ts)
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT, updated REAL
);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, source TEXT, message TEXT
);
CREATE INDEX IF NOT EXISTS logs_ts ON logs (ts);
CREATE TABLE IF NOT EXISTS price_minutes (
    symbol TEXT, minute TEXT, source TEXT, open REAL, high REAL, low REAL, close REAL, n INTEGER,
    PRIMARY KEY (symbol, minute, source)
);
"""


class Store:
    def __init__(self, path: str | Path | None = None, readonly: bool = False, url: str | None = None):
        self.db = DB(url=url, sqlite_path=path)
        self.readonly = readonly
        self._pending: list = []          # writes that failed, retried later (oldest first)
        self._plock = threading.Lock()
        self.healthy = True
        self.last_error: str | None = None
        self._schema_ok = readonly
        if not readonly:
            self.ensure_schema()

    def ensure_schema(self) -> bool:
        if not self._schema_ok:
            try:
                self.db.script(SCHEMA)
                self._schema_ok = True
            except DBError as exc:
                log.error("Database schema not created yet (%s); will retry", exc)
        return self._schema_ok

    @property
    def kind(self):
        return self.db.kind

    # ------------------------------------------------------------------ resilient writes
    def _write(self, sql, params, many=False):
        if not self._schema_ok:
            self.ensure_schema()
        with self._plock:
            queue = self._pending + [(sql, params, many)]
            self._pending = []
        done = 0
        try:
            for q in queue:
                self.db.run(q[0], q[1], many=q[2])
                done += 1
            if not self.healthy:
                log.info("Database writes working again (%d delayed writes saved)", len(queue) - 1)
            self.healthy, self.last_error = True, None
        except DBError as exc:
            with self._plock:
                self._pending = queue[done:] + self._pending
                if len(self._pending) > 20000:       # memory guard: keep the newest
                    self._pending = self._pending[-20000:]
            if self.healthy:
                log.error("Database write failed (%s); keeping %d writes in memory and retrying", exc,
                          len(self._pending))
            self.healthy, self.last_error = False, str(exc)

    def flush(self):
        """Retry delayed writes (called from the heartbeat)."""
        if self._pending:
            self._write("SELECT 1", ())

    # ---- writes (bot) ----
    def add_event(self, e, strategy: str = "GOLDTEN"):
        self._write("INSERT INTO events (ts, kind, contract, side, lots, price, pnl, charges, note, strategy) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (e.ts, e.kind, e.contract, e.side, e.lots, e.price, e.pnl, e.charges, e.note, strategy))

    def set(self, key: str, value):
        self._write("INSERT INTO kv (key, value, updated) VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                    (key, json.dumps(value, default=str), time.time()))

    def add_equity(self, ts, equity, realized, unrealized, charges, strategy: str = "GOLDTEN"):
        self._write("INSERT INTO equity_by_strategy VALUES (?,?,?,?,?,?) ON CONFLICT(strategy, ts) DO UPDATE SET "
                    "equity=excluded.equity, realized=excluded.realized, unrealized=excluded.unrealized, "
                    "charges=excluded.charges", (strategy, ts, equity, realized, unrealized, charges))

    def add_logs(self, rows):
        if rows:
            self._write("INSERT INTO logs (ts, level, source, message) VALUES (?,?,?,?)", rows, many=True)

    def add_minutes(self, rows):
        """rows: (symbol, minute 'YYYY-MM-DD HH:MM', source, o, h, l, c, n)"""
        if rows:
            self._write("INSERT INTO price_minutes VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(symbol, minute, source) "
                        "DO UPDATE SET high=excluded.high, low=excluded.low, close=excluded.close, n=excluded.n",
                        rows, many=True)

    def prune(self, log_days: int, minute_days: int, today):
        import datetime as dt
        self._write("DELETE FROM logs WHERE ts < ?", ((today - dt.timedelta(days=log_days)).isoformat(),))
        self._write("DELETE FROM price_minutes WHERE minute < ?",
                    ((today - dt.timedelta(days=minute_days)).isoformat(),))

    # ---- reads (API and bot restart) ----
    def _q(self, sql, params=()):
        return self.db.run(sql, params, fetch=True)

    def get(self, key: str, default=None):
        rows = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return default if not rows else json.loads(rows[0]["value"])

    def get_with_time(self, key: str):
        rows = self._q("SELECT value, updated FROM kv WHERE key=?", (key,))
        return (None, None) if not rows else (json.loads(rows[0]["value"]), rows[0]["updated"])

    def events(self, limit=200, kinds=None, strategy=None):
        q, args, where = "SELECT * FROM events", [], []
        if kinds:
            where.append(f"kind IN ({','.join('?' * len(kinds))})")
            args += list(kinds)
        if strategy:
            where.append("strategy = ?")
            args.append(strategy)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id DESC LIMIT ?"
        return self._q(q, args + [limit])

    def equity_curve(self, limit=2000, strategy="GOLDTEN"):
        rows = self._q("SELECT * FROM equity_by_strategy WHERE strategy=? ORDER BY ts DESC LIMIT ?",
                       (strategy, limit))
        return list(reversed(rows))

    def logs(self, since=None, until=None, level=None, q=None, limit=500):
        sql, args, where = "SELECT ts, level, source, message FROM logs", [], []
        if since:
            where.append("ts >= ?"); args.append(since)
        if until:
            where.append("ts <= ?"); args.append(until)
        if level:
            lv = {"WARNING": ("WARNING", "ERROR", "CRITICAL"), "ERROR": ("ERROR", "CRITICAL")}.get(
                level.upper(), (level.upper(),))
            where.append(f"level IN ({','.join('?' * len(lv))})"); args += list(lv)
        if q:
            where.append("message LIKE ?"); args.append(f"%{q}%")
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._q(sql + " ORDER BY id DESC LIMIT ?", args + [limit])
        return [(r["ts"], r["level"], r["source"], r["message"]) for r in reversed(rows)]

    def minutes(self, symbol, since, until=None):
        sql, args = "SELECT * FROM price_minutes WHERE symbol=? AND minute>=?", [symbol, since]
        if until:
            sql += " AND minute<=?"; args.append(until)
        return self._q(sql + " ORDER BY minute, source", args)
