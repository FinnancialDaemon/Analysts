# Install and setup

Two scripts at the repo root, following EventHub's and DataFeeder's conventions. Plain bash, safe to re-run, no sudo, never the system Python's pip.

## install.sh

    ./install.sh [--no-mcp] [--with-tests] [--python PATH] [--dry-run] [-h]

| Flag | Effect |
|---|---|
| `--no-mcp` | skip `requirements-mcp.lock` and the `[mcp]` extra (the agent tools); the core and the waker need no extra |
| `--with-tests` | also install the `[test]` extra (pytest, respx) |
| `--python PATH` | use this Python 3.12 instead of `python3.12` from PATH |
| `--dry-run` | print the steps, change nothing |

Steps: find Python 3.12 (else an error with the hint: `brew install python@3.12`; `sudo apt install python3.12 python3.12-venv` on Ubuntu/Debian, which you run yourself); create `.venv` if absent (an existing one is kept);
`pip install -r requirements.lock`, then `-r requirements-mcp.lock` (unless `--no-mcp`); `pip install -e .` (with `[mcp]` and/or `[test]`); `pip check`. A missing lock file is an error.
`requirements.lock` pins `httpx==0.28.1`, `pytest==9.1.1`, `respx==0.23.1` and their dependencies; `requirements-mcp.lock` pins `mcp==2.3.0` and its dependencies (same versions as the feeders). `tests/test_install_setup.py` checks that every pin in `pyproject.toml` is in a lock file.
It never creates the data home (`~/.analysts`), a token, a rule or a limit, and starts nothing. On a headless Ubuntu server `./install.sh --no-mcp` is enough for the waker.

## setup.sh

    ./setup.sh [--home DIR] [--instance NAME] [--non-interactive] [--register-mcp] [--register-mcp-run] [-h]

It calls only `.venv/bin/analysts` (needs `./install.sh` first). Home: `--home`, else `$ANALYSTS_HOME`, else `~/.analysts`; instance: `--instance`, else `$ANALYSTS_INSTANCE`, else `default`.
Input is validated before the first change (a bad `--instance` or a home that is a file exits 2, nothing changed).

Done every time (mechanism, idempotent): create the home, `<home>/secrets` and `<home>/notes` with mode 700 when missing (an existing home is kept; a looser mode only produces a note), then create `analysts.db` through the CLI (`analysts settings show`, mode 600; no setting is written).
Printed, never run (your politics and your tokens): the `settings set` commands (`debounce_seconds`, `max_wakes_per_hour`, `max_wakes_per_day`, `wake_cost_cents`, `max_daily_cost_usd`, `max_counsel_rounds`, ...), `waker rules add`, `waker launcher set`, `waker lens set`, and the commands to run the waker. No default is adopted; until you set them **nothing wakes**.
Optional (developer machines with Claude Code; **not used on the servers**, where the MCP server is registered in OpenCode's config, `docs/analyst.md` section 16): `--register-mcp` prints `claude mcp add analysts -- <abs>/.venv/bin/analysts [--home DIR --instance NAME] mcp` (no `--token-file`: each service token is read from its default file); `--register-mcp-run` also runs it if `claude` is on PATH. Interactive mode asks only these two questions (empty = no).

### Token files (created by each service's own CLI; setup.sh checks only whether the file exists, never reads or prints it, never overwrites it)

| File in `<home>/secrets/` | Read by | Create with |
|---|---|---|
| `datafeeder.token` | `analysts mcp` | `datafeeder tokens create analysts --ttl 30d --file <home>/secrets/datafeeder.token` |
| `newsfeeder.token` | `analysts mcp` | `newsfeeder tokens create analysts --ttl 30d --file <home>/secrets/newsfeeder.token` |
| `eventhub.token` (scope `read`) | `analysts mcp` | `eventhub --instance local tokens create analysts --scopes read --ttl 30d --file <home>/secrets/eventhub.token` |
| `waker.token` (scopes `read,ack`) | `analysts waker run|start --token-file <home>/secrets/waker.token` | `eventhub --instance local tokens create waker --scopes read,ack --ttl 30d --file <home>/secrets/waker.token` |

The waker's default file is `eventhub.token` (the same name `analysts mcp` reads); the commands above keep them apart, so the agents never hold the waker's `ack` power, which means the waker must always be given `--token-file`. Token files must be mode 600 (the waker refuses group- or world-readable ones).
Tokens last 30 days by default (90 at most): renew with the service's `tokens rotate`. The hub's cursor is stored under the token name, so a renamed token starts a new cursor.

## Running the waker (systemd)

The launchers are the person's: `analysts waker launcher set -- ...` for the Analyst and `analysts waker launcher set --profile counsel -- ...` for Counsel (both `opencode run`, example lines in `docs/analyst.md` section 16), plus `analysts waker identity set --profile analyst --vendor V` and `--profile counsel --vendor V --model M` (Counsel must be another vendor; until set, Counsel never wakes). Run the sessions from a neutral `WorkingDirectory=` (not this repo). The token contract is unchanged: the waker alone holds the `read,ack` token; neither agent, nor the Counsel runner, gets a hub token.

`analysts [--home DIR] [--instance NAME] waker run --token-file <home>/secrets/waker.token` stays in the foreground, writes `<UTC time> <text>` lines to stdout (flushed), holds `<home>/instances/<name>/run/waker.pid`, and exits 0 on SIGTERM or SIGINT within a few seconds (also while the hub is down), removing the pidfile. It exits 1 when another waker of the instance runs or the token file is unreadable. Restart on failure is safe (`Last-Event-ID` and the hub cursor resume where it stopped); `--skip-backlog` skips what was missed.
Needs the PRIVATE EventHub on `127.0.0.1:8714` (a second instance: `eventhub --instance local --port 8714 start`; `EVENTHUB_PORT` overrides; `live` instance +100). Ports 8704 and 8804 are the Server's public hub and are refused for the private hub, because private events never go to the Server. `waker start|stop|status` are the background form and not for systemd. The daily scan is a separate cron line, `analysts waker scan` (exit 0, once per UTC day).

## deploy/ (launchers, daily script, Operator workspace)

`deploy/` holds the portable launchers for the waker, `daily_after_close.sh` and the Operator workspace template, all configured by one file, `$ANALYSTS_HOME/config/launchers.env`. The person's politics (models, budget, timeout) are empty in the example and the launchers refuse to run without them (exit 2). See `deploy/README.md` for the contract, the keys and how an installer uses it; the offline tests are `tests/test_deploy*.py`.

## Uninstall

Delete `.venv` and, if you like, the data home. Nothing else is installed.

## Tests

`tests/test_install_setup.py`: `install.sh` against a stub Python (no real pip, no network) plus one real `--dry-run`; `setup.sh` against the real CLI and a temp home. `tests/test_wakerd.py` covers the foreground run and its exit codes on SIGTERM and SIGINT.
