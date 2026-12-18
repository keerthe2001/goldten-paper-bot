"""The mentor-check: parsing his real Telegram messages and comparing them with the bot's levels."""
import datetime as dt

from bot.mentor import compare, parse
from bot.products import PRODUCTS

SILVERMIC_0212 = """TRADING SECRETS ACADEMY PVT LTD
02/12/2026

SILVER MICRO FUTURES

BUY ( FEB 26  )

ENTRY🪄 - 161452
TARGET🎯 - 164681
STOPLOSS🚫 - 158222

SELL ( FEB 26 )

ENTRY🪄 - 150407
TARGET🎯 - 147399
STOPLOSS🚫 - 153415

ROLLOVER
SELL ( FEB 26 )
HOLDING🪄
STOPLOSS 2🚫 -  161452"""

GOLDM_0212 = """TRADING SECRETS ACADEMY PVT LTD
02/12/2026

GOLD M FUTURES

BUY ( JAN 05 )

ENTRY🪄 - 127641
TARGET🎯 - 129556
STOPLOSS🚫 - 125726

SELL ( JAN 05 )

ENTRY🪄 - 122445
TARGET🎯 - 120608
STOPLOSS🚫 - 124282"""

GOLDTEN_NEW = """TRADING SECRETS ACADEMY PVT LTD
NEW LEVELS

GOLD TEN FUTURES GAP UP ENTRY MISSED, NEW ENTRY CALCULATION

BUY ( DEC 31 )

ENTRY🪄 - 128353
TARGET🎯 - 130278
STOPLOSS🚫 - 126428

ROLLOVER STOPLOSS 2 MISSED

SELL ( DEC 31 )
STOPLOSS 2🚫 - 128353"""


def snap(buy, sell, hh4, ll4, hh2, ll2, T, gap=None, pos=None):
    return dict(levels=dict(buy_entry=buy, sell_entry=sell, buy_target=round(buy * (1 + T)),
                            sell_target=round(sell * (1 - T)), hh4=hh4, ll4=ll4, hh2=hh2, ll2=ll2),
                gap_entry=gap or {"1": None, "-1": None}, position=pos)


def test_parse_daily_message():
    m = parse(SILVERMIC_0212)
    assert m["product"] == "SILVERMIC" and m["date"] == dt.date(2026, 12, 2) and m["kind"] == "daily"
    assert m["buy"] == {"contract": "FEB 26", "entry": 161452, "target": 164681, "sl": 158222}
    assert m["sell"] == {"contract": "FEB 26", "entry": 150407, "target": 147399, "sl": 153415}
    assert m["holding"] == {"side": -1, "contract": "FEB 26", "sl2": 161452}


def test_parse_product_names():
    assert parse(GOLDM_0212)["product"] == "GOLDM"
    assert parse(GOLDTEN_NEW, dt.datetime(2026, 11, 30, 9, 17))["product"] == "GOLDTEN"
    assert parse("Good morning everyone") is None


def test_parse_new_levels_message_uses_post_date():
    m = parse(GOLDTEN_NEW, dt.datetime(2026, 11, 30, 9, 17))
    assert m["kind"] == "new" and m["date"] == dt.date(2026, 11, 30)
    assert m["buy"]["entry"] == 128353 and m["sell"] is None
    assert m["holding"] == {"side": -1, "contract": "DEC 31", "sl2": 128353}


def test_gold_mini_2_dec_matches_exactly():
    """2 Dec 2026: the bot's Gold Mini levels were identical to the mentor's (entries, targets, stops)."""
    p = PRODUCTS["GOLDM"]
    s = snap(127641, 122445, 127488, 122592, 127448, 123700, p.normal["T"])
    assert compare(parse(GOLDM_0212), s, p.normal, p.gap) == []


def test_silver_micro_2_dec_wrong_angel_data_is_caught():
    """2 Dec 2026: Angel's daily candles gave the bot 159,390 / 145,354, and it held a BUY. Must be flagged."""
    p = PRODUCTS["SILVERMIC"]
    s = snap(159390, 145354, 159199, 145529, 159199, 147650, p.normal["T"],
             pos=dict(side=1, sl=153945, lots=1))
    diffs = compare(parse(SILVERMIC_0212), s, p.normal, p.gap)
    text = " | ".join(diffs)
    assert "BUY entry: mentor 161452, bot 159390" in text
    assert "SELL entry: mentor 150407, bot 145354" in text
    assert "position side: mentor SELL, bot BUY" in text


def test_gap_message_when_bot_saw_no_gap_is_caught():
    """30 Nov 2026: the bot missed the gap; the mentor's NEW LEVELS message must expose that."""
    p = PRODUCTS["GOLDTEN"]
    s = snap(128188, 122000, 128034, 122147, 128034, 123000, p.normal["T"])
    diffs = compare(parse(GOLDTEN_NEW, dt.datetime(2026, 11, 30, 9, 17)), s, p.normal, p.gap)
    assert any("BUY gap entry: mentor 128353, bot has no gap level" in d for d in diffs)


def test_gap_level_compared_with_bots_gap_entry():
    p = PRODUCTS["GOLDTEN"]
    s = snap(128188, 122000, 128034, 122147, 128034, 123000, p.normal["T"], gap={"1": 128199 * 1.0012, "-1": None})
    diffs = compare(parse(GOLDTEN_NEW, dt.datetime(2026, 11, 30, 9, 17)), s, p.normal, p.gap)
    assert not any("entry" in d for d in diffs)          # 128,353 matches
    # the mentor's gap target is 1.5% (130,278); the bot's gap rule uses 1.25%: reported, not hidden
    assert any(d.startswith("BUY target: mentor 130278") for d in diffs)


def test_contract_month_difference_is_reported():
    p = PRODUCTS["GOLDM"]
    s = snap(127641, 122445, 127488, 122592, 127448, 123700, p.normal["T"])
    s["active"] = "GOLDM05FEB27FUT"
    assert compare(parse(GOLDM_0212), s, p.normal, p.gap) == ["contract: mentor JAN 05, bot GOLDM05FEB27FUT"]
    s["active"] = "GOLDM05JAN27FUT"
    assert compare(parse(GOLDM_0212), s, p.normal, p.gap) == []
