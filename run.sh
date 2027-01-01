#!/usr/bin/env bash
# Run the Proposal Store (Python) with demo data. The console opens at http://127.0.0.1:8400.
#
#   ./run.sh            start; the first run seeds a demo store and mints its keys
#   ./run.sh --reset    wipe the demo store and seed it again
#
# Settings live in .env (made from .env.example on first run); see that file for each one.
# PORT (8400) and DB (demo.db) pick the port and database. A PROPOSAL_STORE_* variable set in the
# environment wins over .env, e.g. PROPOSAL_STORE_AGENT= ./run.sh runs once with no agent.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8400}"
DB="${DB:-demo.db}"
KEYS=.demo-keys

[[ -f .env ]] || { cp .env.example .env && echo "Made .env from .env.example; edit it to change settings."; }

command -v uv >/dev/null || { echo "This needs uv: https://docs.astral.sh/uv/getting-started/installation/" >&2; exit 1; }
uv sync -q

if [[ "${1:-}" == "--reset" ]]; then
  rm -f "$DB" "$DB-shm" "$DB-wal"
  rm -rf "$KEYS"
fi

if [[ ! -f "$DB" ]]; then
  uv run -q proposal-store seed --db "$DB" --no-activity
  mkdir -p "$KEYS" && chmod 700 "$KEYS"
  uv run -q proposal-store create-operator-key --db "$DB" > "$KEYS/operator.key"
  chmod 600 "$KEYS"/*.key
fi

echo
echo "  Proposal Store console   http://127.0.0.1:$PORT"
if [[ -f "$KEYS/operator.key" ]]; then
  echo "  Console key              $(cat "$KEYS/operator.key")"
  echo "  To try it as a buyer, use ./run-passport.sh"
else
  echo "  No demo keys for $DB. Run ./run.sh --reset for a fresh demo store with keys."
fi
echo

exec uv run -q proposal-store serve --db "$DB" --port "$PORT"
