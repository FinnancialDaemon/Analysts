"""The thesis format and its lifecycle: pure functions, no storage, no network.

A thesis is a falsifiable, dated claim about one US stock or ETF against a benchmark, with the evidence that was known
when it was written, plus a PLAN: machine-readable entry, exit, stop, target and time limits (price LEVELS are allowed there)
that the Registrar can simulate. The person places real orders by hand, so no field may carry a broker, account, order id,
routing or quantity to send (refused by name, anywhere in the document). The checks here are the ones code can do (look-ahead,
numeric success rule, plan shape and direction, small sample, flags); what code cannot judge (is the claim sensible?) is
Counsel's veto and the person's decision.
"""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from analysts.errors import ThesisError

NY_TZ = ZoneInfo("America/New_York")

SUBJECT_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ORDER_KEYS = frozenset({"quantity", "qty", "shares", "order", "orders", "order_id", "orderid", "order_type", "size", "sizing", "notional",
                        "leverage", "account", "broker", "side", "routing", "route", "venue", "time_in_force"})
FIELDS = frozenset({"subject", "instrument", "direction", "claim", "horizon_sessions", "benchmark", "success",
                    "invalidation", "as_of", "evidence", "risks", "confidence", "rationale", "data_quality",
                    "sample", "memory_claims", "trigger", "lens", "plan", "origin", "edge_assessment", "interpretation", "assumptions",
                    "recommendation", "earnings"})
REQUIRED = ("subject", "instrument", "direction", "claim", "horizon_sessions", "benchmark", "success", "invalidation",
            "as_of", "evidence", "risks", "confidence", "rationale", "plan", "origin")
PLAN_FIELDS = frozenset({"entry", "exit", "stop", "target", "entry_window_sessions", "max_holding_days"})
PLAN_REQUIRED = ("entry", "stop", "target", "entry_window_sessions", "max_holding_days")
PLAN_OPTIONAL_FOR_RELATIVE = ("stop", "target")     # optional only when success.metric is excess_return
LEVEL_TYPES = ("price_above", "price_below", "close_above", "close_below")      # price = touched intraday, close = daily close
PCT_TYPES = ("pct_move_up", "pct_move_down")
DOWN_TYPES = ("price_below", "close_below", "pct_move_down")
UP_TYPES = ("price_above", "close_above", "pct_move_up")
PCT_FROM = ("entry", "last_close")
MAX_CONDITIONS = 3
MAX_HOLDING_DAYS = 90
INSTRUMENTS = ("stock", "etf")
DIRECTIONS = ("long", "short")
CONFIDENCE = ("low", "medium", "high")
ORIGINS = ("analyst", "user", "earnings_filter")     # earnings_filter: a filter pick the person sent for review; code sets it (picks.py)
# the origins of an idea the person sent: both need what a user idea needs
PERSON_ORIGINS = {"user": "a user idea", "earnings_filter": "a filter pick"}
EDGE = ("supported", "weak", "no_edge")
SOURCES = ("datafeeder", "newsfeeder", "eventhub")
METRICS = ("excess_return", "return")
UNIVERSES = ("point_in_time", "current_constituents", "not_applicable")
FLAGS = ("delayed", "unofficial", "time_estimated", "revised_possible", "small_sample", "stale", "survivorship_risk", "llm_memory", "no_min_sample")
MAX_HORIZON = 60
MAX_ASSUMPTIONS = 10
RECOMMENDATIONS = ("enter", "wait", "avoid")     # enter: entry expected within the window; wait: only after wait_for; avoid: advise against
RECOMMENDATION_FIELDS = frozenset({"action", "reason", "wait_for"})
EARNINGS_FIELDS = ("next_report_date", "inside_window", "source")
EARNINGS_SOURCES = ("datafeeder", "unknown")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z", re.ASCII)

STATES = ("draft", "submitted_to_counsel", "disputed", "revising", "shelved", "withdrawn", "approved_by_counsel",
          "presented_to_user", "user_accepted", "user_declined", "expired")
VERDICTS = ("approve", "require_changes", "reject")
DECISIONS = ("user_accepted", "user_declined")
RECHECK_OUTCOMES = ("still_valid", "no_longer_valid")

# (from, to) -> the one role allowed to make the move. `None` as from-state = creation.
# Counsel's verdict is a veto: no row lets the Analyst reach approved_by_counsel, and disputed only leads to a revision (a new
# version Counsel must judge again), a withdrawal or the shelf. The person executes by hand: nothing here orders anything.
TRANSITIONS = {
    (None, "draft"): "analyst",
    ("draft", "draft"): "analyst",                       # a new version
    ("draft", "submitted_to_counsel"): "analyst",
    ("submitted_to_counsel", "approved_by_counsel"): "counsel",
    ("submitted_to_counsel", "disputed"): "counsel",
    ("disputed", "revising"): "analyst",                 # only while rounds < max_counsel_rounds
    ("revising", "revising"): "analyst",
    ("revising", "submitted_to_counsel"): "analyst",
    ("draft", "withdrawn"): "analyst",
    ("revising", "withdrawn"): "analyst",
    ("disputed", "withdrawn"): "analyst",
    ("approved_by_counsel", "withdrawn"): "analyst",
    ("disputed", "shelved"): "analyst",
    ("approved_by_counsel", "presented_to_user"): "operator",
    ("presented_to_user", "user_accepted"): "operator",   # records what the person said; the person places the order by hand
    ("presented_to_user", "user_declined"): "operator",
    ("approved_by_counsel", "expired"): "operator",
    ("presented_to_user", "expired"): "operator",
}


def parse_time(value, name="time"):
    if not isinstance(value, str):
        raise ThesisError([f"{name} must be an ISO 8601 time with a zone"])
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ThesisError([f"{name} must be an ISO 8601 time with a zone"]) from None
    if when.tzinfo is None:
        raise ThesisError([f"{name} needs a time zone (use Z or +00:00)"])
    return when.astimezone(timezone.utc)


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _text(problems, value, name, cap, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        problems.append(f"{name} must be non-empty text")
        return None
    if len(value) > cap:
        problems.append(f"{name} is longer than {cap} characters")
        return None
    if CONTROL_RE.search(value):
        problems.append(f"{name} contains control characters")
        return None
    return value


def _order_keys(node, where=""):
    """Every (path, key) in the document whose name is an order, account, broker or quantity field."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and k.lower() in ORDER_KEYS:
                found.append((where, k))
            found += _order_keys(v, f"{where}{k}.")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found += _order_keys(v, f"{where}[{i}].")
    return found


def _number(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) and v == v and v not in (float("inf"), float("-inf"))


def _condition(problems, c, name, *, entry=False):
    if not isinstance(c, dict):
        problems.append(f"{name} must be an object {{type, level}} or {{type, pct, from}}")
        return None
    kind = c.get("type")
    if kind in LEVEL_TYPES:
        allowed = {"type", "level"}
        if not _number(c.get("level")) or not c["level"] > 0:
            problems.append(f"{name}.level must be a price above 0")
    elif kind in PCT_TYPES:
        allowed = {"type", "pct", "from"}
        if not _number(c.get("pct")) or not c["pct"] > 0:
            problems.append(f"{name}.pct must be a number above 0")
        if c.get("from") not in PCT_FROM:
            problems.append(f"{name}.from must be one of {', '.join(PCT_FROM)}")
        elif entry and c["from"] == "entry":
            problems.append(f"{name}.from cannot be entry inside an entry condition (use last_close)")
    else:
        problems.append(f"{name}.type must be one of {', '.join(LEVEL_TYPES + PCT_TYPES)}")
        return None
    extra = set(c) - allowed
    if extra:
        problems.append(f"{name}: fields not allowed for {kind}: {sorted(extra)}")
    return c


def _plan(problems, plan, direction, metric=None):
    if not isinstance(plan, dict):
        problems.append("plan must be an object {entry, stop, target, entry_window_sessions, max_holding_days, exit?}")
        return None
    for key in sorted(set(plan) - PLAN_FIELDS - ORDER_KEYS):
        problems.append(f"plan.{key}: unknown field")
    for key in PLAN_REQUIRED:
        if key in PLAN_OPTIONAL_FOR_RELATIVE and metric == "excess_return":
            continue
        if key not in plan:
            problems.append(f"plan.{key} is required")
    out = {}
    for key, cap in (("entry", MAX_CONDITIONS), ("exit", MAX_CONDITIONS)):
        if key not in plan:
            if key == "exit":
                out["exit"] = []
            continue
        conds = plan[key]
        low = 1 if key == "entry" else 0
        if not isinstance(conds, list) or not low <= len(conds) <= cap:
            problems.append(f"plan.{key} must be a list of {low} to {cap} conditions" + (" (all must hold)" if key == "entry" else " (any one triggers)"))
        else:
            out[key] = [_condition(problems, c, f"plan.{key}[{i}]", entry=key == "entry") for i, c in enumerate(conds)]
    for key, ok_types, side in (("stop", DOWN_TYPES if direction == "long" else UP_TYPES, "below" if direction == "long" else "above"),
                                ("target", UP_TYPES if direction == "long" else DOWN_TYPES, "above" if direction == "long" else "below")):
        if key in plan:
            c = _condition(problems, plan[key], f"plan.{key}")
            if c is not None and c.get("type") not in ok_types and direction in DIRECTIONS:
                problems.append(f"plan.{key} of a {direction} must be a condition {side} the price ({', '.join(ok_types)})")
            out[key] = c
    stop, target = out.get("stop"), out.get("target")
    if (isinstance(stop, dict) and isinstance(target, dict) and "level" in stop and "level" in target
            and _number(stop["level"]) and _number(target["level"])):
        wrong = stop["level"] >= target["level"] if direction == "long" else stop["level"] <= target["level"]
        if wrong:
            problems.append(f"plan.target level must be on the profit side of plan.stop level for a {direction}")
    for key, cap in (("entry_window_sessions", 20), ("max_holding_days", MAX_HOLDING_DAYS)):
        if key in plan:
            v = plan[key]
            if not _is_int(v) or not 1 <= v <= cap:
                problems.append(f"plan.{key} must be a whole number from 1 to {cap}")
            out[key] = v
    return out


def _recommendation(problems, r):
    """The Analyst's call on the plan: enter, wait (for a named condition) or avoid. Optional; absent in older theses."""
    if not isinstance(r, dict):
        problems.append("recommendation must be an object {action, reason, wait_for?}")
        return None
    extra = set(r) - RECOMMENDATION_FIELDS
    if extra:
        problems.append(f"recommendation: unknown fields {sorted(extra)}")
    action = r.get("action")
    if action not in RECOMMENDATIONS:
        problems.append(f"recommendation.action must be one of {', '.join(RECOMMENDATIONS)}")
    out = {"action": action, "reason": _text(problems, r.get("reason"), "recommendation.reason", 300)}
    if action == "wait":
        if "wait_for" not in r:
            problems.append("recommendation.wait_for is required when action is wait: name the condition that must happen first")
        else:
            out["wait_for"] = _text(problems, r["wait_for"], "recommendation.wait_for", 300)
    elif "wait_for" in r and action in RECOMMENDATIONS:
        problems.append(f"recommendation.wait_for is only allowed when action is wait (not {action})")
    return out


def _easter(year: int) -> date:
    """Easter Sunday (Anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, p = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, p + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date, *, skip_saturday: bool = False) -> date | None:
    if d.weekday() == 5:
        return None if skip_saturday else d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


_HOLIDAY_CACHE: dict[int, frozenset[date]] = {}


def us_market_holidays(year: int) -> frozenset[date]:
    """US equity market (NYSE/Nasdaq) regular holidays for `year`."""
    cached = _HOLIDAY_CACHE.get(year)
    if cached is not None:
        return cached
    days = {
        _nth_weekday(year, 1, 0, 3),            # Martin Luther King Jr. Day (3rd Mon Jan)
        _nth_weekday(year, 2, 0, 3),            # Washington's Birthday (3rd Mon Feb)
        _easter(year) - timedelta(days=2),      # Good Friday
        _last_weekday(year, 5, 0),              # Memorial Day (last Mon May)
        _nth_weekday(year, 9, 0, 1),            # Labor Day (1st Mon Sep)
        _nth_weekday(year, 11, 3, 4),           # Thanksgiving Day (4th Thu Nov)
    }
    # NYSE Rule 7.2: Saturday New Year's Day is not observed on the prior year's Dec 31
    nyd = _observed(date(year, 1, 1), skip_saturday=True)
    if nyd is not None:
        days.add(nyd)
    if year >= 2022:
        jt = _observed(date(year, 6, 19))       # Juneteenth National Independence Day
        if jt is not None:
            days.add(jt)
    for month, day in ((7, 4), (12, 25)):       # Independence Day, Christmas Day
        obs = _observed(date(year, month, day))
        if obs is not None:
            days.add(obs)
    res = frozenset(days)
    _HOLIDAY_CACHE[year] = res
    return res


def is_trading_day(d: date) -> bool:
    """True when `d` is a Monday-Friday US market trading session (not a weekend or NYSE/Nasdaq holiday)."""
    return d.weekday() < 5 and d not in us_market_holidays(d.year)


def ny_date(when: datetime | date | str) -> date:
    """Calendar date in America/New_York for a datetime or ISO timestamp (a date or YYYY-MM-DD string stays that calendar date)."""
    if isinstance(when, datetime):
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(NY_TZ).date()
    if isinstance(when, date):
        return when
    s = str(when).strip()
    if DATE_RE.match(s):
        return date.fromisoformat(s)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(NY_TZ).date()


def add_weekdays(day, n):
    """Advance `n` US trading sessions after `day` (Monday-Friday, skipping NYSE/Nasdaq holidays)."""
    d = ny_date(day)
    while n > 0:
        d += timedelta(days=1)
        if is_trading_day(d):
            n -= 1
    return d


def weekdays_between(first, last) -> int:
    """US trading sessions strictly after `first` up to and including `last` (0 when first >= last)."""
    d, end = ny_date(first), ny_date(last)
    n = 0
    while d < end:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n


def earnings_inside_window(as_of, report_date, entry_window_sessions, max_holding_days):
    """Does the report fall inside the plan's possible life? None when a needed field is missing or unreadable.

    Conservative (the widest reading): the plan may live from the New York as_of date to the last possible entry (as_of +
    entry_window_sessions trading sessions, US market holidays skipped) plus max_holding_days CALENDAR days (the Registrar counts
    the holding days from the entry bar). A report on or before that last day is inside; a report before the as_of date was
    already refused. No threshold: pure date arithmetic."""
    if not (_is_int(entry_window_sessions) and _is_int(max_holding_days)) or not isinstance(report_date, str) or not DATE_RE.match(report_date):
        return None
    try:
        day = datetime.strptime(report_date, "%Y-%m-%d").date()
        base = ny_date(as_of)
    except (ValueError, TypeError):
        return None
    return day <= add_weekdays(base, entry_window_sessions) + timedelta(days=max_holding_days)


def _earnings(problems, e):
    """The next earnings report as the levels tool gave it at as_of. Optional; absent in older theses."""
    if not isinstance(e, dict):
        problems.append("earnings must be an object {next_report_date, inside_window, source}")
        return None
    extra = set(e) - set(EARNINGS_FIELDS)
    if extra:
        problems.append(f"earnings: unknown fields {sorted(extra)}")
    for key in EARNINGS_FIELDS:
        if key not in e:
            problems.append(f"earnings.{key} is required (null when unknown, except source)")
    date = e.get("next_report_date")
    if date is not None:
        ok = isinstance(date, str) and DATE_RE.match(date)
        if ok:
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                ok = False
        if not ok:
            problems.append("earnings.next_report_date must be a date YYYY-MM-DD or null")
    inside = e.get("inside_window")
    if inside not in (True, False, None) or (inside is not None and not isinstance(inside, bool)):
        problems.append("earnings.inside_window must be true, false or null")
    elif date is None and inside is not None:
        problems.append("earnings.inside_window must be null when next_report_date is null")
    if e.get("source") not in EARNINGS_SOURCES:
        problems.append(f"earnings.source must be one of {', '.join(EARNINGS_SOURCES)}")
    return {key: e.get(key) for key in EARNINGS_FIELDS}


def validate(content, *, now: datetime, min_sample_n=None) -> dict:
    """Return the normalised thesis (computed flags added) or raise ThesisError listing every problem."""
    if not isinstance(content, dict):
        raise ThesisError(["a thesis must be a JSON object"])
    if content and not set(content) & FIELDS:
        raise ThesisError(["the input is not a thesis: none of its keys is a thesis field (key names are not echoed)"])
    problems = []
    for where, key in _order_keys(content):
        problems.append(f"{where}{key}: an order is not a thesis field (no quantity, account, broker, order id or routing; the person places orders by hand)")
    for key in sorted(set(content) - FIELDS):
        if key not in ORDER_KEYS:
            problems.append(f"{key}: unknown field")
    for key in REQUIRED:
        if key not in content:
            problems.append(f"{key} is required")
    if problems and any("is required" in p for p in problems):
        raise ThesisError(problems)

    out = {}
    subject = content["subject"]
    if not isinstance(subject, str) or not SUBJECT_RE.match(subject):
        problems.append("subject must be one upper-case stock or ETF ticker (letters, digits, . or -, up to 10); futures are evidence, not a subject")
    out["subject"] = subject
    for key, allowed in (("instrument", INSTRUMENTS), ("direction", DIRECTIONS), ("confidence", CONFIDENCE)):
        if content[key] not in allowed:
            problems.append(f"{key} must be one of {', '.join(allowed)}")
        out[key] = content[key]
    out["claim"] = _text(problems, content["claim"], "claim", 300)
    out["invalidation"] = _text(problems, content["invalidation"], "invalidation", 300)
    out["rationale"] = _text(problems, content["rationale"], "rationale", 2000)
    bench = content["benchmark"]
    if not isinstance(bench, str) or not SUBJECT_RE.match(bench):
        problems.append("benchmark must be one ticker such as SPY or a sector ETF")
    out["benchmark"] = bench

    horizon = content["horizon_sessions"]
    if not _is_int(horizon) or not 1 <= horizon <= MAX_HORIZON:
        problems.append(f"horizon_sessions must be a whole number from 1 to {MAX_HORIZON}")
    out["horizon_sessions"] = horizon

    success = content["success"]
    if not isinstance(success, dict):
        problems.append("success must be an object {metric, threshold_pct, window_sessions}: a number, not words")
    else:
        extra = set(success) - {"metric", "threshold_pct", "window_sessions"}
        if extra:
            problems.append(f"success: unknown fields {sorted(extra)}")
        if success.get("metric") not in METRICS:
            problems.append(f"success.metric must be one of {', '.join(METRICS)}")
        t = success.get("threshold_pct")
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not t > 0:
            problems.append("success.threshold_pct must be a number above 0")
        w = success.get("window_sessions")
        if not _is_int(w) or w < 1:
            problems.append("success.window_sessions must be a whole number of sessions")
        elif _is_int(horizon) and w > horizon:
            problems.append("success.window_sessions cannot exceed horizon_sessions")
    out["success"] = success
    metric = success.get("metric") if isinstance(success, dict) else None
    out["plan"] = _plan(problems, content["plan"], content["direction"], metric)

    as_of = None
    try:
        as_of = parse_time(content["as_of"], "as_of")
        if as_of > now:
            problems.append("as_of is in the future")
        out["as_of"] = iso(as_of)
    except ThesisError as e:
        problems += e.problems

    flags = set()
    declared = content.get("data_quality", [])
    if not isinstance(declared, list) or any(f not in FLAGS for f in declared):
        problems.append(f"data_quality entries must be among: {', '.join(FLAGS)}")
    else:
        flags.update(declared)

    evidence = content["evidence"]
    ev_out = []
    if not isinstance(evidence, list) or not evidence:
        problems.append("evidence must be a non-empty list")
    else:
        for i, e in enumerate(evidence):
            tag = f"evidence[{i}]"
            if not isinstance(e, dict):
                problems.append(f"{tag} must be an object")
                continue
            extra = set(e) - {"source", "ref", "known_at", "what", "quote", "time_estimated"}
            if extra:
                problems.append(f"{tag}: unknown fields {sorted(extra)}")
            if e.get("source") not in SOURCES:
                problems.append(f"{tag}.source must be one of {', '.join(SOURCES)} (own memory is not evidence)")
            item = {"source": e.get("source")}
            item["ref"] = _text(problems, e.get("ref"), f"{tag}.ref", 200)
            item["what"] = _text(problems, e.get("what"), f"{tag}.what", 200)
            if "quote" in e:
                item["quote"] = _text(problems, e["quote"], f"{tag}.quote", 280)
            if e.get("time_estimated") is True:
                item["time_estimated"] = True
                flags.add("time_estimated")
            elif "time_estimated" in e and e["time_estimated"] is not False:
                problems.append(f"{tag}.time_estimated must be true or false")
            try:
                known = parse_time(e.get("known_at"), f"{tag}.known_at")
                item["known_at"] = iso(known)
                if as_of is not None and known > as_of:
                    problems.append(f"{tag}: look-ahead, known_at is after as_of")
            except ThesisError as err:
                problems += err.problems
            ev_out.append(item)
    out["evidence"] = ev_out

    risks = content["risks"]
    if not isinstance(risks, list) or not risks:
        problems.append("risks must be a non-empty list (what could make this wrong)")
        out["risks"] = []
    else:
        out["risks"] = [_text(problems, r, f"risks[{i}]", 300) for i, r in enumerate(risks)]

    if "memory_claims" in content:
        mc = content["memory_claims"]
        if not isinstance(mc, list):
            problems.append("memory_claims must be a list of short texts")
        else:
            out["memory_claims"] = [_text(problems, m, f"memory_claims[{i}]", 200) for i, m in enumerate(mc)]
            if mc:
                flags.add("llm_memory")

    if "interpretation" in content:
        out["interpretation"] = _text(problems, content["interpretation"], "interpretation", 500)
    if "assumptions" in content:
        a = content["assumptions"]
        if not isinstance(a, list) or not a or len(a) > MAX_ASSUMPTIONS:
            problems.append(f"assumptions must be a list of 1 to {MAX_ASSUMPTIONS} short texts")
        else:
            out["assumptions"] = [_text(problems, x, f"assumptions[{i}]", 300) for i, x in enumerate(a)]

    if "sample" in content:
        s = content["sample"]
        if not isinstance(s, dict) or set(s) - {"n", "description", "universe"}:
            problems.append("sample must be {n, description, universe}")
        else:
            if not _is_int(s.get("n")) or s["n"] < 0:
                problems.append("sample.n must be a whole number")
            desc = _text(problems, s.get("description"), "sample.description", 300)
            if s.get("universe") not in UNIVERSES:
                problems.append(f"sample.universe must be one of {', '.join(UNIVERSES)}")
            if min_sample_n is None:
                flags.add("no_min_sample")      # the person set no minimum sample size: none was applied (mechanism, not politics)
            elif _is_int(s.get("n")) and s["n"] < min_sample_n:
                flags.add("small_sample")
            if s.get("universe") == "current_constituents":
                flags.add("survivorship_risk")
            out["sample"] = {"n": s.get("n"), "description": desc, "universe": s.get("universe")}

    if content["origin"] not in ORIGINS:
        problems.append(f"origin must be one of {', '.join(ORIGINS)}")
    out["origin"] = content["origin"]
    if "edge_assessment" in content:
        if content["edge_assessment"] not in EDGE:
            problems.append(f"edge_assessment must be one of {', '.join(EDGE)}")
        out["edge_assessment"] = content["edge_assessment"]
    trig = content.get("trigger")
    if isinstance(trig, dict) and trig.get("kind") == "analysis_request":
        problems.append("trigger.kind analysis_request cannot start a thesis: an analysis request produces a saved report (analysts report save), not a thesis")
    what = PERSON_ORIGINS.get(content["origin"]) if isinstance(content["origin"], str) else None
    if what:
        if not (isinstance(trig, dict) and trig.get("kind") == "idea"):
            problems.append(f"{what} needs trigger {{kind: idea, ref: the hub event id}}")
        if "edge_assessment" not in content:
            problems.append(f"{what} needs edge_assessment (supported, weak or no_edge): analyse it neutrally; no edge is a valid answer")
        if "interpretation" not in content:
            problems.append(f"{what} needs interpretation: the idea restated as a testable claim, as you understood it")
        if "assumptions" not in content:
            problems.append(f"{what} needs assumptions: the list of readings and choices you made where the idea was ambiguous")
    if isinstance(trig, dict) and trig.get("kind") == "candidate":
        ref = trig.get("ref")
        if not (isinstance(ref, str) and re.match(r"^[1-9][0-9]{0,8}\Z", ref)):
            problems.append("trigger {kind: candidate} needs ref: the radar candidate id as text, like \"12\"")
    if content.get("edge_assessment") in ("weak", "no_edge") and content.get("confidence") == "high":
        problems.append("confidence cannot be high when the edge is assessed weak or absent")
    for key in ("trigger", "lens"):
        if key in content:
            v = content[key]
            allowed = {"trigger": {"kind", "ref"}, "lens": {"name", "version"}}[key]
            if not isinstance(v, dict) or set(v) - allowed or not v:
                problems.append(f"{key} must be an object with fields from {sorted(allowed)}")
            else:
                out[key] = {k: _text(problems, x, f"{key}.{k}", 100) for k, x in v.items()}

    if "recommendation" in content:
        out["recommendation"] = _recommendation(problems, content["recommendation"])
    if "earnings" in content:
        out["earnings"] = _earnings(problems, content["earnings"])
        nrd = (out["earnings"] or {}).get("next_report_date")
        as_of_ny = ny_date(as_of).isoformat() if as_of is not None else None
        # the NEXT report is on or after the New York as_of date (with one day of slack for a yesterday-dated as_of)
        if as_of is not None and isinstance(nrd, str) and DATE_RE.match(nrd) and nrd < min(as_of_ny, (as_of - timedelta(days=1)).date().isoformat()):
            problems.append(f"earnings.next_report_date is before as_of ({nrd} < {as_of_ny}): it must be the next report on or "
                            "after as_of (levels next_report_date), not the last one")
        claimed = (out["earnings"] or {}).get("inside_window")
        plan = out.get("plan") or {}
        if as_of is not None and isinstance(claimed, bool) and (out["earnings"] or {}).get("source") != "unknown":
            computed = earnings_inside_window(as_of, nrd, plan.get("entry_window_sessions"), plan.get("max_holding_days"))
            if computed is not None and computed != claimed:
                problems.append(f"earnings.inside_window is {str(claimed).lower()} but next_report_date {nrd} against as_of {as_of_ny}, "
                                f"entry_window_sessions {plan['entry_window_sessions']} (sessions) and max_holding_days {plan['max_holding_days']} (calendar "
                                f"days) gives {str(computed).lower()}: fix it or set it to null (it is computed, not judged)")

    if "small_sample" in flags and content.get("confidence") == "high":
        problems.append("confidence cannot be high with a small sample")
    out["data_quality"] = sorted(flags)
    if problems:
        raise ThesisError(problems)
    return out


def plan_status(as_of, last_recheck, now, ttl_hours):
    """Is the plan stale? It is fresh from `as_of` (the data it rests on) or from the Operator's last `still_valid` recheck,
    whichever is later. Without the person's `proposal_ttl_hours` there is no expiry (stale is False, never guessed)."""
    since = max(as_of, last_recheck) if last_recheck else as_of
    age = round((now - since).total_seconds() / 3600, 2)
    return {"stale": ttl_hours is not None and age > ttl_hours, "ttl_hours": ttl_hours, "age_hours": age, "fresh_since": iso(since)}


def content_hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def label_for_reader(content: dict) -> dict:
    """The thesis as other agents should read it: quotes are outside text (untrusted), the rationale is the model's own text."""
    out = json.loads(json.dumps(content))
    for e in out.get("evidence", []):
        if isinstance(e.get("quote"), str):
            e["quote"] = {"untrusted": True, "text": e["quote"]}
    if isinstance(out.get("rationale"), str):
        out["rationale"] = {"llm_authored": True, "text": out["rationale"]}
    return out
