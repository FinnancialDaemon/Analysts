# Operator workspace (OpenCode layout)

Template for the live OpenCode Operator folder (e.g. `~/FinnancialDaemon/Operator`):
`opencode.json` (MCP server `finn mcp` + permissions), `AGENTS.md` (the rules
that never change), `SKILL.md` (goes to `.opencode/skills/operator/SKILL.md`).

Render by hand: replace `@@FINN_BIN@@` with the finn binary and `@@FINN_HOME@@`
with the Workstation home, copy `AGENTS.md` and `opencode.json` into the folder,
and `SKILL.md` into `.opencode/skills/operator/`.

**D82 (2026-12-22):** OpenCode resolves permissions last-match-wins, so the
specific rules must come AFTER the broad ones. The write commands (`finn submit`,
`finn ticker request`, `finn list add|rm`, `registrar decision record`,
`registrar order report`) are `ask` after the `deny finn *` catch-all — the
Operator runs them itself and the host's approval prompt is the enforcement
(WR12). The injection denies (`finn *;*` etc.) come last so a compound command
is always denied. `tests/finn/test_operator_opencode.py` pins this order.
