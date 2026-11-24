#!/usr/bin/env bash
# render_claude_mcp.sh ANALYSTS_BIN ANALYSTS_HOME OUTFILE
# Writes the Analyst's claude-mcp.json: only the analysts MCP server.
# No secrets: the server reads its own token files under ANALYSTS_HOME.
set -eu
if [ "$#" -ne 3 ]; then
  echo "usage: render_claude_mcp.sh ANALYSTS_BIN ANALYSTS_HOME OUTFILE" >&2
  exit 2
fi
mkdir -p "$(dirname "$3")"
tmp="$(mktemp "$3.XXXXXX")"
python3 - "$1" "$2" > "$tmp" <<'PY'
import json
import sys

cfg = {"mcpServers": {"analysts": {
    "command": sys.argv[1], "args": ["--home", sys.argv[2], "mcp"]}}}
print(json.dumps(cfg))
PY
mv -f "$tmp" "$3"
chmod 644 "$3"
