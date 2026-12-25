"""Read-only API for the dashboard.

It never trades and never writes: it only reads the SQLite file and the log file
that the bot writes. If this crashes, the bot keeps running.

Run:  uvicorn api.main:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import json
import time
from collections import deque
from pathlib import Path

from dotenv import load_dotenv
import base64
import secrets as _secrets

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from bot.products import PRODUCTS, key
from bot.store import Store

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
DB = ROOT / os.getenv("DB_PATH", "data/goldten.db")
LOG = ROOT / os.getenv("LOG_DIR", "logs") / "bot.log"
STALE_AFTER = 20  # seconds without a heartbeat -> bot shown as stopped

app = FastAPI(title="MCX Paper Bot API")
DASH_USER, DASH_PASS = os.getenv("DASH_USER"), os.getenv("DASH_PASS")
DEBUG_KEY = os.getenv("DEBUG_KEY") or "OdDpT4kPUYJfjWGpt6PAflgum7CCamsW"   # /debug pages need ?key=<it> (built in; env overrides)


@app.middleware("http")
async def password(request: Request, call_next):
    """Optional login for the dashboard (DASH_USER / DASH_PASS). /healthz stays open for the keep-awake pinger."""
    if request.url.path.startswith("/debug"):
        ok = len(DEBUG_KEY) >= 16 and _secrets.compare_digest(request.query_params.get("key", ""), DEBUG_KEY)
        return await call_next(request) if ok else Response(status_code=404)
    if DASH_USER and DASH_PASS and request.url.path != "/healthz":
        ok = False
        h = request.headers.get("authorization", "")
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                ok = _secrets.compare_digest(u, DASH_USER) and _secrets.compare_digest(p, DASH_PASS)
            except Exception:
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Paper bot"'})
    return await call_next(request)


@app.get("/debug", response_class=PlainTextResponse)
def debug(since: str | None = None, until: str | None = None, level: str | None = None, q: str | None = None,
          limit: int = Query(500, le=5000)):
    """Plain-text troubleshooting page (no login, needs ?key=DEBUG_KEY). Examples:
      /debug?key=...                         last 500 log lines + current status of every product
      /debug?key=...&level=WARNING           only warnings and errors
      /debug?key=...&since=2026-12-18 09:00&until=2026-12-18 09:30
      /debug?key=...&q=GOLDTEN               lines containing GOLDTEN
    """
    from bot.dblog import redact
    out = []
    s = store()
    if s:
        beat, updated = s.get_with_time("heartbeat")
        age = None if updated is None else round(time.time() - updated)
        req = (beat or {}).get("angel_requests") or {}
        out.append(f"== ANGEL REQUESTS  today {req.get('total_today', 0)} {req.get('today', {})} | last hour "
                   f"{req.get('last_hour', {})} | last minute {req.get('last_min', {})} | peak/min "
                   f"{req.get('peak_per_min', 0)} | refused today {req.get('refused_today', 0)}")
        out.append(f"== STATUS  heartbeat {age}s ago  {redact(json.dumps(beat or {}, default=str))}")
        for x in (beat or {}).get("strategies") or [{"id": "GOLDTEN"}]:
            snap = s.get(key(x["id"], "snapshot")) or {}
            lv, p = snap.get("levels") or {}, snap.get("position")
            out.append(f"-- {x['id']} {snap.get('active')} levels buy {lv.get('buy_entry')} sell {lv.get('sell_entry')} "
                       f"4D {lv.get('hh4')}/{lv.get('ll4')} 2D {lv.get('hh2')}/{lv.get('ll2')} gap {snap.get('gap_entry')} "
                       f"gapstop {snap.get('gap_stop')} block {snap.get('entry_block')} mentor {snap.get('mentor')} "
                       f"pos {json.dumps(p, default=str) if p else 'flat'} ltp {(snap.get('last_price') or {}).get(snap.get('active'))}")
        out.append(f"== LOG ({level or 'all levels'}{', ' + q if q else ''}{', from ' + since if since else ''}"
                   f"; database {s.kind})")
        try:
            for ts, lvl, src, msg in s.logs(since, until, level, q, limit):
                out.append(f"{ts} {lvl:<7} {src} | {msg}")
        except Exception as exc:
            out.append(f"(logs unavailable: {exc.__class__.__name__}: {exc})")
    else:
        out.append("== DATABASE UNREACHABLE")
    return "\n".join(out)


@app.get("/healthz")
def healthz():
    """For the outside watchdog (UptimeRobot) and the bot's own keep-awake ping.
    200 "ok" when healthy; 503 with the reason when something needs attention."""
    problems = []
    s = store()
    if not s:
        problems.append("database unreachable")
    else:
        try:
            beat, updated = s.get_with_time("heartbeat")
        except Exception as exc:
            beat, updated = None, None
            problems.append(f"database read failed: {exc.__class__.__name__}")
        age = None if updated is None else time.time() - updated
        if age is None or age > 90:
            problems.append(f"bot heartbeat stale ({'never' if age is None else f'{age:.0f} s'})")
        elif beat:
            if beat.get("db_ok") is False:
                problems.append(f"bot cannot write to the database: {beat.get('db_error')}")
            if beat.get("session") == "open" and (beat.get("stream_age_s") or 0) > 60 \
                    and (beat.get("poll_age_s") or 0) > 60:
                problems.append("no prices for over 60 s during market hours")
            if beat.get("session") in ("login_failed", "error"):
                problems.append(f"bot state: {beat.get('session')}")
    if problems:
        return PlainTextResponse("PROBLEM: " + "; ".join(problems), status_code=503)
    return PlainTextResponse("ok")


_STORE = None


def store() -> Store | None:
    """One shared connection for the API (reconnects by itself)."""
    global _STORE
    if _STORE is None:
        try:
            _STORE = Store(DB, readonly=True)
        except Exception:
            return None
    return _STORE


@app.get("/api/status")
def status():
    s = store()
    if not s:
        return {"alive": False, "reason": "No database yet: the bot has not started."}
    beat, updated = s.get_with_time("heartbeat")
    age = None if updated is None else round(time.time() - updated, 1)
    strategies = (beat or {}).get("strategies") or [dict(id="GOLDTEN", label="Gold Ten", mult=1)]
    return {
        "alive": age is not None and age < STALE_AFTER,
        "heartbeat_age_s": age,
        "heartbeat": beat,
        "strategies": strategies,
        "snapshots": {x["id"]: s.get(key(x["id"], "snapshot")) for x in strategies},
        "snapshot": s.get("snapshot"),
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/config")
def config():
    """What the dashboard needs to embed the tracking sheet (behind the Nginx login)."""
    sid = os.getenv("GOOGLE_SHEET_ID") or ""

    def url(gid):
        return f"https://docs.google.com/spreadsheets/d/{sid}/edit?rm=minimal" + (f"#gid={gid}" if gid else "")
    gids = {p: os.getenv(f"GOOGLE_SHEET_GID_{p}") or (os.getenv("GOOGLE_SHEET_GID") if p == "GOLDTEN" else "")
            for p in PRODUCTS}
    return {"sheet_url": url(gids["GOLDTEN"]) if sid else None,
            "sheet_urls": {p: url(g) for p, g in gids.items()} if sid else {}}


@app.get("/api/events")
def events(limit: int = Query(200, le=2000), trades_only: bool = False, strategy: str | None = None):
    s = store()
    if not s:
        return []
    kinds = ["ENTRY", "TARGET", "STOP", "ROLL_OUT", "ROLL_IN", "SKIP"] if trades_only else None
    try:
        return s.events(limit, kinds, strategy)
    except Exception:
        return []


@app.get("/api/equity")
def equity(strategy: str = "GOLDTEN"):
    s = store()
    try:
        return s.equity_curve(strategy=strategy) if s else []
    except Exception:
        return []


@app.get("/api/logs")
def logs(lines: int = Query(200, le=2000)):
    if not LOG.exists():
        return {"lines": []}
    with LOG.open(encoding="utf-8", errors="replace") as f:
        return {"lines": list(deque(f, maxlen=lines))}


@app.get("/api/logs/stream")
async def logs_stream():
    """Server-Sent Events: pushes each new log line to the browser as it is written."""
    async def gen():
        while not LOG.exists():
            yield ": waiting for log\n\n"
            await asyncio.sleep(2)
        with LOG.open(encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)                      # start at the end, like `tail -f`
            idle = 0
            while True:
                line = f.readline()
                if line:
                    idle = 0
                    yield f"data: {line.rstrip()}\n\n"
                else:
                    idle += 1
                    if idle % 30 == 0:
                        yield ": keep-alive\n\n"   # stops proxies closing an idle connection
                    if LOG.stat().st_size < f.tell():  # log rotated -> reopen
                        f.close()
                        f = LOG.open(encoding="utf-8", errors="replace")
                    await asyncio.sleep(0.5)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Local development convenience: serve the dashboard too (in production Nginx does this).
WEB = ROOT / "web"


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


@app.get("/{name}")
def static(name: str):
    path = (WEB / name).resolve()
    if path.parent == WEB.resolve() and path.is_file():
        return FileResponse(path)
    return FileResponse(WEB / "index.html")


# The dashboard itself (on the old server Nginx served these files; on Hugging Face this does).
if os.getenv("SERVE_WEB", "1") == "1":
    app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
