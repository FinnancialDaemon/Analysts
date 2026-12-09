#!/usr/bin/env bash
# Analysts setup wizard: a re-runnable wrapper over the `analysts` CLI (.venv/bin/analysts).
# Mechanism here, politics yours: it prepares the data home and analysts.db and PRINTS the commands for everything that is
# your decision (waker rules, launcher, Lens, limits, settings) and for every token. It creates no token, sets no rule or
# limit, reads no token file and never prints a token. Nothing it prints is run for you except the optional MCP registration.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: ./setup.sh [--home DIR] [--instance NAME] [--non-interactive] [--register-mcp] [--register-mcp-run] [-h]

  --home DIR          data home (default: $ANALYSTS_HOME, else ~/.analysts)
  --instance NAME     instance name (default: the program's own, ANALYSTS_INSTANCE or "default")
  --non-interactive   ask nothing; do only what the flags say (the home and analysts.db are always prepared)
  --register-mcp      print the `claude mcp add analysts ...` command
  --register-mcp-run  also run it, if `claude` is on PATH
  -h, --help          this text

Always done: create the home, <home>/secrets and <home>/notes (mode 700, only when missing), then create analysts.db
through the CLI (`analysts settings show`). Always printed: the settings, waker and token commands for you to run.
USAGE
}

die() { echo "error: $*" >&2; exit 2; }

HOME_ARG=""; INSTANCE_ARG=""; NONINT=0; REG=0; REG_RUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --home) [ $# -ge 2 ] || die "--home needs a directory"; HOME_ARG="$2"; shift ;;
    --instance) [ $# -ge 2 ] || die "--instance needs a name"; INSTANCE_ARG="$2"; shift ;;
    --non-interactive) NONINT=1 ;;
    --register-mcp) REG=1 ;;
    --register-mcp-run) REG=1; REG_RUN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$ROOT/.venv"
AN_BIN="$VENV/bin/analysts"
if [ ! -x "$AN_BIN" ]; then
  echo "error: $AN_BIN not found; run ./install.sh first" >&2
  exit 1
fi

G=()   # global CLI options, placed before the command
[ -n "$HOME_ARG" ] && G+=(--home "$HOME_ARG")
[ -n "$INSTANCE_ARG" ] && G+=(--instance "$INSTANCE_ARG")
an() { "$AN_BIN" ${G[@]+"${G[@]}"} "$@"; }

# the home the program will use, resolved the way it does (config.analysts_home)
if [ -n "$HOME_ARG" ]; then H="$HOME_ARG"
elif [ -n "${ANALYSTS_HOME:-}" ]; then H="$ANALYSTS_HOME"
else H="$HOME/.analysts"; fi
case "$H" in "~"*) H="$HOME${H#\~}" ;; esac
case "$H" in /*) ;; *) H="$PWD/$H" ;; esac
INSTANCE="${INSTANCE_ARG:-${ANALYSTS_INSTANCE:-default}}"

ask() { local p="$1"; printf '%s ' "$p" >&2; REPLY=""; read -r REPLY || true; printf '\n' >&2 2>/dev/null || true; }
yes() { case "$1" in y|Y|yes|YES|Yes) return 0 ;; *) return 1 ;; esac; }

if [ "$NONINT" -eq 0 ]; then
  echo "Analysts setup. Nothing about your politics is chosen for you: those commands are only printed."
  echo
  ask "Print the command that registers the MCP server with Claude Code? (y/N, empty = no):"; yes "$REPLY" && REG=1
  if [ "$REG" -eq 1 ]; then ask "Run that command too, if claude is installed? (y/N):"; yes "$REPLY" && REG_RUN=1; fi
fi

# ---- validate everything before changing anything -----------------------------------------------------------
INSTANCE_RE='^[a-z][a-z0-9_-]{0,19}$'
bad=0
fail() { echo "error: $*" >&2; bad=1; }
[[ "$INSTANCE" =~ $INSTANCE_RE ]] || fail "--instance '$INSTANCE' is not valid (a lowercase letter, then letters, digits, - or _; at most 20)"
[ -n "$H" ] || fail "the data home is empty"
if [ -e "$H" ] && [ ! -d "$H" ]; then fail "$H exists and is not a directory"; fi
[ "$bad" -eq 0 ] || { echo "nothing was changed." >&2; exit 2; }

# ---- apply (mechanism only) ---------------------------------------------------------------------------------
mkdir_private() {  # create the directory (and its parents) if missing; mode 700 only on what this call creates
  local d="$1"
  if [ -d "$d" ]; then echo "exists: $d"; return 0; fi
  local parent; parent="$(dirname "$d")"
  [ -d "$parent" ] || mkdir_private "$parent"
  mkdir -m 700 "$d" && echo "created: $d (mode 700)"
}
echo "== data home $H (instance $INSTANCE)"
mkdir_private "$H"
mkdir_private "$H/secrets"
mkdir_private "$H/notes"
perm="$(stat -c %a "$H" 2>/dev/null || stat -f %Lp "$H")"
case "$perm" in *00) ;; *) echo "note: $H has mode $perm; 700 is advised (chmod 700 $H). Left as it is." ;; esac
an settings show >/dev/null
echo "analysts.db: $H/instances/$INSTANCE/analysts.db (created or already present; no setting was changed)"

# ---- MCP registration ---------------------------------------------------------------------------------------
BIN_CMD="$AN_BIN"; [ ${#G[@]} -gt 0 ] && BIN_CMD="$AN_BIN ${G[*]}"
MCP_ARGS=(${G[@]+"${G[@]}"} mcp)
if [ "$REG" -eq 1 ]; then
  echo "== register the MCP server"
  echo "command: claude mcp add analysts -- $AN_BIN ${MCP_ARGS[*]}"
  if ! "$VENV/bin/python" -c 'import mcp' >/dev/null 2>&1; then echo "note: the mcp package is not installed in .venv (./install.sh without --no-mcp)"; fi
  if [ "$REG_RUN" -eq 1 ]; then
    if command -v claude >/dev/null 2>&1; then claude mcp add analysts -- "$AN_BIN" "${MCP_ARGS[@]}"
    else echo "claude is not on PATH; run the command above where it is installed"; fi
  fi
fi

# ---- print what is yours to run (never run here) ------------------------------------------------------------
tok() { if [ -e "$1" ]; then echo "present"; else echo "missing"; fi; }   # existence only: the file is never read
echo
echo "== token files (this script creates none and reads none; each is created by the service's own CLI, mode 600, never overwritten)"
echo "  $H/secrets/datafeeder.token  [$(tok "$H/secrets/datafeeder.token")]  read by 'analysts mcp'   -> datafeeder tokens create analysts --ttl 30d --file $H/secrets/datafeeder.token"
echo "  $H/secrets/newsfeeder.token  [$(tok "$H/secrets/newsfeeder.token")]  read by 'analysts mcp'   -> newsfeeder tokens create analysts --ttl 30d --file $H/secrets/newsfeeder.token"
echo "  $H/secrets/eventhub.token    [$(tok "$H/secrets/eventhub.token")]  read by 'analysts mcp' (scope read) -> eventhub --instance local tokens create analysts --scopes read --ttl 30d --file $H/secrets/eventhub.token"
echo "  $H/secrets/waker.token       [$(tok "$H/secrets/waker.token")]  read by 'analysts waker run --token-file' (scopes read,ack) -> eventhub --instance local tokens create waker --scopes read,ack --ttl 30d --file $H/secrets/waker.token"
echo "  $H/secrets/eventhub-manual.token  [$(tok "$H/secrets/eventhub-manual.token")]  read by 'analysts idea submit|request' (publish, source manual) -> eventhub --instance local tokens create eventhub-manual --scopes publish --source manual --ttl 30d --file $H/secrets/eventhub-manual.token"
echo "  (run each service's command with that service's own --home/--instance/--port if you changed them; tokens last 30 days by default, 90 at most: renew with 'tokens rotate')"
echo
echo "== your politics: nothing is set, so NOTHING WAKES (examples, not recommendations)"
echo "  limits:    $BIN_CMD settings set debounce_seconds N      (also max_wakes_per_hour, max_wakes_per_day, wake_cost_cents, max_daily_cost_usd)"
echo "  settings:  $BIN_CMD settings set max_counsel_rounds N    (also min_sample_n, proposal_ttl_hours, max_drafts_per_day)"
echo "  rules:     $BIN_CMD waker rules add --topic TOPIC --profile analyst --template user_idea"
echo "  launcher:  $BIN_CMD waker launcher set -- /path/to/launcher ARG ...      (the prompt arrives on stdin)"
echo "  Lens:      $BIN_CMD waker lens set /path/to/lens.txt"
echo "  notes:     put your NAME.md files in $H/notes"
echo
echo "== run the waker (needs $H/secrets/waker.token and every limit set above)"
echo "  foreground (systemd ExecStart; exit 0 on SIGTERM or SIGINT): $BIN_CMD waker run --token-file $H/secrets/waker.token"
echo "  background:                                                   $BIN_CMD waker start --token-file $H/secrets/waker.token   (stop: waker stop; state: waker status)"
echo "  daily scan (cron, once a UTC day):                            $BIN_CMD waker scan"
echo
echo "== summary"
an settings show || true
echo
echo "Re-run this wizard any time: ./setup.sh"
