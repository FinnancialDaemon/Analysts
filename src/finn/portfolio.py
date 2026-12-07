"""STAND-IN for W9's portfolio read (the Registrar has no portfolio tables yet): <FINN_HOME>/portfolios/NAME.json, written by the owner.

Every value is the OWNER's number (WR4, D2): no default, no inference. A key that is absent is "not set" and the command that needs it refuses and
names it (WR9). Closed key set; money and ratios are decimal strings (never JSON floats), basis points and counts are integers.
"""
import json
import re
from decimal import Decimal, InvalidOperation

from finn.errors import FinnError

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}\Z")
DEC_RE = re.compile(r"^\d{1,15}(\.\d{1,8})?\Z")
DECIMALS = {"min_risk_reward", "max_position_value", "fee_per_order", "equity", "cash"}
INTS = {"max_horizon_sessions", "max_risk_per_trade_bp", "max_position_pct_bp", "quote_stale_after_minutes", "max_sector_pct_bp"}
ENUMS = {"horizon_class": {"SWING", "LONG_TERM"}}
KEYS = DECIMALS | INTS | set(ENUMS) | {"instruments", "currency", "label", "note"}
SIZER_NEEDS = ("max_risk_per_trade_bp", "equity", "max_position_value", "cash", "fee_per_order")
FIT_NEEDS = SIZER_NEEDS + ("horizon_class", "max_horizon_sessions", "min_risk_reward", "max_position_pct_bp", "instruments", "quote_stale_after_minutes")


def load(config, name, needs):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise FinnError("a portfolio name is lowercase letters, digits, - or _, up to 20 characters")
    try:
        raw = json.loads((config.portfolios_dir / f"{name}.json").read_text())
    except (OSError, ValueError):
        raise FinnError(f"portfolio {name} is not defined: the owner's file is missing or unreadable (no number is invented)") from None
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise FinnError("the portfolio file has a key outside the closed key set")
    out = {}
    for k, v in raw.items():
        if k in DECIMALS:
            if not isinstance(v, str) or not DEC_RE.fullmatch(v):
                raise FinnError(f"{k} must be a decimal string (no floats)")
            out[k] = Decimal(v)
        elif k in INTS:
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise FinnError(f"{k} must be a whole number of 0 or more")
            out[k] = v
        elif k in ENUMS:
            if v not in ENUMS[k]:
                raise FinnError(f"{k} must be one of {sorted(ENUMS[k])}")
            out[k] = v
        elif k == "instruments":
            if not isinstance(v, list) or not v or not set(v) <= {"STOCK", "ETF"}:
                raise FinnError("instruments must be a non-empty subset of STOCK, ETF (FUTURES is data only, D12)")
            out[k] = list(v)
        elif k == "currency":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Z]{3}", v):
                raise FinnError("currency must be an ISO 4217 code")
            out[k] = v
    missing = [k for k in needs if k not in out]
    if missing:
        raise FinnError("rules not set by the owner, so there is no output: " + ", ".join(missing))
    return out
