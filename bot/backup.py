"""Keep the bot's data safe on Hugging Face (free), because a Space loses its files on restart.

Saved to a PRIVATE Hugging Face dataset (HF_DATA_REPO, e.g. "keerthe2001/goldten-data"):
  goldten.db               trades, wallet, levels, saved daily highs/lows   (every 10 min + at close)
  ticks/YYYY-MM-DD.csv.gz  every stream price and exchange candle of that day (each night)
  logs/YYYY-MM-DD.log.gz   the bot's log for that day                        (each night)

On start (deploy/hf_start.sh) goldten.db is downloaded back, so a restart carries on where it stopped.
With HF_TOKEN / HF_DATA_REPO unset (a normal server or laptop) every function quietly does nothing.

  python -m bot.backup restore     download goldten.db (run before the bot starts)
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import logging
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

log = logging.getLogger("backup")
ROOT = Path(__file__).resolve().parent.parent


def _cfg():
    token, repo = os.getenv("HF_TOKEN"), os.getenv("HF_DATA_REPO")
    return (token, repo) if token and repo else (None, None)


def enabled() -> bool:
    return _cfg()[0] is not None


def _api():
    from huggingface_hub import HfApi
    token, repo = _cfg()
    api = HfApi(token=token)
    api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
    return api, repo


def _upload_bytes(data: bytes, path_in_repo: str, message: str):
    api, repo = _api()
    api.upload_file(path_or_fileobj=io.BytesIO(data), path_in_repo=path_in_repo, repo_id=repo,
                    repo_type="dataset", commit_message=message)


def save_db(db_path: Path):
    """Consistent snapshot of the main SQLite database (safe while the bot is writing)."""
    if not enabled() or not db_path.exists():
        return
    with tempfile.TemporaryDirectory() as d:
        snap = Path(d) / "goldten.db"
        src, dst = sqlite3.connect(db_path), sqlite3.connect(snap)
        with dst:
            src.backup(dst)
        src.close(), dst.close()
        _upload_bytes(snap.read_bytes(), "goldten.db", "database snapshot")
    log.info("Backup: database saved to Hugging Face")


def save_day(ticks_db: Path, log_dir: Path, day: dt.date):
    """That day's raw prices and candles (one gzip CSV) and log lines (one gzip file)."""
    if not enabled():
        return
    d = day.isoformat()
    if ticks_db.exists():
        con = sqlite3.connect(ticks_db)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["table", "ts_or_fetched", "symbol", "price_or_start", "source_or_minutes", "high", "low", "kind"])
        for r in con.execute("SELECT ts, symbol, price, source FROM ticks WHERE ts >= ? AND ts < ? ORDER BY ts",
                             (d, (day + dt.timedelta(days=1)).isoformat())):
            w.writerow(["tick", *r])
        for r in con.execute("SELECT fetched, symbol, start, minutes, high, low, kind FROM candles "
                             "WHERE fetched >= ? AND fetched < ? ORDER BY fetched",
                             (d, (day + dt.timedelta(days=1)).isoformat())):
            w.writerow(["candle", *r])
        con.close()
        _upload_bytes(gzip.compress(buf.getvalue().encode()), f"ticks/{d}.csv.gz", f"prices {d}")
    lines = []
    for f in sorted(log_dir.glob("bot.log*"), reverse=True):     # oldest rotated file first
        try:
            lines += [ln for ln in f.read_text(encoding="utf-8", errors="replace").splitlines() if ln.startswith(d)]
        except OSError:
            pass
    if lines:
        _upload_bytes(gzip.compress("\n".join(lines).encode()), f"logs/{d}.log.gz", f"log {d}")
    log.info("Backup: prices and log for %s saved to Hugging Face", d)


def restore_db(db_path: Path):
    if not enabled():
        return
    from huggingface_hub import hf_hub_download
    token, repo = _cfg()
    try:
        p = hf_hub_download(repo, "goldten.db", repo_type="dataset", token=token, force_download=True)
    except Exception as exc:          # first run: nothing saved yet
        print(f"Restore: no saved database yet ({exc.__class__.__name__}); starting fresh")
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(Path(p).read_bytes())
    print(f"Restore: database downloaded from {repo}")


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    if sys.argv[1:] == ["restore"]:
        restore_db(ROOT / (os.getenv("DB_PATH") or "data/goldten.db"))
    else:
        print(__doc__)
