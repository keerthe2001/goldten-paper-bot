"""Raw price log: every price the live stream sends and every exchange candle the bot reads.

Kept in its own SQLite file (data/ticks.db) so the main database stays small. About 300k rows
(~15 MB) a day for 6 contracts; days older than TICK_DAYS (default 30) are deleted each morning.

Look at it on the server, for example:
  sqlite3 data/ticks.db "SELECT * FROM ticks WHERE symbol LIKE 'GOLDTEN%' AND ts BETWEEN
                         '2026-12-03T09:00' AND '2026-12-03T09:15' ORDER BY ts"
  sqlite3 data/ticks.db "SELECT * FROM candles WHERE symbol LIKE 'SILVERMIC%' ORDER BY start DESC LIMIT 20"
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticks (ts TEXT, symbol TEXT, price REAL, source TEXT);
CREATE INDEX IF NOT EXISTS ticks_sym_ts ON ticks (symbol, ts);
CREATE TABLE IF NOT EXISTS candles (fetched TEXT, symbol TEXT, start TEXT, minutes INTEGER,
                                    high REAL, low REAL, kind TEXT);
CREATE INDEX IF NOT EXISTS candles_sym ON candles (symbol, start);
"""


class TickLog:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.buf: list = []
        self.cbuf: list = []

    def tick(self, ts: dt.datetime, symbol: str, price: float, source: str = "stream"):
        self.buf.append((ts.isoformat(timespec="milliseconds"), symbol, price, source))

    def candle(self, fetched: dt.datetime, symbol: str, start: dt.datetime, minutes: int,
               high: float, low: float, kind: str):
        self.cbuf.append((fetched.isoformat(timespec="seconds"), symbol, start.isoformat(timespec="minutes"),
                          minutes, high, low, kind))

    def flush(self):
        if self.buf:
            self.db.executemany("INSERT INTO ticks VALUES (?,?,?,?)", self.buf)
        if self.cbuf:
            self.db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", self.cbuf)
        if self.buf or self.cbuf:
            self.db.commit()
        self.buf, self.cbuf = [], []

    def prune(self, keep_days: int, today: dt.date):
        cut = (today - dt.timedelta(days=keep_days)).isoformat()
        self.db.execute("DELETE FROM ticks WHERE ts < ?", (cut,))
        self.db.execute("DELETE FROM candles WHERE fetched < ?", (cut,))
        self.db.commit()
