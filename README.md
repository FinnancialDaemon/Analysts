# Analysts

Prompts, skills, MCP tools and a draft-thesis store for an LLM agent that reads financial data, explores investment ideas and tests theses.

The **Analyst** reads what DataFeeder (prices, futures), NewsFeeder (news), EventHub (events), the user's notes and the Registrar (orders, planned) deliver, looks for ideas of its own and takes yours, and
writes falsifiable theses that are **plans** (entry, exit, stop, target, time limits, rationale). **Counsel**, a different vendor, holds a veto; the **Operator** presents an approved plan to you. **You place any real order by hand** and report it to the
**Registrar**, which also shadow-tracks every thesis as a simulated order. The Analyst never touches a broker, never places or records an order, and nothing here talks to an engine.

- Design, decisions, open questions: `docs/analyst.md`
- Agent rules for this repo: `CLAUDE.md`
- Skills: `skills/analyst/SKILL.md`, `skills/thesis/SKILL.md`, `skills/evaluar-idea/SKILL.md` (from an interactive session: send one of your ticker ideas for the waker's review, follow it and show the card)

## Install and test

    ./install.sh --with-tests                    # .venv from the pinned lock files; --no-mcp skips the optional mcp extra; --dry-run previews
    ./setup.sh                                   # home, notes/, analysts.db; prints your politics and token commands (details: docs/install.md)
    .venv/bin/pytest                             # offline; non-loopback network is blocked

## Use

    analysts mcp                                   # read-only tools on stdio (register it with your agent host)
    analysts thesis draft < thesis.json            # the Analyst's write path: drafts only
    analysts thesis request-counsel 1
    analysts counsel record 1 --version 1 --hash HASH < verdict.json   # {verdict: approve|require_changes|reject, concerns, reasoning, model, vendor}
    analysts operator present 1                    # Operator: show you the approved plan (stale plans flagged for recheck)
    analysts operator decide 1 --decision user_accepted   # your answer; you then place any order by hand and report it to the Registrar
    analysts filing pending                        # the outbox in an envelope (instance_id, count, bundle_sha256) for the Registrar; receipts: filing confirm ID --registrar-ref rg1:... | --receipts-file F
    analysts settings set max_counsel_rounds 2     # your politics; no code default
    analysts waker rules add --topic idea --profile analyst --template user_idea   # example, not a recommendation; with no rule nothing wakes
    analysts waker launcher set -- /path/to/launcher arg ...   # the prompt arrives on stdin; no default. Also: waker lens set FILE, waker pause|resume, waker audit
    analysts settings set debounce_seconds 60      # likewise max_wakes_per_hour, max_wakes_per_day, wake_cost_cents, max_daily_cost_usd: any unset = nothing wakes
    analysts idea submit "your idea" | --file F    # publishes it to the PRIVATE hub (EventHub instance `local`, port 8714; token <home>/secrets/eventhub-manual.token), never to the Server's hub; prints the idea ID
    analysts idea submit --pick SYMBOL             # sends a listed earnings-filter pick for review (no text of yours; its thesis gets origin earnings_filter)
    analysts idea show ID | idea list              # status, the thesis, Counsel's verdict; Counsel is queued by the waker for every user idea
    analysts thesis card ID [--version V]          # plain-text card in Spanish for you: ENTRAR / ESPERAR / NO ENTRAR, plan, risk/reward, earnings warning, Counsel
    analysts idea card ID                          # the same card for the latest thesis of one of your ideas
    analysts settings set capital_for_sizing N     # and risk_per_trade_pct P (0 < P <= 100): only with both does the card show a position size (display only, never stored; no default)
    analysts radar profile seed-example [--news-intensity-example] | set [--file F] | use V | show | list   # the sector radar's versioned, hashed profile (all numbers yours; nothing adopted by default; seed-example is a labelled example, not a recommendation)
    analysts radar intensity-check [--profile N --version V --horizons 20,60 --from D]   # RETRO pre-check of news intensity (counts from NewsFeeder /v1/counts, flagged retro; never writes the log)
    analysts radar run [--as-of D] | show | scoreboard [--version V] [--include-retro] | digest [--include-retro]     # pure code, no model, reads DataFeeder bars <= as_of; appends to an append-only daily log (one atomic run per version and as_of, with completeness metadata; a feeder error other than 404 aborts); scoreboard skips incomplete and retro dates by default; digest is plain text (no wake, no notify)
    analysts levels NVDA --as-of 2026-11-20 [--benchmark SPY]   # read-only price anchors from DataFeeder bars <= as_of (ATR, SMAs, swings, 52w range, gaps, earnings date); numbers only; MCP tool get_levels
    analysts calc reward-risk|pct-change|expected-value|score-total|atr-multiple   # pure arithmetic, JSON out (no network, no database, no judgment); the agents compute nothing themselves
    analysts waker run | start | stop | status     # consumes the private hub (token file mode 600, scopes read,ack); cron: `analysts waker scan` queues the daily scan

Register the MCP server (tokens are created by each service's own CLI, e.g. `datafeeder tokens create analysts --ttl 30d --file ~/.analysts/secrets/datafeeder.token`):

    # OpenCode (servers): register the MCP server in opencode.jsonc, see docs/analyst.md section 16. On a developer machine with Claude Code:
    claude mcp add analysts -- /path/to/Analysts/.venv/bin/analysts mcp

Agent definitions for OpenCode: `agents/analyst.md`, `agents/counsel.md` (permission matrix per role); skills in `skills/` (add the folder to OpenCode's `skills` config or symlink them). Claude Code is not used on the servers; the launcher is `opencode run` (`docs/analyst.md` section 16). Data lives in `~/.analysts` (`ANALYSTS_HOME`), outside this repo.

## Status

First build: MCP server (DataFeeder, NewsFeeder and EventHub live, Registrar stub PLANNED, note files), thesis/plan format and lifecycle, append-only working-copy store with a filing outbox, CLI, skills, offline tests.
The waker (`analysts waker`, `docs/analyst.md` section 15) and the Counsel runner (a submitted round wakes profile `counsel` with its own launcher, `waker launcher set --profile counsel`, and declared vendors via `waker identity set`) are built; it ran against a fake hub and once against the real EventHub; no real LLM launcher was run.
Built since: a minimal Operator (docs/analyst.md section 19), the Counsel runner and the Registrar (own repo). Not built: environment preparation, proposers, a push channel. See `docs/analyst.md` section 12.
