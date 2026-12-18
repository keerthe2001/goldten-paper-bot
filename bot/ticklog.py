"""Price record: 1-minute OHLC of everything the bot sees, in the database (table price_minutes).

  source "stream"  built from the live WebSocket prices (and REST polling when the stream is quiet)
  source "1m"/"5m"/"15m"  exchange candles the bot read from Angel (1-minute checks, 9:10 check, 9:15 candle)

Comparing "stream" with "1m" for the same minute shows exactly what the live feed missed.
Kept PRICE_DAYS (default 365) days; about 2 x 900 rows a day for two products.
"""
from __future__ import annotations

import datetime as dt


class TickLog:
    def __init__(self, store):
        self.store = store
        self.cur: dict = {}          # symbol -> [minute, o, h, l, c, n] for the minute in progress
        self.out: list = []

    def tick(self, ts: dt.datetime, symbol: str, price: float, source: str = "stream"):
        minute = ts.strftime("%Y-%m-%d %H:%M")
        c = self.cur.get(symbol)
        if c and c[0] == minute:
            c[2], c[3], c[4], c[5] = max(c[2], price), min(c[3], price), price, c[5] + 1
            return
        if c:
            self.out.append((symbol, c[0], "stream", *c[1:]))
        self.cur[symbol] = [minute, price, price, price, price, 1]

    def candle(self, fetched: dt.datetime, symbol: str, start: dt.datetime, minutes: int,
               high: float, low: float, kind: str):
        self.out.append((symbol, start.strftime("%Y-%m-%d %H:%M"), f"{minutes}m", None, high, low, None, 0))

    def flush(self, include_open: bool = False):
        rows, self.out = self.out, []
        if include_open:             # also save the minute still in progress (session close)
            rows += [(s, c[0], "stream", *c[1:]) for s, c in self.cur.items()]
        self.store.add_minutes(rows)

    def prune(self, keep_days: int, today: dt.date):
        pass                         # done by Store.prune with the logs (one place)
