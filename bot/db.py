"""One database layer for the whole bot: PostgreSQL (Supabase, production) or SQLite (tests, laptop).

DATABASE_URL set  -> PostgreSQL. Every write goes straight to the database, so a restart of the
                     host loses nothing (Render's own disk is wiped on every restart).
DATABASE_URL unset -> SQLite file (DB_PATH), for tests and local runs.

SQL is written once with "?" placeholders; for PostgreSQL they become "%s".
A dropped connection is re-opened automatically (3 tries) before an error is raised.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("db")


class DBError(RuntimeError):
    pass


class DB:
    def __init__(self, url: str | None = None, sqlite_path: str | Path | None = None):
        self.url = url or os.getenv("DATABASE_URL") or ""
        self.pg = self.url.startswith(("postgres://", "postgresql://"))
        self.sqlite_path = str(sqlite_path or "data/goldten.db")
        self._lock = threading.RLock()
        self._con = None
        try:
            self._connect()
        except Exception as exc:              # not reachable yet: run() connects on first use
            log.error("Database not reachable at start (%s)", exc)

    # ------------------------------------------------------------------ connection
    def _connect(self):
        if self.pg:
            import psycopg
            self._con = psycopg.connect(self.url, autocommit=True, connect_timeout=15,
                                        keepalives=1, keepalives_idle=30, prepare_threshold=None)
        else:
            Path(self.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(self.sqlite_path, check_same_thread=False, isolation_level=None)
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA busy_timeout=5000")

    @property
    def kind(self) -> str:
        return "postgres" if self.pg else "sqlite"

    def _sql(self, sql: str) -> str:
        if not self.pg:
            return sql
        sql = sql.replace("?", "%s")
        sql = re.sub(r"INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", sql)
        return sql.replace(" REAL", " DOUBLE PRECISION")

    # ------------------------------------------------------------------ queries
    def run(self, sql: str, params=(), many: bool = False, fetch: bool = False):
        """Execute; with fetch=True return a list of dicts. Retries with a fresh connection."""
        last = None
        for attempt in range(3):
            try:
                with self._lock:
                    if self._con is None:
                        self._connect()
                    cur = self._con.cursor()
                    if many:
                        cur.executemany(self._sql(sql), params)
                    else:
                        cur.execute(self._sql(sql), params)
                    if fetch:
                        cols = [d[0] for d in cur.description] if cur.description else []
                        return [dict(zip(cols, r)) for r in cur.fetchall()]
                    return None
            except Exception as exc:
                last = exc
                if self._con is not None and not self._is_connection_error(exc):
                    raise DBError(f"{exc.__class__.__name__}: {exc}") from exc
                log.warning("Database connection problem (%s); reconnecting (%d/3)", exc, attempt + 1)
                time.sleep(1 + attempt * 2)
                try:
                    with self._lock:
                        try:
                            self._con.close()
                        except Exception:
                            pass
                        self._connect()
                except Exception as exc2:
                    last = exc2
        raise DBError(f"database unreachable: {last}")

    def script(self, sql: str):
        """Several statements separated by ';' (schema creation)."""
        for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
            self.run(stmt)

    def ping(self) -> bool:
        try:
            self.run("SELECT 1", fetch=True)
            return True
        except Exception:
            return False

    def _is_connection_error(self, exc) -> bool:
        if self.pg:
            import psycopg
            return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))
        return isinstance(exc, sqlite3.OperationalError) and "locked" not in str(exc)
