"""Typed fields of a public thesis (RG3), validated by type; prose is never read here (WR10). A model-supplied derived value is not an input:
only the Hub's own `derived` block is used."""
import re
from decimal import Decimal

from finn.errors import FinnError
from finn.symbols import SYMBOL_RE

REF_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}\Z")
DEC = re.compile(r"^\d{1,15}(\.\d{1,12})?\Z")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")


def _dec(v, what):
    if not isinstance(v, str) or not DEC.fullmatch(v):
        raise FinnError(f"thesis field {what} is missing or malformed (a decimal string is required)")
    return Decimal(v)


def check_ref(ref):
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise FinnError("a thesis reference is 1 to 64 characters of letters, digits and . _ : -")
    return ref


def read(server, ref):
    status, body = server.get("registrar", f"/v1/theses/{check_ref(ref)}")
    if status != 200:
        raise FinnError(f"the thesis could not be read (HTTP {status})")
    if isinstance(body.get("thesis"), dict):
        body = body["thesis"]
    plan, derived = body.get("plan"), body.get("derived")
    if not isinstance(plan, dict) or not isinstance(derived, dict):
        raise FinnError("the thesis has no plan or derived block")
    ticker = plan.get("ticker", body.get("ticker"))
    if not isinstance(ticker, str) or not SYMBOL_RE.fullmatch(ticker):
        raise FinnError("thesis ticker is malformed")
    zone = plan.get("entry_zone")
    if not isinstance(zone, dict):
        raise FinnError("thesis field entry_zone is missing")
    sessions = derived.get("horizon_sessions")
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 1:
        raise FinnError("thesis derived.horizon_sessions is missing or malformed")
    t = {"thesis_id": check_ref(body.get("thesis_id", ref)), "ticker": ticker,
         "entry": _dec(plan.get("entry_price"), "entry_price"), "stop": _dec(plan.get("stop_price"), "stop_price"),
         "target": _dec(plan.get("target_price"), "target_price"), "zone_low": _dec(zone.get("low"), "entry_zone.low"),
         "zone_high": _dec(zone.get("high"), "entry_zone.high"), "risk_reward": _dec(derived.get("risk_reward"), "derived.risk_reward"),
         "horizon_sessions": sessions}
    for k in ("entry_valid_until", "time_stop_date"):
        v = plan.get(k)
        if not isinstance(v, str) or not DATE.fullmatch(v):
            raise FinnError(f"thesis field {k} is missing or malformed")
        t[k] = v
    for k, allowed in (("horizon_class", {"SWING", "LONG_TERM"}), ("instrument", {"STOCK", "ETF"})):
        v = body.get(k)
        t[k] = v if v in allowed else None            # absent or unknown: the rule says not_applicable, never a guess
    s = body.get("sector")
    t["sector"] = s if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9 &_\-]{1,40}", s) else None
    return t


def last_quote(server, ticker):
    status, body = server.get("datafeeder", f"/v1/quotes/{ticker}")
    q = body.get("quote") if status == 200 else None
    if isinstance(q, dict):
        price = _dec(q.get("price") if isinstance(q.get("price"), str) else (None if q.get("price") is None else str(q["price"])), "quote.price")
        ts = q.get("ts") if isinstance(q.get("ts"), str) else None
        return {"price": price, "ts": ts[:40] if ts else None, "quality": body.get("quality") if isinstance(body.get("quality"), str) and re.fullmatch(r"[a-z/]{1,12}", body["quality"]) else None}
    b_status, b_body = server.get("datafeeder", f"/v1/bars/{ticker}", query={"limit": 1})
    bars = b_body.get("bars") if b_status == 200 else None
    if isinstance(bars, list) and bars and isinstance(bars[-1], dict) and bars[-1].get("close") is not None:
        bar = bars[-1]
        raw_c = bar["close"]
        price = _dec(raw_c if isinstance(raw_c, str) else str(raw_c), "bar.close")
        ts = bar.get("ts") or bar.get("date")
        ts_s = ts[:40] if isinstance(ts, str) else None
        if ts_s and DATE.fullmatch(ts_s):
            ts_s = f"{ts_s}T21:00:00Z"
        return {"price": price, "ts": ts_s, "quality": "eod"}
    raise FinnError("no stored quote for this symbol (the entry status needs one)")


def gate_state(server):
    """('open'|the Hub's closed state word|'unset', label). The label is PAPER unless the Hub says exactly `open` (WR11): unreachable or odd = unset."""
    try:
        status, body = server.get("registrar", "/v1/gate")
    except FinnError:
        return "unset", "PAPER"
    s = body.get("state") if status == 200 else None
    if not isinstance(s, str) or not re.fullmatch(r"[a-z]+(: [a-z ]{1,30})?", s):
        return "unset", "PAPER"
    return s, (None if s == "open" else "PAPER")
