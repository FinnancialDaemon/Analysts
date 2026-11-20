"""`analysts study event-return`: a fixed, parameterised, READ-ONLY event study over DataFeeder daily bars.

Mechanism, not politics: every judgment parameter (symbol, condition, threshold, lookback, horizon, benchmark, gap) is an argument with no default
(the non-overlap gap defaults to the horizon, documented below). The output is numbers only: the descriptive distribution of forward returns after the
days that met a condition, next to the distribution over ALL eligible days, overlapping and thinned. It never says whether anything works.

Conditions (closes only, using data up to and including day t; a test checks that bars after t never change whether t is an event):
  near_high      close(t) >= (1 - X) * max(close over the N sessions ending at t)         0 < X < 1
  near_low       close(t) <= (1 + X) * min(close over the N sessions ending at t)         0 < X < 1
  breakout_high  close(t) >  max(close over the N sessions BEFORE t)                      X is ignored (must be 0 <= X < 1)
  return_above   close(t) / close(t-N) - 1 >= X                                           -1 <= X <= 10
  return_below   close(t) / close(t-N) - 1 <= X                                           -1 <= X <= 10
--condition-on (required): `symbol` evaluates the condition on the SYMBOL's closes (the lookback and threshold apply to them); `benchmark` evaluates it on
the BENCHMARK's closes ("after SPY falls 3 percent in 5 days, does XLE beat SPY over 10 sessions"). Either way the forward return measured, and the excess
return, are the symbol's against the benchmark over the same dates, and the dates are the inner join of both series. With symbol equal to benchmark the two
settings give the same result. The look-ahead rule is the same: the flag at t uses the evaluated series up to and including t only.
Forward return: close(t+H) / close(t) - 1; excess: the same minus the benchmark's over the same two dates. Symbol and benchmark are inner-joined on
dates first, so "sessions" are the joined sessions. Eligible days: warm-up satisfied and H forward bars exist. Events with no H forward bars are dropped and
counted. Non-overlapping events: greedy, each at least G sessions after the previously kept one (G defaults to H); the unconditional counterpart is
thinned the same way.

Safety: reads only GET /v1/bars/{symbol} and /v1/adjustments of the DataFeeder at its loopback URL, with the instance's datafeeder token (read from its file,
sent only in the Authorization header, never returned). Writes nothing, runs no shell, evaluates nothing. Hard caps: 5000 bars per series, 20 sample events.
"""
import http.client
import json
import math
import re
import statistics
from datetime import date
from urllib.parse import urlencode, urlsplit

from analysts.errors import AnalystsError

CONDITION_ON = ("symbol", "benchmark")
CONDITIONS = ("near_high", "near_low", "breakout_high", "return_above", "return_below")
MAX_BARS = 5000
MAX_SAMPLE = 20
MAX_HORIZON, MAX_LOOKBACK, MAX_GAP = 252, 504, 1000
SYMBOL_RE = re.compile(r"^(?:[A-Z][A-Z0-9.-]{0,9}|_[A-Z]{1,6})\Z")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
TIMEOUT = 10.0
MAX_BODY = 8_000_000
ROUND = 10


# ---- validation -------------------------------------------------------------------------------------------------------
def _whole(name, value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise AnalystsError(f"{name} must be a whole number from {lo} to {hi}")
    return value


def _symbol(name, value):
    v = str(value).strip().upper()
    if not SYMBOL_RE.match(v):
        raise AnalystsError(f"{name} must be a stock symbol: a letter then up to 9 letters, digits, '.' or '-', or a Cboe index like _VIX")
    return v


def _day(name, value):
    if value is None:
        return None
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise AnalystsError(f"{name} must be a date as YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise AnalystsError(f"{name} must be a real date as YYYY-MM-DD") from None
    return value


def validate(*, symbol, condition, threshold, lookback, horizon, benchmark, condition_on, start, end, gap):
    if condition_on not in CONDITION_ON:
        raise AnalystsError(f"condition_on must be one of {', '.join(CONDITION_ON)}")
    if condition not in CONDITIONS:
        raise AnalystsError(f"condition must be one of {', '.join(CONDITIONS)}")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        raise AnalystsError("threshold must be a finite number")
    if condition in ("near_high", "near_low"):
        if not 0 < threshold < 1:
            raise AnalystsError(f"threshold for {condition} must be a fraction above 0 and below 1 (0.02 = within 2 percent)")
    elif condition == "breakout_high":
        if not 0 <= threshold < 1:
            raise AnalystsError("threshold is ignored by breakout_high but must still be a number from 0 to below 1")
    elif not -1 <= threshold <= 10:
        raise AnalystsError(f"threshold for {condition} must be a return fraction from -1 to 10 (0.1 = 10 percent)")
    horizon = _whole("horizon", horizon, 1, MAX_HORIZON)
    lookback = _whole("lookback", lookback, 1, MAX_LOOKBACK)
    gap = horizon if gap is None else _whole("non-overlap gap", gap, 1, MAX_GAP)
    start, end = _day("start", start), _day("end", end)
    if start and end and start > end:
        raise AnalystsError("start is after end")
    return {"symbol": _symbol("symbol", symbol), "condition": condition, "threshold": float(threshold), "lookback": lookback, "horizon": horizon,
            "benchmark": _symbol("benchmark", benchmark), "condition_on": condition_on, "start": start, "end": end, "gap": gap}


# ---- the pure computation ---------------------------------------------------------------------------------------------
def warmup(condition, lookback):
    """The first index with enough history."""
    return lookback - 1 if condition in ("near_high", "near_low") else lookback


def event_flags(closes, condition, threshold, lookback):
    """One bool per day, using only closes up to and including that day."""
    out = []
    for t, c in enumerate(closes):
        if t < warmup(condition, lookback):
            out.append(False)
        elif condition == "near_high":
            out.append(c >= (1 - threshold) * max(closes[t - lookback + 1:t + 1]))
        elif condition == "near_low":
            out.append(c <= (1 + threshold) * min(closes[t - lookback + 1:t + 1]))
        elif condition == "breakout_high":
            out.append(c > max(closes[t - lookback:t]))
        elif condition == "return_above":
            out.append(c / closes[t - lookback] - 1 >= threshold)
        else:
            out.append(c / closes[t - lookback] - 1 <= threshold)
    return out


def condition_flags(sym_closes, bench_closes, condition, threshold, lookback, condition_on):
    """Event flags on the series the condition is evaluated on; the other series is not looked at (both are joined, same length)."""
    return event_flags(sym_closes if condition_on == "symbol" else bench_closes, condition, threshold, lookback)


def greedy(indices, gap):
    """Keep an index only if it is at least `gap` sessions after the last kept one."""
    kept = []
    for i in sorted(indices):
        if not kept or i - kept[-1] >= gap:
            kept.append(i)
    return kept


def _r(x):
    return None if x is None else round(x, ROUND)


def stats(values):
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "median": None, "hit_rate": None, "stdev": None}
    return {"n": n, "mean": _r(statistics.fmean(values)), "median": _r(statistics.median(values)), "hit_rate": _r(sum(v > 0 for v in values) / n),
            "stdev": _r(statistics.stdev(values)) if n >= 2 else None}


def _diff(a, b):
    return {k: None if a[k] is None or b[k] is None else _r(a[k] - b[k]) for k in ("mean", "median", "hit_rate")}


def _cell(cond_vals, all_vals):
    c, u = stats(cond_vals), stats(all_vals)
    return {"conditional": c, "unconditional": u, "difference": _diff(c, u)}


def compute(sym, bench, *, condition, threshold, lookback, horizon, condition_on, gap=None, notes=()):
    """sym, bench: lists of (YYYY-MM-DD, close), oldest first. Returns the report dict (no verdict, numbers only)."""
    gap = horizon if gap is None else gap
    bdates = dict(bench)
    joined = [(d, c, bdates[d]) for d, c in sym if d in bdates]
    sdates = {d for d, _ in sym}
    if len(joined) < warmup(condition, lookback) + horizon + 1:
        raise AnalystsError(f"too few bars: {len(joined)} common sessions, need at least {warmup(condition, lookback) + horizon + 1} "
                            f"for lookback {lookback} and horizon {horizon}")
    ds, sc, bc = [j[0] for j in joined], [j[1] for j in joined], [j[2] for j in joined]
    flags = condition_flags(sc, bc, condition, threshold, lookback, condition_on)
    first, last_ok = warmup(condition, lookback), len(sc) - horizon - 1
    eligible = list(range(first, last_ok + 1))
    events = [t for t in eligible if flags[t]]
    dropped = sum(1 for t in range(last_ok + 1, len(sc)) if flags[t])
    raw = {t: sc[t + horizon] / sc[t] - 1 for t in eligible}
    exc = {t: raw[t] - (bc[t + horizon] / bc[t] - 1) for t in eligible}
    nonov_ev, nonov_all = greedy(events, gap), greedy(eligible, gap)
    results = {}
    for name, ev, al in (("overlapping", events, eligible), ("non_overlapping", nonov_ev, nonov_all)):
        results[name] = {"raw": _cell([raw[t] for t in ev], [raw[t] for t in al]), "excess": _cell([exc[t] for t in ev], [exc[t] for t in al])}
    caveats = [
        "overlapping events share forward windows, so the effective sample is smaller than events_all; compare with events_nonoverlap",
        "one symbol against one benchmark; no other symbol was tested",
        "in-sample and descriptive: the same history chose the question and measures it; it says nothing about the future",
        "no multiple-testing correction: every condition, threshold, lookback and horizon tried adds chances of a chance result; count how many you tried",
        "survivorship: only a symbol that exists today with a long enough history can be asked about",
        "closes only; no costs, spreads or taxes; returns are price returns as the feeder stores them",
        f"sessions are the dates common to symbol and benchmark ({len(sdates)} symbol dates, {len(bdates)} benchmark dates before the join)",
        *(["condition evaluated on the benchmark; the measured return is the symbol's"] if condition_on == "benchmark" else []),
        *notes,
    ]
    return {
        "parameters": {"condition": condition, "condition_on": condition_on, "threshold": threshold, "lookback": lookback, "horizon": horizon, "non_overlap_gap": gap},
        "bars_used": {"joined": {"first": ds[0], "last": ds[-1], "count": len(ds)},
                      "symbol": {"first": sym[0][0], "last": sym[-1][0], "count": len(sym)},
                      "benchmark": {"first": bench[0][0], "last": bench[-1][0], "count": len(bench)},
                      "dropped_symbol_only": len(sdates - set(bdates)), "dropped_benchmark_only": len(set(bdates) - sdates)},
        "eligible_days": len(eligible), "events_all": len(events), "events_nonoverlap": len(nonov_ev), "events_dropped_no_forward": dropped,
        "results": results,
        "sample_events": [{"date": ds[t], "return": _r(raw[t]), "excess_return": _r(exc[t])} for t in events[-MAX_SAMPLE:]],
        "caveats": caveats,
        "look_ahead_safe": True,
    }


# ---- DataFeeder access (read-only GETs) --------------------------------------------------------------------------------
def read_token(path):
    try:
        text = path.read_text().strip()
    except OSError:
        raise AnalystsError("cannot read the datafeeder token file (the person creates it with DataFeeder's own CLI)") from None
    if not text or len(text.split()) != 1:
        raise AnalystsError("the datafeeder token file must hold exactly one token")
    return text


class NoBars(AnalystsError):
    """The feeder has no bars for the symbol and range (HTTP 404 or an empty answer). The only Feeder error that means 'unavailable'."""


class Feeder:
    def __init__(self, url, token):
        u = urlsplit(url)
        if u.scheme != "http" or u.hostname not in LOOPBACK or not u.port:
            raise AnalystsError("the DataFeeder URL must be http://127.0.0.1:PORT (loopback only)")
        self.host, self.port, self.token = u.hostname, u.port, token

    def get(self, path, query):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.request("GET", f"{path}?{urlencode(query)}", headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
            r = conn.getresponse()
            raw = r.read(MAX_BODY)
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            return r.status, body if isinstance(body, dict) else {}
        except (OSError, http.client.HTTPException):
            raise AnalystsError(f"DataFeeder is unreachable at {self.host}:{self.port}") from None
        finally:
            conn.close()

    def bars(self, symbol, start, end):
        q = {"timeframe": "1d", "limit": MAX_BARS}
        if start:
            q["start"] = start
        if end:
            q["end"] = end
        status, body = self.get(f"/v1/bars/{symbol}", q)
        if status in (401, 403):
            raise AnalystsError(f"DataFeeder refused the token (HTTP {status})")
        if status == 404 or (status == 200 and not body.get("bars")):
            raise NoBars(f"no bars for {symbol} in DataFeeder for that range")
        if status != 200:
            raise AnalystsError(f"DataFeeder answered HTTP {status} for {symbol}")
        try:
            rows = [(str(b["ts"])[:10], float(b["close"])) for b in body["bars"]]
        except (KeyError, TypeError, ValueError):
            raise AnalystsError(f"DataFeeder returned unreadable bars for {symbol}") from None
        if any(not DATE_RE.match(d) or not math.isfinite(c) or c <= 0 for d, c in rows):
            raise AnalystsError(f"DataFeeder returned a bar with a bad date or a non-positive close for {symbol}")
        if len({d for d, _ in rows}) != len(rows):
            raise AnalystsError(f"DataFeeder returned duplicate dates for {symbol}")
        rows.sort()
        return rows, body.get("quality")

    def adjustments(self, symbol):
        try:
            status, body = self.get("/v1/adjustments", {"symbol": symbol, "limit": 50})
        except AnalystsError:
            return None
        rows = body.get("adjustments") if status == 200 else None
        return rows if isinstance(rows, list) else None


def _adjustment_note(symbol, rows):
    if rows is None:
        return f"the feeder's adjustment log for {symbol} could not be read; split status unknown"
    if not rows:
        return f"the feeder logged no split or adjustment events for {symbol}; bars are used as stored, nothing was re-adjusted here"
    anchors = sorted({str(r.get("anchor_ts", "?"))[:10] for r in rows if isinstance(r, dict)})[:5]
    return (f"the feeder logged {len(rows)} split or adjustment event(s) for {symbol} (anchor dates {', '.join(anchors)}); bars are used as the feeder stores "
            "them and nothing was re-adjusted here; returns across an unadjusted split would be wrong")


def run(instance, **params):
    p = validate(**params)
    feeder = Feeder(instance.service_url("datafeeder"), read_token(instance.token_file("datafeeder")))
    sym, qs = feeder.bars(p["symbol"], p["start"], p["end"])
    bench, qb = (sym, qs) if p["benchmark"] == p["symbol"] else feeder.bars(p["benchmark"], p["start"], p["end"])
    notes = [f"feeder-reported data quality: {p['symbol']}={qs}, {p['benchmark']}={qb}"]
    for s in ([p["symbol"]] if p["symbol"] == p["benchmark"] else [p["symbol"], p["benchmark"]]):
        notes.append(_adjustment_note(s, feeder.adjustments(s)))
    for s, rows in ((p["symbol"], sym), (p["benchmark"], bench)):
        if len(rows) >= MAX_BARS:
            notes.append(f"history of {s} was truncated to the last {MAX_BARS} bars")
    report = compute(sym, bench, condition=p["condition"], threshold=p["threshold"], lookback=p["lookback"], horizon=p["horizon"], condition_on=p["condition_on"],
                    gap=p["gap"], notes=notes)
    report["parameters"].update({"symbol": p["symbol"], "benchmark": p["benchmark"], "start": p["start"], "end": p["end"]})
    return report
