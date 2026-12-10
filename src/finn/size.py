"""The sizer (WR9, portfolios.md section 11): code, no model, exact decimals; `floor` is the only rounding.

shares = floor(min(risk_budget / (entry - stop), max_position_value / entry, (cash - fee) / entry)), risk_budget = max_risk_per_trade_bp/10000 x equity.
The fee setting (proposed reading): `fee_per_order` is charged on entry and on exit; the entry fee is taken from the cash bound; profit_at_target and
loss_at_stop include both fees; money_at_risk is shares x (entry - stop) without fees. `pct_of_equity` is a division (28 significant digits).
"""
import json
from decimal import ROUND_FLOOR, Decimal

from finn import hubthesis, portfolio
from finn.errors import FinnError

TERMS = ("risk_budget", "max_position_value", "cash")


def _f(d):
    return format(d, "f")


def size(*, entry, stop, target, equity, risk_bp, max_position_value, cash, fee):
    per_share = entry - stop
    if per_share <= 0:
        raise FinnError("the plan's stop is not below its entry: nothing can be sized")
    bounds = {"risk_budget": equity * risk_bp / Decimal(10000) / per_share, "max_position_value": max_position_value / entry, "cash": (cash - fee) / entry}
    shares_by = {k: max(int(v.to_integral_value(ROUND_FLOOR)), 0) for k, v in bounds.items()}
    bound_by = next(k for k in TERMS if shares_by[k] == min(shares_by.values()))          # ties: the first term in TERMS
    shares = shares_by[bound_by]
    n = Decimal(shares)
    cost = n * entry
    return {"shares": shares, "bound_by": bound_by, "cost": _f(cost), "money_at_risk": _f(n * per_share), "loss_at_stop": _f(n * per_share + 2 * fee),
            "profit_at_target": _f(n * (target - entry) - 2 * fee), "pct_of_equity": _f(cost / equity * 100) if equity else None,
            "shares_by_term": shares_by}


def run(config, server, ref, name, out):
    p = portfolio.load(config, name, portfolio.SIZER_NEEDS)
    t = hubthesis.read(server, ref)
    gate, label = hubthesis.gate_state(server)
    res = size(entry=t["entry"], stop=t["stop"], target=t["target"], equity=p["equity"], risk_bp=p["max_risk_per_trade_bp"],
               max_position_value=p["max_position_value"], cash=p["cash"], fee=p["fee_per_order"])
    out.write(json.dumps({**res, "thesis_id": t["thesis_id"], "ticker": t["ticker"], "entry_price": _f(t["entry"]), "stop_price": _f(t["stop"]),
                          "target_price": _f(t["target"]), "gate_state": gate, "label": label, "portfolio": name}, sort_keys=True) + "\n")
    return 0
