#!/usr/bin/env bash
# DRY-RUN launcher: reads the wake prompt on stdin, logs its size and first 200 chars.
# Never calls an LLM or the network and files nothing.
LOG="${ANALYSTS_HOME:-$HOME/.analysts}/dryrun.log"
mkdir -p "$(dirname "$LOG")"
P=$(mktemp "${TMPDIR:-/tmp}/dryrun.XXXXXX") || exit 1
cat > "$P"
N=$(wc -c < "$P" | tr -d ' ')
HEAD=$(head -c 200 "$P" | tr '\n\r\t' '   ')
printf '%s wake_id=%s profile=%s bytes=%s head=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${ANALYSTS_WAKE_ID:-?}" "${ANALYSTS_WAKE_PROFILE:-?}" "$N" "$HEAD" >> "$LOG"
rm -f "$P"
echo "dry-run launcher: prompt of $N bytes logged, nothing launched"
exit 0
