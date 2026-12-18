"""Bot-level safety checks: bad price prints are ignored, real moves are accepted, and candle checks run
only near a level."""
import datetime as dt
import os

import pytest


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.setenv("GOOGLE_CREDS_FILE", "")
    monkeypatch.setenv("TELEGRAM_TOKEN", "")
    from bot.main import Bot
    return Bot(sim=True, speed=1)


def test_single_bad_print_is_ignored(bot):
    assert bot.accept_price("X", 128000)
    assert not bot.accept_price("X", 140000)           # +9% within a second: a bad print
    assert bot.accept_price("X", 128050)               # back to normal: fine
    assert bot.rejected == 1


def test_real_big_move_is_accepted_when_confirmed(bot):
    assert bot.accept_price("X", 128000)
    assert not bot.accept_price("X", 131000)           # +2.3%: suspicious at first
    assert bot.accept_price("X", 131100)               # second price confirms the move
    assert bot.last_good["X"][0] == 131100


def test_candle_checks_only_near_a_level(bot):
    st = bot.strats["GOLDTEN"]
    e = st.engine
    from bot.strategy import Levels
    sym = "GOLDTEN29JAN27FUT"
    e.active = sym
    e.levels[sym] = Levels(sym, 130000, 124000, 129000, 125000)      # buy ~130,156, sell ~123,851
    e.last_price[sym] = 127000                                         # 2.4% from the buy: far
    assert not bot.near_level(st, sym)
    e.last_price[sym] = 129900                                         # 0.2% below the buy: near
    assert bot.near_level(st, sym)
