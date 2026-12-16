#!/usr/bin/env bash
# Sourced by the launchers and by daily_after_close.sh. No secrets here.
# Configuration: ONE file, $ANALYSTS_HOME/config/launchers.env (KEY=VALUE
# shell). A non-empty environment variable always wins over the file.
# Politics (models, budget, timeout) have NO default in code: see
# require_politics. See deploy/README.md for the keys.
ANALYSTS_HOME="${ANALYSTS_HOME:-$HOME/.analysts}"
export ANALYSTS_HOME
CONFIG_FILE="$ANALYSTS_HOME/config/launchers.env"
LOGDIR="$ANALYSTS_HOME/logs"; WORK="$ANALYSTS_HOME/agent-work"
mkdir -p "$LOGDIR" "$WORK"
chmod 700 "$LOGDIR" "$WORK" 2>/dev/null || true
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

LAUNCHER_KEYS="ANALYSTS_BIN ANALYSTS_SRC REGISTRAR_BIN REGISTRAR_HOME \
REGISTRAR_SRC REGISTRAR_NIGHTLY BUNDLES_DIR DATAFEEDER_URL S7_MCP_CONFIG \
S7_CLAUDE_BIN S7_AGY_BIN S7_ANALYST_MODEL S7_COUNSEL_MODEL \
S7_ANALYST_BUDGET_USD S7_TIMEOUT_S S7_ANALYSTS_BIN S7_ANALYSTS_SRC \
S7_DATAFEEDER_URL PGHOST PGPORT"

log_line() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOGDIR/launchers.log"
}
log_prompt() {
  local n head
  n=$(wc -c < "$2" | tr -d ' ')
  head=$(head -c 120 "$2" | tr '\n\r\t' '   ')
  log_line "$1 wake_id=${ANALYSTS_WAKE_ID:-?} bytes=$n head=$head"
}

# 1. remember non-empty environment values, 2. source the file, 3. restore
__k=""; __v=""
for __k in $LAUNCHER_KEYS; do
  __v="${!__k-}"
  if [ -n "$__v" ]; then printf -v "__pre_$__k" '%s' "$__v"; fi
done
if [ -f "$CONFIG_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$CONFIG_FILE"
  set +a
fi
for __k in $LAUNCHER_KEYS; do
  __p="__pre_$__k"
  if [ -n "${!__p-}" ]; then printf -v "$__k" '%s' "${!__p}"; fi
done
unset __k __v __p

# find an executable: command -v, then ~/.local/bin, else the bare name
find_bin() {
  local p
  p="$(command -v "$1" 2>/dev/null)" && { echo "$p"; return; }
  [ -x "$HOME/.local/bin/$1" ] && { echo "$HOME/.local/bin/$1"; return; }
  echo "$1"
}
real_path() {
  python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$1" \
    2>/dev/null || echo "$1"
}

# older S7_* names still work and win over the file
[ -z "${__pre_S7_ANALYSTS_BIN:-}" ] || ANALYSTS_BIN="$__pre_S7_ANALYSTS_BIN"
[ -z "${__pre_S7_ANALYSTS_SRC:-}" ] || ANALYSTS_SRC="$__pre_S7_ANALYSTS_SRC"
[ -z "${__pre_S7_DATAFEEDER_URL:-}" ] || DATAFEEDER_URL="$__pre_S7_DATAFEEDER_URL"

# Paths and binaries (mechanism: derived, never the person's values)
[ -n "${ANALYSTS_BIN:-}" ] || ANALYSTS_BIN="$(command -v analysts 2>/dev/null || true)"
REGISTRAR_HOME="${REGISTRAR_HOME:-$HOME/.registrar}"
BUNDLES_DIR="${BUNDLES_DIR:-$REGISTRAR_HOME/bundles}"
DATAFEEDER_URL="${DATAFEEDER_URL:-http://127.0.0.1:${DATAFEEDER_PORT:-8703}}"
S7_MCP_CONFIG="${S7_MCP_CONFIG:-$ANALYSTS_HOME/claude-mcp.json}"
S7_CLAUDE_BIN="${S7_CLAUDE_BIN:-$(find_bin claude)}"
S7_AGY_BIN="${S7_AGY_BIN:-$(find_bin agy)}"
if [ -z "${ANALYSTS_SRC:-}" ] && [ -n "$ANALYSTS_BIN" ]; then
  # <src>/.venv/bin/analysts -> <src>
  ANALYSTS_SRC="$(dirname "$(dirname "$(dirname "$(real_path "$ANALYSTS_BIN")")")")"
fi
if [ -n "$ANALYSTS_BIN" ] && [ -x "$(dirname "$ANALYSTS_BIN")/python" ]; then
  PY="$(dirname "$ANALYSTS_BIN")/python"
else
  PY="$(command -v python3 2>/dev/null || echo python3)"
fi
export ANALYSTS_BIN ANALYSTS_SRC REGISTRAR_BIN REGISTRAR_HOME BUNDLES_DIR \
  DATAFEEDER_URL S7_MCP_CONFIG S7_CLAUDE_BIN S7_AGY_BIN
# names the Python runner reads
export S7_PILOT_HOME="$ANALYSTS_HOME" S7_ANALYSTS_BIN="$ANALYSTS_BIN"
export S7_ANALYSTS_SRC="${ANALYSTS_SRC:-}" S7_DATAFEEDER_URL="$DATAFEEDER_URL"
export S7_COUNSEL_MODEL="${S7_COUNSEL_MODEL:-}"

# Politics: the person's values, never defaulted. Usage: require_politics KEY...
# Budget is the exception: S7_ANALYST_BUDGET_USD empty/unset means unlimited
# (the launcher omits --max-budget-usd instead of refusing).
require_politics() {
  local k v
  for k in "$@"; do
    v="${!k-}"
    if [ -z "$v" ]; then
      echo "launcher: $k is not set. It is your choice, with no default:" \
        "set it in $CONFIG_FILE (or the environment)." >&2
      log_line "refused: $k not set (see $CONFIG_FILE)"
      exit 2
    fi
  done
}
