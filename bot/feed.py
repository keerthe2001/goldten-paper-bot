"""Market data feeds.

AngelFeed  - real MCX futures prices (Gold Ten, Gold, Silver, ...) from Angel One SmartAPI
             (WebSocket stream first, REST polling as automatic backup).
SimFeed    - a fake Gold Ten market with a fast clock, for testing on your laptop.

Both expose the same methods, so main.py does not care which one it uses.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import os
import random
import socket
import threading
import time
from typing import Callable

import requests

from .strategy import Bar

log = logging.getLogger("feed")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
SCRIP_MASTER = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


class AuthError(RuntimeError):
    """Credentials were rejected: never retry (repeated wrong PINs can lock the Angel account)."""


def _retry(fn, what, tries=5, base=2.0):
    """Call fn(); on failure wait 2, 4, 8, 16 s ... (exponential backoff)."""
    for i in range(tries):
        try:
            return fn()
        except AuthError:
            raise
        except Exception as exc:
            wait = base * 2 ** i
            log.warning("%s failed (%s); retry %d/%d in %.0fs", what, exc, i + 1, tries, wait)
            time.sleep(wait)
    raise RuntimeError(f"{what} failed after {tries} tries")


class AngelFeed:
    def __init__(self, api_key, client_code, pin, totp_secret, symbol="GOLDTEN"):
        clean = lambda v: (v or "").strip()
        self.api_key, self.pin = clean(api_key), clean(pin)
        self.client_code = clean(client_code).upper()                  # Angel client IDs are upper case
        self.totp_secret = clean(totp_secret).replace(" ", "").upper()  # base32: no spaces, upper case
        self.symbol = symbol
        self.api = None
        self.jwt = self.feed_token = None
        self.sws = None
        self._stream_cb: Callable | None = None
        self.last_stream_tick = 0.0

    @staticmethod
    def now() -> dt.datetime:
        return dt.datetime.now(IST).replace(tzinfo=None)

    def sleep(self, seconds):
        time.sleep(seconds)

    # ---- login ----
    @staticmethod
    def _quiet_smartapi():
        """smartapi-python logs whole requests (API key, PIN, TOTP) to the console and to
        logs/<date>/app.log. Silence it so secrets never reach our logs or journald."""
        import logzero
        logzero.loglevel(logging.CRITICAL + 1)
        logzero.logfile(None)

    @staticmethod
    def _public_ip() -> str:
        """The server's real public IP (must match the Static IP registered on the SmartAPI app)."""
        ip = os.getenv("SERVER_PUBLIC_IP")
        if ip:
            return ip.strip()
        return requests.get("https://api.ipify.org", timeout=10).text.strip()

    def login(self):
        import pyotp
        from SmartApi import SmartConnect

        public_ip = self._public_ip()
        try:
            local_ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            local_ip = "127.0.0.1"

        def _do():
            api = SmartConnect(api_key=self.api_key)
            from .apicount import install
            install(api)                       # count every request (shown on the /debug page)
            self._quiet_smartapi()
            # The library always sends a hard-coded placeholder IP (106.193.147.98) because of a
            # bug in its IP detection; send the real one instead.
            api.clientPublicIp = api.clientPublicIP = public_ip
            api.clientLocalIp = api.clientLocalIP = local_ip
            res = api.generateSession(self.client_code, self.pin, pyotp.TOTP(self.totp_secret).now())
            if not res or not res.get("status"):
                msg = (res or {}).get("message", "empty response")
                code = (res or {}).get("errorcode", "")
                raise AuthError(f"login rejected: {msg} {code}".strip())
            self.api = api
            self.jwt = res["data"]["jwtToken"].replace("Bearer ", "")
            self.feed_token = api.getfeedToken()
        _retry(_do, "Angel One login")
        log.info("Logged in to Angel One as %s", self.client_code)

    # ---- instruments ----
    def contracts(self, names=None) -> dict:
        """{name: {trading_symbol: {"token": str, "expiry": date}}} for the given MCX futures
        (e.g. ["GOLDTEN", "SILVERMIC"]); one scrip-master download covers them all."""
        names = list(names or [self.symbol])
        data = _retry(lambda: requests.get(SCRIP_MASTER, timeout=60).json(), "Scrip master download")
        out = {n: {} for n in names}
        for r in data:
            if r.get("exch_seg") == "MCX" and r.get("name") in out and r.get("instrumenttype") == "FUTCOM":
                exp = dt.datetime.strptime(r["expiry"], "%d%b%Y").date()
                out[r["name"]][r["symbol"]] = {"token": r["token"], "expiry": exp}
        for n in names:
            if not out[n]:
                log.error("No %s futures found in scrip master", n)
        if not any(out.values()):
            raise RuntimeError(f"No futures found in scrip master for {names}")
        return out

    # ---- history ----
    # Angel's candle API allows about 3 calls/second and 180/minute for the whole account.
    # Stay well inside that: at least 0.4 s apart and at most CANDLE_PER_MIN in any 60 s.
    CANDLE_PER_MIN = 40
    COOLDOWN = 60                     # after "exceeding access rate": no routine checks for 60 s

    def _throttle(self):
        import collections
        calls = self.__dict__.setdefault("_calls", collections.deque())
        cool = self.__dict__.get("_cooldown_until", 0) - time.time()
        if cool > 0:                      # Angel refused us recently: don't ask (or wait) until it resets
            raise RuntimeError(f"rate-limit pause, {cool:.0f} s left")
        while True:
            now = time.time()
            while calls and now - calls[0] > 60:
                calls.popleft()
            wait = 0.0
            if calls and now - calls[-1] < 0.4:
                wait = 0.4 - (now - calls[-1])
            if len(calls) >= self.CANDLE_PER_MIN:
                wait = max(wait, 60 - (now - calls[0]) + 0.1)
            if wait <= 0:
                calls.append(now)
                return
            time.sleep(min(wait, 5))

    def rate_limited(self) -> bool:
        """True while cooling down after Angel refused a request for being too frequent."""
        return time.time() < self.__dict__.get("_cooldown_until", 0)

    def _candles(self, token, interval, start: dt.datetime, end: dt.datetime, tries=5):
        params = {"exchange": "MCX", "symboltoken": token, "interval": interval,
                  "fromdate": start.strftime("%Y-%m-%d %H:%M"), "todate": end.strftime("%Y-%m-%d %H:%M")}

        def _do():
            self._throttle()
            try:
                res = self.api.getCandleData(params)
            except Exception as exc:
                if "access rate" in str(exc).lower():
                    # each refusal in a row doubles the pause: 1, 2, 4, 8, then 15 min at most
                    n = self.__dict__.get("_refusals", 0) + 1
                    self._refusals = n
                    pause = min(self.COOLDOWN * 2 ** (n - 1), 900)
                    self._cooldown_until = time.time() + pause
                    log.warning("Angel rate limit hit (%d in a row): candle requests pause for %d s", n, pause)
                raise
            self._refusals = 0
            if not res or not res.get("status"):
                raise RuntimeError(res.get("message") if res else "empty response")
            return res.get("data") or []
        if tries <= 1 or self.rate_limited():
            return _do()                  # one try; the caller carries on without it
        return _retry(_do, f"Candles {interval} {token}", tries=tries)

    def daily_bars(self, token, before: dt.date, days=20) -> list[Bar]:
        start = dt.datetime.combine(before - dt.timedelta(days=days), dt.time(9, 0))
        end = dt.datetime.combine(before - dt.timedelta(days=1), dt.time(23, 59))
        bars = []
        for ts, o, h, l, c, *_ in self._candles(token, "ONE_DAY", start, end):
            d = dt.datetime.fromisoformat(ts).date()
            if d < before:
                bars.append(Bar(d, float(o), float(h), float(l), float(c)))
        return bars

    def first15(self, token, day: dt.date, open_time: dt.time = dt.time(9, 0)):
        """Official high/low/open of the first 15-minute candle (from the exchange data), or None if
        it isn't published yet. More accurate than the bot's own price samples, which can miss a
        brief spike."""
        start = dt.datetime.combine(day, open_time)
        rows = self._candles(token, "FIFTEEN_MINUTE", start, start + dt.timedelta(minutes=15))
        for ts, o, h, l, c, *_ in rows:
            if dt.datetime.fromisoformat(ts).replace(tzinfo=None) == start:
                return float(h), float(l), float(o)
        return None

    def quote(self, token):
        """Exchange's own figures for the current (or just-closed) session: (open, high, low, close)."""
        def _do():
            res = self.api.getMarketData("FULL", {"MCX": [token]})
            rows = (res or {}).get("data", {}).get("fetched") or []
            if not res or not res.get("status") or not rows:
                raise RuntimeError(res.get("message") if res else "empty response")
            q = rows[0]
            return float(q["open"]), float(q["high"]), float(q["low"]), float(q["ltp"])
        return _retry(_do, f"Quote {token}")

    def last_trade_time(self, token) -> dt.datetime | None:
        """When MCX last traded this contract, as the exchange reports it (one request, no retry).
        Raises if Angel itself does not answer."""
        res = self.api.getMarketData("FULL", {"MCX": [token]})
        rows = (res or {}).get("data", {}).get("fetched") or []
        if not res or not res.get("status") or not rows:
            raise RuntimeError(res.get("message") if res else "empty response")
        q = rows[0]
        for k in ("exchTradeTime", "exchFeedTime"):
            v = (q.get(k) or "").strip()
            for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y %H:%M"):
                try:
                    return dt.datetime.strptime(v, fmt)
                except ValueError:
                    pass
        return None

    def hourly_bar(self, token, day: dt.date):
        """The day's open/high/low/close rebuilt from that day's hourly candles (None if Angel has none)."""
        rows = self._candles(token, "ONE_HOUR", dt.datetime.combine(day, dt.time(9, 0)),
                             dt.datetime.combine(day, dt.time(23, 59)))
        rows = [r for r in rows if dt.datetime.fromisoformat(r[0]).date() == day]
        if not rows:
            return None
        return (float(rows[0][1]), max(float(r[2]) for r in rows), min(float(r[3]) for r in rows), float(rows[-1][4]))

    def candles(self, token, minutes: int, start: dt.datetime, end: dt.datetime):
        """Official 1- or 5-minute candles {start_time: (high, low)} in [start, end), straight from the exchange data."""
        iv = {1: "ONE_MINUTE", 5: "FIVE_MINUTE"}[minutes]
        out = {}
        for ts, o, h, l, c, *_ in self._candles(token, iv, start, end, tries=1):
            t = dt.datetime.fromisoformat(ts).replace(tzinfo=None)
            if start <= t < end:
                out[t] = (float(h), float(l))
        return out

    def minute_candles(self, token, start: dt.datetime, end: dt.datetime):
        """1-minute candles [(time, o, h, l, c)] between start and end, used to replay a missed morning."""
        out = []
        for ts, o, h, l, c, *_ in self._candles(token, "ONE_MINUTE", start, end):
            t = dt.datetime.fromisoformat(ts).replace(tzinfo=None)
            if start <= t < end:
                out.append((t, float(o), float(h), float(l), float(c)))
        return out

    # ---- live prices ----
    def ltp(self, trading_symbol, token) -> float:
        def _do():
            res = self.api.ltpData("MCX", trading_symbol, token)
            if not res or not res.get("status"):
                raise RuntimeError(res.get("message") if res else "empty response")
            return float(res["data"]["ltp"])
        return _do()          # one quick try: the caller polls again in a few seconds

    def start_stream(self, tokens: list[str], on_price: Callable):
        """WebSocket stream in QUOTE mode: every update carries the last price AND the exchange's own
        open / high / low of the day, so a spike the stream skipped still shows up (as a new day high
        or low) without any extra request. Prices arrive in paise -> divide by 100.
        on_price(token, ltp, day_open, day_high, day_low)"""
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        self._stream_cb = on_price
        sws = SmartWebSocketV2(self.jwt, self.api_key, self.client_code, self.feed_token,
                               max_retry_attempt=5, retry_strategy=1, retry_delay=5)

        def on_data(wsapp, msg):
            try:
                self.last_stream_tick = time.time()
                hi, lo, op = (msg.get("high_price_of_the_day"), msg.get("low_price_of_the_day"),
                              msg.get("open_price_of_the_day"))
                on_price(str(msg["token"]), msg["last_traded_price"] / 100.0,
                         op / 100.0 if op else None, hi / 100.0 if hi else None, lo / 100.0 if lo else None)
            except Exception as exc:
                log.warning("Bad stream message: %s", exc)

        sws.on_open = lambda wsapp: sws.subscribe("paperbot", 2, [{"exchangeType": 5, "tokens": tokens}])
        sws.on_data = on_data
        sws.on_error = lambda *a: log.warning("Stream error: %s", a[-1] if a else "")
        sws.on_close = lambda wsapp: log.warning("Stream closed")
        self.sws = sws
        threading.Thread(target=sws.connect, daemon=True, name="angel-ws").start()
        log.info("WebSocket stream started for tokens %s", tokens)

    def stop_stream(self):
        if self.sws:
            try:
                self.sws.close_connection()
            except Exception:
                pass
            self.sws = None


class SimFeed:
    """A pretend Gold Ten market for local testing.
    `speed` = how many market seconds pass per real second (600 -> a 14.5 h session in ~90 s)."""

    def __init__(self, start_day: dt.date | None = None, speed: float = 600, seed: int = 7,
                 start_price: float = 128000.0):
        self.speed = speed
        self.rng = random.Random(seed)
        self.t0_real = time.time()
        day = start_day or dt.date.today()
        while day.weekday() >= 5:          # start the fake market on a weekday
            day -= dt.timedelta(days=1)
        self.t0_mkt = dt.datetime.combine(day, dt.time(8, 50))
        self.price = start_price
        self.history: dict[str, list[Bar]] = {}
        self.last_stream_tick = time.time()
        self._cb = None
        self._contracts = self._make_contracts(day)
        self._all: dict[str, str] = {}             # token -> symbol for every product asked for
        self._seed_history(day)

    def now(self) -> dt.datetime:
        return self.t0_mkt + dt.timedelta(seconds=(time.time() - self.t0_real) * self.speed)

    def sleep(self, seconds):
        time.sleep(seconds / self.speed)

    def login(self):
        log.info("SimFeed: pretend login OK")

    SIM_PRICE = {"GOLDTEN": 1.0, "GOLDM": 1.0, "GOLD": 1.0, "SILVERMIC": 1.25,
                 "SILVERM": 1.25, "SILVER": 1.25}

    def _make_contracts(self, day, name="GOLDTEN"):
        out, d = {}, day.replace(day=1)
        for i in range(4):
            m = (d.month - 1 + i) % 12 + 1
            y = d.year + (d.month - 1 + i) // 12
            nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
            exp = nxt - dt.timedelta(days=1)
            while exp.weekday() >= 5:
                exp -= dt.timedelta(days=1)
            out[f"{name}{exp:%y%b}FUT".upper()] = {"token": f"SIM{name}:{i}", "expiry": exp}
        return out

    def contracts(self, names=None):
        out = {}
        for n in names or ["GOLDTEN"]:
            out[n] = self._make_contracts(self.t0_mkt.date(), n)
            for sym, c in out[n].items():
                if c["token"] not in self.history:      # same fake path, scaled per product
                    base = self.history[f"SIMGOLDTEN:{c['token'].split(':')[1]}"]
                    f = self.SIM_PRICE.get(n, 1.0)
                    self.history[c["token"]] = [Bar(b.date, b.open * f, b.high * f, b.low * f, b.close * f) for b in base]
                self._all[c["token"]] = sym
        return out

    def _seed_history(self, day):
        px = self.price
        bars, d = [], day - dt.timedelta(days=30)
        while d < day:
            if d.weekday() < 5:
                o = px
                moves = [self.rng.gauss(0, 0.004) for _ in range(20)]
                path = [o]
                for m in moves:
                    path.append(path[-1] * (1 + m / math.sqrt(20) * 2))
                bars.append(Bar(d, o, max(path), min(path), path[-1]))
                px = path[-1]
            d += dt.timedelta(days=1)
        self.price = px
        for i, sym in enumerate(sorted(self._contracts, key=lambda s: self._contracts[s]["expiry"])):
            prem = 1 + 0.006 * i      # later contracts trade at a small premium
            self.history[self._contracts[sym]["token"]] = [Bar(b.date, b.open * prem, b.high * prem,
                                                               b.low * prem, b.close * prem) for b in bars]

    def daily_bars(self, token, before, days=20):
        return [b for b in self.history.get(token, []) if b.date < before][-days:]

    def first15(self, token, day, open_time=None):
        return None   # SimFeed builds the 15-minute candle from its own ticks

    def minute_candles(self, token, start, end):
        return []     # the fake market has no history to replay

    def candles(self, token, minutes, start, end):
        return {}

    def quote(self, token):
        raise RuntimeError("no quotes in the fake market")

    def last_trade_time(self, token):
        return self.now()

    def hourly_bar(self, token, day):
        return None

    def ltp(self, trading_symbol, token):
        name, i = token[3:].split(":")
        return round(self.price * self.SIM_PRICE.get(name, 1.0) * (1 + 0.006 * int(i)), 0)

    def step(self):
        """Advance the fake market by one tick (called by the sim stream thread)."""
        drift = 0.00002 * math.sin(time.time() / 50)
        self.price *= 1 + drift + self.rng.gauss(0, 0.0006)

    def start_stream(self, tokens, on_price):
        self._cb = on_price

        def run():
            while self._cb:
                self.step()
                self.last_stream_tick = time.time()
                for tok in tokens:
                    on_price(tok, self.ltp(self._all.get(tok, ""), tok), None, None, None)
                time.sleep(0.05)
        threading.Thread(target=run, daemon=True, name="sim-stream").start()

    def stop_stream(self):
        self._cb = None


def candles_to_ticks(candles):
    """Turn 1-minute candles into the 4 prices a live feed would have shown: open, the two extremes,
    close. For an up candle the low is assumed to come first, for a down candle the high."""
    ticks = []
    for t, o, h, l, c in candles:
        mid = (l, h) if c >= o else (h, l)
        for sec, px in ((0, o), (15, mid[0]), (30, mid[1]), (59, c)):
            ticks.append((t + dt.timedelta(seconds=sec), px))
    return ticks
