"""Every log line also goes into the database (table `logs`), kept LOG_KEEP_DAYS (default 90) days.

Read through the dashboard's troubleshooting page, /debug?key=<DEBUG_KEY> (see api/main.py).
Secrets are blanked before anything is stored: the Angel client code, API key, PIN, TOTP secret,
Telegram/Hugging Face tokens and anything that looks like a token.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (ts TEXT, level TEXT, source TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS logs_ts ON logs (ts);
"""

_SECRET_ENV = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET", "TELEGRAM_TOKEN",
               "TELEGRAM_CHAT_ID", "HF_TOKEN", "TG_SESSION", "TG_API_HASH", "DASH_PASS", "DEBUG_KEY")
_TOKENISH = re.compile(r"(eyJ[\w-]{10,}\.[\w-]+\.[\w-]+|hf_[A-Za-z0-9]{10,}|\b\d{8,10}:[\w-]{30,}\b|1[A-Za-z0-9_-]{100,})")


def redact(text: str) -> str:
    for name in _SECRET_ENV:
        v = (os.getenv(name) or "").strip()
        if len(v) >= 4:
            text = text.replace(v, f"<{name.lower()}>").replace(v.upper(), f"<{name.lower()}>")
    return _TOKENISH.sub("<token>", text)


class DbLogHandler(logging.Handler):
    """Buffers records in memory; flush() (called from the bot's heartbeat) writes them in one go."""

    def __init__(self, path: Path, keep_days: int = 90):
        super().__init__(level=logging.INFO)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.keep_days = keep_days
        self.buf: list = []
        self._mylock = threading.Lock()
        self.last_prune = ""

    def emit(self, record):
        try:
            ts = dt.datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            with self._mylock:
                self.buf.append((ts, record.levelname, record.name, redact(msg)[:4000]))
                if len(self.buf) > 5000:            # never grow without bound if flushing stalls
                    self.buf = self.buf[-5000:]
        except Exception:
            pass

    def flush(self):
        with self._mylock:
            rows, self.buf = self.buf, []
        if not rows:
            return
        try:
            with self._mylock:
                self.db.executemany("INSERT INTO logs VALUES (?,?,?,?)", rows)
                today = dt.date.today().isoformat()
                if self.last_prune != today:        # once a day: drop lines older than keep_days
                    cut = (dt.date.today() - dt.timedelta(days=self.keep_days)).isoformat()
                    self.db.execute("DELETE FROM logs WHERE ts < ?", (cut,))
                    self.last_prune = today
                self.db.commit()
        except Exception:
            pass


def read(path: Path, since: str | None = None, until: str | None = None, level: str | None = None,
         q: str | None = None, limit: int = 500) -> list[tuple]:
    """Newest-last list of (ts, level, source, message) matching the filters."""
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    sql, args, where = "SELECT ts, level, source, message FROM logs", [], []
    if since:
        where.append("ts >= ?"); args.append(since)
    if until:
        where.append("ts <= ?"); args.append(until)
    if level:
        levels = {"WARNING": ("WARNING", "ERROR", "CRITICAL"), "ERROR": ("ERROR", "CRITICAL")}.get(level.upper(),
                                                                                                (level.upper(),))
        where.append(f"level IN ({','.join('?' * len(levels))})"); args += list(levels)
    if q:
        where.append("message LIKE ?"); args.append(f"%{q}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY rowid DESC LIMIT ?"
    args.append(limit)
    rows = con.execute(sql, args).fetchall()
    con.close()
    return rows[::-1]
