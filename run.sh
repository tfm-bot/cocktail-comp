#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -d "$SCRIPT_DIR/.git" ]]; then
  DIR="${DIR:-$SCRIPT_DIR}"
else
  DIR="${DIR:-$HOME/cocktail-comp}"
fi

REPO="https://github.com/tfm-bot/cocktail-comp.git"
INTERVAL="${INTERVAL:-30}"
SERVER_PID=""

if [[ ! -d "$DIR/.git" ]]; then
  git clone "$REPO" "$DIR"
else
  git -C "$DIR" pull --ff-only || true
fi

start_server() {
  (cd "$DIR" && exec python3 server.py) &
  SERVER_PID=$!
}

cleanup() {
  [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
  exit 0
}
trap cleanup INT TERM

start_server

while true; do
  sleep "$INTERVAL"
  before=$(git -C "$DIR" rev-parse HEAD)
  git -C "$DIR" pull --ff-only -q || continue
  after=$(git -C "$DIR" rev-parse HEAD)

  if [[ "$before" != "$after" ]]; then
    if git -C "$DIR" diff --name-only "$before" "$after" | grep -q '\.py$'; then
      echo "[sync] Python changed ($before -> $after), restarting server..."
      kill "$SERVER_PID" 2>/dev/null || true
      wait "$SERVER_PID" 2>/dev/null || true
      start_server
    else
      echo "[sync] Updated ($before -> $after), no restart needed."
    fi
  fi
done
