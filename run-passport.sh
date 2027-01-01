#!/usr/bin/env bash
# Try Buyer Passport on this computer: a demo store that takes passports, and a test sign-in for it.
#
#   ./run-passport.sh            start both; the first run seeds a separate demo store
#   ./run-passport.sh --reset    wipe that store and its test sign-ins, and start again
#
# Open http://localhost:8600 to pick who you are, and connect Claude Code as it says below. This is a local
# stand-in, not the real registry. It uses its own database, so ./run.sh and its store are not touched.
set -euo pipefail
cd "$(dirname "$0")"

STORE_PORT="${STORE_PORT:-8401}"
SIGNIN_PORT="${SIGNIN_PORT:-8600}"
DB=passport-demo.db
KEYS=.demo-keys

command -v uv >/dev/null || { echo "This needs uv: https://docs.astral.sh/uv/getting-started/installation/" >&2; exit 1; }
uv sync -q
mkdir -p "$KEYS" && chmod 700 "$KEYS"

if [[ "${1:-}" == "--reset" ]]; then
  rm -f "$DB" "$DB-shm" "$DB-wal" "$KEYS/passport-operator.key" "$KEYS/passport-signin.json"
fi

if [[ ! -f "$DB" ]]; then
  uv run -q proposal-store seed --db "$DB"
  (umask 077 && uv run -q proposal-store create-operator-key --db "$DB" > "$KEYS/passport-operator.key")
fi

export PROPOSAL_STORE_PASSPORT_ISSUER="http://localhost:$SIGNIN_PORT"
export PROPOSAL_STORE_PASSPORT_URL="http://localhost:$STORE_PORT"

echo
echo "  Store console       http://localhost:$STORE_PORT   (key in $KEYS/passport-operator.key)"
echo "  Sign in             http://localhost:$SIGNIN_PORT"
echo "  Connect Claude Code, in .mcp.json:"
echo "    {\"mcpServers\": {\"passport-test\": {\"type\": \"http\", \"url\": \"http://localhost:$SIGNIN_PORT/mcp\","
echo "      \"headersHelper\": \"cat '$PWD/$KEYS/passport-header.json'\"}}}"
echo

uv run -q python -m proposal_store.testing.passport_signin \
  --port "$SIGNIN_PORT" --store "$PROPOSAL_STORE_PASSPORT_URL" --state "$KEYS/passport-signin.json" &
SIGNIN=$!
trap 'kill "$SIGNIN" 2>/dev/null || true' EXIT
uv run -q proposal-store serve --db "$DB" --port "$STORE_PORT"
