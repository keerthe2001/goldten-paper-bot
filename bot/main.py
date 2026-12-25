"""MCX paper-trading bot (Gold Ten, Gold, Gold Mini, Silver, Silver Mini, Silver Micro) — the long-running worker (Tier 2).

Run:   python -m bot.main            (real Angel One feed, settings from .env)
       python -m bot.main --sim      (fake market with a fast clock, no account needed)
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import queue

import requests
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from .feed import AngelFeed, AuthError, SimFeed
from .notify import Sheets, Telegram
from .store import Store
from .holidays import expected as mcx_expected
from .products import ACTIVE, PRODUCTS, key
from . import backup
from .mentor import MentorFeed, compare as mentor_compare
from .ticklog import TickLog
from .dblog import DbLogHandler
from .strategy import Bar, Engine, compute_levels, Wallet, pick_contract

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
log = logging.getLogger("bot")

ALERT_KINDS = {"ENTRY", "TARGET", "STOP", "ROLL_OUT", "ROLL_IN", "GAP", "SKIP"}
SIDE = {1: "BUY", -1: "SELL", 0: ""}


def env(name, default=None, cast=str):
    v = os.getenv(name, default)
    return cast(v) if v not in (None, "") else v


def setup_logging(log_dir: Path):
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(log_dir / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    global DB_LOG
    DB_LOG = DbLogHandler(lambda: Store(ROOT / env("DB_PATH", "data/goldten.db")), env("LOG_KEEP_DAYS", 90, int))
    logging.basicConfig(level=logging.INFO, handlers=[fh, sh, DB_LOG])
    logging.getLogger("telethon").setLevel(logging.WARNING)     # the Telegram library's routine chatter


DB_LOG = None   # every log line also goes to the database (table logs) for the /debug page (90 days)


def session_close(day: dt.date) -> dt.time:
    """MCX bullion closes 23:55 IST in the US winter, 23:30 while the US is on daylight-saving time;
    17:00 on a day whose evening session is a holiday (New Year's Day)."""
    if mcx_expected(day) == "evening":
        return dt.time(17, 0)
    ny = dt.datetime.combine(day, dt.time(12, 0), tzinfo=ZoneInfo("America/New_York"))
    return dt.time(23, 30) if ny.dst() else dt.time(23, 55)


class Strat:
    """One product (e.g. Silver Micro): its engine, paper wallet and Google Sheet tab."""

    def __init__(self, bot, prod):
        self.p, self.id = prod, prod.id
        st = bot.store
        self.k = lambda base: key(prod.id, base)
        cap = env("START_CAPITAL", prod.capital, float) if prod.id == "GOLDTEN" else \
            env(f"CAPITAL_{prod.id}", prod.capital, float)
        wallet = Wallet(cap, margin_pct=env("MARGIN_PCT", 10, float) / 100,
                        buffer=env("MARGIN_BUFFER_PCT", 25, float) / 100, lot_multiplier=prod.mult)
        self.engine = Engine(wallet, lots=env("LOTS", 2, int), roll_days=env("ROLL_DAYS", 10, int),
                             roll_time=dt.time.fromisoformat(env("ROLL_TIME", "21:00")),
                             holidays=bot.holidays, normal=prod.normal, gap=prod.gap)
        self.engine.require_official15 = bot.mode == "live"
        self.engine.require_candles = bot.mode == "live"
        self.candle_done: dict = {}       # (contract, minutes) -> start of the last candle applied
        self.engine.load_state(st.get(self.k("engine_state")))
        tab = env("GOOGLE_SHEET_TAB", prod.sheet_tab) if prod.id == "GOLDTEN" else prod.sheet_tab
        self.sheets = Sheets(env("GOOGLE_CREDS_FILE"), env("GOOGLE_SHEET_ID"), tab,
                             rows=st.get(self.k("sheet_rows"), {}))
        self.contracts: dict = {}
        self.needed: set = set()
        self.mentor: dict = {}            # today's check against the mentor's levels (shown on the dashboard)
        self.last_equity = 0.0
        self._last15_try = 0.0

    def tokens(self):
        return {s: self.contracts[s]["token"] for s in self.needed}


class Bot:
    def __init__(self, sim: bool, speed: float):
        self.keep_awake()                         # first: the host must not sleep while we wait for anything
        self.store = Store(ROOT / env("DB_PATH", "data/goldten.db"))
        self.tg = Telegram(env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID"))
        waited = 0
        while not (self.store.db.ping() and self.store.ensure_schema()):
            # never trade without the memory (positions, levels, wallet): wait for the database
            if waited % 900 == 0:
                log.error("Cannot reach the database (%s); waiting before starting", self.store.kind)
                self.tg.send("🚨 Paper bot cannot reach its database at startup; waiting (checks every 30 s).")
            time.sleep(30)
            waited += 30
        log.info("Database OK (%s)", self.store.kind)
        self.tg = Telegram(env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID"))
        self.holidays = frozenset(dt.date.fromisoformat(d.strip())
                                  for d in (env("MCX_HOLIDAYS", "") or "").split(",") if d.strip())
        if sim:
            self.feed = SimFeed(speed=speed)
            self.mode = "sim"
        else:
            self.feed = AngelFeed(env("ANGEL_API_KEY"), env("ANGEL_CLIENT_CODE"), env("ANGEL_PIN"),
                                  env("ANGEL_TOTP_SECRET"))
            self.mode = "live"
        ids = ACTIVE          # set in bot/products.py (the STRATEGIES setting is no longer used)
        self.strats = {i: Strat(self, PRODUCTS[i]) for i in ids if i in PRODUCTS}
        self.ticks: queue.Queue = queue.Queue()
        self.ticklog = TickLog(self.store)
        self.prepared_day: dt.date | None = None
        self.session_state = "starting"
        self.token_to_symbol: dict[str, str] = {}
        self.symbol_to_strat: dict[str, Strat] = {}
        self.last_beat = 0.0
        self.tick_count = 0
        self.last_backup = time.time()
        self.mentor_feed = MentorFeed()
        self.quiet_days: set = set()       # days found to be exchange holidays (no prices at all)
        self.prices_day, self.prices_today, self.morning_quiet = None, 0, None
        self.session_state_note = ""
        self.last_price_time = time.time()
        self.last_good: dict = {}         # symbol -> (price, time) last accepted price
        self.suspect: dict = {}           # symbol -> price that jumped too far, waiting for confirmation
        self.rejected = 0
        self.alerted: dict = {}           # alert key -> time last sent (no repeats)
        self.last_mentor_check = 0.0

    # ------------------------------------------------------------------ events
    def handle(self, st: Strat, events):
        if not events:
            return
        snap = st.engine.snapshot()
        for e in events:
            self.store.add_event(e, st.id)
            log.info(f"[{st.id}] {e.kind:<8} {e.contract} {SIDE[e.side]} {e.lots or ''} @ {e.price or ''} | {e.note}")
            st.sheets.trade_event(e, snap.get("position"), snap.get("levels"))
            if e.kind in ALERT_KINDS:
                pnl = f"\nP/L: ₹{e.pnl:,.0f}" if e.pnl else ""
                self.tg.send(f"{st.p.label} paper bot\n{e.kind} {SIDE[e.side]} {e.contract}\n"
                             f"Price: {e.price:,.0f}{pnl}\n{e.note}")
        self.store.set(st.k("engine_state"), st.engine.save_state())

    # ------------------------------------------------------------------ morning
    def prepare(self, day: dt.date, now: dt.datetime):
        self.session_state = "preparing"
        self.beat(force=True)
        saved = {i: (self.store.get(st.k("engine_state")) or {}).get("intraday")   # read before anything saves
                 for i, st in self.strats.items()}
        self.feed.login()
        allc = self.feed.contracts(list(self.strats))
        self.token_to_symbol, self.symbol_to_strat = {}, {}
        for i, st in self.strats.items():
            e = st.engine
            st.contracts = allc.get(i, {})
            if not st.contracts:
                st.needed = set()
                continue
            expiries = {s: c["expiry"] for s, c in st.contracts.items()}
            active = pick_contract(day, expiries, e.roll_days, self.holidays)
            st.needed = ({active} | ({e.pos.contract} if e.pos else set())) - {None}
            st.needed &= set(st.contracts)
            bars = {s: self.daily_bars(st, s, day) for s in st.needed}
            self.handle(st, e.prepare_day(day, expiries, bars))
            if e.pos:     # daily stop-loss trail -> tracking sheet (H / K columns)
                lv = e.levels.get(e.pos.contract)
                st.sheets.update_levels(e.pos.opened, e.pos.side,
                                        lv and dict(hh2=lv.hh2, ll2=lv.ll2, hh4=lv.hh4, ll4=lv.ll4))
            for s in st.needed:
                self.token_to_symbol[st.contracts[s]["token"]] = s
                self.symbol_to_strat[s] = st

            # Started late or restarted mid-session? Pick up where we left off, then replay what we missed
            # (1-minute candles) through the same rules, so gaps, entries and stops match a bot that ran all day.
            resume = e.restore_intraday(saved[i])
            if now.time() > dt.time(9, 0):
                start = dt.datetime.fromisoformat(resume) + dt.timedelta(seconds=1) if resume \
                    else dt.datetime.combine(day, dt.time(9, 0))
                self.replay(st, start, now)
        try:
            self.store.prune(env("LOG_KEEP_DAYS", 90, int), env("PRICE_DAYS", 365, int), day)
        except Exception as exc:
            log.warning("Tick log cleanup failed: %s", exc)
        self.feed.stop_stream()
        self.feed.start_stream(list(self.token_to_symbol),
                               lambda tok, px, op=None, hi=None, lo=None: self.ticks.put((tok, px, op, hi, lo)))
        self.prepared_day = day
        self.session_state = "open"

    # ------------------------------------------------------------------ safety checks
    MAX_JUMP = 0.02                       # a price more than 2% away from the last one, within 5 s, is suspicious

    def accept_price(self, sym: str, px: float) -> bool:
        """Reject a single bad print (a jump of over 2% in a few seconds). A real move is accepted as soon
        as a second price confirms it (within 0.5% of the suspicious one)."""
        now = time.time()
        last = self.last_good.get(sym)
        if last and now - last[1] < 5 and abs(px / last[0] - 1) > self.MAX_JUMP:
            s = self.suspect.get(sym)
            if s is None or abs(px / s - 1) > 0.005:
                self.suspect[sym] = px
                self.rejected += 1
                log.warning("Price check: %s %.0f is %.1f%% away from %.0f a few seconds ago; ignored until "
                            "confirmed", sym, px, (px / last[0] - 1) * 100, last[0])
                return False
            log.warning("Price check: %s move to %.0f confirmed by a second price; accepted", sym, px)
        self.suspect.pop(sym, None)
        self.prices_today += 1
        self.last_good[sym] = (px, now)
        self.last_price_time = now
        return True

    def alert(self, key: str, text: str, every: float = 1800, level=logging.ERROR):
        """Log + Telegram, at most once per `every` seconds for the same problem."""
        log.log(level, text)
        if time.time() - self.alerted.get(key, 0) >= every:
            self.alerted[key] = time.time()
            self.tg.send(("🚨 " if level >= logging.ERROR else "ℹ️ ") + text)

    def watchdog(self, now: dt.datetime):
        """Every 15 s: anything that would make the bot trade wrongly or not at all -> alert."""
        if time.time() - getattr(self, "_last_watch", 0) < 15:
            return
        self._last_watch = time.time()
        if not self.store.healthy:
            self.alert("db", f"Database writes failing: {self.store.last_error}. Trading continues; "
                             "writes are kept in memory and retried.")
        if self.session_state != "open":
            return
        if self.prices_today > 0 and time.time() - self.last_price_time > 60:
            self.alert("prices", f"No prices for {time.time() - self.last_price_time:.0f} s during market hours "
                                 "(stream and backup polling both silent).", every=600)
        n = getattr(self.feed, "__dict__", {}).get("_refusals", 0)
        if n >= 4:
            self.alert("ratelimit", f"Angel has refused candle requests {n} times in a row; spike checks are paused "
                                    "(live prices still trade).", every=3600, level=logging.WARNING)
        for st in self.strats.values():
            e = st.engine
            if e.open_time and e.day == now.date() and e.active and e.active not in e.levels and \
                    now > dt.datetime.combine(now.date(), e.open_time) + dt.timedelta(minutes=30):
                self.alert(f"levels-{st.id}", f"{st.p.label}: no levels yet for {e.active}, so it is not trading.",
                           every=3600)
        # daily messages: all-OK at 09:20, report after the close
        today = now.date().isoformat()
        if now.time() >= dt.time(9, 20) and self.alerted.get("ok-day") != today:
            self.alerted["ok-day"] = today
            lines = []
            for st in self.strats.values():
                lv = st.engine.levels.get(st.engine.active) if st.engine.active else None
                lines.append(f"{st.p.label}: " + (f"buy {lv.buy_entry:.0f} / sell {lv.sell_entry:.0f}" if lv
                                                  else "NO LEVELS") + f" · mentor {st.mentor.get('status', '?')}")
            ok = self.store.healthy and time.time() - self.last_price_time < 60
            self.tg.send(("✅ Bot running" if ok else "⚠️ Bot running with problems") +
                         f" ({self.store.kind} database, {self.tick_count} prices so far)\n" + "\n".join(lines))

    def day_report(self, day: dt.date):
        lines = [f"📊 Day report {day:%d %b}"]
        for st in self.strats.values():
            evs = [e for e in self.store.events(200, ["ENTRY", "TARGET", "STOP", "ROLL_OUT", "ROLL_IN"], st.id)
                   if str(e.get("ts", "")).startswith(day.isoformat())]
            pnl = sum(e.get("pnl") or 0 for e in evs)
            w = st.engine.snapshot()["wallet"]
            pos = st.engine.pos
            lines.append(f"{st.p.label}: {len(evs)} trade events, P/L ₹{pnl:,.0f}, equity ₹{w['equity']:,.0f}, "
                         + (f"holding {'BUY' if pos.side == 1 else 'SELL'} {pos.lots} @ {pos.entry:.0f}" if pos else "flat"))
        warn = self.store.logs(since=f"{day.isoformat()} 00:00", level="WARNING", limit=5000) \
            if self.store.healthy else []
        lines.append(f"Warnings/errors today: {len(warn)} · prices ignored by the price check: {self.rejected}")
        self.tg.send("\n".join(lines))

    NEAR = 0.003                          # 0.3%

    def near_level(self, st: Strat, sym: str) -> bool:
        """True if, in the last few minutes, the price came within 0.3% of any level that can act now:
        today's entries (normal or gap), and the open trade's target and stop-loss."""
        e = st.engine
        levels = []
        lv = e.levels.get(sym)
        if lv and sym == e.active:
            levels += [lv.buy_entry, lv.sell_entry]
            levels += [v for v in (e.gap_entry or {}).values() if isinstance(v, (int, float))]
        if e.pos and e.pos.contract == sym:
            levels += [x for x in (e.pos.target, e.pos.sl) if x]
        if not levels:
            return False
        lo = hi = None
        for k, (h, l) in e.minute_ext.items():               # extremes of the last 6 minutes
            if k[0] == sym and k[1] >= (self.feed.now() - dt.timedelta(minutes=6)).strftime("%H:%M"):
                hi, lo = (h if hi is None else max(hi, h)), (l if lo is None else min(lo, l))
        if hi is None:
            px = e.last_price.get(sym)
            if px is None:
                return True                                    # no price yet: check to be safe
            hi = lo = px
        return any(lo * (1 - self.NEAR) <= x <= hi * (1 + self.NEAR) for x in levels)

    def diagnose_quiet(self, now: dt.datetime) -> str | None:
        """No price since the session opened. One quote request tells us why:
          exchange's last trade is from before this session -> "closed" (holiday / session closed)
          last trade is from this session                    -> market open, our stream is broken: alert, restart it
          Angel does not answer                              -> Angel unreachable: alert
        Asked once a minute at most, starting a minute after 09:00 / 17:00."""
        start = dt.datetime.combine(now.date(), dt.time(17, 0) if now.time() >= dt.time(17, 0) else dt.time(9, 0))
        if now < start + dt.timedelta(minutes=1) or self.mode != "live":
            return None
        if time.time() - getattr(self, "_last_diag", 0) < 60:
            return getattr(self, "_diag", None)
        self._last_diag = time.time()
        tok = next(iter(self.token_to_symbol), None)
        if not tok:
            return None
        try:
            last = self.feed.last_trade_time(tok)
        except Exception as exc:
            self._diag = "unreachable"
            self.alert("angel-down", f"Angel One is not answering ({exc.__class__.__name__}); no prices since "
                                     f"{start:%H:%M}. Will keep trying.", every=1800)
            return self._diag
        if last is None:
            self._diag = None
        elif last < start:
            if getattr(self, "_diag", None) != "closed":
                log.info("Exchange's last trade %s is before %s: MCX is not trading this session", last,
                         start.strftime("%H:%M"))
            self._diag = "closed"
        else:
            self._diag = "stream-broken"
            self.alert("stream-broken", f"MCX is trading (last trade {last:%H:%M:%S}) but the bot gets no prices: "
                                        "restarting the price stream.", every=900)
            self.feed.stop_stream()
            self.feed.start_stream(list(self.token_to_symbol),
                                   lambda tok, px, op=None, hi=None, lo=None: self.ticks.put((tok, px, op, hi, lo)))
        return self._diag

    def retry_missing_levels(self, now: dt.datetime):
        """A product that got no levels at startup (Angel blocked the data) tries again every 5 minutes,
        instead of sitting out the whole day."""
        if time.time() - getattr(self, "_last_level_retry", 0) < 300:
            return
        self._last_level_retry = time.time()
        if getattr(self.feed, "rate_limited", lambda: False)():
            return
        for st in self.strats.values():
            e = st.engine
            if not e.active or e.active in e.levels or e.active not in st.contracts:
                continue
            bars = self.daily_bars(st, e.active, now.date())
            lv = compute_levels(e.active, bars, st.p.normal["B"])
            if lv:
                e.levels[e.active] = lv
                log.info("[%s] Levels found on retry for %s: buy %.0f sell %.0f", st.id, e.active,
                         lv.buy_entry, lv.sell_entry)
                self.store.set(st.k("engine_state"), e.save_state())
            else:
                log.warning("[%s] Still no levels for %s (need 4 days of highs/lows); retrying in 5 min",
                            st.id, e.active)

    # ------------------------------------------------------------------ daily highs / lows
    # Angel's ONE_DAY candles are wrong for some contracts (Gold Ten, silver: off by Rs 1,000-7,000 on
    # 2 Dec 2026). So the bot keeps its OWN daily record: at each session close it saves the exchange's
    # open/high/low/close from the live quote, cross-checked against that day's hourly candles.
    def saved_bars(self, sym):
        return self.store.get(f"bars:{sym}", {})       # {"2026-12-02": [o, h, l, c, source]}

    def record_day(self, st: Strat, sym: str, day: dt.date):
        tok = st.contracts.get(sym, {}).get("token")
        if not tok:
            return
        q = hb = None
        try:
            q = self.feed.quote(tok)
        except Exception as exc:
            log.warning("[%s] Day record %s %s: live quote failed (%s)", st.id, sym, day, exc)
        try:
            hb = self.feed.hourly_bar(tok, day)
        except Exception as exc:
            log.warning("[%s] Day record %s %s: hourly candles failed (%s)", st.id, sym, day, exc)
        bar, src = (q, "quote") if q else (hb, "hourly") if hb else (None, None)
        if not bar:
            log.error("[%s] Day record %s %s: NO DATA (quote and hourly both missing)", st.id, sym, day)
            self.tg.send(f"⚠️ {st.p.label}: could not record {day} high/low for {sym}. Check the log.")
            return
        check = "hourly check: none"
        if q and hb:
            ok = abs(q[1] - hb[1]) <= q[1] * 0.0005 and abs(q[2] - hb[2]) <= q[2] * 0.0005
            check = "hourly check OK" if ok else f"HOURLY MISMATCH: hourly H {hb[1]:.0f} L {hb[2]:.0f}"
            if not ok:
                self.tg.send(f"⚠️ {st.p.label} {day}: quote H {q[1]:.0f} L {q[2]:.0f} vs hourly "
                             f"H {hb[1]:.0f} L {hb[2]:.0f}. Using the quote; please check.")
        d = self.saved_bars(sym)
        d[day.isoformat()] = [*bar, src]
        self.store.set(f"bars:{sym}", dict(sorted(d.items())[-40:]))
        log.info("[%s] Saved %s %s: O %.0f H %.0f L %.0f C %.0f (from %s; %s)", st.id, sym, day,
                 *bar, src, check)

    def daily_bars(self, st: Strat, sym: str, day: dt.date):
        """Bars before `day` for the 4-day / 2-day levels. Order of trust: the bot's own saved record,
        then that day's hourly candles, then (last resort, logged as a warning) Angel's daily candle."""
        tok = st.contracts[sym]["token"]
        saved = self.saved_bars(sym)
        try:
            angel = {b.date: b for b in self.feed.daily_bars(tok, day)}
        except Exception as exc:                  # Angel blocked: work from the bot's own saved days
            log.warning("[%s] %s: Angel daily candles unavailable (%s); using saved days only", st.id, sym, exc)
            angel = {}
        days = sorted(set(angel) | {dt.date.fromisoformat(d) for d in saved if dt.date.fromisoformat(d) < day})[-4:]
        out = []
        for dd in days:
            s = saved.get(dd.isoformat())
            if s:
                out.append((Bar(dd, *s[:4]), s[4]))
                continue
            hb = None
            self.beat(force=True)                 # keep the dashboard's heartbeat alive while preparing
            try:
                if getattr(self.feed, "rate_limited", lambda: False)():
                    raise RuntimeError("Angel rate limit: skipped, the mentor check will flag wrong levels")
                hb = self.feed.hourly_bar(tok, dd)
            except Exception as exc:
                log.warning("[%s] Hourly candles %s %s failed (%s)", st.id, sym, dd, exc)
            if hb:
                out.append((Bar(dd, *hb), "hourly"))
                saved[dd.isoformat()] = [*hb, "hourly"]          # remember it: a restart won't fetch it again
                self.store.set(f"bars:{sym}", dict(sorted(saved.items())[-40:]))
            elif dd in angel:
                out.append((angel[dd], "ANGEL DAILY (unverified)"))
                log.warning("[%s] %s %s: no saved or hourly data, using Angel's daily candle", st.id, sym, dd)
        for b, src in out[-4:]:
            a = angel.get(b.date)
            diff = f" | Angel daily H {a.high:.0f} L {a.low:.0f}" if a and (a.high != b.high or a.low != b.low) else ""
            log.info("[%s] Day %s %s: H %.0f L %.0f (%s)%s", st.id, sym, b.date, b.high, b.low, src, diff)
        bars = [b for b, _ in out]
        if len(bars) >= 4:
            b4, b2 = bars[-4:], bars[-2:]
            hh4, ll4 = max(x.high for x in b4), min(x.low for x in b4)
            log.info("[%s] Levels %s for %s: 4DHH %.0f 4DLL %.0f 2DHH %.0f 2DLL %.0f -> buy %.0f sell %.0f",
                     st.id, sym, day, hh4, ll4, max(x.high for x in b2), min(x.low for x in b2),
                     hh4 * (1 + st.p.normal["B"]), ll4 * (1 - st.p.normal["B"]))
        return bars

    def check_mentor(self, now: dt.datetime):
        """Every 30 s: compare each product's levels with the mentor's latest message of today.
        Any difference -> Telegram alert, shown on the dashboard, and (MENTOR_BLOCK=1, the default)
        no NEW entries for that product today until the numbers agree again. Open trades are still managed."""
        if not self.mentor_feed.enabled or time.time() - self.last_mentor_check < 30:
            return
        self.last_mentor_check = time.time()
        msgs = self.mentor_feed.latest(now.date())
        block = env("MENTOR_BLOCK", "1") == "1"
        for st in self.strats.values():
            e = st.engine
            mine = msgs.get(st.id)
            if not mine or e.day != now.date() or not e.levels:
                if not mine and now.time() >= dt.time(9, 5) and st.mentor.get("status") != "no message":
                    st.mentor = {"status": "no message", "time": now.strftime("%H:%M")}
                    log.warning("[%s] Mentor check: no levels message from the mentor today", st.id)
                continue
            last = mine[-1]                       # the newest message (e.g. NEW LEVELS after a gap)
            diffs = mentor_compare(last, e.snapshot(), st.p.normal, st.p.gap)
            status = "match" if not diffs else "mismatch"
            prev = st.mentor
            st.mentor = {"status": status, "time": now.strftime("%H:%M"), "message": last.get("posted"),
                         "kind": last["kind"], "diffs": diffs}
            if (prev.get("status"), prev.get("diffs"), prev.get("message")) == (status, diffs, last.get("posted")):
                continue                          # nothing new: no repeated alerts
            if diffs:
                log.warning("[%s] Mentor check MISMATCH (%s message %s): %s", st.id, last["kind"],
                            last.get("posted"), " | ".join(diffs))
                self.tg.send(f"⚠️ {st.p.label}: levels differ from the mentor's ({last.get('posted')})\n- "
                             + "\n- ".join(diffs) + ("\nNew entries paused for today." if block else ""))
                if block and not e.entry_block:
                    e.entry_block = "Levels differ from the mentor's: " + "; ".join(diffs)
            else:
                log.info("[%s] Mentor check OK: all levels match the mentor's %s message (%s)", st.id,
                         last["kind"], last.get("posted"))
                if e.entry_block:
                    e.entry_block = None
                    self.tg.send(f"✅ {st.p.label}: levels now match the mentor's. Entries resumed.")
            self.store.set(st.k("engine_state"), e.save_state())

    def run_backup(self, day):
        """Copy the data to Hugging Face in the background (never slows the trading loop)."""
        import threading

        def _go():
            try:
                self.ticklog.flush()
                backup.save_db(ROOT / env("DB_PATH", "data/goldten.db"))
                if day or time.time() - getattr(self, "_last_log_backup", 0) > 3600:   # logs: hourly + at close
                    self._last_log_backup = time.time()
                    if DB_LOG:
                        DB_LOG.flush()
                    backup.save_db(ROOT / env("LOG_DB_PATH", "data/logs.db"), "logs.db.gz")
                if day:
                    backup.save_day(ROOT / env("TICK_DB_PATH", "data/ticks.db"), ROOT / env("LOG_DIR", "logs"), day)
            except Exception as exc:
                log.warning("Backup to Hugging Face failed: %s", exc)
        threading.Thread(target=_go, daemon=True).start()

    def fetch_official15(self, st: Strat, now: dt.datetime):
        """After the first 15 minutes, take the exchange's candle (needed for gap entries / gap stops)."""
        e = st.engine
        if self.mode != "live" or not e.open_time or not e.day:
            return
        O = dt.datetime.combine(e.day, e.open_time)
        if now < O + dt.timedelta(minutes=15, seconds=5):
            return
        need = {c for c in ({e.active} | ({e.pos.contract} if e.pos else set())) if c and c not in e.official15}
        if not need or time.time() - st._last15_try < 10:
            return
        st._last15_try = time.time()
        for sym in need:
            tok = st.contracts.get(sym, {}).get("token")
            try:
                c = self.feed.first15(tok, e.day, e.open_time) if tok else None
            except Exception as exc:
                c = None
                log.warning("[%s] 15-minute candle for %s not available yet (%s)", st.id, sym, exc)
            if c:
                hi, lo, _ = c
                self.ticklog.candle(now, sym, O, 15, hi, lo, "first15")
                own = e.first15.get(sym)
                e.set_official15(sym, hi, lo)
                log.info("[%s] Official 15-minute candle %s: H %.0f L %.0f (own prices: %s)", st.id, sym, hi, lo,
                         f"H {own[0]:.0f} L {own[1]:.0f}" if own else "none")
            elif now >= O + dt.timedelta(minutes=17):
                e.official15.add(sym)           # give up waiting: use the candle from our own prices
                log.warning("[%s] No official 15-minute candle for %s by %s; using own prices", st.id, sym,
                            (O + dt.timedelta(minutes=17)).strftime("%H:%M"))

    def check_candles(self, st: Strat, now: dt.datetime):
        """The live stream sends about one price a second and can miss a short spike. Every minute (and every
        5 minutes as a second check) read the exchange's own candle that just closed and apply any high or
        low the stream missed. At order time (09:10 / 17:10) read 09:00-09:10 first for the gap decision."""
        e = st.engine
        if self.mode != "live" or not e.open_time or not e.day:
            return
        O = dt.datetime.combine(e.day, e.open_time)
        place = O + e.PLACE_AFTER
        if now < O + dt.timedelta(minutes=1, seconds=3):
            return
        if getattr(self.feed, "rate_limited", lambda: False)():
            return                            # Angel asked us to slow down: skip this pass
        if time.time() - getattr(st, "_last_candle_try", 0) < 20:
            return
        st._last_candle_try = time.time()
        for sym in list(st.needed):
            tok = st.contracts.get(sym, {}).get("token")
            if not tok:
                continue
            if e.day_ok.get(sym):
                # the stream's exchange day high/low already cover everything since the open: no candle
                # requests are needed (neither for 09:10 nor for missed spikes)
                if sym not in e.pre_checked and now >= place:
                    e.pre_checked.add(sym)
                    hi, lo = e.pre_ext.get(sym, [None, None])
                    log.info("[%s] Order time: exchange day high %s / low %s for %s (from the stream)", st.id,
                             hi, lo, sym)
                continue
            # Fallback (only if the stream's day high/low are missing or unproven):
            # 1) order-time gap decision: 09:00-09:10 candles (1-min and 5-min)
            if sym not in e.pre_checked and now >= place:
                try:
                    complete = False
                    for mins in (1, 5):
                        got = self.feed.candles(tok, mins, O, place)
                        for s, (h, l) in got.items():
                            self.ticklog.candle(now, sym, s, mins, h, l, "order-time")
                            e.add_candle(now, sym, s, mins, h, l)
                        complete |= (place - dt.timedelta(minutes=mins)) in got   # last candle before 09:10 is out
                    if not complete and now < place + dt.timedelta(seconds=50):
                        continue                      # not published yet: try again in a few seconds
                    e.pre_checked.add(sym)
                    hi, lo = e.pre_ext.get(sym, [None, None])
                    log.info("[%s] Exchange candles %s-%s for %s: high %s low %s", st.id, O.strftime("%H:%M"),
                             place.strftime("%H:%M"), sym, hi, lo)
                except Exception as exc:
                    log.warning("[%s] Order-time candles for %s not available (%s)", st.id, sym, exc)
                    if now >= place + dt.timedelta(minutes=1):
                        e.pre_checked.add(sym)        # placement no longer waits; stream prices are used
            # 2) every closed 1-minute and 5-minute candle since the last one applied -- but only when price
            #    has been near a level: a spike that the stream missed can't reach a level 0.3% away.
            near = self.near_level(st, sym)
            for mins in (1, 5):
                if not near:
                    end = now.replace(second=0, microsecond=0)
                    st.candle_done[(sym, mins)] = end - dt.timedelta(minutes=mins + end.minute % mins)
                    continue
                end = now.replace(second=0, microsecond=0)
                end -= dt.timedelta(minutes=end.minute % mins)
                last = st.candle_done.get((sym, mins))
                start = max(last + dt.timedelta(minutes=mins) if last else end - dt.timedelta(minutes=mins), O)
                if start >= end or now < end + dt.timedelta(seconds=3):
                    continue
                try:
                    got = self.feed.candles(tok, mins, start, end)
                except Exception as exc:
                    log.warning("[%s] %d-min candle %s not available (%s)", st.id, mins, sym, exc)
                    continue
                for s in sorted(got):
                    h, l = got[s]
                    self.ticklog.candle(now, sym, s, mins, h, l, "check")
                    self.handle(st, e.add_candle(now, sym, s, mins, h, l))
                    st.candle_done[(sym, mins)] = s
                if not got and now > end + dt.timedelta(minutes=2):
                    st.candle_done[(sym, mins)] = end - dt.timedelta(minutes=mins)   # skip a candle Angel never sent

    def replay(self, st: Strat, start: dt.datetime, end: dt.datetime):
        from .feed import candles_to_ticks
        merged = []
        for sym, tok in st.tokens().items():
            try:
                if getattr(self.feed, "rate_limited", lambda: False)():
                    raise RuntimeError("Angel rate limit: replay skipped, live prices take over")
                merged += [(t, sym, px) for t, px in candles_to_ticks(self.feed.minute_candles(tok, start, end))]
            except Exception as exc:
                log.warning("[%s] Replay: no 1-minute candles for %s (%s)", st.id, sym, exc)
        merged.sort(key=lambda x: x[0])
        if not merged:
            return
        st.engine.official15.update(st.needed)    # 1-minute candles carry the true highs and lows
        st.engine.pre_checked.update(st.needed)
        log.info("[%s] Replaying %d prices from %s to %s", st.id, len(merged), start.strftime("%H:%M"),
                 end.strftime("%H:%M"))
        for t, sym, px in merged:
            evs = st.engine.on_tick(t, sym, px)
            for e in evs:
                e.note += " [replayed]"
            self.handle(st, evs)
        self.store.set(st.k("engine_state"), st.engine.save_state())

    # ------------------------------------------------------------------ status
    def beat(self, force=False):
        if not force and time.time() - self.last_beat < 3:
            return
        self.last_beat = time.time()
        try:
            self.ticklog.flush()
        except Exception as exc:
            log.warning("Tick log write failed: %s", exc)
        if DB_LOG:
            DB_LOG.flush()
        self.store.flush()                                               # retry any delayed writes
        if backup.enabled() and time.time() - self.last_backup > 600:     # cloud copy every 10 min (no DATABASE_URL)
            self.last_backup = time.time()
            self.run_backup(day=None)
        stream_age = time.time() - getattr(self.feed, "last_stream_tick", 0)
        self.store.set("heartbeat", {
            "market_time": self.feed.now().isoformat(timespec="seconds"),
            "session": self.session_state, "mode": self.mode,
            "feed": "stream" if stream_age < 15 else "polling",
            "stream_age_s": round(stream_age, 1), "ticks": self.tick_count,
            "poll_age_s": round(time.time() - self.last_price_time, 1),
            "db_ok": self.store.healthy, "db_error": self.store.last_error, "db": self.store.kind,
            "rejected_prices": self.rejected,
            "angel_requests": __import__("bot.apicount", fromlist=["COUNTER"]).COUNTER.summary(),
            "strategies": [dict(id=st.id, label=st.p.label, mult=st.p.mult) for st in self.strats.values()],
        })
        for st in self.strats.values():
            snap = st.engine.snapshot()
            snap["mentor"] = st.mentor
            self.store.set(st.k("snapshot"), snap)
            if st.sheets.rows != self.store.get(st.k("sheet_rows"), {}):     # remember which row is which trade
                self.store.set(st.k("sheet_rows"), dict(st.sheets.rows))
            if self.session_state == "open":   # remember how far today has been processed (restart resumes here)
                self.store.set(st.k("engine_state"), st.engine.save_state())
            if time.time() - st.last_equity >= 60 and self.session_state == "open":
                st.last_equity = time.time()
                w = snap["wallet"]
                self.store.add_equity(self.feed.now().isoformat(timespec="minutes"), w["equity"], w["realized"],
                                      snap["unrealized"], w["charges"], st.id)

    # ------------------------------------------------------------------ loop
    def keep_awake(self):
        """Free hosts (Render) sleep after 15 min without visits, which would stop the bot too.
        Visit our own public /healthz every 5 minutes so it never sleeps (RENDER_EXTERNAL_URL is set by Render)."""
        import threading
        url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("KEEP_AWAKE_URL")
        if not url:
            return

        def _loop():
            while True:
                try:
                    requests.get(url.rstrip("/") + "/healthz", timeout=30)
                except Exception as exc:
                    log.warning("Keep-awake ping failed: %s", exc)
                time.sleep(300)
        threading.Thread(target=_loop, daemon=True).start()
        log.info("Keep-awake: pinging %s/healthz every 5 minutes", url.rstrip("/"))

    def run(self):
        log.info("Bot starting in %s mode: %s", self.mode, ", ".join(self.strats))
        self.tg.send(f"Paper bot started ({self.mode}): {', '.join(st.p.label for st in self.strats.values())}")
        while True:
            try:
                self.loop_once()
            except KeyboardInterrupt:
                raise
            except AuthError as exc:
                # Wrong PIN / TOTP / API key: do NOT keep retrying (Angel can lock the account).
                log.error("%s. Fix .env, then: sudo systemctl restart goldten-bot", exc)
                self.tg.send(f"⛔ Paper bot login rejected: {exc}. Fix .env and restart the bot.")
                self.session_state = "login_failed"
                while True:                   # stay up so the dashboard shows the problem
                    self.beat(force=True)
                    time.sleep(10)
            except Exception as exc:
                log.exception("Loop error: %s", exc)
                self.alert("loop-error", f"Paper bot error (retrying every 30 s): {exc}", every=3600)
                self.session_state = "error"
                self.beat(force=True)
                self.prepared_day = None      # re-login and re-prepare on the next pass
                time.sleep(30)

    def loop_once(self):
        now = self.feed.now()
        day = now.date()
        close = session_close(day)
        cal = mcx_expected(day)
        trading_day = day.weekday() < 5 and day not in self.holidays and day not in self.quiet_days \
            and cal != "full"
        if cal == "morning" and now.time() < dt.time(16, 55):
            trading_day = trading_day and False       # morning session closed: start at 16:55 for the evening
            if self.session_state not in ("holiday", "closed") or now.time() >= dt.time(8, 45):
                self.session_state_note = "MCX holiday: morning session closed, evening opens 17:00"
        # No price at all since the open: ask the exchange WHY (one request) -- see diagnose_quiet().
        if trading_day and self.prices_day == day and self.prices_today == 0 and self.session_state == "open":
            verdict = self.diagnose_quiet(now)
            if verdict == "closed":
                if now.time() >= dt.time(17, 0):
                    log.info("MCX did not trade today (exchange's last trade is before today's sessions): "
                             "holiday, stopping for the day")
                    self.quiet_days.add(day)
                    self.feed.stop_stream()
                    self.session_state = "holiday"
                else:
                    self.session_state_note = "MCX morning session closed today; waiting for 17:00"
                self.beat(force=True)
                time.sleep(5)
                return
        # Last fallback if the exchange can't be asked: none by 09:30 -> wait for 17:00; none by 17:30 -> holiday.
        if trading_day and self.prices_day == day and self.prices_today == 0 and self.session_state == "open" \
                and getattr(self, "_diag", None) not in ("stream-broken", "unreachable"):
            if now.time() >= dt.time(17, 30):
                log.info("No prices at all today: treating %s as an exchange holiday", day)
                self.quiet_days.add(day)
                self.feed.stop_stream()
                self.session_state = "holiday"
                self.beat(force=True)
                return
            if dt.time(9, 30) <= now.time() < dt.time(16, 55):
                if self.morning_quiet != day:
                    self.morning_quiet = day
                    log.info("No prices since 09:00: morning session closed today; waiting for 17:00")
                self.session_state_note = "morning session closed; waiting for 17:00"
                self.beat()
                time.sleep(5)
                return
        if not trading_day or now.time() < dt.time(8, 45) or now.time() >= close:
            if self.session_state == "open":
                if trading_day and now.time() >= close and self.mode == "live":
                    for st in self.strats.values():       # save today's exchange high/low/open/close
                        for sym in st.needed:
                            self.record_day(st, sym, day)
                self.feed.stop_stream()
                for st in self.strats.values():
                    self.store.set(st.k("engine_state"), st.engine.save_state())
                    log.info("[%s] Session closed for %s. Equity %.0f", st.id, day,
                             st.engine.snapshot()["wallet"]["equity"])
                self.ticklog.flush(include_open=True)
                if trading_day and now.time() >= close:
                    try:
                        self.day_report(day)
                    except Exception as exc:
                        log.warning("Day report failed: %s", exc)
                    self.run_backup(day=day)            # only without DATABASE_URL: file copies to Hugging Face
            self.session_state = "closed" if trading_day else "holiday"
            self.beat()
            time.sleep(1)
            return
        if self.prepared_day != day:
            self.prepare(day, now)
            self.prices_day, self.prices_today = day, 0

        # drain live prices (one thread handles all strategy logic -> no race conditions)
        got = False
        try:
            for i in range(500):          # a batch, then fall through to the heartbeat
                tok, px, op, hi, lo = self.ticks.get(timeout=0.5) if i == 0 else self.ticks.get_nowait()
                sym = self.token_to_symbol.get(tok)
                if sym and px > 0 and self.accept_price(sym, px):
                    got = True
                    self.tick_count += 1
                    self.ticklog.tick(self.feed.now(), sym, px, "stream")
                    st = self.symbol_to_strat[sym]
                    self.handle(st, st.engine.on_tick(self.feed.now(), sym, px))
                    if hi and lo:       # exchange day high/low: catches spikes between stream updates, no request
                        self.handle(st, st.engine.on_day_extremes(self.feed.now(), sym, op, hi, lo))
        except queue.Empty:
            pass

        # backup: stream silent for 15 s -> poll prices over REST
        if not got and time.time() - getattr(self.feed, "last_stream_tick", 0) > 15 \
                and (self.prices_today > 0 or now.time() < dt.time(9, 30) or now.time() >= dt.time(16, 55)
                     or getattr(self, "_diag", None) == "stream-broken"):
            for tok, sym in self.token_to_symbol.items():
                st = self.symbol_to_strat[sym]
                try:
                    px = self.feed.ltp(sym, tok)
                except Exception as exc:
                    log.warning("[%s] LTP %s failed: %s", st.id, sym, exc)
                    continue
                if not self.accept_price(sym, px):
                    continue
                self.tick_count += 1
                self.ticklog.tick(self.feed.now(), sym, px, "poll")
                self.handle(st, st.engine.on_tick(self.feed.now(), sym, px))
            time.sleep(3)
        for st in self.strats.values():
            self.fetch_official15(st, self.feed.now())
            self.check_candles(st, self.feed.now())
        self.check_mentor(self.feed.now())
        self.retry_missing_levels(self.feed.now())
        self.watchdog(self.feed.now())
        self.beat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", action="store_true", help="use the fake market (no Angel One account needed)")
    ap.add_argument("--speed", type=float, default=600, help="sim only: market seconds per real second")
    args = ap.parse_args()
    setup_logging(ROOT / env("LOG_DIR", "logs"))
    Bot(args.sim, args.speed).run()


if __name__ == "__main__":
    main()
