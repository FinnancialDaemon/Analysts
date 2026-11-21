"""News intensity for the sector radar (design_docs/news_intensity.md): the arithmetic (pure, deterministic) and the NewsFeeder counts client.

Mechanism only. Every number (baseline length, minimums, symbol set) is the person's, stored in the radar profile in `analysts.db`.
Intensity is CONTEXT ONLY: it never changes a rank or a score.

What a count is: the vendor's (EODHD) daily number of articles that mention a ticker. It includes boilerplate and multi-ticker articles; it measures
mention volume, not relevance. Days with no row are MISSING (never zero). Rows the feeder flags `suspect_outage` are excluded and reported. Rows flagged
`retro` (backfilled; the vendor may have computed them with hindsight) are used but flagged.

Client: GET /v1/counts?symbols=&from=&to=&as_of= on NewsFeeder (bearer token read from `<home>/secrets/newsfeeder.token`, loopback only, response size and
row caps, typed errors, the token never appears in a message).
"""
import http.client
import json
import math
import statistics
from urllib.parse import urlsplit, urlencode

from analysts import study
from analysts.errors import AnalystsError

SYMBOL_SETS = ("etf", "etf_plus_names", "names")
MAD_SCALE = 1.4826
MIN_SECTORS_FOR_RELATIVE = 3
MAX_SYMBOLS = 100
MAX_RANGE_DAYS = 400
MAX_BODY = 8_000_000
MAX_ROWS = 60_000
TIMEOUT = 10.0
CAVEAT = ("news intensity = vendor mention counts (EODHD): includes boilerplate and multi-ticker articles, not relevance; context only, never scored; "
          "each count is a vendor calendar-day count (likely UTC) and includes articles published after the close of that day, so it is not a point-in-time view of the session; "
          "retro runs (--as-of in the past) read the latest (possibly revised or backfilled) version of each count, not the version known then; retro rows (backfilled, possible vendor hindsight) and suspect-outage rows are flagged, suspect rows are excluded; days with no row are missing, not zero (unless the profile sets missing_as_zero: then a day with no row INSIDE the span the vendor reported for that symbol counts as 0, because the vendor omits quiet days)")


# ---- errors (typed; messages never carry the token) ---------------------------------------------------------------------
class NewsCountsError(AnalystsError):
    """Base: NewsFeeder counts could not be read."""


class NewsUnreachable(NewsCountsError):
    pass


class NewsAuthError(NewsCountsError):
    pass


class NewsBadResponse(NewsCountsError):
    pass


# ---- the profile block -------------------------------------------------------------------------------------------------
BLOCK_KEYS = ("symbol_set", "baseline_sessions", "min_baseline", "min_baseline_days", "compute_relative")
OPTIONAL_KEYS = ("missing_as_zero",)       # absent = false, and absent stays out of the normalised block (so a block that does not use it hashes as before)


def validate_block(b):
    """Strict: every key required (no defaults); the normalised block is what gets hashed."""
    if not isinstance(b, dict):
        raise AnalystsError("profile news_intensity must be an object")
    for k in BLOCK_KEYS:
        if k not in b:
            raise AnalystsError(f"profile news_intensity is missing key: {k} (no defaults)")
    extra = sorted(set(b) - set(BLOCK_KEYS) - set(OPTIONAL_KEYS))
    if extra:
        raise AnalystsError(f"profile news_intensity has unknown keys: {', '.join(extra)}")
    if b["symbol_set"] not in SYMBOL_SETS:
        raise AnalystsError(f"profile news_intensity.symbol_set must be one of {', '.join(SYMBOL_SETS)}")
    for k, lo, hi in (("baseline_sessions", 3, 250), ("min_baseline_days", 1, 250)):
        v = b[k]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise AnalystsError(f"profile news_intensity.{k} must be a whole number from {lo} to {hi}")
    mb = b["min_baseline"]
    if isinstance(mb, bool) or not isinstance(mb, (int, float)) or not math.isfinite(mb) or not 0 < mb <= 1_000_000:
        raise AnalystsError("profile news_intensity.min_baseline must be a number above 0 (a median of 0 never gives a ratio)")
    if b["min_baseline_days"] > b["baseline_sessions"]:
        raise AnalystsError("profile news_intensity.min_baseline_days cannot exceed baseline_sessions")
    if not isinstance(b["compute_relative"], bool):
        raise AnalystsError("profile news_intensity.compute_relative must be true or false")
    if isinstance(mb, float) and mb.is_integer():
        mb = int(mb)                      # 3 and 3.0 mean the same: one hash, one profile version
    out = {"symbol_set": b["symbol_set"], "baseline_sessions": b["baseline_sessions"], "min_baseline": mb,
           "min_baseline_days": b["min_baseline_days"], "compute_relative": b["compute_relative"]}
    if "missing_as_zero" in b:
        if not isinstance(b["missing_as_zero"], bool):
            raise AnalystsError("profile news_intensity.missing_as_zero must be true or false")
        out["missing_as_zero"] = b["missing_as_zero"]
    return out


def example_block():
    return {"symbol_set": "etf_plus_names", "baseline_sessions": 30, "min_baseline": 3, "min_baseline_days": 15, "compute_relative": True, "missing_as_zero": True}


# ---- the arithmetic (pure) ---------------------------------------------------------------------------------------------
def _r(x, nd=6):
    return None if x is None else round(x, nd)


def index_rows(rows):
    """rows (as the feeder returns them) -> ({symbol: {day: (count, retro)}}, {symbol: {day}}) with suspect-outage rows kept apart (excluded from the
    arithmetic and reported). If a (symbol, day) appears twice the LAST row wins (the feeder already sends the latest version)."""
    ok, suspect = {}, {}
    for r in rows:
        if r.get("suspect_outage"):
            suspect.setdefault(r["symbol"], set()).add(r["day"])
            ok.get(r["symbol"], {}).pop(r["day"], None)
        else:
            ok.setdefault(r["symbol"], {})[r["day"]] = (r["count"], bool(r.get("retro")))
            suspect.get(r["symbol"], set()).discard(r["day"])
    return ok, suspect


def _span(ok, s, as_of):
    """(first, last) usable day of symbol `s` among the days <= as_of, or None. Rows after as_of are never read: at as_of the feeder holds none."""
    days = [d for d in ok.get(s, {}) if d <= as_of]
    return (min(days), max(days)) if days else None


def _cell(ok, suspect, s, d, zero, span=None):
    """The usable (count, retro) of symbol `s` on day `d`, or None when unknown. With `zero` (profile missing_as_zero) a day with no row counts as 0
    ONLY inside the span the vendor reported for that symbol up to as_of (first to last usable row, `span`): the vendor omits quiet days (never sends a 0 row),
    but a day before its first row or after its last is unknown, not zero (so a quiet as_of day is unknown, however many rows follow in a retro check).
    A suspect-outage day is never a zero."""
    rows = ok.get(s, {})
    if d in rows:
        return rows[d]
    if zero and span is not None and d not in suspect.get(s, ()) and span[0] < d < span[1]:
        return (0, False)
    return None


def sector_symbols(etf, names, symbol_set):
    if symbol_set == "etf":
        return [etf]
    if symbol_set == "names":
        return list(names)
    return [etf, *names]


def _median(v):
    return statistics.median(v)


def _mad(v, med):
    return statistics.median([abs(x - med) for x in v])


def sector_intensity(ok, suspect, symbols, sessions, as_of, p):
    """One sector at one as_of. `sessions`: the radar's benchmark session days, ascending. `p`: the validated block (baseline_sessions, min_baseline,
    min_baseline_days). Only days <= as_of are read; the baseline is the previous `baseline_sessions` sessions, as_of excluded.
    n_today is summed over R = the symbols with a usable (non-suspect) row on as_of; a baseline day counts only if every symbol of R has a usable row that day
    (so numerator and baseline cover the same symbols); otherwise the day is MISSING."""
    base = {"set_size": len(symbols), "symbols_used": 0, "missing_symbols": [], "n_today": None, "median": None, "mad": None, "baseline_days_available": 0,
            "baseline_sessions": p["baseline_sessions"], "ratio": None, "ratio_reason": None, "z": None, "z_reason": None, "relative": None,
            "relative_reason": None, "retro_used": False, "suspect_excluded": 0}
    if not symbols:
        return {**base, "ratio_reason": "no_symbols", "z_reason": "no_symbols"}
    if as_of not in sessions:
        return {**base, "ratio_reason": "no_session", "z_reason": "no_session"}
    i = sessions.index(as_of)
    prev = sessions[max(0, i - p["baseline_sessions"]):i]
    window = [*prev, as_of]
    suspect_n = sum(1 for s in symbols for d in window if d in suspect.get(s, ()))
    zero = bool(p.get("missing_as_zero"))
    spans = {s: _span(ok, s, as_of) for s in symbols} if zero else {}
    R = [s for s in symbols if _cell(ok, suspect, s, as_of, zero, spans.get(s)) is not None]
    base.update(suspect_excluded=suspect_n, symbols_used=len(R), missing_symbols=[s for s in symbols if s not in R])
    if not R:
        return {**base, "ratio_reason": "no_data_today", "z_reason": "no_data_today"}
    today = [_cell(ok, suspect, s, as_of, zero, spans.get(s)) for s in R]
    n_today = sum(c for c, _ in today)
    retro = any(rt for _, rt in today)
    vals = []
    for d in prev:
        cells = [_cell(ok, suspect, s, d, zero, spans.get(s)) for s in R]
        if all(c is not None for c in cells):
            vals.append(sum(c for c, _ in cells))
            retro = retro or any(rt for _, rt in cells)
    base.update(n_today=n_today, baseline_days_available=len(vals), retro_used=retro)
    if not vals:
        return {**base, "ratio_reason": "insufficient", "z_reason": "insufficient"}
    med = _median(vals)
    mad = _mad(vals, med)
    base.update(median=_r(med), mad=_r(mad))
    if med < p["min_baseline"] or len(vals) < p["min_baseline_days"] or med <= 0:
        return {**base, "ratio_reason": "insufficient", "z_reason": "insufficient"}
    base.update(ratio=_r(n_today / med))
    if mad == 0:
        base.update(z_reason="zero_mad")
    else:
        base.update(z=_r((n_today - med) / (MAD_SCALE * mad)))
    return base


def compute_intensity(ok, suspect, sectors, sector_map, sessions, as_of, p, symbol_set):
    """{sector: result} for one symbol set at one as_of, with the sector-relative ratio added when the block asks for it."""
    out = {etf: sector_intensity(ok, suspect, sector_symbols(etf, sector_map.get(etf, []), symbol_set), sessions, as_of, p) for etf in sectors}
    if p["compute_relative"]:
        ratios = [r["ratio"] for r in out.values() if r["ratio"] is not None]
        if len(ratios) >= MIN_SECTORS_FOR_RELATIVE:
            m = _median(ratios)
            for r in out.values():
                if r["ratio"] is None:
                    r["relative_reason"] = "no_ratio"
                elif m <= 0:
                    r["relative_reason"] = "zero_median"
                else:
                    r["relative"] = _r(r["ratio"] / m)
        else:
            for r in out.values():
                r["relative_reason"] = "few_sectors"
    else:
        for r in out.values():
            r["relative_reason"] = "not_requested"
    return out


# ---- the NewsFeeder counts client --------------------------------------------------------------------------------------
def read_token(path):
    try:
        text = path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        raise NewsAuthError("cannot read the newsfeeder token file (the person creates it with NewsFeeder's own CLI)") from None
    if not text or len(text.split()) != 1:
        raise NewsAuthError("the newsfeeder token file must hold exactly one token")
    return text


def _validate_row(r, wanted, start, end):
    if not isinstance(r, dict):
        raise NewsBadResponse("NewsFeeder returned an unreadable counts row")
    sym, day, cnt = r.get("symbol"), r.get("day"), r.get("count")
    if not isinstance(sym, str) or not study.SYMBOL_RE.match(sym) or sym not in wanted:
        raise NewsBadResponse("NewsFeeder returned a counts row for a symbol that was not requested or is malformed")
    if not isinstance(day, str) or not study.DATE_RE.match(day):
        raise NewsBadResponse(f"NewsFeeder returned a bad day for {sym}")
    if day < start or day > end:
        raise NewsBadResponse(f"NewsFeeder returned a day outside the requested range for {sym}")
    if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
        raise NewsBadResponse(f"NewsFeeder returned a bad count for {sym} on {day}")
    for flag in ("retro", "suspect_outage"):
        if not isinstance(r.get(flag), bool):
            raise NewsBadResponse(f"NewsFeeder returned a row without the boolean flag {flag} ({sym} {day})")
    return {"symbol": sym, "day": day, "count": cnt, "retro": r["retro"], "suspect_outage": r["suspect_outage"],
            "ingest_time": r.get("ingest_time") if isinstance(r.get("ingest_time"), str) else None}


class CountsClient:
    def __init__(self, url, token):
        u = urlsplit(url)
        if u.scheme != "http" or u.hostname not in study.LOOPBACK or not u.port:
            raise NewsCountsError("the NewsFeeder URL must be http://127.0.0.1:PORT (loopback only)")
        self.host, self.port, self.token = u.hostname, u.port, token

    def _get(self, query):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.request("GET", f"/v1/counts?{urlencode(query)}", headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
            r = conn.getresponse()
            raw = r.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise NewsBadResponse("NewsFeeder counts answer is larger than the allowed size")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            return r.status, body if isinstance(body, dict) else {}
        except (OSError, http.client.HTTPException):
            raise NewsUnreachable(f"NewsFeeder is unreachable at {self.host}:{self.port}") from None
        finally:
            conn.close()

    def counts(self, symbols, start, end, as_of=None):
        """Rows for the symbols over [start, end] (inclusive days), in as many requests as the feeder's caps need (100 symbols, 400 days). `as_of` (ISO UTC)
        asks the feeder for the versions known at that time. Returns (rows, notes)."""
        from datetime import date, timedelta
        spelled = {}                                    # the feeder stores BRK.B as BRK-B: ask in its form, give rows back under the caller's spelling
        for x in symbols:
            spelled.setdefault(x.replace(".", "-"), x)
        symbols = list(spelled)
        if not symbols:
            return [], []
        s0, e0 = date.fromisoformat(start), date.fromisoformat(end)
        if s0 > e0:
            raise NewsCountsError("counts range: start is after end")
        rows, notes, seen = [], [], set()
        lo = s0
        while lo <= e0:
            hi = min(e0, lo + timedelta(days=MAX_RANGE_DAYS - 1))
            for k in range(0, len(symbols), MAX_SYMBOLS):
                chunk = symbols[k:k + MAX_SYMBOLS]
                q = {"symbols": ",".join(chunk), "from": lo.isoformat(), "to": hi.isoformat()}
                if as_of:
                    q["as_of"] = as_of
                status, body = self._get(q)
                if status in (401, 403):
                    raise NewsAuthError(f"NewsFeeder refused the token (HTTP {status})")
                if status == 404:
                    raise NewsBadResponse("NewsFeeder has no /v1/counts route (is it the version with news counts?)")
                if status in (400, 422):
                    raise NewsBadResponse(f"NewsFeeder refused the counts request (HTTP {status})")
                if status != 200:
                    raise NewsBadResponse(f"NewsFeeder answered HTTP {status} for counts")
                got = body.get("counts")
                if not isinstance(got, list):
                    raise NewsBadResponse("NewsFeeder returned an unreadable counts answer")
                if isinstance(body.get("note"), str) and body["note"] not in notes:
                    notes.append(body["note"][:300])
                for r in got:
                    v = _validate_row(r, set(chunk), lo.isoformat(), hi.isoformat())
                    v["symbol"] = spelled[v["symbol"]]
                    key = (v["symbol"], v["day"])
                    if key in seen:
                        raise NewsBadResponse(f"NewsFeeder returned two rows for {v['symbol']} on {v['day']}")
                    seen.add(key)
                    rows.append(v)
                if len(rows) > MAX_ROWS:
                    raise NewsBadResponse("NewsFeeder returned more counts rows than the allowed cap")
            lo = hi + timedelta(days=1)
        rows.sort(key=lambda r: (r["symbol"], r["day"]))
        return rows, notes
