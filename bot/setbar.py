"""See or correct the bot's saved daily highs/lows (used for the 4-day and 2-day levels).

  List what is saved:        .venv/bin/python -m bot.setbar SILVERMIC26FEB27FUT
  Correct / add one day:     .venv/bin/python -m bot.setbar SILVERMIC26FEB27FUT 2026-12-01 161258 150588
                             (high then low; optional open and close after them)
The bot reads these at its next morning preparation (or restart: sudo systemctl restart goldten-bot).
"""
import datetime as dt
import sys
from pathlib import Path

from dotenv import load_dotenv

from .store import Store

ROOT = Path(__file__).resolve().parent.parent


def main(argv):
    import os
    load_dotenv(ROOT / ".env")
    if not argv:
        print(__doc__)
        return
    store = Store(ROOT / (os.getenv("DB_PATH") or "data/goldten.db"))
    sym, key = argv[0].upper(), f"bars:{argv[0].upper()}"
    bars = store.get(key, {})
    if len(argv) >= 4:
        day = dt.date.fromisoformat(argv[1]).isoformat()
        h, l = float(argv[2]), float(argv[3])
        o = float(argv[4]) if len(argv) > 4 else (bars.get(day) or [h])[0]
        c = float(argv[5]) if len(argv) > 5 else (bars.get(day) or [0, 0, 0, l])[3]
        old = bars.get(day)
        bars[day] = [o, h, l, c, "manual"]
        store.set(key, dict(sorted(bars.items())))
        print(f"{sym} {day}: was {old}, now H {h:.0f} L {l:.0f} (manual)")
    for d, b in sorted(bars.items())[-10:]:
        print(f"  {d}  O {b[0]:.0f}  H {b[1]:.0f}  L {b[2]:.0f}  C {b[3]:.0f}  ({b[4]})")
    if not bars:
        print(f"  nothing saved yet for {sym}")


if __name__ == "__main__":
    main(sys.argv[1:])
