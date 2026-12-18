"""Cross-check the bot's levels against the mentor's Telegram channel, every trading day.

The mentor posts, around 08:40, one message per product, e.g.

    TRADING SECRETS ACADEMY PVT LTD
    02/12/2026
    SILVER MICRO FUTURES
    BUY ( FEB 26 )   ENTRY - 161452  TARGET - 164681  STOPLOSS - 158222
    SELL ( FEB 26 )  ENTRY - 150407  TARGET - 147399  STOPLOSS - 153415
    ROLLOVER  SELL ( FEB 26 )  HOLDING  STOPLOSS 2 - 161452

and, after a gap, a "NEW LEVELS ... GAP UP ENTRY MISSED, NEW ENTRY CALCULATION" message.

MentorFeed reads the channel through the user's own Telegram account (Telethon, official
client API) in a background thread; it only READS one channel. compare() checks every number
against the bot's own and reports differences. Nothing here places or changes a trade:
main.py decides what to do with a mismatch (alert, and optionally pause new entries).

Settings (secrets on the host):
  TG_API_ID, TG_API_HASH   from my.telegram.org -> API development tools
  TG_SESSION               login string made once with:  python -m bot.tg_login
  TG_LEVELS_CHANNEL        the channel's @username, numeric id, or exact title
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
import time

log = logging.getLogger("mentor")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

PRODUCT_NAMES = [            # longest names first so "GOLD TEN" is not read as "GOLD"
    ("GOLD TEN", "GOLDTEN"), ("GOLDTEN", "GOLDTEN"), ("GOLD MINI", "GOLDM"), ("GOLD M", "GOLDM"),
    ("GOLDM", "GOLDM"), ("SILVER MICRO", "SILVERMIC"), ("SILVERMIC", "SILVERMIC"),
    ("SILVER MINI", "SILVERM"), ("SILVERM", "SILVERM"), ("GOLD", "GOLD"), ("SILVER", "SILVER"),
]
_NUM = r"(\d[\d,]*(?:\.\d+)?)"


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse(text: str, posted: dt.datetime | None = None) -> dict | None:
    """One mentor message -> dict, or None if it is not a levels message.

    {"date": date, "product": "SILVERMIC", "kind": "daily" | "new",
     "buy":  {"contract": "FEB 26", "entry": 161452, "target": 164681, "sl": 158222},
     "sell": {...}, "holding": {"side": -1, "contract": "FEB 26", "sl2": 161452}}
    """
    if not text:
        return None
    up = text.upper()
    product = None
    m = re.search(r"([A-Z ]+?)\s+FUTURES", up)
    if m:
        name = " ".join(m.group(1).split())
        for label, pid in PRODUCT_NAMES:
            if name.endswith(label):
                product = pid
                break
    if not product:
        return None
    dm = re.search(r"(\d{2})/(\d{2})/(\d{4})", up)
    if dm:
        date = dt.date(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))
    elif posted:
        date = posted.astimezone(IST).date() if posted.tzinfo else posted.date()
    else:
        return None
    out = {"date": date, "product": product, "kind": "new" if "NEW LEVELS" in up or "NEW ENTRY" in up else "daily",
           "buy": None, "sell": None, "holding": None}

    section, in_roll = None, False
    for raw in up.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("ROLLOVER"):
            in_roll = True
            section = None
            continue
        side_m = re.match(r"(BUY|SELL)\s*\(\s*([A-Z]{3}\s*\d{1,2})\s*\)", line)
        if side_m:
            side = 1 if side_m.group(1) == "BUY" else -1
            contract = " ".join(side_m.group(2).split())
            if in_roll:
                out["holding"] = {"side": side, "contract": contract, "sl2": None}
                section = "holding"
            else:
                section = "buy" if side == 1 else "sell"
                out[section] = {"contract": contract, "entry": None, "target": None, "sl": None}
            continue
        nm = re.search(r"-\s*" + _NUM, line)
        if not nm or section is None:
            continue
        val = _num(nm.group(1))
        if section == "holding":
            if "STOPLOSS" in line or "SL" in line:
                out["holding"]["sl2"] = val
        elif "ENTRY" in line:
            out[section]["entry"] = val
        elif "TARGET" in line:
            out[section]["target"] = val
        elif "STOPLOSS" in line:
            out[section]["sl"] = val
    if not (out["buy"] or out["sell"] or out["holding"]):
        return None
    return out


def _close(a, b, tol):
    return a is not None and b is not None and abs(a - b) <= tol


def expected_sl1(side, entry, levels, normal):
    """The bot's stop-loss 1 for an entry at `entry`: max loss M%, or the 2-day level +/- B, whichever is closer."""
    if side == 1:
        return max(entry * (1 - normal["M"]), levels["ll2"] * (1 - normal["B"]))
    return min(entry * (1 + normal["M"]), levels["hh2"] * (1 + normal["B"]))


def compare(msg: dict, snap: dict, normal: dict, gap: dict, tol: float = 2.0) -> list[str]:
    """Differences between a parsed mentor message and the bot's snapshot (empty list = all match).
    tol: allowed difference in price points (the mentor rounds to whole numbers)."""
    diffs = []
    lv = snap.get("levels") or {}
    g = snap.get("gap_entry") or {}
    if not lv:
        return ["bot has no levels yet"]
    active = (snap.get("active") or "").upper()
    for key in ("buy", "sell"):         # same contract month? mentor writes e.g. "DEC 31", symbol has "31DEC26"
        c = (msg.get(key) or {}).get("contract")
        if c and active:
            mon, day = c.split()[0], c.split()[-1].zfill(2)
            if f"{day}{mon}" not in active:
                diffs.append(f"contract: mentor {c}, bot {active}")
            break
    for side, key in ((1, "buy"), (-1, "sell")):
        m = msg.get(key)
        if not m or m.get("entry") is None:
            continue
        name = "BUY" if side == 1 else "SELL"
        bot_gap = g.get(str(side))
        if msg["kind"] == "new" or isinstance(bot_gap, (int, float)):
            # gap level: the bot's must exist and match
            if not isinstance(bot_gap, (int, float)):
                diffs.append(f"{name} gap entry: mentor {m['entry']:.0f}, bot has no gap level "
                             f"({'still waiting' if bot_gap == 'wait' else 'no gap seen'})")
                continue
            entry = bot_gap
            target = entry * (1 + gap["T"]) if side == 1 else entry * (1 - gap["T"])
            params = gap
        else:
            entry = lv.get("buy_entry" if side == 1 else "sell_entry")
            target = lv.get("buy_target" if side == 1 else "sell_target")
            params = normal
        if not _close(m["entry"], entry, tol):
            diffs.append(f"{name} entry: mentor {m['entry']:.0f}, bot {entry:.0f} ({entry - m['entry']:+.0f})")
        if m.get("target") is not None and not _close(m["target"], target, tol):
            diffs.append(f"{name} target: mentor {m['target']:.0f}, bot {target:.0f} ({target - m['target']:+.0f})")
        if m.get("sl") is not None and lv.get("ll2") is not None:
            sl = expected_sl1(side, entry, lv, params)
            if not _close(m["sl"], sl, tol):
                diffs.append(f"{name} stop-loss: mentor {m['sl']:.0f}, bot {sl:.0f} ({sl - m['sl']:+.0f})")
    h = msg.get("holding")
    if h:
        pos = snap.get("position")
        if not pos:
            diffs.append(f"mentor HOLDING {'BUY' if h['side'] == 1 else 'SELL'}, bot has no position")
        else:
            if pos["side"] != h["side"]:
                diffs.append(f"position side: mentor {'BUY' if h['side'] == 1 else 'SELL'}, "
                             f"bot {'BUY' if pos['side'] == 1 else 'SELL'}")
            if h.get("sl2") is not None and not _close(h["sl2"], pos.get("sl"), tol):
                diffs.append(f"stop-loss 2: mentor {h['sl2']:.0f}, bot {pos.get('sl') or 0:.0f}")
    return diffs


class MentorFeed:
    """Background reader of the mentor's channel. Call latest(day) from the main thread."""

    POLL = 60            # seconds between reads

    def __init__(self):
        self.api_id = os.getenv("TG_API_ID")
        self.api_hash = os.getenv("TG_API_HASH")
        self.session = os.getenv("TG_SESSION")
        self.channel = os.getenv("TG_LEVELS_CHANNEL")
        self.enabled = all([self.api_id, self.api_hash, self.session, self.channel])
        self._lock = threading.Lock()
        self._msgs: dict[int, dict] = {}          # telegram message id -> parsed message
        self.last_ok: float = 0.0
        self.error: str | None = None
        if self.enabled:
            threading.Thread(target=self._run, daemon=True, name="mentor-feed").start()

    def latest(self, day: dt.date) -> dict[str, list[dict]]:
        """{product: [messages of `day`, oldest first]}"""
        with self._lock:
            msgs = [m for _, m in sorted(self._msgs.items()) if m["date"] == day]
        out: dict[str, list[dict]] = {}
        for m in msgs:
            out.setdefault(m["product"], []).append(m)
        return out

    def _run(self):
        import asyncio
        asyncio.run(self._main())

    async def _main(self):
        import asyncio
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(self.session), int(self.api_id), self.api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            self.error = "Telegram login string is not valid any more: run python -m bot.tg_login again"
            log.error(self.error)
            return
        entity = await self._find_channel(client)
        if entity is None:
            return
        log.info("Mentor feed: reading %s every %d s", getattr(entity, "title", self.channel), self.POLL)
        while True:
            try:
                today = dt.datetime.now(IST).date()
                got = 0
                async for msg in client.iter_messages(entity, limit=60):
                    if msg.date.astimezone(IST).date() < today - dt.timedelta(days=1):
                        break
                    p = parse(msg.message or "", msg.date)
                    if p:
                        p["posted"] = msg.date.astimezone(IST).strftime("%H:%M")
                        p["msg_id"] = msg.id
                        with self._lock:
                            if msg.id not in self._msgs:
                                got += 1
                            self._msgs[msg.id] = p
                if got:
                    log.info("Mentor feed: %d new level message(s)", got)
                self.last_ok, self.error = time.time(), None
            except Exception as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                log.warning("Mentor feed read failed: %s", self.error)
            await asyncio.sleep(self.POLL)

    async def _find_channel(self, client):
        ch = self.channel.strip()
        try:
            if ch.startswith("@") or "t.me/" in ch:
                return await client.get_entity(ch)
            # a fresh login knows no ids yet, so look through the chats: match the id written with or
            # without the "-100" prefix / minus sign, or the exact title
            digits = ch.lstrip("-")
            want = {digits, digits[3:] if digits.startswith("100") else digits, "100" + digits} \
                if digits.isdigit() else set()
            async for d in client.iter_dialogs():
                ids = {str(d.id).lstrip("-"), str(getattr(d.entity, "id", ""))}
                if (want & ids) or (d.name or "").strip().lower() == ch.lower():
                    return d.entity
        except Exception as exc:
            self.error = f"channel {ch!r}: {exc}"
            log.error("Mentor feed: cannot open channel %r (%s)", ch, exc)
            return None
        self.error = f"channel {ch!r} not found among your chats"
        log.error("Mentor feed: %s", self.error)
        return None
