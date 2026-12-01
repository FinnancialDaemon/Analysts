"""3-Stage Earnings Run-Up Filter (`analysts radar earnings`).

Stage 1: Calendar window [as_of + min_sessions, as_of + max_sessions]
         from DataFeeder GET /v1/earnings/calendar, plus market-cap floor. A
         row the latest calendar collection did not confirm (`confirmed:
         false`: moved or cancelled) is left out, and the run says how many
         symbols that removed.
Stage 2: Daily bars up to as_of (with one-time batch lookup into DataFeeder
         DB for missing/stale symbols when allowed, largest companies first,
         at most `earnings_stage2_max_lookups` per run; the Operator's daily
         ticker cap is not touched). A lookup writes no bars for a symbol a
         DataFeeder list or the watchlist maintains (SPY included), or whose
         bars come from another provider: those are not asked for and use none
         of the cap. The lookups stop after LOOKUP_MAX_FAILURES failed or
         timed-out ones in a row, or after LOOKUP_PHASE_MAX_S in total (each
         one gets at most the time left); the run is then saved as incomplete.
         After a restart of DataFeeder made by the run (or by the refresh that
         calls it), it waits, at most BENCHMARK_WAIT_S, while SPY or a listed
         candidate is behind the expected date, and names those left behind.
         A bar dated today counts only from SESSION_FINAL_NY (New York) on a
         trading day. A reread DataFeeder does not answer keeps the bars held.
         From SESSION_FINAL_NY on a trading day, a run as of today expects
         today's bar: the wait lasts for it, and once SPY or a candidate has
         it, the symbols that only lack it are looked up too (after those
         behind anyway, only in a pause the run makes anyway or after the
         caller's restart). If after the wait SPY lacks it, or more than 1 in
         LATE_ONE_IN of the candidates that reach the previous session do, the
         run uses the previous session (or SPY's older last date) and says
         `todays_bar_missing`; else it uses today and says how many it left
         out (`todays_bar_left_out`).
         Every series is then cut at one common date, SPY's last bar (after
         that rule), so every number of a run comes from that date; a symbol
         whose bars end before it is never scored. Floors: >= 50 bars, and the
         person's `earnings_min_price_usd` (close) and
         `earnings_min_dollar_volume_usd` (20-session average traded amount).
         DataFeeder allows a limited number of requests a minute (HTTP 429):
         a read is retried every RATE_LIMIT_WAIT_S, for at most
         RATE_LIMIT_MAX_S of waiting in one run; a symbol still refused is
         `rate_limited`, never "no bars".
Stage 3: Deterministic 0-100 dual scoring:
         - Style A (`A_uptrend`): uptrend vs SMA50/SMA200 + 20d/60d excess
           return vs SPY, penalized when the last 3 sessions rose more than
           `earnings_max_jump_atr` ATR14 (do not chase).
         - Style B (`B_beaten_down`): drawdown from 52w/60d highs + proximity
           to 52w low + short-term stabilization.
         Picks N distinct symbols (`N // 2` Style A + `N - N // 2` Style B).
         Every run and every scored candidate, picked or not, is appended to
         `earnings_runs` / `earnings_candidates` for later grading.
"""
import math
import re
import statistics
import time
from contextlib import nullcontext
from datetime import date, timedelta

from analysts import feeders, levels, study, thesis, ticker
from analysts.errors import AnalystsError
from analysts.picks import review_command

SETTING_NAMES = (
    "earnings_picks_per_day",
    "earnings_min_sessions",
    "earnings_max_sessions",
    "earnings_min_market_cap_usd",
    "earnings_stage2_max_lookups",
    "earnings_min_price_usd",
    "earnings_min_dollar_volume_usd",
    "earnings_max_jump_atr",
)
BENCHMARK = "SPY"
LIST_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")     # DataFeeder's list names
MIN_BARS = 50
BARS_CALENDAR_DAYS = 400
BARS_LIMIT = 260
STYLE_A = "A_uptrend"
STYLE_B = "B_beaten_down"
JUMP_SESSIONS = 3
JUMP_PENALTY = 25.0
CALENDAR_LIMIT = 5000
BENCHMARK_WAIT_S = 600    # longest wait for DataFeeder's collection
BENCHMARK_POLL_S = 15
WAIT_READS_PER_MIN = 80   # the wait's own pace, under DataFeeder's 120 a minute
LEFT_NAMED = 50           # symbols named in `collection_left_behind`
LATE_ONE_IN = 10          # the person's 1 in 10 without today's bar
LOOKUP_MAX_FAILURES = 5   # failed or timed-out lookups in a row (the person's)
LOOKUP_PHASE_MAX_S = 900  # all lookups of one run (the person's)
SESSION_FINAL_NY = (16, 30)     # DataFeeder drops today's bar before this
RATE_LIMIT_WAIT_S = 10    # between retries of a read DataFeeder refused (429)
RATE_LIMIT_MAX_S = 900    # all such waiting of one run
LOOKUP_PROVIDER = "eodhd"   # what `datafeeder lookup` fetches from by default


class RateLimited(AnalystsError):
    """DataFeeder still answers 429 after the run's waiting is used up."""


def _within_rate_limit(get, sleep, state):
    """`get`, waiting out a 429. `state["waited"]` counts the run's seconds;
    `state["cap"]`, while set, ends the waiting earlier."""
    def limited(path, query=None):
        while True:
            status, body = get(path, query)
            most = min(RATE_LIMIT_MAX_S, state.get("cap", RATE_LIMIT_MAX_S))
            if status != 429 or state["waited"] >= most:
                return status, body
            sleep(RATE_LIMIT_WAIT_S)
            state["waited"] += RATE_LIMIT_WAIT_S
    return limited


def _clamp(val, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(val)))


def unset_settings(store):
    return [k for k in SETTING_NAMES if store.get_setting(k) is None]


def _require_settings(store):
    vals = {k: store.get_setting(k) for k in SETTING_NAMES}
    unset = unset_settings(store)
    if unset:
        names = ", ".join(unset)
        raise AnalystsError(
            f"unset earnings filter settings ({names}); every threshold is "
            "the person's politics (no code default): set them with "
            "`analysts settings set NAME VALUE`"
        )
    if vals["earnings_min_sessions"] > vals["earnings_max_sessions"]:
        raise AnalystsError(
            "earnings_min_sessions cannot exceed earnings_max_sessions"
        )
    return vals


def _fetch_calendar(get, d_min, d_max):
    status, body = get(
        "/v1/earnings/calendar",
        {"from": d_min, "to": d_max, "limit": CALENDAR_LIMIT},
    )
    if status in (401, 403):
        raise AnalystsError(f"DataFeeder refused the token (HTTP {status})")
    if status != 200:
        raise AnalystsError(
            f"DataFeeder answered HTTP {status} for /v1/earnings/calendar"
        )
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise AnalystsError(
            "DataFeeder returned unreadable earnings calendar items"
        )
    truncated = body.get("truncated") is True
    return items, body.get("providers") or [], truncated


def _fetch_bars_upto(get, symbol, as_of):
    start = (
        date.fromisoformat(as_of) - timedelta(days=BARS_CALENDAR_DAYS)
    ).isoformat()
    q = {
        "timeframe": "1d",
        "start": start,
        "end": as_of,
        "limit": BARS_CALENDAR_DAYS,
    }
    status, body = get(f"/v1/bars/{symbol}", q)
    if status in (401, 403):
        raise AnalystsError(f"DataFeeder refused the token (HTTP {status})")
    if status == 429:
        raise RateLimited(
            f"DataFeeder's rate limit still refuses the bars of {symbol} "
            "(HTTP 429); run the filter again later")
    if status == 404 or (status == 200 and not body.get("bars")):
        return []
    if status != 200:
        return []
    try:
        rows = levels.upto(levels.parse_bars(body, symbol), start, as_of)
    except AnalystsError:
        return []
    return rows


def _cut(rows, last):
    """The newest BARS_LIMIT bars dated up to `last`, the run's common date."""
    return [r for r in rows if r["date"] <= last][-BARS_LIMIT:]


def _previous_session(day):
    """The last US session before `day`."""
    d = date.fromisoformat(day) - timedelta(days=1)
    while not thesis.is_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


def _expected_date(bars_by_sym, day, due=None):
    """The date SPY should have reached: the newest candidate bar read, at
    least the last US session before `day`, and `due` (see `_due_today`)."""
    return max([_previous_session(day), *([due] if due else []),
                *(r[-1]["date"] for r in bars_by_sym.values() if r)])


def _final_through(now):
    """The newest date whose daily bar may be used: today in New York only on a
    trading day from SESSION_FINAL_NY, else the day before."""
    local = now.astimezone(thesis.NY_TZ)
    today = local.date()
    if (thesis.is_trading_day(today)
            and (local.hour, local.minute) >= SESSION_FINAL_NY):
        return today
    return today - timedelta(days=1)


def _due_today(day, now):
    """`day` when it is today in New York, a trading day, and its bar is final
    (from SESSION_FINAL_NY): the run then expects that bar. Else None."""
    final = _final_through(now)
    return day if day == final.isoformat() == thesis.ny_date(
        now).isoformat() else None


def _named(symbols):
    """The symbols for a warning, the first LEFT_NAMED of them."""
    more = len(symbols) - LEFT_NAMED
    shown = ",".join(symbols[:LEFT_NAMED])
    return shown if more <= 0 else f"{shown},+{more}_more"


def _stage1_filter(items, as_of, min_sess, max_sess, min_mcap):
    """(survivors, warnings, symbols left out for an unknown market cap,
    symbols left out because the latest collection confirmed none of their
    dates). One candidate per symbol, at its earliest confirmed report date in
    the window; a market cap or estimate count any of its rows carries serves
    it. A row without `confirmed` (an older DataFeeder) counts as confirmed."""
    by_sym, extra, doubted = {}, {}, set()
    for raw in items:
        if not isinstance(raw, dict):
            continue
        sym = str(raw.get("symbol") or "").strip().upper()
        rep = str(raw.get("report_date") or "").strip()[:10]
        if not study.SYMBOL_RE.match(sym) or sym.startswith("_"):
            continue
        if sym == BENCHMARK or not study.DATE_RE.match(rep):
            continue
        if rep <= as_of:
            continue
        sess = thesis.weekdays_between(as_of, rep)
        if not (min_sess <= sess <= max_sess):
            continue
        known = extra.setdefault(sym, {})
        mcap = raw.get("market_cap")
        if (isinstance(mcap, (int, float)) and not isinstance(mcap, bool)
                and math.isfinite(mcap)):
            known.setdefault("market_cap", float(mcap))
        n_est = raw.get("num_estimates")
        if isinstance(n_est, int) and not isinstance(n_est, bool):
            known.setdefault("num_estimates", n_est)
        if raw.get("confirmed") is False:
            doubted.add(sym)
            continue
        prev = by_sym.get(sym)
        if prev is None or rep < prev["report_date"]:
            by_sym[sym] = {
                "symbol": sym,
                "report_date": rep,
                "sessions_to_report": sess,
                "timing": raw.get("timing") or "unknown",
                "estimate": raw.get("estimate"),
                "provider": raw.get("provider"),
            }
    candidates = [
        {**by_sym[s], "market_cap": extra[s].get("market_cap"),
         "num_estimates": extra[s].get("num_estimates")}
        for s in sorted(by_sym)
    ]
    doubted -= set(by_sym)

    def left_out(floor):    # those that would otherwise have been candidates
        return sum(floor is None or (extra[s].get("market_cap") or 0) >= floor
                   for s in doubted)

    if min_mcap <= 0 or not candidates:
        return candidates, [], 0, left_out(min_mcap if min_mcap > 0 else None)
    if all(c["market_cap"] is None for c in candidates):
        return candidates, ["market_cap_unavailable"], 0, left_out(None)
    unknown = sum(c["market_cap"] is None for c in candidates)
    survivors = [
        c for c in candidates
        if c["market_cap"] is not None and c["market_cap"] >= min_mcap
    ]
    warnings = [f"market_cap_unknown_excluded:{unknown}"] if unknown else []
    return survivors, warnings, unknown, left_out(min_mcap)


def _maintained_symbols(get):
    """The symbols DataFeeder collects itself (active members of its lists, the
    watchlist being the list `default`), or None when they cannot be read."""
    status, body = get("/v1/lists", {})
    lists = body.get("lists") if status == 200 else None
    if not isinstance(lists, list):
        return None
    found = set()
    for item in lists:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not LIST_NAME_RE.match(name):
            return None
        status, body = get(f"/v1/lists/{name}", {})
        symbols = body.get("symbols") if status == 200 else None
        if not isinstance(symbols, list):
            return None
        found.update(s for s in symbols if isinstance(s, str))
    return found


def _other_provider(get, symbol, day, now):
    """Do the stored bars of `symbol` come from a provider other than the
    lookup's? Only the point-in-time read names it; unknown (a read DataFeeder
    does not answer included) answers False."""
    try:
        status, body = get(f"/v1/bars/{symbol}", {
            "timeframe": "1d", "end": day, "limit": BARS_CALENDAR_DAYS,
            "asof": now,
            "start": (date.fromisoformat(day)
                      - timedelta(days=BARS_CALENDAR_DAYS)).isoformat()})
    except AnalystsError:
        return False
    bars = body.get("bars") if status == 200 else None
    return any(isinstance(b, dict)
               and b.get("source") not in (None, LOOKUP_PROVIDER)
               for b in bars or [])


def _split_lookups(get, need_lookup, bars_by_sym, max_lookups, day, now,
                   maintained):
    """(the first `max_lookups` symbols a lookup can bring bars for, the ones
    it cannot by reason). `datafeeder lookup` refuses to write bars for a
    `maintained` symbol (None: unknown) or over another provider's."""
    batch, skipped = [], {}
    for sym in need_lookup:
        if sym in (maintained or ()):
            skipped.setdefault("maintained", []).append(sym)
        elif len(batch) >= max_lookups:
            continue
        elif bars_by_sym[sym] and _other_provider(get, sym, day, now):
            skipped.setdefault("other_provider", []).append(sym)
        else:
            batch.append(sym)
    return batch, skipped


def _lookup(run_cmd, argv, limit):
    """One `datafeeder lookup`, given at most `limit` seconds."""
    if run_cmd is ticker.default_runner:
        return run_cmd(argv, timeout=limit)
    return run_cmd(argv)        # a test's runner takes no limit


def _price_requests(run_cmd, cfg, symbols, monotonic):
    """The lookups, DataFeeder being stopped: (the symbols to read again, None
    or why and where they stopped early). A lookup failed when it reports an
    error (a timeout is one) and stored no new bar."""
    looked_up, asked, failures, reason = [], 0, 0, None
    deadline = monotonic() + LOOKUP_PHASE_MAX_S
    failed = False
    for sym in symbols:
        left = deadline - monotonic()
        if failures >= LOOKUP_MAX_FAILURES or left < 1:
            break
        argv = [
            cfg["datafeeder_bin"],
            "--home", str(cfg["datafeeder_home"]),
            "--instance", str(cfg["datafeeder_instance"]),
            "--port", str(cfg["datafeeder_port"]),
            "lookup", sym, "--json",
        ]
        parsed = ticker._parse_df_output(*_lookup(
            run_cmd, argv, min(ticker.SUBPROCESS_TIMEOUT_S, left)))
        asked += 1
        failed = not parsed["ok"] and not parsed["bars_new"]
        failures = failures + 1 if failed else 0
        if parsed["bars_count"] > 0 or parsed["ok"]:
            looked_up.append(sym)
    if failures >= LOOKUP_MAX_FAILURES:
        reason = f"{LOOKUP_MAX_FAILURES}_failures_in_a_row"
    elif monotonic() >= deadline - 1 and (asked < len(symbols) or failed):
        reason = f"time_limit_{LOOKUP_PHASE_MAX_S}s"
    if reason is None:
        return looked_up, None
    return looked_up, {"reason": reason, "asked": asked,
                       "not_asked": list(symbols[asked:])}


def _batch_lookup_bars(instance, store, clock, symbols, max_lookups,
                       runner=None, paths=None, *, lock_held=False,
                       pause_state=None, restart_only=False,
                       monotonic=time.monotonic):
    """Stop DataFeeder once, run `datafeeder lookup SYM --json` for up to
    `max_lookups` symbols (in the order given, within `_price_requests`'
    bounds), and ALWAYS restart it. Returns (looked up, warnings, None or why
    the lookups stopped early).
    `restart_only`: with no symbol, still stop and start it (its start runs the
    collection that maintains the listed symbols).
    `lock_held`: the caller holds the feeder lock (a second flock would fail)
    and handles an interrupt itself; `pause_state` receives the stop and
    restart result."""
    if max_lookups <= 0 or not (symbols or restart_only):
        return [], [], None
    with (nullcontext(True) if lock_held
          else feeders.lock(instance.db_path)) as held:
        if not held:
            return [], ["stage2_lookup_skipped:lookup_in_progress"], None
        if ticker.wake_in_progress(store, clock.now()):
            return [], ["stage2_lookup_skipped:wake_in_progress"], None
        run_cmd = runner or ticker.default_runner
        cfg = paths or ticker.resolve_paths(instance)
        looked_up, warnings, incomplete = [], [], None
        state = {} if pause_state is None else pause_state
        try:
            with feeders.paused(run_cmd, cfg["findaemon_bin"], state):
                if not state["stop_error"]:
                    looked_up, incomplete = _price_requests(
                        run_cmd, cfg, symbols[:max_lookups], monotonic)
        except feeders.Interrupted as e:
            if lock_held:
                raise
            again = ("DataFeeder was started again" if state.get("restarted")
                     else "start DataFeeder: findaemon start data")
            raise AnalystsError(f"interrupted ({e}); {again}") from None
        for key in ("stop", "start"):
            if state[f"{key}_error"]:
                msg = ticker.scrub(state[f"{key}_error"])[:200]
                warnings.append(f"stage2_{key}_failed:{msg}")
        if incomplete:
            warnings.append(
                f"price_requests_incomplete:{incomplete['reason']}"
                f":not_asked:{len(incomplete['not_asked'])}")
    return looked_up, warnings, incomplete


# ---- the waiting step ----------------------------------------------------
def _behind(rows, goal):
    return not rows or rows[-1]["date"] < goal


def _wait_for_collection(get, spy_rows, bars_by_sym, watched, unread, day,
                         due, bars_end, sleep, reread, rate, monotonic):
    """After a restart DataFeeder runs its collection again, the only writer
    of the bars its lists maintain, one symbol after another. Wait, at most
    BENCHMARK_WAIT_S (rate-limit waiting included), while SPY is behind the
    expected date, a `watched` (listed) candidate is behind or one is still
    `unread`. Polls slow down so that many reads stay under the rate limit.
    Returns (SPY rows, seconds waited)."""
    began, rated, slept = monotonic(), rate["waited"], 0

    def spent():
        return max(slept + rate["waited"] - rated, int(monotonic() - began))

    while True:
        goal = max(_expected_date(bars_by_sym, day, due),
                   spy_rows[-1]["date"])
        spy_behind = spy_rows[-1]["date"] < goal
        behind = [s for s in watched if _behind(bars_by_sym[s], goal)]
        pending = sorted(unread.union(behind))
        if not spy_behind and not pending:
            break
        left = BENCHMARK_WAIT_S - spent()
        if left <= 0:
            break
        pace = math.ceil((len(pending) + 1) * 60 / WAIT_READS_PER_MIN)
        pause = min(max(BENCHMARK_POLL_S, pace), left)
        sleep(pause)
        slept += pause
        rate["cap"] = rate["waited"] + max(0, BENCHMARK_WAIT_S - spent())
        if spy_behind:
            try:
                spy_rows = (_fetch_bars_upto(get, BENCHMARK, bars_end)
                            or spy_rows)
            except AnalystsError:
                pass    # another lookup may have DataFeeder stopped
        for sym in pending:
            if spent() >= BENCHMARK_WAIT_S:
                break
            reread(sym, keep=True)
    rate.pop("cap", None)
    waited = spent()
    if waited:
        last = spy_rows[-1]["date"]
        for sym, rows in bars_by_sym.items():
            if _behind(rows, last):
                reread(sym, keep=True)
    return spy_rows, waited


def _jump_atr(rows):
    """The close's move over the last JUMP_SESSIONS sessions, in units of the
    ATR14 measured before them (None with too little history)."""
    if len(rows) < levels.ATR_N + JUMP_SESSIONS + 1:
        return None
    before = levels.wilder_atr(rows[:-JUMP_SESSIONS])
    if not before:
        return None
    return (rows[-1]["close"] - rows[-1 - JUMP_SESSIONS]["close"]) / before


def _points(value, offset, factor, top):
    if value is None:
        return 0.0
    return _clamp((value + offset) * factor, 0.0, top)


def _show(value, spec="+.1f"):
    return "n/a" if value is None else format(value, spec)


def score_candidate(rows, spy_rows, max_jump_atr):
    """Compute deterministic 0-100 `(score_a, score_b, metrics, reasons)`.
    A measure without enough history is None and earns no points."""
    closes = [r["close"] for r in rows]
    last = closes[-1]
    sma20 = levels.sma(closes, 20)
    sma50 = levels.sma(closes, 50)
    sma200 = levels.sma(closes, 200)
    pct_sma20 = levels.pct(last, sma20)
    pct_sma50 = levels.pct(last, sma50)
    pct_sma200 = levels.pct(last, sma200)

    rel = levels.relative(rows, spy_rows, BENCHMARK)
    ex20 = rel.get("excess_20_pp")
    ex60 = rel.get("excess_60_pp")

    w52 = rows[-min(len(rows), 252):]
    hi52 = max(levels._hi(r) for r in w52)
    lo52 = min(levels._lo(r) for r in w52)
    w60 = rows[-min(len(rows), 60):]
    hi60 = max(levels._hi(r) for r in w60)
    dd52 = (1.0 - last / hi52) * 100 if hi52 > 0 else 0.0
    dd60 = (1.0 - last / hi60) * 100 if hi60 > 0 else 0.0
    span52 = max(hi52 - lo52, 1e-9)
    pos52 = (last - lo52) / span52
    ret5 = (
        (last / closes[-6] - 1) * 100 if len(closes) >= 6 else 0.0
    )
    jump = _jump_atr(rows)
    jumped = jump is not None and jump > max_jump_atr

    # Style A: Uptrend run-up (0..100)
    trend50 = _points(pct_sma50, 5.0, 2.0, 30.0)
    trend200 = _points(pct_sma200, 10.0, 0.75, 20.0)
    align = 10.0 if sma50 and sma200 and sma50 >= sma200 else 0.0
    rs20 = _points(ex20, 5.0, 1.25, 25.0)
    rs60 = _points(ex60, 5.0, 0.6, 15.0)
    penalty = JUMP_PENALTY if jumped else 0.0
    score_a = round(
        _clamp(trend50 + trend200 + align + rs20 + rs60 - penalty), 2
    )

    # Style B: Beaten-down stabilization (0..100)
    draw52 = _clamp(dd52 * 1.1, 0.0, 45.0)
    draw60 = _clamp(dd60 * 1.0, 0.0, 25.0)
    near_low = _clamp((1.0 - pos52) * 15.0, 0.0, 15.0)
    stab = (0.0 if pct_sma20 is None
            else _clamp(15.0 - abs(pct_sma20), 0.0, 15.0))
    if ret5 < -8.0:
        stab = max(0.0, stab - 8.0)
    score_b = round(_clamp(draw52 + draw60 + near_low + stab), 2)

    def r2(v):
        return None if v is None else round(v, 2)

    metrics = {
        "pct_from_sma_20": r2(pct_sma20),
        "pct_from_sma_50": r2(pct_sma50),
        "pct_from_sma_200": r2(pct_sma200),
        "excess_20_pp": r2(ex20),
        "excess_60_pp": r2(ex60),
        "drawdown_52w_pct": round(dd52, 2),
        "drawdown_60d_pct": round(dd60, 2),
        "range_52w_pos": round(pos52, 3),
        "return_5d_pct": round(ret5, 2),
        "move_3d_atr": r2(jump),
    }
    reasons_a = [
        f"vs SMA50 {_show(pct_sma50)}%, vs SMA200 {_show(pct_sma200)}%",
        f"RS vs SPY: 20d {_show(ex20)} pp, 60d {_show(ex60)} pp",
    ]
    if jumped:
        reasons_a.append(
            f"jump penalty: up {jump:.1f} ATR in {JUMP_SESSIONS} sessions "
            f"(above {max_jump_atr})")
    reasons_b = [
        f"drawdown {dd52:.1f}% from 52w high ({dd60:.1f}% from 60d high)",
        f"52w range pos {pos52 * 100:.0f}%, 5d return {ret5:+.1f}%",
    ]
    return score_a, score_b, metrics, {STYLE_A: reasons_a, STYLE_B: reasons_b}


def select_dual_picks(scored, n_total):
    """Select `places_a = n_total // 2` Style A and `places_b = n_total -
    places_a` Style B distinct symbols, resolving overlap by stronger rank
    or score."""
    places_a = n_total // 2
    places_b = n_total - places_a
    order_a = sorted(
        scored, key=lambda c: (-c["score_a"], c["symbol"])
    )
    order_b = sorted(
        scored, key=lambda c: (-c["score_b"], c["symbol"])
    )
    rank_a = {c["symbol"]: i for i, c in enumerate(order_a)}
    rank_b = {c["symbol"]: i for i, c in enumerate(order_b)}

    picks_a, picks_b, used = [], [], set()
    ia = ib = 0
    while (len(picks_a) < places_a or len(picks_b) < places_b) and (
        ia < len(order_a) or ib < len(order_b)
    ):
        while ia < len(order_a) and order_a[ia]["symbol"] in used:
            ia += 1
        while ib < len(order_b) and order_b[ib]["symbol"] in used:
            ib += 1
        want_a = len(picks_a) < places_a and ia < len(order_a)
        want_b = len(picks_b) < places_b and ib < len(order_b)
        if not want_a and not want_b:
            break
        if want_a and want_b:
            ca, cb = order_a[ia], order_b[ib]
            if ca["symbol"] == cb["symbol"]:
                sym = ca["symbol"]
                if (rank_a[sym], -ca["score_a"]) <= (
                    rank_b[sym], -ca["score_b"]
                ):
                    picks_a.append(ca)
                else:
                    picks_b.append(cb)
                used.add(sym)
                continue
            if len(picks_a) <= len(picks_b):
                picks_a.append(ca)
                used.add(ca["symbol"])
            else:
                picks_b.append(cb)
                used.add(cb["symbol"])
        elif want_a:
            ca = order_a[ia]
            picks_a.append(ca)
            used.add(ca["symbol"])
        else:
            cb = order_b[ib]
            picks_b.append(cb)
            used.add(cb["symbol"])

    out = []
    for style, group, key in (
        (STYLE_A, picks_a, "score_a"),
        (STYLE_B, picks_b, "score_b"),
    ):
        for item in group:
            rank = len(out) + 1
            sym = item["symbol"]
            out.append({
                "as_of": item["as_of"],
                "rank": rank,
                "symbol": sym,
                "style": style,
                "winning_score": item[key],
                "score_a": item["score_a"],
                "score_b": item["score_b"],
                "report_date": item["report_date"],
                "sessions_to_report": item["sessions_to_report"],
                "market_cap": item["market_cap"],
                "num_estimates": item["num_estimates"],
                "price": item["price"],
                "dollar_volume_20d": item["dollar_volume_20d"],
                "reasons": item["reasons_by_style"][style],
                "metrics": item["metrics"],
                "details": {
                    "reasons": item["reasons_by_style"][style],
                    "metrics": item["metrics"],
                    "timing": item.get("timing"),
                    "estimate": item.get("estimate"),
                },
                "review_command": review_command(sym),
            })
    return places_a, places_b, out


def _unscored_reason(rows, data_date, min_price, min_dollar_volume):
    """Why a calendar survivor cannot be scored, or None."""
    if not rows:
        return "no_bars"
    if rows[-1]["date"] < data_date:
        return "stale_bars"
    if len(rows) < MIN_BARS:
        return "too_few_bars"
    if rows[-1]["close"] < min_price:
        return "price_below_floor"
    if any(r["volume"] is None for r in rows[-20:]):
        return "volume_missing"
    if statistics.fmean(r["close"] * r["volume"]
                        for r in rows[-20:]) < min_dollar_volume:
        return "dollar_volume_below_floor"
    return None


def run_earnings_filter(instance, store, clock, *, as_of=None,
                        no_lookup=False, get=None, runner=None, paths=None,
                        sleep=None, lock_held=False, pause_state=None,
                        extra_warnings=(), monotonic=None):
    """Execute the 3-stage earnings filter, append the run to `store`, and
    return the full JSON report. `lock_held` and `pause_state`: see
    `_batch_lookup_bars`. `extra_warnings` (what the caller knows about the
    collected calendar) are kept with the run."""
    cfg = _require_settings(store)
    today = thesis.ny_date(clock.now()).isoformat()
    day = study._day("as_of", as_of) if as_of else today
    if day > today:
        raise AnalystsError(
            f"as_of {day} is in the future (today is {today} NY)"
        )
    if get is None:
        feeder = study.Feeder(
            instance.service_url("datafeeder"),
            study.read_token(instance.token_file("datafeeder")),
        )
        get = feeder.get
    sleep = sleep or time.sleep
    rate = {"waited": 0}
    get = _within_rate_limit(get, sleep, rate)
    # decided once: a bar read before the close may still be unfinished
    started = clock.now()
    bars_end = min(day, _final_through(started).isoformat())
    due = _due_today(day, started)

    min_sess = cfg["earnings_min_sessions"]
    max_sess = cfg["earnings_max_sessions"]
    min_mcap = cfg["earnings_min_market_cap_usd"]
    max_lookups = cfg["earnings_stage2_max_lookups"]
    picks_n = cfg["earnings_picks_per_day"]

    d_min = thesis.add_weekdays(day, min_sess).isoformat()
    d_max = thesis.add_weekdays(day, max_sess).isoformat()

    cal_items, providers, truncated = _fetch_calendar(get, d_min, d_max)
    s1_survivors, warnings, unknown_mcap, unconfirmed = _stage1_filter(
        cal_items, day, min_sess, max_sess, min_mcap
    )
    warnings = [*extra_warnings, *warnings]
    if unconfirmed:
        warnings.append(f"calendar_unconfirmed_left_out:{unconfirmed}")
    if not cal_items:
        warnings.append("earnings_calendar_empty")
    if truncated:
        warnings.append("earnings_calendar_truncated")

    spy_rows = _fetch_bars_upto(get, BENCHMARK, bars_end)
    if not spy_rows:
        raise AnalystsError(
            f"no bars for {BENCHMARK} in DataFeeder on or before {day}"
        )
    # what a symbol must reach not to be looked up: SPY may still be behind
    lookup_goal = max(spy_rows[-1]["date"], _previous_session(day))

    bars_by_sym, need_lookup = {}, []
    limited = set()         # symbols whose latest read the rate limit refused
    unread = set()          # held symbols whose latest reread got no answer

    def reread(sym, keep=False):
        """Read `sym` again; `keep` the bars held when the answer is empty.
        A first read DataFeeder does not answer ends the run; a reread keeps
        what is held."""
        try:
            rows = _fetch_bars_upto(get, sym, bars_end)
        except RateLimited:
            limited.add(sym)
            unread.discard(sym)
            bars_by_sym.setdefault(sym, [])
            return
        except AnalystsError:
            if sym not in bars_by_sym:
                raise
            unread.add(sym)
            return
        limited.discard(sym)
        unread.discard(sym)
        bars_by_sym[sym] = rows or (bars_by_sym[sym] if keep else rows)

    lists_read = []

    def maintained():
        """`_maintained_symbols`, read once a run (None: unreadable)."""
        if not lists_read:
            try:
                lists_read.append(_maintained_symbols(get))
            except AnalystsError:
                lists_read.append(None)
            if lists_read[0] is None:
                warnings.append("datafeeder_lists_unreadable")
        return lists_read[0]

    late = []               # lack only today's bar (`due`)
    for c in s1_survivors:
        sym = c["symbol"]
        reread(sym)
        rows = bars_by_sym[sym]
        if sym in limited:
            continue
        if len(rows) < MIN_BARS or rows[-1]["date"] < lookup_goal:
            need_lookup.append(c)
        elif due and rows[-1]["date"] < due:
            late.append(c)

    # no provider quota for today's bar while nothing read shows it is out
    if late and all(_behind(r, due)
                    for r in (spy_rows, *bars_by_sym.values())):
        late = []

    def largest_first(chosen):
        return [c["symbol"] for c in sorted(
            chosen, key=lambda c: (-(c["market_cap"] or 0),
                                   -(c["num_estimates"] or 0), c["symbol"]))]

    need_lookup, late = largest_first(need_lookup), largest_first(late)

    looked_up, not_fetchable, incomplete = [], {}, None
    state = {} if pause_state is None else pause_state
    if not no_lookup and max_lookups > 0 and (
            need_lookup or (late and lock_held)):
        batch, not_fetchable = _split_lookups(
            get, need_lookup, bars_by_sym, max_lookups, day,
            thesis.iso(clock.now()), maintained())
        # today's bar alone never makes the run stop DataFeeder; in a pause it
        # makes anyway (or after the caller's restart) it is asked for last
        if late and (lock_held or batch or not_fetchable.get("maintained")):
            more, skipped = _split_lookups(
                get, late, bars_by_sym, max_lookups - len(batch), day,
                thesis.iso(clock.now()), maintained())
            batch += more
            for why, symbols in skipped.items():
                not_fetchable.setdefault(why, []).extend(symbols)
            need_lookup += late
        # `lock_held`: the caller has just restarted DataFeeder, so with
        # nothing to fetch a second restart would only cut its collection off
        looked_up, lk_warn, incomplete = _batch_lookup_bars(
            instance, store, clock, batch, max_lookups,
            runner=runner, paths=paths, lock_held=lock_held,
            pause_state=state,
            restart_only=(bool(not_fetchable.get("maintained"))
                          and not lock_held),
            monotonic=monotonic or time.monotonic,
        )
        warnings.extend(lk_warn)
        for sym in looked_up:
            reread(sym)

    # Did this run (any stage 2 pause) or the refresh calling it restart
    # DataFeeder, and did it come back? Then its collection is running,
    # whatever the lookups brought.
    restarted = state.get("restarted", lock_held)
    waited, watched = None, []
    if restarted:
        goal = max(_expected_date(bars_by_sym, day, due),
                   spy_rows[-1]["date"])
        symbols = [c["symbol"] for c in s1_survivors
                   if c["symbol"] not in limited]
        if (spy_rows[-1]["date"] < goal or unread
                or any(_behind(bars_by_sym[s], goal) for s in symbols)):
            listed = maintained()
            watched = [s for s in symbols if listed is None or s in listed]
        spy_rows, waited = _wait_for_collection(
            get, spy_rows, bars_by_sym, watched, unread, day, due,
            bars_end, sleep, reread, rate, monotonic or time.monotonic)
    if limited:
        warnings.append(f"rate_limited_symbols:{len(limited)}")
    if unread:
        warnings.append(f"bars_reread_failed:{_named(sorted(unread))}")

    # one date for every number of the run: SPY's last bar
    spy_rows = spy_rows[-BARS_LIMIT:]
    lacking = reaching = 0      # candidates without today's bar (`due`)
    if due:
        previous = _previous_session(due)
        reach = [rows for sym, rows in bars_by_sym.items()
                 if sym not in limited and not _behind(rows, previous)]
        reaching = len(reach)
        lacking = sum(_behind(rows, due) for rows in reach)
        # today's bar is late: never score only the few that have it
        if (_behind(spy_rows, due)
                or lacking * LATE_ONE_IN > reaching):
            spy_rows = [r for r in spy_rows if r["date"] <= previous]
    data_date = spy_rows[-1]["date"]
    # one session behind is normal while today's has not closed
    if thesis.weekdays_between(data_date, day) >= 2:
        warnings.append(f"benchmark_bars_stale:{data_date}")
    if due and data_date < due:     # today's bar is late
        if data_date < _previous_session(day):
            warnings.append(f"data_date_behind:{data_date}:expected:{due}")
        warnings.append(f"todays_bar_missing:{due}:using:{data_date}"
                        f":lacking:{lacking}_of_{reaching}")
    else:
        expected = _expected_date(bars_by_sym, day)
        if data_date < expected:
            warnings.append(
                f"data_date_behind:{data_date}:expected:{expected}")
        if lacking:
            warnings.append(
                f"todays_bar_left_out:{due}:{lacking}_of_{reaching}")
    left = [s for s in watched if _behind(bars_by_sym[s], data_date)]
    if left:
        warnings.append(f"collection_left_behind:{_named(left)}")

    scored, not_scored = [], {}
    for c in s1_survivors:
        sym = c["symbol"]
        rows = _cut(bars_by_sym.get(sym) or [], data_date)
        why = "rate_limited" if sym in limited else _unscored_reason(
            rows, data_date, cfg["earnings_min_price_usd"],
            cfg["earnings_min_dollar_volume_usd"])
        if why:
            not_scored.setdefault(why, []).append(sym)
            continue
        adv20 = statistics.fmean(r["close"] * r["volume"] for r in rows[-20:])
        sa, sb, metrics, reasons_by_style = score_candidate(
            rows, spy_rows, cfg["earnings_max_jump_atr"])
        scored.append({
            **c,
            "as_of": day,
            "price": round(rows[-1]["close"], 4),
            "dollar_volume_20d": round(adv20, 2),
            "score_a": sa,
            "score_b": sb,
            "metrics": metrics,
            "reasons_by_style": reasons_by_style,
        })

    places_a, places_b, picks = select_dual_picks(scored, picks_n)
    stale = len(not_scored.get("stale_bars", []))
    if stale and not scored and set(not_scored) <= {"stale_bars", "no_bars"}:
        warnings.append(
            f"nothing_scored_stale_bars:{stale}_of_{len(s1_survivors)}")
    if not picks:       # never take the previous list away without saying so
        previous = store.latest_earnings_run()
        held = store.latest_earnings_picks() if previous else []
        if held and previous["as_of"] <= day:
            warnings.append(f"previous_list_replaced:{previous['as_of']}"
                            f":{len(held)}_picks")
    summary = {
        "retro": day < today,
        "window": {
            "from": d_min,
            "to": d_max,
            "min_sessions": min_sess,
            "max_sessions": max_sess,
        },
        "providers": providers,
        "settings": cfg,
        "stage1_calendar_total": len(cal_items),
        "stage1_survivors": len(s1_survivors),
        "stage1_unknown_market_cap": unknown_mcap,
        "stage1_unconfirmed_left_out": unconfirmed,
        "stage2_missing_or_stale": len(need_lookup),
        "stage2_lookups_run": len(looked_up),
        "stage2_looked_up_symbols": looked_up,
        "stage2_not_fetchable": not_fetchable,
        "stage2_incomplete": incomplete,
        "stage2_rate_limit_wait_s": rate["waited"],
        "stage2_benchmark_wait_s": waited,
        "stage2_liquidity_survivors": len(scored),
        "not_scored": not_scored,
        "picks_per_day": picks_n,
        "places_a": places_a,
        "places_b": places_b,
        "warnings": warnings,
    }
    store.save_earnings_run(day, data_date, scored, picks, summary)
    saved = store.latest_earnings_picks(day)
    return {
        "as_of": day,
        "data_date": data_date,
        **summary,
        "picks": saved,
    }
