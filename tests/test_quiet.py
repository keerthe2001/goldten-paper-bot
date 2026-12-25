"""No prices since the open: the bot asks the exchange why, and acts on the answer."""
import datetime as dt

import pytest


class Feed:
    def __init__(self, last=None, fail=False):
        self.last, self.fail, self.restarted = last, fail, 0

    def last_trade_time(self, tok):
        if self.fail:
            raise ConnectionError("timed out")
        return self.last

    def stop_stream(self):
        pass

    def start_stream(self, tokens, cb):
        self.restarted += 1


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.setenv("GOOGLE_CREDS_FILE", "")
    monkeypatch.setenv("TELEGRAM_TOKEN", "")
    from bot.main import Bot
    b = Bot(sim=True, speed=1)
    b.mode = "live"
    b.token_to_symbol = {"T1": "GOLDTEN29JAN27FUT"}
    return b


NOW = dt.datetime(2026, 12, 25, 9, 2)


def test_holiday_last_trade_yesterday(bot):
    bot.feed = Feed(last=dt.datetime(2026, 12, 24, 23, 54, 59))
    assert bot.diagnose_quiet(NOW) == "closed"


def test_market_open_but_stream_broken_restarts_stream(bot):
    bot.feed = Feed(last=dt.datetime(2026, 12, 25, 9, 1, 30))
    assert bot.diagnose_quiet(NOW) == "stream-broken" and bot.feed.restarted == 1


def test_angel_down(bot):
    bot.feed = Feed(fail=True)
    assert bot.diagnose_quiet(NOW) == "unreachable"


def test_not_asked_in_the_first_minute(bot):
    bot.feed = Feed(fail=True)
    assert bot.diagnose_quiet(dt.datetime(2026, 12, 25, 9, 0, 30)) is None
