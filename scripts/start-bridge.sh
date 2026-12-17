#!/usr/bin/env bash
# Runs telegram-ai-bridge with auto-restart (macOS/Linux). Ctrl+C to stop.
# Home folder (.env, projects.json, inbox/, bridge.log): $TELEGRAM_AI_BRIDGE_HOME or the repo root.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="${TELEGRAM_AI_BRIDGE_HOME:-$ROOT}"
PYTHON="$(command -v python3 || command -v python)" || { echo "Python 3.10+ not found on PATH" >&2; exit 1; }

if [ ! -f "$HOME_DIR/.env" ]; then
  echo "Missing $HOME_DIR/.env. Run: PYTHONPATH=\"$ROOT/src\" $PYTHON -m telegram_ai_bridge --init --home \"$HOME_DIR\"" >&2
  exit 1
fi
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

# Keep macOS awake while the bridge runs (no-op elsewhere)
KEEPAWAKE=()
command -v caffeinate >/dev/null 2>&1 && KEEPAWAKE=(caffeinate -i)

trap 'echo "Stopping."; exit 0' INT TERM
while true; do
  ${KEEPAWAKE[@]+"${KEEPAWAKE[@]}"} "$PYTHON" -m telegram_ai_bridge --home "$HOME_DIR"
  echo "Bridge exited with code $?. Restarting in 10s..." >&2
  sleep 10
done
