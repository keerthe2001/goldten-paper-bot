"""The MCX futures the bot paper-trades, each with its own rules, size and paper wallet.

Rules come from the course Excel (Gold Fut and Silver Fut sheets):
  Gold, Gold Mini, Gold Ten:          entry 4DHH/4DLL +/- 0.12%, target 1.5%, max stop 1.5%
  Silver, Silver Mini, Silver Micro:  entry 4DHH/4DLL +/- 0.12%, target 2%,   max stop 2%
Each contract's levels come from its OWN daily highs and lows.

mult = rupees per 1 point of price for one lot:
  gold is quoted per 10 g  -> Gold Ten (10 g) 1, Gold Mini (100 g) 10, Gold (1 kg) 100
  silver is quoted per kg  -> Silver Micro (1 kg) 1, Silver Mini (5 kg) 5, Silver (30 kg) 30
capital = the course's money-management sheet for 2 lots.
"""
from __future__ import annotations

from dataclasses import dataclass

GOLD_NORMAL = dict(T=0.015, M=0.015, B=0.0012, sl2_breakeven=False, sl2_days=4)
GOLD_GAP = dict(T=0.0125, M=0.0125, B=0.0012, sl2_breakeven=True, sl2_days=2)
# The Gap Up / Gap Down sheets only say "replace the 4-day high/low with the first 15-minute
# high/low"; no separate silver gap numbers exist, so silver keeps its normal percentages.
SILVER_NORMAL = dict(T=0.02, M=0.02, B=0.0012, sl2_breakeven=False, sl2_days=4)
SILVER_GAP = dict(SILVER_NORMAL)


@dataclass(frozen=True)
class Product:
    id: str            # Angel One scrip-master name, e.g. GOLDTEN, SILVERMIC
    label: str         # shown on the dashboard
    mult: float
    capital: float
    normal: dict
    gap: dict
    sheet_tab: str


PRODUCTS = {p.id: p for p in [
    Product("GOLDTEN", "Gold Ten", 1, 60_000, GOLD_NORMAL, GOLD_GAP, "Gold Ten Fut"),
    Product("GOLDM", "Gold Mini", 10, 400_000, GOLD_NORMAL, GOLD_GAP, "Gold Mini Fut"),
    Product("GOLD", "Gold", 100, 4_000_000, GOLD_NORMAL, GOLD_GAP, "Gold Fut"),
    Product("SILVERMIC", "Silver Micro", 1, 100_000, SILVER_NORMAL, SILVER_GAP, "Silver Micro Fut"),
    Product("SILVERM", "Silver Mini", 5, 400_000, SILVER_NORMAL, SILVER_GAP, "Silver Mini Fut"),
    Product("SILVER", "Silver", 30, 2_400_000, SILVER_NORMAL, SILVER_GAP, "Silver Fut"),
]}


# The products the bot trades. Kept small on purpose: every product adds Angel candle requests,
# and Angel blocks the account when there are too many. Add ids here to trade more.
ACTIVE = ["GOLDTEN", "SILVERMIC"]


def key(pid: str, base: str) -> str:
    """Database key for one product. Gold Ten keeps the original names so its history carries on."""
    return base if pid == "GOLDTEN" else f"{base}:{pid}"
