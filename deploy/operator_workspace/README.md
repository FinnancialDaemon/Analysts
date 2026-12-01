# Operator workspace

A plain folder (not a git repo), created by `deploy/render_operator.sh` of the Analysts repo. Open it and talk to Claude: `cd <this folder> && claude`.

- `CLAUDE.md`: the role and the rules. The working steps live in the `operator` skill of the Analysts repo (`skills/operator/SKILL.md`); the script links it as `.claude/skills/operator` (an absolute symlink).
- `.mcp.json`: the read-only `analysts` MCP server (it also reads prices and news through its own read tokens), rendered from `mcp.json.template` with the path of the `analysts` executable and the data home. The feeders' own `mcp` servers are not added: they need an `mcp.token` file that is not created here.
- `.claude/settings.json`: allowed commands (`analysts operator|idea|thesis card/list/show|levels|study`, read commands of `registrar`), `ask` for `operator decide|plan|recheck|expire`, `idea submit` (ideas and `--pick`), `earnings refresh` and `registrar order report` (`idea request` and `idea wait`, the "any ideas?" path, and the read-only `earnings wait` run without a prompt), deny for tokens, secrets, settings, waker, counsel, filing, trading, purge. It also sets `ANALYSTS_WAKE_PROFILE=operator` so the CLI gates itself.
- Needs `analysts` and `registrar` on PATH (Claude Code matches the command text). Example, once: `ln -s <analysts repo>/.venv/bin/analysts ~/.local/bin/analysts` and the same for the Registrar's `registrar`.
- `analysts earnings refresh` (after asking him) stops DataFeeder, collects both earnings calendars, starts it again and runs the filter in a background process; `earnings wait REF` follows it. It needs the `earnings_*` settings, the DataFeeder token, DataFeeder's Alpha Vantage key and allowed hosts, and `findaemon` beside the repo (`InfraSetup/bin/findaemon`).
- The money plan needs his broker capital: `analysts settings capital BROKER AMOUNT CURRENCY` (his command, not the Operator's).

The canonical copy of `.claude/settings.json` is `agents/operator-settings.json` of the Analysts repo (a test compares the live copy). Money plans in a non-USD broker need the person's FX rate.
