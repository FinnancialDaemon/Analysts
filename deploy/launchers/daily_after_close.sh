#!/usr/bin/env bash
# Daily pass after the US close (cron, Mon-Fri). Decided by the person 2026-11-23: radar table daily, NO Analyst wake;
# Registrar nightly pass (outbox -> ingest -> confirm -> track -> label). No orders, no LLM, no secrets in argv.
# Each step is logged; a failing step does not stop the next one.
# Idea candidates: after the digest `radar enqueue` (the person's rules), then `candidate expire-due` (a clock; runs even when a dependency is down).
# Configuration: $ANALYSTS_HOME/config/launchers.env (see deploy/README.md), read by common.sh; no politics are needed here.
# Dependencies (audit 2026-11-24): the radar reads DataFeeder (127.0.0.1:${DATAFEEDER_PORT:-8703}) which sits on PostgreSQL. The person starts Postgres on
# demand ON PURPOSE, so this script NEVER starts Postgres or a feeder: if one is down it says so (log, digest file, desktop notification when there is one) and exits non-zero.
# The Registrar pass needs Postgres: if it is down it is skipped and recorded, without failing the radar part.
set -u
# cron has a minimal PATH: add the usual places (Homebrew, local, PostgreSQL packages, ~/.local/bin); pg_isready lives in one of them
export PATH="${PATH:-/usr/bin:/bin}:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
for __d in /usr/lib/postgresql/*/bin; do [ -d "$__d" ] && PATH="$PATH:$__d"; done
unset __d
. "$(dirname "$0")/common.sh"
DAY="$(date +%Y%m%d)"
LOG="$LOGDIR/daily_after_close.log"
A="${ANALYSTS_BIN:-}"
say() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG"; }
# Desktop notification when one exists (osascript on macOS, notify-send on a desktop Linux), else only the log line.
notify() {
  say "NOTIFY: $1"
  if command -v osascript >/dev/null 2>&1; then
    osascript -e "display notification \"$1\" with title \"daily_after_close\"" >/dev/null 2>&1 || true
  elif command -v notify-send >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
    notify-send "daily_after_close" "$1" >/dev/null 2>&1 || true
  fi
  return 0
}

say "start"
if [ -z "$A" ] || [ ! -x "$A" ]; then
  say "FAILED: ANALYSTS_BIN is not set or not executable (set it in $CONFIG_FILE)"
  notify "analysts executable not found: see $CONFIG_FILE"
  exit 2
fi
DIG="$LOGDIR/radar_digest_latest.txt"
LASTGOOD="$LOGDIR/radar_digest_last_good.txt"
rc_total=0

# DataFeeder address without a trailing slash or /v1 (launchers.env may carry either form)
DF_BASE="${DATAFEEDER_URL%/}"; DF_BASE="${DF_BASE%/v1}"
# the target of the Postgres check: PGHOST/PGPORT of launchers.env (a cluster the person owns writes its socket folder and port there) or of the
# environment, else localhost:5432. A bare `pg_isready` would ask the client's compiled-in default, which may be another cluster's socket.
pg_up=1; pg_isready -q -t 5 -h "${PGHOST:-localhost}" -p "${PGPORT:-5432}" >/dev/null 2>&1 || pg_up=0
feeder_up=1; curl -fsS -m 5 -o /dev/null "$DF_BASE/v1/health" >/dev/null 2>&1 || feeder_up=0
down=""
[ "$feeder_up" -eq 0 ] && down="datafeeder"
[ "$pg_up" -eq 0 ] && down="${down:+$down, }postgres"

if [ -n "$down" ]; then
  say "radar run FAILED: dependency down ($down): not started on purpose; start it and run 'analysts radar run' by hand (the as_of of a late run is logged as late)"
  printf 'radar not run: dependency down (%s) at %s\nlast good digest is kept in %s\n' "$down" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$LASTGOOD" > "$DIG"
  notify "radar not run: dependency down ($down)"
  rc_total=1
else
  RUNJSON="$LOGDIR/radar_run_$DAY.json"
  if "$A" --home "$ANALYSTS_HOME" radar run > "$RUNJSON" 2>> "$LOG"; then say "radar run ok (json in $RUNJSON)"; else rc=$?; say "radar run FAILED (exit $rc; see $RUNJSON and the lines above)"; rc_total=1; fi
  "$A" --home "$ANALYSTS_HOME" radar digest > "$DIG.tmp" 2>&1; rc=$?
  if [ "$rc" -eq 0 ]; then mv -f "$DIG.tmp" "$DIG"; cp -f "$DIG" "$LASTGOOD"; say "radar digest ok"; else rm -f "$DIG.tmp"; say "radar digest FAILED (exit $rc), kept the last good digest"; fi
  # Idea candidates (2026-11-24): queue the logged date by the person's candidate_signals rules (pure code, DB only, idempotent; unset rules queue nothing
  # and the output says so). No model and NO Analyst wake here: `analysts waker candidates` stays the person's own cron/choice.
  if "$A" --home "$ANALYSTS_HOME" radar enqueue > "$LOGDIR/candidates_enqueue_$DAY.json" 2>> "$LOG"; then say "radar enqueue ok (json in candidates_enqueue_$DAY.json)"; else rc=$?; say "radar enqueue FAILED (exit $rc)"; rc_total=1; fi
fi
# Clock only (DB only, no feeder, no Postgres): queued candidates past candidate_review_ttl_hours and vetted ideas past vetted_idea_ttl_days become expired.
if "$A" --home "$ANALYSTS_HOME" candidate expire-due >> "$LOG" 2>&1; then say "candidate expire-due ok"; else say "candidate expire-due FAILED (exit $?)"; rc_total=1; fi

NIGHTLY="${REGISTRAR_NIGHTLY:-${REGISTRAR_SRC:+$REGISTRAR_SRC/scripts/nightly.sh}}"
if [ "$pg_up" -eq 0 ]; then
  say "nightly SKIPPED: postgres down (the Registrar pass needs it; not started on purpose)"
elif [ -z "$NIGHTLY" ] || [ ! -f "$NIGHTLY" ]; then
  say "nightly FAILED: no nightly script (set REGISTRAR_SRC or REGISTRAR_NIGHTLY in $CONFIG_FILE)"
  rc_total=1
else
  export REGISTRAR_HOME ANALYSTS_HOME BUNDLES_DIR
  export ANALYSTS_BIN="$A"
  [ -n "${REGISTRAR_BIN:-}" ] || REGISTRAR_BIN="$(command -v registrar 2>/dev/null || true)"
  export REGISTRAR_BIN
  # the Registrar reads DATAFEEDER_URL as the API base, which ends in /v1
  if DATAFEEDER_URL="$DF_BASE/v1" bash "$NIGHTLY" >> "$LOG" 2>&1; then say "nightly ok"; else say "nightly FAILED (exit $?)"; fi
fi
say "end"
exit "$rc_total"
