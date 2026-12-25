"""Counts every request the bot sends to Angel One, by type, so we know the real numbers.

Every call goes through SmartConnect._request(route, ...); install() wraps it on the bot's client.
The live price stream (WebSocket) is one connection, not requests, so it is not counted here.

  summary() -> {"last_min": {...}, "last_hour": {...}, "today": {...}, "peak_per_min": n,
                "refused_today": n}
"""
from __future__ import annotations

import collections
import datetime as dt
import threading
import time

ROUTE_NAMES = {
    "api.candle.data": "candles",
    "api.market.data": "quote",
    "api.ltp.data": "ltp",
    "api.login": "login",
    "api.token": "token",
    "api.user.profile": "profile",
    "api.search.scrip": "search",
}


class ApiCounter:
    def __init__(self):
        self._lock = threading.Lock()
        self.recent: collections.deque = collections.deque()     # (time, kind) for the last hour
        self.day = dt.date.today()
        self.today: collections.Counter = collections.Counter()
        self.refused_today = 0
        self.peak_per_min = 0

    def record(self, route: str, refused: bool = False):
        kind = ROUTE_NAMES.get(route, route)
        now = time.time()
        with self._lock:
            if dt.date.today() != self.day:
                self.day, self.today, self.refused_today, self.peak_per_min = dt.date.today(), \
                    collections.Counter(), 0, 0
            self.recent.append((now, kind))
            while self.recent and now - self.recent[0][0] > 3600:
                self.recent.popleft()
            self.today[kind] += 1
            if refused:
                self.refused_today += 1
            last_min = sum(1 for t, _ in self.recent if now - t <= 60)
            self.peak_per_min = max(self.peak_per_min, last_min)

    def summary(self) -> dict:
        now = time.time()
        with self._lock:
            lm = collections.Counter(k for t, k in self.recent if now - t <= 60)
            lh = collections.Counter(k for t, k in self.recent)
            return {"last_min": dict(lm), "last_hour": dict(lh), "today": dict(self.today),
                    "total_today": sum(self.today.values()), "peak_per_min": self.peak_per_min,
                    "refused_today": self.refused_today}


COUNTER = ApiCounter()


def install(api):
    """Wrap one SmartConnect instance so each request is counted (refusals too)."""
    orig = getattr(api, "_request", None)
    if orig is None:              # a stand-in client (tests): nothing to count
        return api

    def counted(route, method, parameters=None):
        try:
            res = orig(route, method, parameters)
        except Exception as exc:
            COUNTER.record(route, refused="access rate" in str(exc).lower())
            raise
        COUNTER.record(route)
        return res
    api._request = counted
    return api
