"""The fit check (WR9, portfolios.md section 11): one result per rule, `pass | fail | not_applicable`, with its numbers. Code, no model, no verdict.

Money rules (cash, concentration, maximum position) test the RISK-SIZED position: floor(risk_budget / (entry - stop)) shares at the plan's entry price,
before any other cap, so a rule can fail (the sizer, which applies every cap, would always pass them). A thesis field the Hub does not carry gives
`not_applicable` with the reason; a portfolio rule the owner has not set means no output at all.
"""
import json
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal

from finn import hubthesis, portfolio
from finn.errors import FinnError


def now():
    return datetime.now(timezone.utc)


def _f(d):
    return format(d, "f")


def _age_minutes(ts):
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if t.tzinfo is None:
            return None
        return (now() - t).total_seconds() / 60
    except (AttributeError, ValueError):
        return None


def check(t, p, quote):
    per_share = t["entry"] - t["stop"]
    if per_share <= 0:
        raise FinnError("the plan's stop is not below its entry")
    shares = max(int((p["equity"] * p["max_risk_per_trade_bp"] / Decimal(10000) / per_share).to_integral_value(ROUND_FLOOR)), 0)
    value = shares * t["entry"]
    r = []

    def add(rule, ok, **numbers):
        r.append({"rule": rule, "result": "not_applicable" if ok is None else ("pass" if ok else "fail"), **numbers})

    add("horizon_class", None if t["horizon_class"] is None else t["horizon_class"] == p["horizon_class"], thesis=t["horizon_class"], portfolio=p["horizon_class"],
        **({"reason": "the Hub's thesis carries no horizon class"} if t["horizon_class"] is None else {}))
    add("horizon_length", t["horizon_sessions"] <= p["max_horizon_sessions"], actual=t["horizon_sessions"], maximum=p["max_horizon_sessions"])
    add("risk_reward", t["risk_reward"] >= p["min_risk_reward"], actual=_f(t["risk_reward"]), minimum=_f(p["min_risk_reward"]))
    add("cash", shares > 0 and value + p["fee_per_order"] <= p["cash"], risk_sized_shares=shares, cost_with_entry_fee=_f(value + p["fee_per_order"]), cash=_f(p["cash"]))
    cap = p["equity"] * p["max_position_pct_bp"] / Decimal(10000)
    ok = value <= cap
    extra = {}
    if "max_sector_pct_bp" in p:
        if t["sector"] is None:
            extra["sector"] = "not_applicable: the Hub's thesis carries no sector"
        else:
            ok = ok and value <= p["equity"] * p["max_sector_pct_bp"] / Decimal(10000)
    add("concentration", ok, position_value=_f(value), maximum_in_one_name=_f(cap), **extra)
    add("max_position", value <= p["max_position_value"], position_value=_f(value), maximum=_f(p["max_position_value"]))
    add("instrument", None if t["instrument"] is None else t["instrument"] in p["instruments"], thesis=t["instrument"], allowed=p["instruments"],
        **({"reason": "the Hub's thesis carries no instrument type"} if t["instrument"] is None else {}))
    age = _age_minutes(quote["ts"])
    if age is None or age > p["quote_stale_after_minutes"]:
        status = "stale"
    else:
        status = "in_zone" if t["zone_low"] <= quote["price"] <= t["zone_high"] else ("above_zone" if quote["price"] > t["zone_high"] else "below_zone")
    add("entry_status", status == "in_zone", status=status, last_price=_f(quote["price"]), quote_ts=quote["ts"], zone_low=_f(t["zone_low"]), zone_high=_f(t["zone_high"]),
        stale_after_minutes=p["quote_stale_after_minutes"])
    return r


def run(config, server, ref, name, out):
    p = portfolio.load(config, name, portfolio.FIT_NEEDS)
    t = hubthesis.read(server, ref)
    quote = hubthesis.last_quote(server, t["ticker"])
    gate, label = hubthesis.gate_state(server)
    out.write(json.dumps({"thesis_id": t["thesis_id"], "ticker": t["ticker"], "portfolio": name, "rules": check(t, p, quote), "gate_state": gate, "label": label},
                         sort_keys=True) + "\n")
    return 0
