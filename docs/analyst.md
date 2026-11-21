# Analyst: design (updated 2026-11-10, after the scope correction)

**Scope.** FinnancialDaemon is a **prediction and analysis system for stocks**. The user executes real orders **by hand** at the broker and reports them to the
Registrar. There is no engine proposal, no Gatekeeper path and no order automation for now (automation may come once the system is mature). Analysts holds no order power of any kind.

The Analyst is an LLM agent that reads what the data services deliver, forms falsifiable theses with a machine-readable **plan**, has each one checked by Counsel (who holds a veto),
and lets the Operator present the approved plan to the user, who decides and acts.

Status: **design plus a first build in this repo**: the MCP server (`analysts mcp`), the thesis/plan format and lifecycle, the working-copy store with its outbox and CLI, two skills, all with offline tests
(numbers in section 14). The waker (section 15), the Counsel runner (section 15, last part) and the OpenCode agent files (section 16) are built. Not built here: the Operator front end, the Registrar. Those are marked PLANNED wherever used.
If this page and the code disagree, the code wins and the page gets fixed.
Related: `~/agentic_trading/design_docs/architecture_overview.md` (section 6 item 3), `summaries/2026-11-08_analyst_predictions_planning.md`, `design_docs/rename_reviewer_to_counsel.md`,
`~/FinnancialDaemon/EventHub/docs/eventhub.md`, `~/FinnancialDaemon/Registrar/docs/registrar.md`, and the feeders' `docs/mcp.md`.

## 1. Roles

| Who | What it is | Power |
|---|---|---|
| **Analyst** (this repo's prompts, skills, tools) | LLM session. Reads events, prices, futures and news; looks for ideas of its own and takes the user's; writes **theses with plans** and reports | Reads. Writes only theses/plans and reports to `analysts.db` (section 6). No order, no broker, no token handling, no settings. Never records an order |
| **Counsel** (actor `counsel`; the token name `second-opinion` stays) | Independent adviser, a **different vendor** from the Analyst (the user's decision; model and budget are open). Challenges a frozen version and writes one verdict per round | **Holds the veto.** `approve`, `reject` or `require_changes`. The Analyst can never override it; dissent is recorded and never deleted |
| **Operator** (the `desk` agent the user talks to; no chat front end yet) | Presents approved plans to the user, takes the user's answer, rechecks stale plans, **prepares the environment** (section 8), relays the user's idea and requests | Records the user's decision. It does not decide for the user and holds no free write path to any feeder |
| **User** | Decides and **executes by hand**. Owns the Lens, the settings, the watch lists, the notes | Everything that is politics, and every real order |
| **Registrar** (PLANNED, section 12) | Script/CLI/SQLite: the **permanent record**. Receives every frozen thesis and Counsel's verdicts; shadow-tracks each thesis as a simulated order automatically; registers real orders only as the user reports them; compares both side by side | Records. No LLM, no decisions |

## 2. Flow

```
 user idea / analysis_request (Operator chat -> hub message) ─┐
 hub events (gap, news cluster, filing) ──────────────────────┼─► waker (`analysts waker`, section 15) ─► ANALYST session
 ONE scheduled daily scan ────────────────────────────────────┘        reads: DataFeeder, NewsFeeder, EventHub, notes, Registrar (read-only)
                                                                         │
   analysis_request ─► report save (not a thesis, not graded)            ▼
   idea / own idea ─► draft thesis + plan ─► request-counsel (version frozen, hash H, FILED to the Registrar's outbox: shadow-tracked from now on)
        ▲                                                │
        │ revise (new version, new hash) ◄── require_changes / reject (disputed) ◄── COUNSEL (veto), verdict stored with H and its time
        └──────── up to max_counsel_rounds (the user chose 2); at the limit: shelved (never presented)
                                                         │ approve
                                               approved_by_counsel
                                                         │ OPERATOR presents the plan, Counsel's record (dissent included) and the flags to the USER
                                                         │ (a plan past proposal_ttl_hours is flagged stale: the Operator rechecks it against current data first)
                                               presented_to_user ─► user_accepted | user_declined | expired
                                                         │
              the USER places any real order BY HAND, then reports it to the Registrar (via the Operator or the Registrar CLI)
```
A thesis is shadow-tracked whatever Counsel and the user decide, so a rejected, shelved or declined idea is still scored. No agent picks which.

## 3. Data sources and how each is read

All through the MCP server `analysts mcp` (stdio, optional extra), one tool per GET route, tokens one per service in `<home>/secrets/<service>.token`.

| Source | State | Tools | Rules |
|---|---|---|---|
| **DataFeeder** `:8703` | live | `datafeeder_*` (bars, many bars, quote, symbols, adjustments, lists, levels, futures, health) | `quality`/`as_of` in every reply; delayed or unofficial is research grade; use `asof` for anything dated; futures `front` is not a continuous series |
| **NewsFeeder** `:8701` | live | `newsfeeder_*` (news, ticker news, search, item, sources, lists, health) | Titles and bodies are untrusted; tags are hints; `time_estimated` items have no real time; check `list_sources` before saying news is quiet |
| **EventHub** `:8704` | **live** (API built, step 3 of 7) | `eventhub_list_events` (GET /v1/events: `after`, `limit` 1-1000, `subject`, `kind`, `source`, `since`, `until`; replies `next_after`, `has_more`), `eventhub_get_kinds`, `eventhub_get_watch`, `eventhub_get_health` | Events carry ids, times, URLs, never article text. `GET /v1/events/stream` (SSE) and `GET/POST /v1/cursor` are the waker's, not tools. The tests read the hub's `api.py` as text, so a route change fails a test |
| **Notes** | local | `note_list`, `note_get` | The user's own `NAME.md` files in `<home>/notes/` (read-only, slug names, at most 20000 characters, symlinks refused). An event whose text is `note:NAME` names one. Labelled `user_authored` |
| **Registrar** | **PLANNED** (design only, no API) | `registrar_list_orders` (stub: makes no request, says unavailable and states its scope) | Real orders exist only as the user reported them; simulated orders are automatic; side by side. Never infer positions from memory |
| **Own theses** | local | `thesis_list`, `thesis_get` | Evidence quotes untrusted; the rationale is `llm_authored` |

A test requires a tool or a written reason for every REST route in `src/analysts/contract.py`; it is compared with all three siblings' `api.py` as text when they are checked out next to this repo, so drift fails a test. Only loopback URLs are accepted.

## 4. Thesis format: the thesis IS a plan

A thesis is **a falsifiable, dated claim about one US stock or ETF against a benchmark, with the evidence known at `as_of`, plus a plan the Registrar can simulate**. The schema is strict (unknown fields are refused).

| Field | Rule |
|---|---|
| `subject`, `instrument` (`stock`/`etf`), `direction` (`long`/`short`) | One upper-case ticker. Futures are evidence, never a subject |
| `origin` | `analyst` or `user`; required, fixed for the life of the thesis (a revision cannot change it). Travels in the filing bundle so the Registrar can compare hit rates by origin |
| `claim` (300), `invalidation` (300), `rationale` (2000) | The Analyst's own text, no control characters. The rationale (why these numbers) is labelled `llm_authored` |
| `horizon_sessions` 1-60, `benchmark` | Swing first, SPY or the sector ETF; the plan and the success rule are measured against it |
| `success` | `{metric: excess_return or return, threshold_pct > 0, window_sessions <= horizon}` |
| `plan` | Section 4a |
| `as_of` (UTC, zone required, not in the future) | Everything cited was known by then |
| `evidence[]` (at least 1) | `{source: datafeeder/newsfeeder/eventhub, ref, known_at <= as_of, what, quote?, time_estimated?}`. Own memory is not a source |
| `risks[]` (at least 1) | What could make it wrong |
| `confidence` | `low`/`medium`/`high`: the model's label, not a probability. `high` is refused with a small sample or a weak/absent edge |
| `edge_assessment` | `supported`/`weak`/`no_edge`. Required for a user idea (neutrality guard) |
| `interpretation?` (500) | The idea restated as a testable claim, as the Analyst understood it. **Required when `origin` is `user`** (refused otherwise with a clear message); part of the content hash |
| `assumptions[]?` (1-10 texts of 300) | The readings and choices made where the idea was ambiguous. **Required when `origin` is `user`**; part of the content hash |
| `sample?`, `memory_claims[]?`, `data_quality[]`, `trigger?`, `lens?` | As before: computed flags `small_sample`, `no_min_sample`, `survivorship_risk`, `time_estimated`, `llm_memory`; declarable `delayed`, `unofficial`, `revised_possible`, `stale` |

**Refused by name, anywhere in the document (plan included):** quantity, qty, shares, size, sizing, notional, leverage, order, orders, order_id, order_type, account, broker, side, routing, route, venue, time_in_force. The old rule that refused price fields by name is **relaxed**: price LEVELS inside plan conditions are allowed (they are the plan); a top-level `price`, `stop` or `target` is simply an unknown field.

### 4a. The plan

| Field | Rule |
|---|---|
| `entry` | 1-3 conditions, all must hold. `pct_*` with `from: entry` is refused here |
| `entry_window_sessions` | 1-20: the time limit for the entry to trigger, else the plan lapses |
| `exit` | optional, 0-3 conditions, any one closes early |
| `stop`, `target` | one condition each. Required when `success.metric` is `return`; optional (either, both or none) when it is `excess_return`, where the Analyst omits them unless it has a data-based reason for a price level. When present, validated as ever. For a long: stop in `price_below`/`close_below`/`pct_move_down`, target in `price_above`/`close_above`/`pct_move_up`; a short mirrors. With both levels, the target is on the profit side of the stop |
| `max_holding_days` | 1-90 after entry |
| condition | `{type, level}` for `price_above/below` (touched in a session) and `close_above/below` (daily close), level > 0; or `{type, pct, from}` for `pct_move_up/down`, pct > 0, `from` in `entry`, `last_close` |

Interpretation choices of mine (reversible): `time limit` = entry window in sessions; `max_holding_days` counted in calendar days; benchmark is the thesis-level field, not repeated in the plan.
Each version is stored whole and hashed (SHA-256 of canonical JSON); the hash is what Counsel's verdict is bound to.

## 5. Lifecycle

States: `draft`, `submitted_to_counsel`, `disputed`, `revising`, `shelved`, `withdrawn`, `approved_by_counsel`, `presented_to_user`, `user_accepted`, `user_declined`, `expired`.
Each move names the one role that may make it (`thesis.TRANSITIONS`, tested):

| From | To | Role |
|---|---|---|
| (new) | draft | analyst |
| draft | draft (new version) | analyst |
| draft, revising | submitted_to_counsel (freezes version and hash; **files it**) | analyst |
| submitted_to_counsel | approved_by_counsel, disputed | **counsel** |
| disputed | revising (new version, only while rounds < `max_counsel_rounds`) | analyst |
| revising | revising (new version) | analyst |
| draft, revising, disputed, approved_by_counsel | withdrawn | analyst |
| disputed | shelved | analyst |
| approved_by_counsel | presented_to_user (only if the latest verdict is `approve` for the latest version and hash) | **operator** |
| presented_to_user | user_accepted, user_declined (records the answer; the user acts by hand) | **operator** |
| approved_by_counsel, presented_to_user | expired (a stale plan, or one that failed a recheck) | **operator** |

Terminal: `shelved`, `withdrawn`, `user_declined`, `user_accepted`, `expired`. `user_accepted` means "the user will act", not that an order exists: orders exist only in the Registrar, as the user reports them.
Outcomes (was the thesis right) are the Registrar's to label; Analysts never writes them.

**Plan expiry and recheck.** `proposal_ttl_hours` is the person's setting, no default: unset means plans never go stale. When set, a plan is stale when it is older than the TTL, counted from its `as_of` (the data it rests on) or from the Operator's last `still_valid` recheck, whichever is later.
A stale plan is flagged on `operator present` (`recheck_required`), listed by `operator stale`, and **cannot be accepted** until `operator recheck --outcome still_valid` (the Operator compared it with current data); `no_longer_valid` expires it; `operator expire` expires a stale one the user never answered. Declining is always allowed.

## 6. What the Analyst may write, what stays local, and why this path

**Only** theses and reports (`analysts thesis draft|revise|request-counsel|withdraw|shelve`, `analysts report save`) into one local file, `<home>/instances/<name>/analysts.db` (SQLite, mode 600, append-only by trigger).

**`analysts.db` is the working area, not the permanent record.** What stays local: drafts and their versions (working copy), reports, the person's settings, Operator rechecks, and an **outbox** with receipts. What is permanent and lives in the Registrar:
the frozen thesis/plan, Counsel's verdicts, the lifecycle moves and, later, the user's reported orders and the outcomes. The copy is automatic and not chosen by any agent: `request-counsel` writes a `frozen_thesis` outbox row (with `origin`, the whole content and `shadow_track: true`) in the same transaction as the freeze;
a verdict writes a `counsel_verdict` row (version, hash, verdict, concerns, reasoning, model, vendor, time); every move from the freeze on writes a `lifecycle` row. The audited Registrar path (`analysts filing pending|confirm`, not the Analyst's group) hands the rows over and records receipts.
**Filing export and receipts (envelope `analysts-outbox/1`).** `analysts filing pending` prints `{"envelope": {...}, "pending": [ROW, ...]}` (keys sorted). `pending` is unchanged: rows `{id, thesis_id, kind, payload, at}` with no receipt, by `id`. Envelope fields:
`format` (`analysts-outbox/1`), `instance_id` (`an-` + 32 hex, random, made once when `analysts.db` is created and kept in its append-only `meta` table; a recreated database gets a new one, so ids that restart can never collide), `generated_at` (UTC), `count`, `first_id`, `last_id` (null when empty),
`bundle_sha256` (SHA-256 of `json.dumps(pending, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` as UTF-8: rows only, not `generated_at`, so the same rows always give the same hash and the hash changes as receipts clear rows).
**The Registrar's `--source` label should now default to `instance_id`** (it can stop asking for a label). Actor names are not added to rows: the outbox does not store them (only roles in `lifecycle` payloads); they exist only in the local `transitions` and `verdicts` tables.
Receipts: `analysts filing confirm FILING_ID --registrar-ref rg1:<instance_id>:<FILING_ID>:<12 hex>` (at most 100 characters, no control characters), or `analysts filing confirm --receipts-file FILE` with the Registrar's receipts file (`source` must equal the instance id; all receipts are recorded or none).
A receipt is refused when its source is another instance id, its id differs from FILING_ID, the row does not exist or already has a receipt, or the ref is not in `rg1:` form (the old free-text refs are no longer accepted).
Until the Registrar API exists the outbox just accumulates. If the two copies ever disagree, the Registrar's wins. Drafts are not filed until frozen. Pruning local history after receipts is not designed (the tables are append-only); open.

**Verdict before outcome:** the verdict's time is stored with its hash and filed; the Registrar can check that it precedes any outcome it labels. This repo cannot check outcomes (it never sees them), so that comparison is the Registrar's to enforce (not built).

Why a CLI and not an MCP tool: the MCP server keeps one absolute property, *no tool writes, places orders or touches tokens*. The write path is a separate command that can only insert theses and reports, validated against the strict schema, with a daily cap (`max_drafts_per_day`),
per-role command groups (`thesis`/`report` Analyst, `counsel`, `operator`, `filing`, `settings`), so a host permits exactly one group per agent profile. The role is a label checked against the transition table, **not authentication**; the real gate is the host's allow-list per agent profile (`agents/analyst.md`, `agents/counsel.md`, section 16), which was not tested against a real OpenCode.
Second, in-code gate (built with the Counsel runner): a session the waker starts has `ANALYSTS_WAKE_PROFILE=analyst|counsel` in its environment, and the CLI then refuses every command outside that profile's group (`cli.PROFILE_GROUPS`: Analyst = `thesis`, `report`; Counsel = `counsel record` and `thesis show|list`; both may start `mcp`; any other value fails closed) and ignores `--actor`. So the Analyst profile cannot record a verdict and Counsel cannot edit a thesis even if the host's allow-list were wrong. It is a label set by the launcher: an agent with a free shell could unset it, so the allow-list must also hold.

The person's settings (`analysts settings set`, **no code default**): `max_counsel_rounds` (the user chose **2**; `analysts settings set max_counsel_rounds 2`), `min_sample_n`, `proposal_ttl_hours`, `max_drafts_per_day`, and `max_daily_cost_usd` (the cost cap that bounds the daily scan and event-driven ideas; enforced by the waker), plus the waker's `debounce_seconds`, `max_wakes_per_hour`, `max_wakes_per_day`, `wake_cost_cents` (section 15).

## 7. Counsel: the veto

- **Recorded in** `analysts.db` table `verdicts` (append-only) by `analysts counsel record ID --version N --hash H` with JSON `{verdict, concerns[], reasoning, model, vendor}`; and filed to the Registrar. The lifecycle gets `approved_by_counsel` or `disputed`.
- **Verdicts:** `approve` (may still carry concerns, which the Operator shows), `require_changes`, `reject`. The last two move the thesis to `disputed` and need concerns saying what must change or why.
- **Bound to the content:** refused unless it names the open round's exact version and hash; `operator present` re-checks that the latest verdict is `approve` for the latest version and hash.
- **The Analyst can never override:** no Analyst transition reaches `approved_by_counsel`; after a dispute it can only revise (a new version Counsel must judge again), withdraw or shelve; resubmitting content that Counsel already disputed (same hash) is refused. A thesis at the round limit can only be shelved or withdrawn. It is never presented.
- **Dissent is never deleted:** verdicts and the log are append-only, every round is filed, and `operator present` shows all rounds to the user, including earlier rejections.
- **Equal for every origin:** the veto applies to a user's idea exactly as to the Analyst's own.
- **Independence:** a different session and, **by the user's decision, a different vendor** from the Analyst. The verdict records `model` and `vendor` (required). The person declares the identities (`analysts waker identity set --profile analyst --vendor V`, `--profile counsel --vendor V --model M`; no default): the waker does not wake Counsel while any is unset or the two vendors are equal (case and edge spaces ignored; skipped and audited `counsel_vendor_not_different`), and a woken Counsel's verdict is recorded with the DECLARED model and vendor, not what the model writes about itself. What the vendor field means is the person's declaration: code cannot check what the endpoint really serves. Model and budget values are the person's.
- Counsel's text is model-authored; readers treat it as data. A verdict is stored before any outcome is known: it is time-stamped at recording and the thesis was filed (and shadow-tracked) only from the freeze.

## 8. Triggers, the user's ideas, the Operator's environment preparation

The Analyst is a session, not a daemon. It is started by the **waker**, built in this repo (`analysts waker ...`, section 15; the user decided it lives here, not in agentic_trading; it takes the place of EventHub's planned `eventclient` for this purpose). Without it, the same runs can be started by hand or cron.

1. **Analyst initiative.** (a) Event-driven: hub events such as a price gap, a cluster of news on one ticker, a filing. (b) **One scheduled daily scan** of the user's lists. Both are bounded by `max_drafts_per_day` and the cost cap `max_daily_cost_usd` (person's settings, no defaults).
   Ideas must come from data in the feeders, never from the model's memory (look-ahead guard: evidence `known_at <= as_of`, `memory_claims` flagged).
2. **User ideas and requests** come through the Operator chat, which publishes an EventHub `message` event (source `cron` or `manual`, text up to 512 characters, `origin: user`) with topic:
   - `idea`: a thesis candidate. The `user_idea` task makes the Analyst: restate the idea as a testable claim with horizon and benchmark (`interpretation`); take the most natural reading and never refuse for ambiguity, listing its `assumptions`; check the premise against stored feeder data and say when it is false (in the pilot, "AAPL up 10% in 10 days" was false in the stored bars); run `analysts study event-return` for the base rate when the idea fits an event study (required `--condition-on symbol|benchmark` says which series the condition is evaluated on; the measured return is always the symbol's against the benchmark, so "after SPY falls 3% in 5 days, does XLE beat SPY" is `--symbol XLE --benchmark SPY --condition-on benchmark`); treat the person's thesis as a hypothesis; conclude `no_edge` when that is the finding (a weak idea is still filed); answer in the idea's language (Spanish or English; keys stay English). The thesis has `origin: user`, `trigger {kind: idea, ref: event id}`, `edge_assessment`, `interpretation` and `assumptions`.
     **Counsel is mandatory for a user idea (waker, decided 2026-11-20).** After a successful `user_idea` wake the waker itself calls `request_counsel` (actor `waker`) for every thesis that is still a `draft`, was created at or after the moment the group's first event was offered to the engine, and whose first version has trigger `{kind: idea, ref}` with `ref` equal to one of the group's event ids (`event:ID` or the bare ID). Using the group's first event (not the attempt's start) means a draft made by a failed earlier attempt is still sent when a retry succeeds; second resolution; the ref match keeps a draft of another idea out, and the lower bound keeps out a stale draft whose id the hub reused after a wipe. Known limit: if the waker restarts between the failed attempt and its retry, the group is rebuilt from the replayed events and the earlier draft stays in `draft` (the person can send it with `thesis request-counsel`). A thesis the Analyst already sent is not a draft and is left alone (no double request). Audit: `counsel_requested` (thesis id and version) or `counsel_refused` (with the reason; never raised). The round is then woken by `pull_rounds` under the usual rules (launcher, different vendor, caps). Other templates are untouched, and a failed wake requests nothing.
   - `analysis_request`: a question, not a trade. The Analyst answers with a saved report (`analysts report save --kind analysis_request`). It produces no thesis, no plan and is not graded.
   **Submitting and reading ideas (the person's `idea` group, not for agents).** `analysts idea submit "text"` (or `--file F`, optional `--subject`) publishes the `idea` message with a publish token (`<home>/secrets/eventhub-manual.token`, mode 600, `--token-file` overrides) and prints the idea ID (`idea-<UTC time>-<6 hex>`, also the hub ref). Text over 512 characters, or read from a file, is saved unchanged as the note `<home>/notes/<id lowercased>.md` and the event text is `note:<name>`. Exit 0 stored or duplicate, 1 refused or bad input, 3 hub unreachable. `analysts idea show ID` prints one JSON object: the text or note, the hub event id and the linked theses (state, claim, `edge_assessment`, `interpretation`, `assumptions`, every Counsel verdict). Its `status` is `queued` (on the hub, no wake yet), `analysing` (a wake is running), `retrying` (the launcher failed, a retry is due), `skipped` (a limit or the pause skipped the wake; `waker_reason` says which), `abandoned` (retries used up), `analysed_no_thesis` (the wake ended without a thesis), `thesis_filed` (draft), `with_counsel` (submitted to Counsel), `done` (any later state), `unknown` or `hub_unreachable`. `idea list` shows the ideas known locally. A thesis is linked when its trigger ref is the idea ID, the hub event id, or `event:<id>`.
   Longer notes live in a user-owned file `<home>/notes/NAME.md`; the event text is `note:NAME`; the Analyst reads the file with `note_get` (read-only).
3. **Counsel's sample concerns.** Counsel must name `no_min_sample` and `small_sample` (and a count cited without a `sample` block) as a concern, and for a user idea must check `interpretation`, `assumptions` and that the premise was checked.
4. **Neutrality guard.** The Analyst may conclude "no edge". `edge_assessment` is required for a user idea; `weak` or `no_edge` forbids `high` confidence. A weak user idea is **still planned and filed** (the user's choice): the Registrar shadow-tracks it and Counsel's veto applies as to any thesis. `origin` lets the Registrar compare hit rates by origin.
5. **Operator environment preparation (design; the Operator is not built).** Before the Analyst works a new idea the Operator **checks** feeder coverage (ticker lists, price history depth, news sources) through the feeders' read APIs, and **proposes exact CLI commands** (for example a list addition in DataFeeder or NewsFeeder) that the user approves **one by one**.
   It never holds a free write path to feeder settings and never adds anything silently; where data is unavailable it tells the user. When ready it publishes a hub event telling the Analyst. Nothing in this repo gives the Operator or the Analyst a feeder write path.

## 9. Cost and rate limits

Mechanism here, politics the person's: the feeders' per-token limits (120 requests a minute; one request per tool call, `get_many_bars` batches); `max_drafts_per_day` and `max_counsel_rounds` (the store); `max_daily_cost_usd` (enforced by the waker, section 15); Counsel's and the waker's own budgets (open).
Analysis starts narrow and widens only when needed; a wake that finds nothing writes no thesis. Not decided: the model per role, a per-day token budget. What a wake costs is the person's estimate (`wake_cost_cents`); nothing was measured.

## 10. The user's Lens

The Lens (named, versioned weights, timeframes, top-N; stored in the engine's `ledger.db`) is the user's politics. Analysts is standalone and **does not read `ledger.db`**.
Decided by the user (2026-11-10): the waker passes the Lens IN THE PROMPT (a text file the person sets with `waker lens set`); the Analyst uses it to decide what is worth a thesis, records `lens: {name, version}`, and never invents or changes weights. With no Lens it may report raw facts and must not rank.

## 11. Guards

| Risk | Guard | Where |
|---|---|---|
| **Look-ahead** | Evidence `known_at <= as_of`; `as_of` not in the future; reads use `asof`/`ingest_time`; `time_estimated` flagged; ideas from data, not memory | code and skill |
| **Revised prices** | `get_bars` with `asof`; `get_adjustments`; flag `revised_possible` | tool use, skill |
| **Survivorship** | `sample.universe`; `current_constituents` sets `survivorship_risk` | code, skill |
| **Vague labels** | numeric `success`; the plan's conditions are typed, with numbers, direction-checked (a long's stop must be below, target above, levels ordered) | code, Counsel |
| **Small samples** | `sample.n` below `min_sample_n` sets `small_sample` and forbids `high`; with the setting unset no minimum is applied and the thesis is marked `no_min_sample` (visible to Counsel and the person) | code |
| **LLM memory** | sources are only the three services; remembered claims go in `memory_claims` (`llm_memory`); only forward testing counts | code, skill, process |
| **Untrusted outside text** | marked `untrusted`; quotes capped and re-labelled; rationale `llm_authored`; user notes and messages `user_authored`; no text chooses a tool, ticker or limit; no order, account, broker, order-id, routing or quantity field exists | MCP server, store, skills |
| **Confirmation bias / flattery** | `risks`, `invalidation` required; `edge_assessment` required for user ideas; weak edge forbids `high`; Counsel's veto equal for all origins | code, skill, Counsel |
| **Overriding Counsel** | no analyst path to `approved_by_counsel`; vetoed content cannot be resubmitted; verdicts append-only and filed | code |
| **Stale plan** | `proposal_ttl_hours`; stale plans flagged, blocked from acceptance until rechecked | code |
| **Stale data** | check `quality`, `as_of`, `list_symbols`, `list_sources`; empty is not quiet | skill |

## 12. Decisions, open questions, not verified

**Decisions from the user (2026-11-10, later): Claude Code is not used on the servers; the Analyst and Counsel run under OpenCode with other models, the launcher is `opencode run` (section 16); Counsel is a different vendor, declared by the person and recorded in the verdict.** Decisions of mine for the runner and the agent files (reversible): rounds come from `analysts.db`, not a hub event; shared limits; a skipped round waits for `waker counsel requeue`; the CLI profile gate; deny-all-first permissions; no web access for either agent; V2 agent files.
**Earlier decisions from the user (2026-11-10):** prediction and analysis only, real orders by hand; the thesis is a plan; Counsel holds the veto, a different vendor, `max_counsel_rounds` = 2; every thesis shadow-tracked automatically; the Registrar registers real orders only as the user reports them, simulated ones automatic, compared side by side;
user ideas and analysis requests through the Operator and hub; Operator proposes CLI commands the user approves one by one; Analyst initiative = events plus one daily scan; `origin` on every thesis; neutrality, "no edge" allowed, weak user ideas still filed; `analysis_request` = report, not graded.

**Decisions I made (reversible):** one MCP server for all services; writes by a separate role-grouped CLI, not MCP; stock/ETF only; the verdict is bound to version and hash; settings have no code default (unset means the stricter behaviour except the caps and expiry, where unset means none); the Lens comes in the prompt;
the plan's "time limit" = entry window in sessions and `max_holding_days` = calendar days; a stale plan is flagged and blocked from acceptance rather than auto-expired; the staleness clock starts at `as_of`; the `reject` and `require_changes` verdicts both go to `disputed` (reject is not terminal because rounds remain); `edge_assessment` is a required field for user ideas;
every frozen version is filed (not only the final one) so each Counsel round is shadow-tracked; the outbox is local and the Registrar copy wins; the `note:NAME` convention and slug-only note names; the added setting `max_daily_cost_usd`; verdict `vendor` is a required free-text field.

**Open questions for the user:**
1. Edge hypothesis and the ticker list (what the first thesis kinds are).
2. Values for `min_sample_n`, `proposal_ttl_hours`, `max_drafts_per_day`, `max_daily_cost_usd` (`max_counsel_rounds` is 2).
3. Which model for the Analyst and for Counsel (vendor pair), and a token or cost budget per day.
4. ~~How the waker hands the Lens to the Analyst~~ decided: in the prompt (section 15).
5. Do you want a digest of shelved or disputed theses, or only on request?
6. Should a thesis with several frozen versions count once or per version in the Registrar's hit rates (my default files each version)?
7. Pruning of the local working copy after the Registrar confirms receipts.

**Not verified:**
- Nothing has run against the real services or a real MCP host: tests use mocked HTTP, a loopback fake server and a stdio subprocess; the host allow-list per command group was not tried.
- The EventHub route comparison reads its `api.py` as text and passes; no request was made against a running hub. Its `message` events with topics `idea`/`analysis_request` follow its `send` rules (a free slug topic, 512-character text) from reading the code, not from sending one.
- The Registrar has no API; the stub is a placeholder; the filing outbox has no consumer. Verdict-before-outcome ordering and hit rates by origin are the Registrar's to compute (not built).
- The Operator front end and environment preparation are unbuilt; the Counsel runner is built but ran only against a fake launcher.
- Whether role separation by command group resists an agent with a full shell: it does not (section 6).
- Real token cost, rate-limit behaviour and a long running wake were not measured. Only loopback is supported.

## 15. The waker (`analysts waker ...`, built 2026-11-10)

A standalone process in this repo: HTTP to EventHub over loopback only (standard library `http.client`, no import of EventHub, no proxy, no redirect), with a `read,ack` consumer token read from a mode-600 file
(default `<home>/secrets/eventhub.token`, or `--token-file`; a group- or world-readable file is refused). The token is sent only in the Authorization header to `127.0.0.1`; it is never printed, logged, stored in the database,
put in argv or passed to the launcher (environment variables with TOKEN in their name are removed). No engine, no Gatekeeper, no order path: it only starts an agent session.

**Politics (the person's; set only at the CLI; no defaults; nothing is shipped enabled; unset means NOTHING WAKES).** All in `analysts.db`; every change goes to `settings_history`, every decision to the append-only `wake_audit`.
- Rules: `waker rules add [--kind K] [--source S] [--subject T] [--topic X] --profile analyst --template NAME [--note ..]` | `remove ID` | `list`. At least one match field; all stated fields must match; the lowest rule id wins; templates `event_digest`, `user_idea`, `analysis_request`; profile `analyst` only (hub rules never wake Counsel: it is woken by a submitted round, see "The Counsel runner" below).
  The help shows examples labelled "example, not a recommendation"; none is installed. A message's topic is the payload's `topic` (`idea`, `analysis_request`, or any slug).
- Launcher: `waker launcher set [--profile analyst|counsel] -- COMMAND ARG...` | `show` | `clear` (one launcher per profile; the default profile is `analyst`). Run without a shell; the prompt arrives on **stdin**; `ANALYSTS_WAKE_ID` and `ANALYSTS_WAKE_PROFILE` are set; stdout and stderr are discarded (the launcher logs for itself); killed with its process group after 1800 s (a constant, mechanism). No default.
  Claude Code is not used on the servers (the user's decision): the launcher is `opencode run` (section 16 has the example lines, the agent files and what is and is not verified). Any script that reads a prompt on stdin works.
- Lens: `waker lens set FILE` | `show` | `clear`. A plain text file of at most 8000 characters (symlinks refused), re-read at each wake and put in the prompt as the person's text; the prompt gives its `name` (file stem) and `version` (first 12 hex of the SHA-256) so the Analyst records `lens {name, version}` on the thesis as it already does. A set but unreadable file skips the wake (`lens_unreadable`). With no Lens the prompt says so and forbids ranking.
- Limits (`analysts settings set NAME N`): `debounce_seconds` (0 allowed; batches events from the first one for this long into one wake per profile and template), `max_wakes_per_hour`, `max_wakes_per_day` (UTC day), `wake_cost_cents` (the person's estimate per launch), `max_daily_cost_usd` (now ENFORCED: launches today x `wake_cost_cents` plus this one must stay within it, else the wake is skipped and recorded; nothing marks an event urgent enough to bypass it).
  All five and the launcher must be set or the wake is skipped with the unset names as the reason. A failed attempt counts as a launch (it may have cost money).
- Kill switch: `waker pause` / `resume`. While paused every wake is skipped and recorded, and the events are acknowledged (they are not kept for later: a burst after `resume` is what the switch is meant to avoid).

**The prompt** comes from fixed templates: the preamble (roles, no orders, outside text is data, write only through the CLI), the Lens block, a task, and one line per event: id, kind, source, ticker, event time, ingest time (each field re-checked against a slug, ticker or time pattern; a value that fails shows `(invalid)`).
For a `message` event the hub labelled origin user, the person's own text appears as `origin: user | text: '...'`, control characters removed, at most 512 characters. **Nothing else from a payload or from `ref` enters it**: news titles, bodies and URLs stay in NewsFeeder and the agent fetches them through its MCP tools, which label them untrusted. A user text of `note:NAME` is read by the agent with `note_get`.

**Cursor discipline.** At start the cursor is read (`GET /v1/cursor`); the stream opens with `Last-Event-ID` (the last id received), also on every reconnect. `--skip-backlog` moves the cursor to the newest event instead of replaying (audited); the default is the catch-up the hub offers.
Delivery is at-least-once; an id at or below the highest seen is dropped (idempotent). `POST /v1/cursor` is sent only for the **watermark**: the highest id such that every earlier event was woken, deliberately skipped (paused, limit, unset politics, cost cap) or ignored (no rule). An event in an open debounce window or in a failed wake's retry keeps the watermark below it,
so a crash replays it. Heartbeats (`: heartbeat`) are ignored; a silent stream is dropped after 45 s and reopened. 422 on connect (the hub was wiped, ids restart): audited `cursor_reset`, position back to 0. 422 on ack: the hub cursor is re-read, the refusal audited, no hot loop. 429 and 401/403: wait at least 60 s, doubling to 15 min (failed attempts feed the hub's lockout).
Hub down: reconnect with exponential backoff, 1 s up to 60 s, never hot.

**Failures.** A launcher that exits non-zero, cannot be run or times out is audited `failed` and retried at 30 s, 60 s, 120 s ... up to 1 h; each retry re-checks every limit; after 5 attempts the wake is `abandoned` (audited) and its events are acknowledged. A stop signal during a launch kills it and leaves the events un-acked (the hub replays them).

**Daily scan.** `analysts waker scan` (cron-friendly, exit 0) queues one scan per UTC day in `analysts.db` (a second call the same day is a no-op) and warns on stderr when no waker runs; the running waker takes it from the queue through the same limits (no debounce) with the `daily_scan` template.
A scan needs no rule: the person's crontab line is the opt-in (my decision; reversible). A failed scan keeps its attempt count across a waker restart.

**Audit.** `waker audit [--limit N]` prints `wake_audit` rows: `launch` (an attempt; carries the cost), `woke`, `failed` (with the retry delay), `skipped` (reason: `paused`, `unset:...`, `max_wakes_per_hour`, `max_wakes_per_day`, `max_daily_cost_usd`, `lens_unreadable`), `abandoned`, `ignored` (a range of events no rule matched, with the count), `info` (`cursor_reset`, `skipped_backlog`, `ack_refused`). Rows hold ids, rule ids, profile, template, cost and exit code: no event text, no secret.

**Process (the feeders' conventions).** `waker run` (foreground), `start` (background, new session, log `<home>/instances/<name>/logs/waker.log`), `stop` (SIGTERM, waits up to 30 s), `status` (JSON: running, pid, paused, which politics are set, limits, pending scans, last audit rows).
Pidfile `<home>/instances/<name>/run/waker.pid`, removed on every exit path; a live pid makes `run` and `start` refuse (exit 1); a stale file is ignored. Log lines are `<UTC time> <text>` and never carry a token, header or event text. No Operator front end.

**Text for EventHub's docs (a note kept here; the EventHub repo was not edited).** Step 7 of its section 11 is realised by `analysts waker` in the Analysts repo, not by an `eventclient` in agentic_trading. It is a consumer with a token of scopes `read,ack` (create it with `eventhub tokens create waker --scopes read,ack --file <analysts home>/secrets/eventhub.token`; the consumer name is the token name, so one waker per token),
opens `GET /v1/events/stream` without server-side filters (the person's rules decide), resumes with `Last-Event-ID`, acknowledges with `POST /v1/cursor` only up to the id it has fully handled, and treats 422 (cursor ahead of a wiped hub), 429 and heartbeats as described above. Wake rules and the Lens live in `analysts.db`, not in `ledger.db`.

**Decisions of mine (reversible):** paused and limit skips acknowledge the events (nothing is replayed after `resume`); a cap skip is final, not deferred; one wake per (profile, template) group per window; the first matching rule by id wins; the prompt shows only whitelisted fields; the launcher gets the prompt on stdin and its output is discarded; retries 30 s doubling to 1 h, 5 attempts; a scan needs no rule; a failed attempt counts toward the hourly, daily and cost limits; costs are the person's estimate per launch, not measured; the new limits live in `settings` (cost in cents because `max_daily_cost_usd` is whole dollars).
**Open questions for the user:** values for the five limits and the cost per wake; the launcher commands; whether paused events should be held instead of dropped; whether a cap skip should defer to the next window; whether a scan should respect a market calendar.

### The Counsel runner (built 2026-11-10)

**Trigger without a new hub event.** `analysts thesis request-counsel` already freezes a version and moves the thesis to `submitted_to_counsel` in `analysts.db`. The waker reads that state: every tick it lists the theses whose latest state is `submitted_to_counsel` (`store.open_rounds()`), and each one whose round (thesis id + version) has no final decision yet becomes a wake of profile `counsel`, template `counsel_review`. No EventHub kind and no `eventhub kinds add` line is needed, and Counsel needs **no hub token**: the single `read,ack` token of the waker is unchanged and is never given to either agent. (Why not an event: an event would need a publisher token for the Analyst's path and would put the trigger outside the database that already holds the truth.)
**Opt-in and politics (all the person's, no defaults).** Nothing is pulled until `waker launcher set --profile counsel -- ...` is set (a Counsel launcher of its own, separate from the Analyst's). The wake then needs the same five limits, and the declared identities (`waker identity set`, above); if one is unset the round is skipped, audited with the unset names, and waits. The limits are SHARED with the Analyst (the same hourly and daily counts and the same cost cap, one `wake_cost_cents` per launch), so a busy day of events can crowd Counsel out: that is a decision of mine, reversible. There is no urgent override; `waker pause` stops Counsel too.
**Rounds.** One wake per round; a failed launch is retried like the Analyst's (30 s doubling to 1 h, 5 attempts, then `abandoned`; the attempt count survives a restart because it is rebuilt from the audit). A round whose verdict arrives (or whose thesis moved) before its wake is closed without a launch (`skipped`, `round_closed`). A revised version is a new round. Unlike hub events nothing is acknowledged, so a skipped, abandoned or empty-handed round (launcher exit 0 but no verdict) is not retried silently: `waker status` lists `counsel_rounds` (with `final` and `last_decision`), and `analysts waker counsel requeue ID` (the person's command) wakes Counsel for it again, through the same limits. `waker counsel rounds` lists them. Audit rows of a round carry `thesis_id` and `version` (columns added to older databases when they are opened).
**The prompt** is a fixed template with the thesis id, the version, the content hash (re-checked as integers and 64 hex) and the person's Lens: no claim, rationale or confidence. Counsel fetches the frozen version through `thesis_get`. The design does not say Counsel is blind to the Analyst's confidence, so it is not enforced (an open question); the agent text tells Counsel to form its own view first and treat confidence as a claim.
**Role separation (tested, with mutation checks).** The Analyst profile cannot record a verdict and Counsel cannot edit a thesis, at three levels: the agent files' permission matrix (`tests/test_agents.py`, with a model of OpenCode's documented rule semantics), the CLI's profile gate (`tests/test_wake_profile_gate.py`), and the store's role-checked lifecycle (existing). Under `ANALYSTS_WAKE_PROFILE=counsel` the CLI takes the verdict's `model` and `vendor` from the person's declaration and refuses when the vendors are equal or unset.
**Not built or not verified:** a real Counsel run (no LLM ran; the tests use a fake launcher); that a real `opencode run` session inherits `ANALYSTS_WAKE_PROFILE` into its shell tool and MCP children (documented nowhere I read; the gate then simply does not apply and the allow-list is the gate); Counsel's own MCP token (it uses the same read tokens as the Analyst through the same `analysts mcp` and `<home>/secrets`; a separate set would need its own `--home`: open question).
**Not verified:** a real launcher (`opencode run` or any LLM host) and its flags; real wake costs and token spend; Linux; a launch near the 1800 s kill (tested with a short timeout only); a hub restart under the real daemon (the wiped-hub 422 path ran only against a fake hub, the real daemon once end to end); several agent profiles under a real daemon (the Counsel runner ran against a fake launcher only); `waker scan` from a real crontab; many events in one window at volume; wall-clock changes (rate windows use the wall clock).

## 13. Build order for the rest (suggested)
1. Answer the open questions above (1 to 3 first).
2. Register the MCP server with a real OpenCode and test the per-profile allow-list (section 16).
3. ~~Counsel runner that calls `counsel record` (different vendor).~~ built (section 15); next: a real run under OpenCode with two vendors.
4. ~~EventHub step 7, the waker and the daily scan~~ built (section 15); next: register it with a real host and watch real costs.
5. Registrar API: shadow tracking, user-reported real orders, side-by-side comparison, hit rates by origin; then replace the stub and wire `filing`.
6. Operator front end: present, recheck, environment preparation, relaying ideas and requests.
7. Forward-test for 3-6 months before any model is fitted.

## 14. Tests
`.venv/bin/pytest` (all offline; a guard blocks every non-loopback connection). Earlier run 2026-11-10: 307 passed, 0 skipped (239 before the waker; the waker added 68: 33 engine, 24 fake-hub process, 9 CLI, 1 end-to-end against the real EventHub daemon, which skips when its checkout is absent; 15 mutation checks by hand, all caught, see section 15) (the three sibling route-drift tests, DataFeeder, NewsFeeder and EventHub, ran because they are checked out next to this repo; they skip otherwise). Written test-first: the new tests failed before the code changed.

Counsel runner, agent files and OpenCode (section 16): 418 passed in the full suite (338 before, plus 80: 19 Counsel runner and engine, 30 profile gate and identity CLI, 31 agent permission matrix and mutation checks). Written test-first. Mutation checks done by hand, all caught: profile gate off, a profile group widened (Analyst gets `counsel`, Counsel gets `thesis draft`), identity override off, vendor comparison always false, round pulled twice, closed round launched, wrong launcher for the profile, vendor check off, requeue marker ignored; and 13 widened or narrowed permission rules in the agent files (Analyst may record a verdict, Counsel may draft, web allowed, deny-all removed).

## 16. OpenCode on the servers: agent files, permissions, skills, launcher

Claude Code is not used on the servers (the user's decision, 2026-11-10). The Analyst and Counsel run under OpenCode (https://opencode.ai) with the person's models; the waker's launcher is `opencode run`. Model names, endpoint and key files are the person's: nothing here sets a default.
**Docs read 2026-11-10 (all fetched, none run):** agents https://opencode.ai/docs/agents/, permissions https://opencode.ai/docs/permissions/, skills https://opencode.ai/docs/skills/, MCP https://opencode.ai/docs/mcp-servers/, rules https://opencode.ai/docs/rules/, config https://opencode.ai/docs/config/, CLI https://opencode.ai/docs/cli/ and https://opencode.ai/docs/cli/commands/, migration https://opencode.ai/docs/migrate-v1/, and the V1 pages https://opencode.ai/v1/docs/agents and https://opencode.ai/v1/docs/cli.
**Two schema generations exist.** The current docs are **V2** (`permissions` as an ordered list of `{action, resource, effect}` rules, `shell` for bash, `mcp.servers`, `disabled`, no `tools` map); V1 used `permission:` maps with `bash` patterns and `mcp` servers directly. A file is read as one or the other. `agents/analyst.md` and `agents/counsel.md` are **V2**. Which one is installed on a server was not checked (the V2 curl installer replaces V1; a package-manager install is probably V1). V1 form of the same rules, from the V1 docs' example and NOT tested: `permission: {"*": deny, edit: deny, webfetch: deny, websearch: deny, bash: {"*": deny, "analysts thesis draft *": allow, ...}}` (last matching rule wins; MCP tool and skill keys in V1 were not read, so they are not verified).

**What the docs confirmed.** Agent markdown files live in `~/.config/opencode/agents/` or `.opencode/agents/`; the body is the system prompt; `description`, `mode` (`primary` for a custom agent), `model` (`provider/model`) are fields. Permission rules: the LAST matching rule wins; `*` matches any characters including `/`; a pattern ending in ` *` also matches the bare command; no matching rule means `ask`; the base policy ALLOWS everything, so every agent here starts with `* * deny`. Shell commands are split into subcommands and each is checked (so `analysts thesis draft x; rm -rf y` should hit the deny rule); commands the scanner cannot analyse are an error. MCP tools are named `<server>_<tool>` and are permitted by `action: "analysts_*"`. Skills: directory form `<id>/SKILL.md`, found in `.opencode/skills`, `.claude/skills`, `.agents/skills`, `~/.config/opencode/skills`, or any directory listed in the config's `skills` array; the model loads one with the `skill` tool, controlled by `action: skill`. `opencode run [message..]` exists with `--agent`, `--model`, `--format json`, `--file`, `--continue`, `--session`, `--auto`. `{file:path}` and `{env:NAME}` substitute into the config.
**What the docs did NOT say (not verified):** whether `opencode run` reads the prompt from stdin (only a positional message is documented); what a headless run does with an `ask` (the agents never rely on it: everything not allowed is denied); exit codes; whether child processes (the shell tool, MCP servers) inherit the launcher's environment (so `ANALYSTS_WAKE_PROFILE`, which the CLI gate needs); `--dir` for `run` (V1 lists it, V2 does not); the V2 provider field for an OpenAI-compatible base URL (the config page showed only `settings.apiKey` and `models`: read https://opencode.ai/docs/providers/ when configuring the endpoint); whether a heredoc (`analysts thesis draft <<'EOF' ... EOF`, how the agent passes JSON, since file edits are denied) passes the shell scanner and matches `analysts thesis draft *`; whether the `skills` entry may point at the parent directory (`<repo>/skills`) holding the skill directories; per-agent MCP enabling (not documented: the matrix denies by permission instead). If the heredoc does not pass, the fallback is an `edit` allow rule for one scratch directory and `--file` (the CLI already supports it).

**Files.** `agents/analyst.md` and `agents/counsel.md` (system prompts adapted from the user's own bsdero/starry prompts: `role_economist`, `role_researcher`, `role_historian`, `role_stockbroker` for the Analyst, `role_codereviewer`, `role_researcher`, `role_historian`, `role_economist` for Counsel, plus `default.md`; each header credits it; rewritten to this system's rules). They carry identity, character and hard limits and point to the skills for the working rules: no content is duplicated (a test checks no skill line is copied). Skills stay where they are: `skills/analyst/SKILL.md`, `skills/thesis/SKILL.md` (name equals directory, kebab-case, a description: the directory form OpenCode documents). The Analyst may load both; Counsel only `thesis`.

**Permission matrix** (everything not listed is denied; both roles: no webfetch, no websearch, no read/edit/glob/grep, no subagent, no question, no external directory):

| | Analyst | Counsel |
|---|---|---|
| MCP `analysts_*` (all read-only) | allow | allow |
| `analysts thesis draft\|revise\|request-counsel\|withdraw\|shelve` | allow | deny |
| `analysts thesis show\|list` | allow | allow |
| `analysts report save\|show\|list` | allow | deny |
| `analysts counsel record` | **deny** | allow |
| `analysts operator\|filing\|settings\|waker\|mcp`, global flags before the group (`--actor`, `--instance`), any other command | deny | deny |
| skills | `analyst`, `thesis` | `thesis` |

Web policy: denied for both. News and provider text is untrusted, web pages are dated after the thesis's `as_of` (look-ahead) and a thesis may cite only datafeeder, newsfeeder and eventhub evidence anyway; the person may loosen it by editing the rules. The patterns say `analysts`: the binary must be on the session's PATH under that name (an absolute path would not match). A global flag such as `--actor` before the group does not match any allow rule, so a session cannot choose its audit name.

**Setup the person (or InfraSetup's generator) does; this repo creates none of it.** (V2 shapes, from the docs read; adapt the paths.)
1. Agents: `ln -s <repo>/agents/analyst.md ~/.config/opencode/agents/analyst.md` (and `counsel.md`), or `OPENCODE_CONFIG_DIR`.
2. `opencode.jsonc`: `"mcp": {"servers": {"analysts": {"type": "local", "command": ["<repo>/.venv/bin/analysts", "--home", "<home>", "mcp"]}}}`, `"skills": ["<repo>/skills"]`, the provider with the endpoint, and its key through `{file:<path>}` (the waker removes environment variables whose name contains TOKEN from the launcher's environment, so do not name the key variable that). Two providers, since Counsel is another vendor.
3. Run the sessions from a neutral directory (systemd `WorkingDirectory=<home>/agent-work`), not from this repo: OpenCode loads `AGENTS.md` from the working directory upwards and this repo's is the coding rules for developers.
4. Declare politics: `analysts waker identity set --profile analyst --vendor VENDOR_A`, `analysts waker identity set --profile counsel --vendor VENDOR_B --model MODEL_B`.
5. Launchers. Examples, not defaults, never run in a test. Because the documented `opencode run` takes the message as an argument and stdin reading is not documented, the sample bridges stdin to the argument (the prompt holds only whitelisted ids, tickers, the person's own text and the Lens):

       analysts waker launcher set -- sh -c 'exec opencode run --agent analyst --model "$1" "$(cat)"' wake PROVIDER_A/MODEL_A
       analysts waker launcher set --profile counsel -- sh -c 'exec opencode run --agent counsel --model "$1" "$(cat)"' wake PROVIDER_B/MODEL_B

   If your `opencode run` reads stdin, `analysts waker launcher set -- opencode run --agent analyst --model PROVIDER_A/MODEL_A` is enough (not verified). No `--auto`: nothing here ever asks.
6. The old Claude Code lines are for a developer's machine only; `setup.sh --register-mcp` still prints a `claude mcp add` line and is unchanged (it is not used on the servers).

## 17. The sector radar (`analysts radar ...`, built 2026-11-20; design in `design_docs/screener_explorer.md` sections 7-9)
Pure code in `src/analysts/radar.py`: no model, no tokens, no wake, no notification (the gate and the `inspiration` event are Phase 4). It is the PERSON's group (cron or by hand); no wake profile may run it, so the Analyst cannot change or rerun it. It reads DataFeeder daily bars over loopback REST with the same client as `study` (GET /v1/bars with `end` = as_of, and a second filter on ts <= as_of) and writes only to `analysts.db`.
- **Profile (politics).** Every number lives in a versioned, hashed profile in `analysts.db` (`radar_profiles`): benchmark, sector ETF list, `rank_window`, the two windows (example 20/60), the two trend averages (50/200), breadth average, `rotation_sessions`, `rank_change_n`, `min_sample_n`, forward horizons, `stale_days`, bootstrap size and level, control seed and draws, context ratios and levels, and the sector map (the user's tickers per ETF). No key has a default (a missing key is refused). The hash is SHA-256 of the canonical JSON; the same content is not a new version, any change is a new version of its name. Nothing is adopted by default: `radar profile set` (JSON on stdin or `--file`) stores and adopts; `radar profile seed-example` stores and adopts the labelled example (the section 7 draft table; "example, not a recommendation"); `radar profile use V` re-adopts (V = hash prefix of 6+, `name:N`, or a version number). Adoptions, profiles, the log and the run log are append-only (triggers).
- **Signals.** Relative strength: return over each window minus the benchmark's over the same joined sessions, ranked on `rank_window` (ties by symbol). Trend: close against the fast and slow averages (distance and above/below; none when history is short); breadth: names of the sector map above their own average (counted, missing names listed with the reason). Rotation: rank change over `rotation_sessions`, positive = moved up; `rank_change_flag` only marks |change| >= `rank_change_n`. Context ratios and levels are shown and never scored. A sector with no bars, no bar on the as_of session, or too little history is listed as unavailable, not ranked. The effective as_of is the benchmark's last session on or before the requested date; staleness (calendar days, `stale_days`) is reported and a caveat added. **News intensity is NOT computed**: NewsFeeder tag coverage is not verifiable here, so it is left out and the output says so. Volume surge is also not built (closes only).
- **Output.** `radar run` prints JSON: profile name, hash, as_of, requested as_of, staleness, every number per sector, unavailable list, context, caveats, what was logged and the looks count. No prose verdict.
- **Log, metadata and looks (review fixes 2026-11-20).** `(version, as_of)` is ATOMIC: if any `radar_log` row exists for it the whole run is ignored (nothing added, so no ties or mixed universes) and reported as existing (`logged.ignored`, with a caveat); the first run also appends one `radar_meta` row (append-only): `universe_size` (= len(profile sectors)), `n_ranked`, `unavailable` (JSON), `staleness`, `requested_as_of`, `logged_at`, `complete` (every sector ranked) and `retro`. Rows logged before metadata existed get a derived row at the next `ensure_schema` (`complete` = rows for that date equal len(sectors) of the profile, `migrated` 1, `retro` 0 because the old flag also marked ordinary next-morning runs; log rows are never rewritten). A run that ranks no sector writes nothing, is not a look, and says so (`logged.logged` false). `radar_runs` records every other run, including an ignored rerun. "Looks" = runs and distinct as_of dates per version. **Retro** = the person passed an explicit `--as-of` earlier than the latest completed session found in the feeder (one extra benchmark read from as_of onward, sessions before today only; never a signal); a run without `--as-of` is never retro. Past-date runs read today's stored bars, not point-in-time restated bars.
- **Scoreboard.** `radar scoreboard [--version V] [--include-retro]`: for each forward horizon, the excess return (against the benchmark) of the top-ranked sector, the mean over all logged sectors, and a fixed-seed random control (`control_draws` seeded picks per date, informational, not part of the edge criterion). Windows are counted on the BENCHMARK session calendar (h sessions after the as_of); a sector missing its as_of bar or the target bar is `missing_data`, never stretched to a later bar; no benchmark session yet is `pending_future`. Incomplete dates are always excluded and counted (`dates_excluded_incomplete`); retro dates are excluded unless `--include-retro` (`dates_excluded_retro`); per horizon `n`, `n_without_retro`, `n_with_retro`, hit rate, median and a moving-block bootstrap interval (seeded; with fewer than 2 observations the interval is None and never counts as above zero). **Block rule:** a block is the observations whose session index lies within h sessions of the block start (h = the horizon), so it never spans more than h sessions whatever the gaps; with contiguous dates it equals the usual blocks of h observations. Overlapping windows mean n overstates the evidence. A feeder error other than 404 or an empty answer (HTTP 5xx or 429, unreadable bars, duplicate dates) aborts `run` (nothing logged) and `scoreboard` with exit 1 and the symbol named (the benchmark is named as such); only 404 or empty means a symbol is unavailable. Duplicate tickers in a NEW profile's `sector_map` (within or across ETFs) are refused; stored profiles and the hash function are unchanged. `rank_change` is None when the sectors ranked then and now differ (`n_ranked_then` is returned).
- **The edge line is mechanical.** `no demonstrated edge yet` unless, at every horizon, n >= `min_sample_n` (counting only the dates the scoreboard uses), the interval for top-minus-all has a lower bound above zero, and `missing_data` is 0; reasons are listed. The criterion is the person's politics and is printed with the scoreboard (`edge_criterion`): the interval is central at `ci_level`, so using only the lower bound is one-sided at (1+ci_level)/2; no correction for the number of horizons. When the thresholds are met the line is a statement about thresholds ("in-sample, one profile version, not a forecast"), not advice.
- **Digest.** `radar digest [--as-of D] [--version V] [--include-retro]`: plain text of the latest logged table (marks an INCOMPLETE date) plus the scoreboard with the used and excluded counts, n with and without retro, `pending_future`, `missing_data`, the block rule and the criterion (if the feeder fails it says `scoreboard unavailable: ...`). Nothing is sent anywhere.
- **News intensity (built 2026-11-20; design in `design_docs/news_intensity.md` of the trading repo; code `src/analysts/news_intensity.py`).** OPTIONAL profile block `news_intensity` {`symbol_set` etf|etf_plus_names|names, `baseline_sessions` B, `min_baseline`, `min_baseline_days`, `compute_relative`}, all the person's numbers, no defaults. A profile without the block keeps its exact old hash and runs as before (`news_intensity: "not configured"`); the labelled example block is only added by `radar profile seed-example --news-intensity-example`. With the block, `radar run` reads vendor daily mention counts from NewsFeeder `GET /v1/counts` (token `<home>/secrets/newsfeeder.token`, URL from `NEWSFEEDER_PORT` or port 8701, loopback only, one request for sectors plus their names, split only when a cap of 100 symbols or 400 days needs it) and, per sector, computes `n_today` (summed over the symbols with a usable row on as_of), the median and MAD of the previous B benchmark sessions (days with no row are MISSING, never zero; `baseline_days_available` is reported), `intensity_ratio` (None, reason `insufficient`, if the median is below `min_baseline` or the days below `min_baseline_days`), the robust z `(n - median) / (1.4826 MAD)` (None, `zero_mad`, if MAD is 0) and the sector-relative ratio (ratio divided by the median ratio of all sectors that day; needs 3 sectors). Suspect-outage rows are excluded and counted; retro rows are used and flagged. Sets `etf` and `etf_plus_names` are both computed and logged (the append-only `radar_news` table, written in the same transaction as a FIRST run; one status row plus one row per set and sector); the printed JSON, `show` and the digest carry the configured set with the caveat (vendor mention counts, boilerplate and multi-ticker articles, not relevance). CONTEXT ONLY: it never changes a rank or a score. If NewsFeeder is unreachable, the token is refused or missing, the radar still runs and says `unavailable` with the reason (recorded, never zeros). `radar_news` is created by `ensure_schema` (CREATE only; old rows are never rewritten).
- **Retro pre-check.** `radar intensity-check [--profile NAME] [--version V] [--horizons 20,60] [--from DATE]` (default from: one year back): for every session, each sector's intensity z (and relative ratio) from fetched counts (retro allowed, FLAGGED) and DataFeeder bars, the top-intensity sector (at least 3 sectors with a value), and its forward excess return against the benchmark versus all compared sectors and the same seeded random control, with the scoreboard's own helpers (`_forward`, `_control`, `_horizon_block`, `block_bootstrap`; the scoreboard was refactored to share them, output unchanged), n, interval and the existing `no demonstrated edge yet` line. It states that it is retro and not a live result, and writes nothing to the log or scoreboard (not a look).
- **Not verified:** a live run against the real DataFeeder with real ETF bars (tests use a fake local feeder); the example profile's ticker map is a draft from the design doc.
