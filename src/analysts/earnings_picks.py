"""3-Stage Earnings Run-Up Filter (`analysts radar earnings`).

Stage 1: Calendar window [as_of + min_sessions, as_of + max_sessions]
         from DataFeeder GET /v1/earnings/calendar, plus market-cap floor.
Stage 2: Daily bars up to as_of (with one-time batch lookup into DataFeeder
         DB for missing/stale symbols when allowed, largest companies first,
         at most `earnings_stage2_max_lookups` per run; the Operator's daily
         ticker cap is not touched), plus Lens liquidity floors (>= 50 bars,
         close >= $5, 20-day avg dollar volume >= $20M). A symbol whose bars
         end before the benchmark's is never scored (no mixed-date ranking).
Stage 3: Deterministic 0-100 dual scoring:
         - Style A (`A_uptrend`): uptrend vs SMA50/SMA200 + 20d/60d excess
           return vs SPY, penalized when the last 3 sessions rose more than
           2.5 ATR14 (do not chase).
         - Style B (`B_beaten_down`): drawdown from 52w/60d highs + proximity
           to 52w low + short-term stabilization.
         Picks N distinct symbols (`N // 2` Style A + `N - N // 2` Style B).
         Every run and every scored candidate, picked or not, is appended to
         `earnings_runs` / `earnings_candidates` for later grading.
"""
import math
import statistics
from datetime import date, timedelta

from analysts import feeders, levels, study, thesis, ticker
from analysts.errors import AnalystsError

SETTING_NAMES = (
    "earnings_picks_per_day",
    "earnings_min_sessions",
    "earnings_max_sessions",
    "earnings_min_market_cap_usd",
    "earnings_stage2_max_lookups",
)
BENCHMARK = "SPY"
MIN_BARS = 50
MIN_PRICE_USD = 5.0
MIN_ADV20_USD = 20_000_000.0
BARS_CALENDAR_DAYS = 400
BARS_LIMIT = 260
STYLE_A = "A_uptrend"
STYLE_B = "B_beaten_down"
JUMP_SESSIONS = 3
JUMP_ATR = 2.5            # style A: a rise above this many ATR14 is penalised
JUMP_PENALTY = 25.0
CALENDAR_LIMIT = 5000


def _clamp(val, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(val)))


def _require_settings(store):
    vals = {k: store.get_setting(k) for k in SETTING_NAMES}
    unset = [k for k, v in vals.items() if v is None]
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
        "limit": BARS_LIMIT,
    }
    status, body = get(f"/v1/bars/{symbol}", q)
    if status in (401, 403):
        raise AnalystsError(f"DataFeeder refused the token (HTTP {status})")
    if status == 404 or (status == 200 and not body.get("bars")):
        return []
    if status != 200:
        return []
    try:
        rows = levels.upto(levels.parse_bars(body, symbol), start, as_of)
    except AnalystsError:
        return []
    return rows[-BARS_LIMIT:]


def _stage1_filter(items, as_of, min_sess, max_sess, min_mcap):
    """(survivors, warnings, symbols left out for an unknown market cap).
    One candidate per symbol, at its earliest report date in the window; a
    market cap or estimate count any of its rows carries serves it."""
    by_sym, extra = {}, {}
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
    if min_mcap <= 0 or not candidates:
        return candidates, [], 0
    if all(c["market_cap"] is None for c in candidates):
        return candidates, ["market_cap_unavailable"], 0
    unknown = sum(c["market_cap"] is None for c in candidates)
    survivors = [
        c for c in candidates
        if c["market_cap"] is not None and c["market_cap"] >= min_mcap
    ]
    warnings = [f"market_cap_unknown_excluded:{unknown}"] if unknown else []
    return survivors, warnings, unknown


def _batch_lookup_bars(instance, store, clock, symbols, max_lookups,
                       runner=None, paths=None):
    """Stop DataFeeder once, run `datafeeder lookup SYM --json` for up to
    `max_lookups` symbols (in the order given), and ALWAYS restart it."""
    if not symbols or max_lookups <= 0:
        return [], []
    with feeders.lock(instance.db_path) as held:
        if not held:
            return [], ["stage2_lookup_skipped:lookup_in_progress"]
        if ticker.wake_in_progress(store, clock.now()):
            return [], ["stage2_lookup_skipped:wake_in_progress"]
        run_cmd = runner or ticker.default_runner
        cfg = paths or ticker.resolve_paths(instance)
        looked_up, warnings, state = [], [], {}
        try:
            with feeders.paused(run_cmd, cfg["findaemon_bin"], state):
                batch = [] if state["stop_error"] else symbols[:max_lookups]
                for sym in batch:
                    argv = [
                        cfg["datafeeder_bin"],
                        "--home", str(cfg["datafeeder_home"]),
                        "--instance", str(cfg["datafeeder_instance"]),
                        "--port", str(cfg["datafeeder_port"]),
                        "lookup", sym, "--json",
                    ]
                    parsed = ticker._parse_df_output(*run_cmd(argv))
                    if parsed["bars_count"] > 0 or parsed["ok"]:
                        looked_up.append(sym)
        except feeders.Interrupted as e:
            again = ("DataFeeder was started again" if state.get("restarted")
                     else "start DataFeeder: findaemon start data")
            raise AnalystsError(f"interrupted ({e}); {again}") from None
        for key in ("stop", "start"):
            if state[f"{key}_error"]:
                msg = ticker.scrub(state[f"{key}_error"])[:200]
                warnings.append(f"stage2_{key}_failed:{msg}")
    return looked_up, warnings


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


def score_candidate(rows, spy_rows):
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
    jumped = jump is not None and jump > JUMP_ATR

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
            f"(above {JUMP_ATR})")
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
            rep = item["report_date"]
            cmd = (
                f"analysts idea submit 'Earnings run-up candidate {sym} "
                f"({style}, report {rep})' --subject {sym}"
            )
            out.append({
                "as_of": item["as_of"],
                "rank": rank,
                "symbol": sym,
                "style": style,
                "winning_score": item[key],
                "score_a": item["score_a"],
                "score_b": item["score_b"],
                "report_date": rep,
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
                "review_command": cmd,
            })
    return places_a, places_b, out


def _unscored_reason(rows, benchmark_last):
    """Why a calendar survivor cannot be scored, or None."""
    if not rows:
        return "no_bars"
    if rows[-1]["date"] < benchmark_last:
        return "stale_bars"
    if len(rows) < MIN_BARS:
        return "too_few_bars"
    if rows[-1]["close"] < MIN_PRICE_USD:
        return "price_below_floor"
    if any(r["volume"] is None for r in rows[-20:]):
        return "volume_missing"
    if statistics.fmean(r["close"] * r["volume"]
                        for r in rows[-20:]) < MIN_ADV20_USD:
        return "dollar_volume_below_floor"
    return None


def run_earnings_filter(instance, store, clock, *, as_of=None,
                        no_lookup=False, get=None, runner=None, paths=None):
    """Execute the 3-stage earnings filter, append the run to `store`, and
    return the full JSON report."""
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

    min_sess = cfg["earnings_min_sessions"]
    max_sess = cfg["earnings_max_sessions"]
    min_mcap = cfg["earnings_min_market_cap_usd"]
    max_lookups = cfg["earnings_stage2_max_lookups"]
    picks_n = cfg["earnings_picks_per_day"]

    d_min = thesis.add_weekdays(day, min_sess).isoformat()
    d_max = thesis.add_weekdays(day, max_sess).isoformat()

    cal_items, providers, truncated = _fetch_calendar(get, d_min, d_max)
    s1_survivors, warnings, unknown_mcap = _stage1_filter(
        cal_items, day, min_sess, max_sess, min_mcap
    )
    if not cal_items:
        warnings.append("earnings_calendar_empty")
    if truncated:
        warnings.append("earnings_calendar_truncated")

    spy_rows = _fetch_bars_upto(get, BENCHMARK, day)
    if not spy_rows:
        raise AnalystsError(
            f"no bars for {BENCHMARK} in DataFeeder on or before {day}"
        )
    spy_last = spy_rows[-1]["date"]
    # one session behind is normal while today's has not closed
    if thesis.weekdays_between(spy_last, day) >= 2:
        warnings.append(f"benchmark_bars_stale:{spy_last}")

    bars_by_sym = {}
    need_lookup = []
    for c in s1_survivors:
        sym = c["symbol"]
        rows = _fetch_bars_upto(get, sym, day)
        bars_by_sym[sym] = rows
        if len(rows) < MIN_BARS or rows[-1]["date"] < spy_last:
            need_lookup.append(c)
    need_lookup = [c["symbol"] for c in sorted(
        need_lookup, key=lambda c: (-(c["market_cap"] or 0),
                                    -(c["num_estimates"] or 0), c["symbol"]))]

    looked_up = []
    if not no_lookup and max_lookups > 0 and need_lookup:
        looked_up, lk_warn = _batch_lookup_bars(
            instance, store, clock, need_lookup, max_lookups,
            runner=runner, paths=paths,
        )
        warnings.extend(lk_warn)
        for sym in looked_up:
            bars_by_sym[sym] = _fetch_bars_upto(get, sym, day)

    scored, not_scored = [], {}
    for c in s1_survivors:
        sym = c["symbol"]
        rows = bars_by_sym.get(sym) or []
        why = _unscored_reason(rows, spy_last)
        if why:
            not_scored.setdefault(why, []).append(sym)
            continue
        adv20 = statistics.fmean(r["close"] * r["volume"] for r in rows[-20:])
        sa, sb, metrics, reasons_by_style = score_candidate(rows, spy_rows)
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
        "stage2_missing_or_stale": len(need_lookup),
        "stage2_lookups_run": len(looked_up),
        "stage2_looked_up_symbols": looked_up,
        "stage2_liquidity_survivors": len(scored),
        "not_scored": not_scored,
        "picks_per_day": picks_n,
        "places_a": places_a,
        "places_b": places_b,
        "warnings": warnings,
    }
    store.save_earnings_run(day, spy_last, scored, picks, summary)
    saved = store.latest_earnings_picks(day)
    return {
        "as_of": day,
        "data_date": spy_last,
        **summary,
        "picks": saved,
    }
