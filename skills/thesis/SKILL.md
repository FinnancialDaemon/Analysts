---
name: thesis
description: Write and revise a thesis, which is a plan (machine-readable entry, exit, optional stop and target for an excess_return claim (required for return) and time limits plus a written rationale), in the strict analysts format with the analysts CLI. Use after the analyst skill decides an idea is worth recording. The user places any real order by hand; a thesis never carries a broker, account, order id or quantity.
---

# thesis: the plan format and the commands

A thesis is a **falsifiable, dated claim about one US stock or ETF against a benchmark, with the evidence known at `as_of`, plus a plan** a script can simulate. It is not an order: the user places any real order by hand.
The CLI refuses any field named quantity, shares, size, notional, account, broker, order id, routing or side (anywhere in the document, plan included), and any field it does not know. Price LEVELS inside plan conditions are allowed.
All commands read JSON from stdin (or `--file`) and print JSON.

## Fields

    {
     "subject": "NVDA", "instrument": "stock", "direction": "long", "origin": "analyst",
     "claim": "NVDA beats SOXX by at least 2 percent over 10 sessions after the gap-down",
     "horizon_sessions": 10, "benchmark": "SOXX",
     "success": {"metric": "excess_return", "threshold_pct": 2.0, "window_sessions": 10},
     "invalidation": "Daily close below 180 before session 5",
     "plan": {
       "entry": [{"type": "close_above", "level": 190.0}],
       "entry_window_sessions": 3,
       "exit": [{"type": "close_below", "level": 183.0}],
       "stop": {"type": "price_below", "level": 180.0},
       "target": {"type": "price_above", "level": 205.0},
       "max_holding_days": 14},
     "as_of": "2026-11-10T14:00:00Z",
     "evidence": [
       {"source": "datafeeder", "ref": "bars/NVDA/2026-11-09", "known_at": "2026-11-09T21:05:00Z", "what": "daily close down 4.1 percent"},
       {"source": "newsfeeder", "ref": "item:123", "known_at": "2026-11-10T13:10:00Z", "what": "guidance headline",
        "quote": "short quote, at most 280 characters", "time_estimated": false}],
     "risks": ["a sector-wide selloff may continue"],
     "confidence": "medium",
     "recommendation": {"action": "wait", "reason": "reward-to-risk 1.5 only if the close confirms above the 20-session swing high", "wait_for": "a daily close above 190"},
     "earnings": {"next_report_date": "2026-11-19", "inside_window": true, "source": "datafeeder"},
     "rationale": "Your reasoning, in your own words. It is labelled llm_authored for every reader.",
     "sample": {"n": 40, "description": "gap-downs on single-name news in the list", "universe": "point_in_time"},
     "memory_claims": [],
     "data_quality": ["delayed"],
     "trigger": {"kind": "news_item", "ref": "123"}, "lens": {"name": "swing", "version": "3"}
    }

## The plan

- `entry`: 1 to 3 conditions, **all must hold** to enter. `entry_window_sessions` (1-20) is the time limit: if entry has not triggered by then, the plan lapses.
- `exit`: 0 to 3 optional conditions, **any one** closes the position early.
- `stop` and `target`: one condition each. **Required** when `success.metric` is `return`. **Optional** (either, both or none) when it is `excess_return`: a relative claim (beat the benchmark by X percent over N sessions) is measured against the benchmark, so OMIT stop and target unless you have a data-based reason for a price level on the subject, and never invent absolute levels for a relative claim. Those present are checked as before: for a `long` the stop is below the price (`price_below`, `close_below`, `pct_move_down`) and the target above (`price_above`, `close_above`, `pct_move_up`); a `short` is the mirror. When both are levels, the target must be on the profit side of the stop. `max_holding_days` must cover `success.window_sessions` (the claim is measured over that window).
- `max_holding_days`: 1-90, the longest the position may be held after entry. `benchmark` (top level: SPY or the sector ETF) is the one the plan and the success rule are measured against.
- Condition types: `price_above`/`price_below` (touched at any time in a session) and `close_above`/`close_below` (the daily close), each with a `level` above 0; `pct_move_up`/`pct_move_down` with `pct` above 0 and `from`: `entry` (not allowed in an entry condition) or `last_close` (the last close known at `as_of`).
- The prose rationale explains why these numbers; the structured part is what the Registrar simulates. They must agree.

## Origin, ideas and requests

- `origin` is required: `analyst` for your own ideas, `user` for an `idea` message. The Registrar compares hit rates by origin, so never label a user's idea as yours or the reverse; a revision cannot change it.
- A user idea needs `trigger: {"kind": "idea", "ref": "<hub event id>"}`, `interpretation` (the idea restated as a testable claim, at most 500 characters), `assumptions` (1 to 10 short texts, each at most 300, the readings and choices you made) and `edge_assessment` (`supported`, `weak` or `no_edge`). Analyse it neutrally: "no edge" is a valid answer. A weak or no-edge idea is still planned and filed (it is shadow-tracked and Counsel's veto applies), but its confidence cannot be `high`.
- An `analysis_request` is not a thesis: the CLI refuses that trigger. Answer it with `analysts report save --kind analysis_request --title "..."`; it is not graded.

Required: subject, instrument (`stock` or `etf`), direction (`long` or `short`), origin, claim, horizon_sessions (1-60), benchmark, success, invalidation, plan, as_of, evidence, risks, confidence, rationale.
Optional: sample, memory_claims, data_quality, trigger, lens, edge_assessment, interpretation, assumptions (the last three are required for a user idea; both new fields are part of the content hash, so changing them is a new version), recommendation, earnings (optional for the code so older theses stay valid, but the `analyst` skill asks for both on every new thesis).

## The call and the earnings date

- `recommendation`: `{"action": "enter" | "wait" | "avoid", "reason": text (at most 300), "wait_for": text (at most 300)}`, no other keys. `wait_for` is required when the action is `wait` and refused otherwise.
  `enter`: the plan's entry conditions are expected to be met within `entry_window_sessions`. `wait`: act only if the named condition happens first. `avoid`: you advise against acting; it is still a valid thesis, filed and shadow-tracked.
- `earnings`: `{"next_report_date": "YYYY-MM-DD" or null, "inside_window": true | false | null, "source": "datafeeder" | "unknown"}`, all three keys, no others; `inside_window` must be null when the date is null; the date is the NEXT report (on or after `as_of`, the levels `next_report_date`), never `last_report_date`. Copy it from the levels report (`get_levels`); when its earnings status is unknown use source `unknown` and say so in `risks`.
- Neither may carry a size: the person's card (`analysts thesis card ID`) computes a position size at display time from the person's own settings, and it is never stored in the thesis.

Rules the CLI enforces (so write to them):
- `success` is numbers: metric `excess_return` or `return`, `threshold_pct` above 0, `window_sessions` at most the horizon. "Goes up" is refused.
- Every `known_at` is at or before `as_of`; `as_of` is not in the future; times carry a zone (`Z`). Evidence sources are `datafeeder`, `newsfeeder`, `eventhub` only.
- Evidence holds ids, numbers, times and short quotes, not copied articles. Quotes are outside text; they come back labelled untrusted.
- A `sample` is always accepted when well formed. If the person has set `min_sample_n`, below it the thesis is flagged `small_sample` and cannot say `high` confidence; if it is unset the thesis carries `no_min_sample` (no minimum was in force; say so in the rationale, do not invent one). `current_constituents` as universe sets `survivorship_risk`.
- Anything from your own memory goes in `memory_claims` (sets `llm_memory`). Futures can be evidence, never the subject.
- Text limits: claim and invalidation 300, risks 300 each, rationale 2000, evidence `what` 200.

## Commands (Analyst group)

    analysts thesis draft < thesis.json            # new thesis, state draft, prints id, version, content_hash (a draft is a local working copy)
    analysts thesis revise ID < thesis.json        # new version (draft, or after a dispute while rounds remain: state revising); same subject and origin
    analysts thesis request-counsel ID             # freezes the version, prints its hash for Counsel, files it (the Registrar shadow-tracks every frozen version)
    analysts thesis withdraw ID --note "why"
    analysts thesis shelve ID --note "no agreement"
    analysts thesis show ID [--version N]          # content, lifecycle log, Counsel verdicts (all rounds)
    analysts thesis list [--state STATE]
    analysts report save --kind analysis_request --title "..." < body.txt

States: `draft`, `submitted_to_counsel`, `disputed`, `revising`, `shelved`, `withdrawn`, `approved_by_counsel`, `presented_to_user`, `user_accepted`, `user_declined`, `expired`. You make the first moves; Counsel's verdicts (`approve`, `require_changes`, `reject`) and the Operator's moves are not yours.
Counsel is a veto: you can never override it, identical content cannot be resubmitted, and its dissent is never deleted.

Do not use `analysts counsel`, `analysts operator`, `analysts filing` or `analysts settings`: they are other roles' (or the person's) and are not yours to run.
A refused draft prints every problem on stderr (exit 1): fix them all, do not retry with the same content. Do not invent a different subject to dodge a cap.

## Quality bar before `request-counsel`

- Could the Registrar label it right or wrong, and simulate the plan, from prices alone, with no judgment? If not, the success rule or a condition is vague.
- Did you write the risks and the invalidation before the case, and are they real? Is the stop where the claim is wrong, not just where it is convenient?
- Is every evidence line something the services delivered, known by `as_of`?
- Are entry, stop and target anchored to numbers from `get_levels` (swing, SMA, 52-week range, a stated ATR multiple), not round numbers? Do `recommendation` and `earnings` agree with the plan, the edge and the sample?
- Does the claim survive "this is the base rate for any stock that gapped down"? If you cite a sample, is it large enough and point-in-time?
- For a user idea: did you assess the edge as you would for your own, and say "weak" or "no edge" if that is what the data shows? Are `interpretation` and `assumptions` honest, and did you check the premise?
