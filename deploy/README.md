# deploy/: launchers, cron script and Operator workspace

Portable (macOS, Ubuntu 24.04, WSL) scripts that run the Analyst and
Counsel sessions and the daily pass, and a template of the Operator
workspace. The installer (InfraSetup) copies or links them and writes one
config file. Nothing here installs software, starts Postgres or a feeder,
uses sudo, or holds a secret.

## Layout (the contract)

    deploy/launchers/   analyst_launcher.sh  counsel_launcher.sh
                        counsel_run.py  counsel_notools.md (copy of
                        agents/counsel_notools.md, a test keeps them equal)
                        with_timeout.py  dryrun_launcher.sh  common.sh
                        daily_after_close.sh  launchers.env.example
    deploy/operator_workspace/  CLAUDE.md  README.md  mcp.json.template
    deploy/render_operator.sh DEST FINN_BIN FINN_HOME [--force | --check]
    deploy/render_claude_mcp.sh ANALYSTS_BIN ANALYSTS_HOME OUTFILE

The launchers run from one directory: `common.sh`, `with_timeout.py`,
`counsel_run.py` and `counsel_notools.md` must sit beside them (copy the
whole `launchers/` folder, for example to `$ANALYSTS_HOME/bin`). Data
home: `$ANALYSTS_HOME`, default `$HOME/.analysts`. Logs go to
`$ANALYSTS_HOME/logs`, scratch to `$ANALYSTS_HOME/agent-work`.

## Configuration: one file

`$ANALYSTS_HOME/config/launchers.env`, shell `KEY=VALUE`, sourced by
`common.sh` (start from `launchers.env.example`). A non-empty environment
variable of the same name wins over the file; the older `S7_ANALYSTS_BIN`,
`S7_ANALYSTS_SRC` and `S7_DATAFEEDER_URL` still work and win too.

| Key | Meaning | Default when empty |
|---|---|---|
| `ANALYSTS_BIN` | the `analysts` executable | `command -v analysts` |
| `REGISTRAR_BIN` | the `registrar` executable | `command -v registrar` |
| `REGISTRAR_HOME` | Registrar data home | `$HOME/.registrar` |
| `REGISTRAR_SRC` | Registrar checkout (finds `scripts/nightly.sh`) | none |
| `BUNDLES_DIR` | Registrar bundles | `$REGISTRAR_HOME/bundles` |
| `DATAFEEDER_URL` | DataFeeder base URL, with or without `/v1` for `daily_after_close.sh` (it hands the Registrar the `/v1` form) | `http://127.0.0.1:8703` |
| `S7_MCP_CONFIG` | the Analyst's MCP config | `$ANALYSTS_HOME/claude-mcp.json` |
| `S7_CLAUDE_BIN`, `S7_AGY_BIN` | the model CLIs | `command -v`, then `~/.local/bin`, else the bare name |
| optional `PGHOST`, `PGPORT` | where PostgreSQL answers, for the readiness check of `daily_after_close.sh` (a PostgreSQL cluster of your own writes its socket folder and port here) | `localhost`, `5432` |
| optional `ANALYSTS_SRC` | Analysts checkout (agents, skills) | derived from `ANALYSTS_BIN` (`<src>/.venv/bin/analysts`) |
| optional `REGISTRAR_NIGHTLY` | the nightly script | `$REGISTRAR_SRC/scripts/nightly.sh` |

## What is politics

`S7_ANALYST_MODEL`, `S7_COUNSEL_MODEL` and
`S7_TIMEOUT_S` are the person's decisions. `S7_ANALYST_BUDGET_USD` is a
decision too, but empty or unset means **unlimited** (the Analyst launcher
then omits `--max-budget-usd` instead of refusing). They have no default in
code and are empty in the example. When a launcher needs one that is unset or
empty it exits 2 and names the key and the file (the Analyst launcher
needs model and timeout; the Counsel launcher needs its model and
the timeout; the dry-run launcher and `daily_after_close.sh` need none).
The installer must never fill them for the person.

## daily_after_close.sh

Cron, Monday to Friday after the close. Radar run, digest, enqueue,
`candidate expire-due`, then the Registrar nightly pass. It never starts
Postgres or a feeder: a dependency that is down is logged, written to the
digest file and notified (osascript on macOS, `notify-send` when a
display exists, else only the log line), and the radar part is skipped.
PATH is extended with Homebrew, `/usr/local/bin`, `~/.local/bin` and any
`/usr/lib/postgresql/*/bin`.

## How InfraSetup installs it

1. Copy `deploy/launchers/` to a stable folder (suggested
   `$ANALYSTS_HOME/bin`); keep the executable bits.
2. Write `$ANALYSTS_HOME/config/launchers.env` from the example with the
   path keys; leave the four politics keys empty and tell the person.
3. `deploy/render_claude_mcp.sh ANALYSTS_BIN ANALYSTS_HOME
   $ANALYSTS_HOME/claude-mcp.json`.
4. `deploy/render_operator.sh DEST FINN_BIN FINN_HOME` (v2.0: the `finn` executable and `FINN_HOME`). It
   refuses to overwrite a file that differs (it prints the diff) unless
   `--force`; it links `DEST/.claude/skills/operator` to the repo's
   `skills/operator`; `agents/operator-settings.json` stays the single
   copy of `settings.json`. `--check` writes nothing (not even DEST): it
   prints the diffs and exits 1 on a conflict, so a dry run can use it.
   The canonical settings are generated from the `finn` role table
   (`python -m finn.adapter --write`).
5. Point the person's launcher settings at the copied scripts
   (`analysts waker launcher set -- ...`, they choose) and the cron line
   at `daily_after_close.sh`.

## Offline tests

    .venv/bin/python -m pytest -q tests/test_deploy.py \
        tests/test_deploy_launchers.py tests/test_deploy_counsel_pack.py

Bash runs against stub executables in temp directories: no network, no
model call, no real home. `test_live_masters_are_not_modified` runs only
when `ANALYSTS_CHECK_MASTERS=1` and `ANALYSTS_MASTERS_DIR` names a checkout
of the old masters (it then compares them with `git status`); by default
it is skipped and no machine-specific path is in the run.
