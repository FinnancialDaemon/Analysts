#!/usr/bin/env bash
# Counsel launcher: Google Antigravity CLI (agy), NO TOOLS design: the host code reads the thesis,
# agy only writes a JSON verdict as text, the host validates it and records it. Prompt arrives on stdin.
# Model and timeout are the person's politics (launchers.env), no default here.
set -u
. "$(dirname "$0")/common.sh"
require_politics S7_COUNSEL_MODEL S7_TIMEOUT_S
[ -n "${ANALYSTS_BIN:-}" ] || { echo "launcher: ANALYSTS_BIN not set in $CONFIG_FILE" >&2; exit 2; }
export S7_TIMEOUT_S
cd "$WORK" || exit 1
exec "$PY" "$HERE/counsel_run.py"
