#!/usr/bin/env bash
# Analyst launcher: Claude Code CLI in print mode. Prompt on stdin. Deny by default.
#  - run from the neutral dir $ANALYSTS_HOME/agent-work (no CLAUDE.md, no repo)
#  - --tools Bash,Write  : Bash plus Write, and Write is allowed ONLY under the scratch dir $WORK (no Edit/Read/Web*/Task...)
#  - --allowedTools      : the analysts MCP server and exactly the analysts commands of the Analyst (agents/analyst.md matrix)
#  - --disallowedTools   : belt and braces (explicit denies, also win over allows)
#  - --permission-mode dontAsk + --permission-prompts none : anything not allowed is refused, nobody is asked
#  - --strict-mcp-config + --mcp-config : only the analysts MCP server
#  - --setting-sources project : no user-level settings (permissive rules) are loaded; the neutral dir has none
#  - --no-session-persistence, --disable-slash-commands, --model (--max-budget-usd only when set)
# Model, budget and timeout are the person's politics (launchers.env), no default here.
# Budget is optional: empty/unset S7_ANALYST_BUDGET_USD means unlimited (no cap, the flag is omitted).
# No secrets in argv. An optional OAuth token file is exported inside this script's environment only.
set -u
. "$(dirname "$0")/common.sh"
require_politics S7_ANALYST_MODEL S7_TIMEOUT_S
[ -n "${ANALYSTS_BIN:-}" ] || { echo "launcher: ANALYSTS_BIN not set in $CONFIG_FILE" >&2; exit 2; }
SRC="${S7_ANALYSTS_SRC:-}"
[ -f "$SRC/agents/analyst.md" ] || { echo "launcher: no agents/analyst.md under ANALYSTS_SRC ($SRC); set ANALYSTS_SRC in $CONFIG_FILE" >&2; exit 2; }
CLAUDE_BIN="$S7_CLAUDE_BIN"
MODEL="$S7_ANALYST_MODEL"
BUDGET="$S7_ANALYST_BUDGET_USD"
TIMEOUT_S="$S7_TIMEOUT_S"
MCP_CFG="$S7_MCP_CONFIG"
cd "$WORK" || exit 1
P=$(mktemp "${TMPDIR:-/tmp}/s7an.XXXXXX") || exit 1; trap 'rm -f "$P"' EXIT
cat > "$P"
[ -s "$P" ] || { log_line "analyst: empty prompt"; exit 2; }
log_prompt analyst "$P"
# optional: `claude setup-token` token kept in a mode-600 file (a keychain may be unreachable from a background process)
if [ -f "$ANALYSTS_HOME/secrets/claude_oauth" ]; then CLAUDE_CODE_OAUTH_TOKEN="$(cat "$ANALYSTS_HOME/secrets/claude_oauth")"; export CLAUDE_CODE_OAUTH_TOKEN; fi
# system prompt: the agent file body (after the front matter) + the two skills; MCP tool names differ in Claude Code
body() { awk 'BEGIN{n=0} /^---[ \t]*$/ {n++; next} n>=2 {print}' "$1"; }
SYS="$(body "$SRC/agents/analyst.md")

In this host the MCP tools are named mcp__analysts__<tool> (for example mcp__analysts__thesis_get). The only shell commands you may run are analysts thesis ..., analysts report ..., analysts study event-return ... (read-only base rates; --condition-on symbol|benchmark is a required argument), analysts candidate list|show|review ... (the radar's idea queue: review drops with a reason or links your thesis draft; only code vets) and analysts calc reward-risk|pct-change|expected-value|score-total|atr-multiple ... (use calc for every number). JSON for a thesis goes through a FILE: write it with the Write tool inside your working directory, then analysts thesis draft --file NAME.json. A report body: write NAME.txt, then analysts report save --kind K --title T --file NAME.txt. No heredocs or pipes. The skills follow as text; do not look for skill files.

$(cat "$SRC/skills/analyst/SKILL.md")

$(cat "$SRC/skills/thesis/SKILL.md")"
ALLOW="mcp__analysts,Edit(/$WORK/*),Bash(analysts thesis draft *),Bash(analysts thesis revise *),Bash(analysts thesis request-counsel *),Bash(analysts thesis withdraw *),Bash(analysts thesis shelve *),Bash(analysts thesis show *),Bash(analysts thesis list *),Bash(analysts report save *),Bash(analysts report show *),Bash(analysts report list *),Bash(analysts candidate review *),Bash(analysts candidate list *),Bash(analysts candidate show *),Bash(analysts study event-return *),Bash(analysts calc reward-risk *),Bash(analysts calc pct-change *),Bash(analysts calc expected-value *),Bash(analysts calc score-total *),Bash(analysts calc atr-multiple *)"
DENY="NotebookEdit,Read,Glob,Grep,WebFetch,WebSearch,Task,Agent,Bash(analysts counsel *),Bash(analysts operator *),Bash(analysts filing *),Bash(analysts settings *),Bash(analysts waker *),Bash(analysts mcp *),Bash(analysts --*)"
ARGS=( -p --model "$MODEL" --tools Bash,Write --allowedTools "$ALLOW" --disallowedTools "$DENY"
  --permission-mode dontAsk --permission-prompts none --strict-mcp-config --mcp-config "$MCP_CFG"
  --setting-sources project --no-session-persistence --disable-slash-commands
  --append-system-prompt "$SYS" )
# optional per-wake budget: empty = unlimited, omit the flag
[ -n "$BUDGET" ] && ARGS+=( --max-budget-usd "$BUDGET" )
export PATH="$(dirname "$ANALYSTS_BIN"):$PATH" ANALYSTS_HOME="$ANALYSTS_HOME"
"$PY" "$HERE/with_timeout.py" "$TIMEOUT_S" --out "$LOGDIR/analyst.last.out" --err "$LOGDIR/analyst.last.err" -- "$CLAUDE_BIN" "${ARGS[@]}" < "$P"
rc=$?
log_line "analyst: exit=$rc out_bytes=$(wc -c < "$LOGDIR/analyst.last.out" 2>/dev/null | tr -d ' ')"
exit $rc
