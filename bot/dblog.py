"""Every log line also goes into the database (table `logs`), kept LOG_KEEP_DAYS (default 90) days.

Read through the troubleshooting page /debug?key=... (api/main.py).
Secrets are blanked before anything is stored: Angel client code, API key, PIN, TOTP secret,
Telegram / Hugging Face tokens, the database password and anything that looks like a token.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
from urllib.parse import urlparse

_SECRET_ENV = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET", "TELEGRAM_TOKEN",
               "TELEGRAM_CHAT_ID", "HF_TOKEN", "TG_SESSION", "TG_API_HASH", "DASH_PASS", "DEBUG_KEY")
_TOKENISH = re.compile(r"(eyJ[\w-]{10,}\.[\w-]+\.[\w-]+|hf_[A-Za-z0-9]{10,}|\b\d{8,10}:[\w-]{30,}\b|1[A-Za-z0-9_-]{100,}"
                       r"|postgres(?:ql)?://\S+)")


def redact(text: str) -> str:
    vals = [(n, (os.getenv(n) or "").strip()) for n in _SECRET_ENV]
    pw = urlparse(os.getenv("DATABASE_URL") or "").password
    if pw:
        vals.append(("DATABASE_PASSWORD", pw))
    for name, v in vals:
        if len(v) >= 4:
            text = text.replace(v, f"<{name.lower()}>").replace(v.upper(), f"<{name.lower()}>")
    return _TOKENISH.sub("<secret>", text)


class DbLogHandler(logging.Handler):
    """Buffers log records; flush() (called from the bot's heartbeat) writes them in one go."""

    def __init__(self, store_factory, keep_days: int = 90):
        super().__init__(level=logging.INFO)
        self.store_factory = store_factory     # its own connection, so logging never waits on the bot's
        self.store = None
        self.keep_days = keep_days
        self.buf: list = []
        self._mylock = threading.Lock()

    def emit(self, record):
        try:
            ts = dt.datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            with self._mylock:
                self.buf.append((ts, record.levelname, record.name, redact(msg)[:4000]))
                if len(self.buf) > 5000:
                    self.buf = self.buf[-5000:]
        except Exception:
            pass

    def flush(self):
        with self._mylock:
            rows, self.buf = self.buf, []
        if not rows:
            return
        try:
            if self.store is None:
                self.store = self.store_factory()
            self.store.add_logs(rows)
        except Exception:
            with self._mylock:                 # keep them for the next try
                self.buf = rows + self.buf
