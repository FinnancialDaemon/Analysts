"""`analysts levels` and the MCP tool `get_levels`: price anchors.

Measured anchors for a plan's entry, stop and target, so the Analyst
does not invent levels. Pure code over DataFeeder daily bars,
READ-ONLY, numbers only: no verdict and no suggested level. Which
anchor a plan uses is the Analyst's judgment and must be stated;
Counsel can recompute the same numbers for the same as_of.

Look-ahead: only bars dated on or before as_of are used. The request
asks for end=as_of and the rows are filtered again here, so a feeder
that returned later bars changes nothing (tests check every number).
Bars are used as the feeder stores them today, like `study` and the
radar (not the point-in-time `asof` view of the bars route).

Window read: the CALENDAR_DAYS calendar days ending at as_of. Measures
(percent fields are percent: 2.5 means 2.5 percent):
  stale_sessions   US trading sessions after the last bar up to and
                   including as_of (weekends and market holidays skipped)
  atr_14, atr_pct  Wilder: TR = max(H-L, |H-Cprev|, |L-Cprev|); the
                   first ATR is the mean of the first 14 TRs of the
                   window, then ATR = (ATR*13 + TR)/14;
                   atr_pct = atr_14 / last_close * 100
  realized_vol_20  sample stdev of the last 20 daily log returns of
                   closes, times sqrt(252), in percent
  sma_N            mean of the last N closes (20, 50, 200);
                   pct_from_sma_N = (last_close / sma_N - 1) * 100
  swing            for 20 and 60 sessions: highest high and lowest low
                   with their dates (ties: the latest date)
  range_52w        the same over 252 sessions, with pct_from_high and
                   pct_from_low of the last close
  adv_20_usd       mean of close * volume over the last 20 sessions
  gaps             |open / previous close - 1| * 100 over the last 60
                   sessions: max and median only (no threshold)
  relative         symbol return minus benchmark return over the last
                   20 and 60 joined sessions, in percentage points
  earnings         DataFeeder GET /v1/earnings from as_of-120d to
                   as_of+120d: the next report date (first on or after
                   as_of) and the last one (latest before as_of) are
                   computed here, not taken from the server; a date the
                   latest calendar collection did not confirm is still
                   given, labelled (next_confirmed, last_confirmed), with
                   the new date when known (next_moved_to, last_moved_to);
                   any failure is status unknown, never an error
A field is null when there are too few bars. A bar without high or low
uses its close for them, and a caveat says how many did.

Safety: GET only (bars, adjustments, earnings) at the DataFeeder's
loopback URL with the instance's datafeeder token (sent only in the
Authorization header, never returned). Writes nothing, runs no shell.
"""
import math
import statistics
from datetime import date, timedelta

from analysts import study, thesis
from analysts.errors import AnalystsError

ATR_N = 14
VOL_N = 20
SMA_NS = (20, 50, 200)
SWING_NS = (20, 60)
RANGE_N = 252
ADV_N = 20
GAP_N = 60
REL_NS = (20, 60)
CALENDAR_DAYS = 400
EARNINGS_DAYS = 120
EARNINGS_ROUTE = "/v1/earnings"
ROUND = 6
# DataFeeder stores timing as one of these (providers.earnings_timing);
# any other value is provider text and is dropped (null), never passed on
TIMINGS = ("before_market", "after_market", "unknown")
SOURCE = "datafeeder GET /v1/earnings"
UNITS = {
    "prices": "the feeder's price units (atr_14, sma_*, swing, range)",
    "pct": "percent: 2.5 means 2.5 percent (atr_pct, pct_from_*, gaps)",
    "realized_vol_20": "annualised percent, sqrt(252) scaling",
    "relative": "percentage points of return, symbol minus benchmark",
    "adv_20_usd": "mean close * volume, in the quote currency",
}


def _r(x):
    return None if x is None else round(x, ROUND)


# ---- validation ------------------------------------------------------
def validate(*, symbol, as_of, benchmark, today):
    """Normalised parameters; as_of is required and not after today."""
    sym = study._symbol("symbol", symbol)
    if as_of is None or as_of == "":
        raise AnalystsError("as_of is required as YYYY-MM-DD")
    day = study._day("as_of", as_of)
    if day > today:
        raise AnalystsError(
            f"as_of {day} is in the future (today is {today} in New York)")
    bench = None
    if benchmark not in (None, ""):
        bench = study._symbol("benchmark", benchmark)
    return {"symbol": sym, "as_of": day, "benchmark": bench}


# ---- bars ------------------------------------------------------------
def _num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError("bool")
    x = float(v)
    if not math.isfinite(x):
        raise ValueError("not finite")
    return x


def parse_bars(body, symbol):
    """Rows {date, open, high, low, close, volume}, oldest first."""
    try:
        rows = [{"date": str(b["ts"])[:10], "close": _num(b["close"]),
                 "open": _num(b.get("open")), "high": _num(b.get("high")),
                 "low": _num(b.get("low")),
                 "volume": _num(b.get("volume"))}
                for b in body["bars"]]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AnalystsError(
            f"DataFeeder returned unreadable bars for {symbol}") from None
    for r in rows:
        if (not study.DATE_RE.match(r["date"]) or r["close"] is None
                or r["close"] <= 0):
            raise AnalystsError(
                f"DataFeeder returned a bar with a bad date or a "
                f"non-positive close for {symbol}")
        for k in ("open", "high", "low"):
            if r[k] is not None and r[k] <= 0:
                r[k] = None
        if (r["high"] is not None and r["low"] is not None
                and r["high"] < r["low"]):
            r["high"] = r["low"] = None
        if r["volume"] is not None and r["volume"] < 0:
            r["volume"] = None
    if len({r["date"] for r in rows}) != len(rows):
        raise AnalystsError(
            f"DataFeeder returned duplicate dates for {symbol}")
    rows.sort(key=lambda r: r["date"])
    return rows


def upto(rows, start, as_of):
    """Only the rows dated from start to as_of (inclusive)."""
    return [r for r in rows if start <= r["date"] <= as_of]


def _hi(r):
    return r["close"] if r["high"] is None else r["high"]


def _lo(r):
    return r["close"] if r["low"] is None else r["low"]


# ---- the pure measures -----------------------------------------------
def true_ranges(rows):
    out = []
    for p, r in zip(rows, rows[1:]):
        h, lo, pc = _hi(r), _lo(r), p["close"]
        out.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return out


def wilder_atr(rows, n=ATR_N):
    tr = true_ranges(rows)
    if len(tr) < n:
        return None
    atr = sum(tr[:n]) / n
    for x in tr[n:]:
        atr = (atr * (n - 1) + x) / n
    return atr


def realized_vol(closes, n=VOL_N):
    if len(closes) < n + 1:
        return None
    c = closes[-(n + 1):]
    lr = [math.log(b / a) for a, b in zip(c, c[1:])]
    return statistics.stdev(lr) * math.sqrt(252) * 100


def sma(closes, n):
    return sum(closes[-n:]) / n if len(closes) >= n else None


def pct(a, b):
    return None if a is None or b is None else (a / b - 1) * 100


def extremes(rows):
    """Highest high and lowest low with dates (ties: the latest)."""
    idx = range(len(rows))
    h = max(idx, key=lambda i: (_hi(rows[i]), i))
    lo = min(idx, key=lambda i: (_lo(rows[i]), -i))
    return {"high": _r(_hi(rows[h])), "high_date": rows[h]["date"],
            "low": _r(_lo(rows[lo])), "low_date": rows[lo]["date"]}


def swing(rows, n):
    if len(rows) < n:
        return None
    return {"sessions": n, **extremes(rows[-n:])}


def range_52w(rows, n=RANGE_N):
    if len(rows) < n:
        return None
    e = extremes(rows[-n:])
    last = rows[-1]["close"]
    return {"sessions": n, **e, "pct_from_high": _r(pct(last, e["high"])),
            "pct_from_low": _r(pct(last, e["low"]))}


def adv_usd(rows, n=ADV_N):
    w = rows[-n:]
    if len(w) < n or any(r["volume"] is None for r in w):
        return None
    return statistics.fmean(r["close"] * r["volume"] for r in w)


def gaps(rows, n=GAP_N):
    """(stats or None, opens missing in the window)."""
    pairs = list(zip(rows, rows[1:]))[-n:]
    if len(pairs) < n:
        return None, 0
    g = [abs(r["open"] / p["close"] - 1) * 100
         for p, r in pairs if r["open"] is not None]
    missing = n - len(g)
    if not g:
        return None, missing
    return {"sessions": n, "n": len(g),
            "max_abs_gap_pct_60": _r(max(g)),
            "median_abs_gap_pct_60": _r(statistics.median(g))}, missing


def relative(rows, bench_rows, benchmark):
    bc = {r["date"]: r["close"] for r in bench_rows}
    j = [(r["date"], r["close"], bc[r["date"]])
         for r in rows if r["date"] in bc]
    out = {"status": "ok", "benchmark": benchmark,
           "joined_sessions": len(j),
           "last_joined_date": j[-1][0] if j else None}
    for n in REL_NS:
        s = b = None
        if len(j) >= n + 1:
            s = (j[-1][1] / j[-1 - n][1] - 1) * 100
            b = (j[-1][2] / j[-1 - n][2] - 1) * 100
        out[f"symbol_return_{n}_pct"] = _r(s)
        out[f"benchmark_return_{n}_pct"] = _r(b)
        out[f"excess_{n}_pp"] = None if s is None else _r(s - b)
    return out


def weekdays_after(last, as_of):
    """US trading sessions after `last` up to and including `as_of`."""
    return thesis.weekdays_between(last, as_of)


# ---- earnings --------------------------------------------------------
def unknown(reason):
    return {"status": "unknown", "reason": reason, "source": SOURCE}


def _timing(v):
    return v if isinstance(v, str) and v in TIMINGS else None


def _day(v):
    """The date at the start of the text `v`, or None."""
    if not isinstance(v, str) or not study.DATE_RE.match(v[:10]):
        return None
    try:
        date.fromisoformat(v[:10])
    except ValueError:
        return None
    return v[:10]


def _confirmed(pair):
    """False only when the feeder says so; None without a report."""
    return None if pair is None else pair[1].get("confirmed") is not False


def _moved_to(pair):
    return None if pair is None else _day(pair[1].get("moved_to"))


def select_earnings(items, as_of):
    """Next (first report_date >= as_of) and last (< as_of) reports, whether
    or not the latest calendar collection confirmed them (`*_confirmed`).
    `next_moved_to`: the next report's new date; when it has none, the
    earliest date from as_of on that another report was moved to and that
    comes before it (DataFeeder's rule, as of `as_of`)."""
    dated = []
    for it in items:
        rd = _day(it.get("report_date")) if isinstance(it, dict) else None
        if rd:
            dated.append((rd, it))
    nxt = sorted((x for x in dated if x[0] >= as_of), key=lambda x: x[0])
    past = sorted((x for x in dated if x[0] < as_of), key=lambda x: x[0])
    n = nxt[0] if nxt else None
    p = past[-1] if past else None
    fetched = n[1].get("fetched_at") if n else None
    moved = _moved_to(n)
    if moved is None:
        ahead = [m for m in map(_moved_to, dated)
                 if m and m >= as_of and (n is None or m < n[0])]
        moved = min(ahead, default=None)
    return {"status": "ok", "source": SOURCE, "items_read": len(items),
            "next_report_date": n[0] if n else None,
            "timing": _timing(n[1].get("timing")) if n else None,
            "next_fetched_at": fetched if isinstance(fetched, str)
            and study.DATE_RE.match(fetched[:10]) else None,
            "weekdays_to_next": weekdays_after(as_of, n[0]) if n else None,
            "next_confirmed": _confirmed(n), "next_moved_to": moved,
            "last_report_date": p[0] if p else None,
            "last_timing": _timing(p[1].get("timing")) if p else None,
            "last_confirmed": _confirmed(p),
            "last_moved_to": _moved_to(p)}


def fetch_earnings(get, symbol, as_of):
    d = date.fromisoformat(as_of)
    q = {"symbol": symbol,
         "from": (d - timedelta(days=EARNINGS_DAYS)).isoformat(),
         "to": (d + timedelta(days=EARNINGS_DAYS)).isoformat()}
    try:
        status, body = get(EARNINGS_ROUTE, q)
    except AnalystsError as e:
        return unknown(f"earnings route not readable: {e}")
    if status == 404:
        return unknown("DataFeeder has no earnings route or no earnings "
                       "for the symbol (HTTP 404)")
    if status != 200:
        return unknown(f"DataFeeder answered HTTP {status} for earnings")
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return unknown("the earnings reply has no readable items list")
    if body.get("symbol") not in (None, symbol):
        return unknown("the earnings reply names another symbol")
    return select_earnings(items, as_of)


def earnings_caveats(e, as_of):
    if e.get("status") != "ok":
        return [f"earnings dates unknown ({e.get('reason')}): do not "
                "assume there is no report inside the plan's horizon"]
    out = ["report dates come from the feeder's provider and are "
           "unverified; companies move them"]
    if e["next_report_date"] is None:
        out.append(f"no report on or after as_of within {EARNINGS_DAYS} "
                   "days is stored; that is not the same as no report")
    if e.get("next_confirmed") is False:
        out.append(f"the next report date {e['next_report_date']} is NOT "
                   "CONFIRMED: the latest calendar collection did not "
                   "confirm it (moved or cancelled); say so in risks")
    if e.get("next_moved_to"):
        out.append(f"a report was moved to {e['next_moved_to']} (not "
                   "confirmed): check the plan's window against that date "
                   "too and name it in risks")
    if e.get("last_confirmed") is False:
        new = e.get("last_moved_to")
        out.append(f"the last report date {e['last_report_date']} is NOT "
                   "CONFIRMED (moved or cancelled"
                   + (f"; moved to {new}" if new else "")
                   + "): that report may not have happened then")
    fa = e.get("next_fetched_at")
    if fa and fa[:10] > as_of:
        out.append(f"the next report date was fetched on {fa[:10]}, after "
                   "as_of: on a past as_of it may not have been known")
    return out


# ---- assembling the report -------------------------------------------
def compute(rows, *, symbol, as_of, bench_rows=None, benchmark=None,
            relative_reason=None, earnings=None, notes=(), today=None):
    """rows, bench_rows: parsed bars, oldest first. Numbers only.
    today: New York date YYYY-MM-DD; a last bar dated today may be partial."""
    rows = [r for r in rows if r["date"] <= as_of]
    if not rows:
        raise study.NoBars(f"no bars for {symbol} on or before {as_of}")
    closes = [r["close"] for r in rows]
    last = closes[-1]
    atr = wilder_atr(rows)
    out = {"symbol": symbol, "benchmark": benchmark, "as_of": as_of,
           "last_bar_date": rows[-1]["date"],
           "stale_sessions": weekdays_after(rows[-1]["date"], as_of),
           "partial_bar_risk": rows[-1]["date"] == today,
           "last_close": _r(last), "bars_used": len(rows),
           "first_bar_date": rows[0]["date"],
           "atr_14": _r(atr),
           "atr_pct": None if atr is None else _r(atr / last * 100),
           "realized_vol_20": _r(realized_vol(closes))}
    for n in SMA_NS:
        s = sma(closes, n)
        out[f"sma_{n}"] = _r(s)
        out[f"pct_from_sma_{n}"] = _r(pct(last, s))
    out["swing"] = {str(n): swing(rows, n) for n in SWING_NS}
    out["range_52w"] = range_52w(rows)
    out["adv_20_usd"] = _r(adv_usd(rows))
    out["gaps"], open_missing = gaps(rows)
    if benchmark is None:
        out["relative"] = None
    elif bench_rows is None:
        out["relative"] = {"status": "unavailable", "benchmark": benchmark,
                           "reason": relative_reason or "no benchmark bars"}
    else:
        bench_rows = [r for r in bench_rows if r["date"] <= as_of]
        out["relative"] = relative(rows, bench_rows, benchmark)
    out["earnings"] = earnings or unknown("earnings were not read")
    out["units"] = UNITS
    out["caveats"] = _caveats(out, rows, open_missing, notes)
    out["look_ahead_safe"] = True
    return out


def _caveats(out, rows, open_missing, notes):
    c = ["delayed or unofficial daily bars: research grade, not "
         "execution prices; these are measured anchors, not a "
         "recommendation, and the plan must say which one it uses",
         "bars are used as the feeder stores them today, not the "
         "point-in-time view: later restatements or split re-adjustments "
         "can differ from what was visible on as_of"]
    c += list(notes)
    if out["partial_bar_risk"]:
        c.append(f"partial bar risk: the last bar "
                 f"({out['last_bar_date']}) is "
                 "dated today (New York) and may be an incomplete "
                 "session; its close, ATR, SMA and swing figures may "
                 "still change")
    if out["stale_sessions"]:
        c.append(f"stale bars: the last bar ({out['last_bar_date']}) is "
                 f"{out['stale_sessions']} trading session(s) before as_of "
                 f"{out['as_of']} (weekends and market holidays skipped)")
    fb = sum(1 for r in rows if r["high"] is None or r["low"] is None)
    if fb:
        c.append(f"OHLC fallback: {fb} of {len(rows)} bars lack high or "
                 "low; their close stands in for both (true range, swing "
                 "and 52-week levels use it)")
    if open_missing:
        c.append(f"{open_missing} of the last {GAP_N} bars lack an open; "
                 "the gap figures leave them out")
    if out["adv_20_usd"] is None and len(rows) >= ADV_N:
        c.append("adv_20_usd is null: a bar of the last 20 has no volume")
    n = len(rows)
    if n < max(SMA_NS):
        c.append(f"short history: {n} bars on or before as_of in the "
                 f"window read; fields needing more are null (atr_14 "
                 f"needs {ATR_N + 1}, realized_vol_20 {VOL_N + 1}, sma_N "
                 f"N, swing N, gaps {GAP_N + 1})")
    if out["range_52w"] is None:
        c.append(f"range_52w is null: {n} bars, it needs {RANGE_N}")
    rel = out["relative"]
    if rel and rel.get("status") == "unavailable":
        c.append(f"relative unavailable: {rel['reason']}")
    elif rel and rel["last_joined_date"] != out["last_bar_date"]:
        c.append(f"relative uses joined sessions; the last common date is "
                 f"{rel['last_joined_date']}, not the symbol's last bar")
    c += earnings_caveats(out["earnings"], out["as_of"])
    return c


# ---- DataFeeder access (GET only) -------------------------------------
def fetch_bars(get, symbol, start, end):
    q = {"timeframe": "1d", "start": start, "end": end,
         "limit": study.MAX_BARS}
    status, body = get(f"/v1/bars/{symbol}", q)
    if status in (401, 403):
        raise AnalystsError(f"DataFeeder refused the token (HTTP {status})")
    if status == 404 or (status == 200 and not body.get("bars")):
        raise study.NoBars(f"no bars for {symbol} in DataFeeder up to {end}")
    if status != 200:
        raise AnalystsError(f"DataFeeder answered HTTP {status} for {symbol}")
    return upto(parse_bars(body, symbol), start, end), body.get("quality")


def fetch_adjustments(get, symbol):
    try:
        status, body = get("/v1/adjustments", {"symbol": symbol,
                                               "limit": 50})
    except AnalystsError:
        return None
    rows = body.get("adjustments") if status == 200 else None
    return rows if isinstance(rows, list) else None


def gather(get, p):
    """Read what the report needs with `get(path, query) -> (status,
    body)` and compute it. p: the output of validate()."""
    sym, as_of, bench = p["symbol"], p["as_of"], p["benchmark"]
    start = (date.fromisoformat(as_of)
             - timedelta(days=CALENDAR_DAYS)).isoformat()
    rows, quality = fetch_bars(get, sym, start, as_of)
    if not rows:
        raise study.NoBars(f"no bars for {sym} on or before {as_of}")
    notes = [f"feeder-reported data quality: {sym}={quality}"]
    bench_rows, reason = None, None
    if bench == sym:
        bench_rows = rows
    elif bench:
        try:
            bench_rows, bq = fetch_bars(get, bench, start, as_of)
            notes.append(f"feeder-reported data quality: {bench}={bq}")
        except study.NoBars as e:
            reason = str(e)
    notes.append(study._adjustment_note(sym, fetch_adjustments(get, sym)))
    if len(rows) >= study.MAX_BARS:
        notes.append(f"history of {sym} was truncated to {study.MAX_BARS}")
    return compute(rows, symbol=sym, as_of=as_of, bench_rows=bench_rows,
                   benchmark=bench, relative_reason=reason,
                   earnings=fetch_earnings(get, sym, as_of), notes=notes,
                   today=p.get("today"))


def run_with(get, *, symbol, as_of, benchmark, today):
    """Validate first (no request on bad input), then read and compute."""
    p = validate(symbol=symbol, as_of=as_of, benchmark=benchmark,
                 today=today)
    return gather(get, {**p, "today": today})


def run(instance, clock, *, symbol, as_of, benchmark):
    """The CLI path: the same client as `study` (http.client, GET)."""
    today = thesis.ny_date(clock.now()).isoformat()
    p = validate(symbol=symbol, as_of=as_of, benchmark=benchmark,
                 today=today)
    feeder = study.Feeder(instance.service_url("datafeeder"),
                          study.read_token(
                              instance.token_file("datafeeder")))
    return gather(feeder.get, {**p, "today": today})
