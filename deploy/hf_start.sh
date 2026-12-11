#!/usr/bin/env bash
# Start script for a free cloud host (Render or Hugging Face): restore data, then run the bot (auto-restart) and the dashboard.
# Settings come from the Space's "Variables and secrets" (never from files in the repo).
cd "$(dirname "$0")/.."
mkdir -p data logs secrets

# Google service-account key: paste the whole JSON into the secret GOOGLE_CREDS_JSON
if [ -n "${GOOGLE_CREDS_JSON:-}" ]; then
  printf '%s' "$GOOGLE_CREDS_JSON" > secrets/google.json
  export GOOGLE_CREDS_FILE=secrets/google.json
fi

python -m bot.backup restore            # bring back trades, wallet, levels and saved highs/lows

( while true; do                        # the bot: restarts itself 10 s after any crash
    python -m bot.main
    echo "bot exited, restarting in 10 s"; sleep 10
  done ) &

exec uvicorn api.main:app --host 0.0.0.0 --port "${PORT:-7860}"   # Render sets PORT
