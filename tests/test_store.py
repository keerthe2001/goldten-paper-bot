"""The memory of the bot: same behaviour on SQLite and PostgreSQL, survives a dropped connection,
and never loses a write when the database is briefly unreachable.

PostgreSQL tests run only when TEST_DATABASE_URL is set (e.g. a local throwaway server)."""
import datetime as dt
import os
import types

import pytest

from bot.store import Store

PG = os.getenv("TEST_DATABASE_URL")
BACKENDS = ["sqlite"] + (["postgres"] if PG else [])


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path):
    if request.param == "postgres":
        s = Store(url=PG)
        for t in ("events", "equity_by_strategy", "kv", "logs", "price_minutes"):
            s.db.run(f"DELETE FROM {t}")
        return s
    return Store(tmp_path / "t.db", url="")


def ev(kind, pnl=0.0):
    return types.SimpleNamespace(ts="2026-12-18T10:00:00", kind=kind, contract="GOLDTEN29JAN27FUT", side=1,
                                 lots=2, price=128000.0, pnl=pnl, charges=12.5, note="test")


def test_state_round_trip(store):
    store.set("engine_state:SILVERMIC", {"pos": {"side": -1, "sl": 161452.0}, "levels": [1, 2]})
    store.set("engine_state:SILVERMIC", {"pos": {"side": -1, "sl": 161000.0}})      # update in place
    assert store.get("engine_state:SILVERMIC") == {"pos": {"side": -1, "sl": 161000.0}}
    assert store.get("missing", {"x": 1}) == {"x": 1}
    v, t = store.get_with_time("engine_state:SILVERMIC")
    assert v and t > 0


def test_events_equity_logs_minutes(store):
    store.add_event(ev("ENTRY"), "GOLDTEN")
    store.add_event(ev("TARGET", 1839.0), "GOLDTEN")
    store.add_event(ev("ENTRY"), "SILVERMIC")
    rows = store.events(10, ["ENTRY", "TARGET"], "GOLDTEN")
    assert [r["kind"] for r in rows] == ["TARGET", "ENTRY"] and rows[0]["pnl"] == 1839.0
    store.add_equity("2026-12-18T10:00", 60000, 0, 10, 12.5, "GOLDTEN")
    store.add_equity("2026-12-18T10:00", 60100, 0, 110, 12.5, "GOLDTEN")              # same minute: updated
    assert [r["equity"] for r in store.equity_curve(strategy="GOLDTEN")] == [60100]
    store.add_logs([("2026-12-18 10:00:00", "INFO", "bot", "hello"), ("2026-12-18 10:00:01", "WARNING", "feed", "slow")])
    assert [r[3] for r in store.logs(level="WARNING")] == ["slow"]
    assert [r[3] for r in store.logs(q="hel")] == ["hello"]
    store.add_minutes([("GOLDTEN29JAN27FUT", "2026-12-18 10:00", "stream", 1, 5, 0.5, 2, 30),
                       ("GOLDTEN29JAN27FUT", "2026-12-18 10:00", "1m", None, 6, 0.4, None, 0)])
    assert {r["source"]: r["high"] for r in store.minutes("GOLDTEN29JAN27FUT", "2026-12-18")} == {"stream": 5, "1m": 6}
    store.prune(90, 30, dt.date(2027, 6, 1))
    assert store.logs() == [] and store.minutes("GOLDTEN29JAN27FUT", "2026-01-01") == []


def test_write_kept_and_retried_when_database_is_down(store):
    real = store.db.run
    calls = {"down": True}

    def flaky(sql, params=(), many=False, fetch=False):
        if calls["down"] and not fetch:
            from bot.db import DBError
            raise DBError("database unreachable: test")
        return real(sql, params, many=many, fetch=fetch)
    store.db.run = flaky
    store.add_event(ev("ENTRY"), "GOLDTEN")
    store.set("engine_state:GOLDTEN", {"pos": "open"})
    assert store.healthy is False and len(store._pending) == 2
    calls["down"] = False
    store.flush()
    assert store.healthy is True and store._pending == []
    assert store.get("engine_state:GOLDTEN") == {"pos": "open"}
    assert len(store.events(10, None, "GOLDTEN")) == 1


@pytest.mark.skipif(not PG, reason="needs TEST_DATABASE_URL")
def test_postgres_reconnects_after_connection_drop():
    s = Store(url=PG)
    s.set("k", 1)
    s.db._con.close()                     # the server dropped us (Supabase pooler restart, network blip)
    s.set("k", 2)
    assert s.get("k") == 2 and s.healthy
