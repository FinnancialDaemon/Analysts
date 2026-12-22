# Operator workspace (v2.0, W13)

A plain folder (not a git repo), created by `deploy/render_operator.sh` of the Analysts repo. Open it and talk to Claude: `cd <this folder> && claude`.

- `CLAUDE.md`: the role and the rules (untrusted text, `paper only`, show `finn fit` and `finn size` unchanged, disclosure and consent before any submission, exact-command approval of every write). The working steps live in the `operator` skill (`skills/operator/SKILL.md`); the script links it as `.claude/skills/operator`.
- `.mcp.json`: the read-only `finn` MCP server (`finn mcp`): one tool per read route of the Proxy allow-list (DataFeeder, NewsFeeder, Screener, Registrar-Hub, the Server's and the private EventHub), `get_levels`, and local reads. Every Server text is inside `untrusted_text`. It needs `FINN_HOME` (the script writes it): `config.json` with the Proxy base URL of each service, the tokens in `secrets/` (mode 600), made by the owner.
- `.claude/settings.json`: GENERATED from the command table of the `finn` package (`python -m finn.adapter --write`; checked-in copy `agents/operator-settings.json`). Deny first; `ask` (the host shows the exact command) for `finn submit`, `finn ticker request`, `finn list add|rm`, `registrar decision record` and `registrar order report`; allow for the read commands. It sets `FINN_AGENT_ROLE=operator` and `ANALYSTS_WAKE_PROFILE=operator` (the empty group: no `analysts` command runs).
- Needs `finn` and `registrar` on PATH (Claude Code matches the command text; inside the container use the shim of `agent-interface.md`).
- The owner makes, once: `config.json`, the token files, and the portfolio definitions `portfolios/NAME.json` (his numbers; `finn fit` and `finn size` refuse and name what is missing).

Nothing in this folder is applied to a live Operator automatically: re-run `deploy/render_operator.sh DEST FINN_BIN FINN_HOME` (it prints a diff and refuses to overwrite a changed file unless `--force`).
