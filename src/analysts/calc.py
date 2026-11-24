"""`analysts calc`: pure arithmetic for the agents, so the model computes nothing itself ("every number comes from a tool").

Read-only and standard library only: no network, no database, no settings, no money, no eval; numbers in, JSON out. It carries NO judgment (no
threshold, no minimum reward-to-risk, no score floor): those are the person's, written in the Lens, and the caller compares the result with them.

  reward-risk     ONE definition, shared with the card and the Operator's brief and plan. mid = (entry_low + entry_high) / 2 (a single entry level goes in both);
                  long (default): reward = target - mid, risk = mid - stop, errors for stop >= entry_low or target <= entry_high;
                  short (--direction short): reward = mid - target, risk = stop - mid, errors for stop <= entry_high or target >= entry_low.
                  reward_pct = reward / mid * 100, risk_pct = risk / mid * 100, reward_risk = reward / risk; reward and risk are also given in price units.
                  Errors too: a level that is not a finite number above 0, entry_low > entry_high.
  Every output is finite (an overflow is the error, never Infinity or NaN) and -0.0 is shown as 0.0. A result that CANNOT be computed is `{"error": ...}`, exit 1;
  a malformed command line is argparse's error (exit 2, stderr) and a wake-profile refusal is exit 1 on stderr.
  pct-change      (b - a) / |a| * 100; error when a is 0.
  expected-value  p * reward_pct - (1 - p) * risk_pct, p in [0, 1], both percentages >= 0 (not both 0); also break_even_p = risk / (reward + risk).
  score-total     components of 0, 1 or 2 (or N/A: the string "N/A"/"NA" in any case, or null) rescaled to 0-100 over the applicable ones:
                  total = points / (2 * applicable) * 100. No applicable component: error (there is no total, never 0).
  atr-multiple    move_pct / atr_pct (signed; abs as well); atr_pct must be above 0.
"""
import json
import math

from analysts.errors import AnalystsError

MAX_COMPONENTS = 20
MAX_NAME = 40
ROUND = 6
NA_WORDS = {"n/a", "na"}
DIRECTIONS = ("long", "short")


def _num(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AnalystsError(f"{name} must be a finite number")
    return value


def _price(name, value):
    if _num(name, value) <= 0:
        raise AnalystsError(f"{name} must be above 0")
    return value


def _fin(x):
    if not math.isfinite(x):
        raise AnalystsError("the result is not a finite number (inputs too large or too small)")
    return x


def _r(x):
    return _fin(round(_fin(x), ROUND)) + 0.0          # + 0.0 turns -0.0 into 0.0


def reward_risk_raw(entry_low, entry_high, stop, target, direction="long"):
    """The ONE definition of reward-to-risk (also used by the card and the Operator's brief and plan), unrounded, in price units.
    mid = (entry_low + entry_high) / 2 (one level: put it in both). long: stop < entry_low, target > entry_high; short: stop > entry_high, target < entry_low.
    risk = |mid - stop|, reward = |target - mid|."""
    if direction not in DIRECTIONS:
        raise AnalystsError("direction must be long or short")
    lo, hi = _price("entry_low", entry_low), _price("entry_high", entry_high)
    stop, target = _price("stop", stop), _price("target", target)
    if lo > hi:
        raise AnalystsError("entry_low must not be above entry_high")
    if direction == "long":
        if stop >= lo:
            raise AnalystsError("stop must be below entry_low for a long (zero risk is refused)")
        if target <= hi:
            raise AnalystsError("target must be above entry_high for a long")
    else:
        if stop <= hi:
            raise AnalystsError("stop must be above entry_high for a short (zero risk is refused)")
        if target >= lo:
            raise AnalystsError("target must be below entry_low for a short")
    mid = _fin(lo + (hi - lo) / 2)
    risk, reward = _fin(abs(mid - stop)), _fin(abs(target - mid))
    return {"direction": direction, "midpoint": mid, "reward": reward, "risk": risk, "reward_pct": _fin(reward / mid * 100), "risk_pct": _fin(risk / mid * 100),
            "reward_risk": _fin(reward / risk)}


def reward_risk(entry_low, entry_high, stop, target, direction="long"):
    raw = reward_risk_raw(entry_low, entry_high, stop, target, direction)
    return {k: (v if k == "direction" else _r(v)) for k, v in raw.items()}


def pct_change(a, b):
    a, b = _num("a", a), _num("b", b)
    if a == 0:
        raise AnalystsError("a must not be 0")
    return {"pct_change": _r(_fin((b - a) / abs(a) * 100))}


def expected_value(p, reward_pct, risk_pct):
    p, reward, risk = _num("p", p), _num("reward_pct", reward_pct), _num("risk_pct", risk_pct)
    if not 0 <= p <= 1:
        raise AnalystsError("p must be from 0 to 1")
    if reward < 0 or risk < 0 or reward + risk == 0:
        raise AnalystsError("reward_pct and risk_pct must be at least 0 and not both 0")
    total = _fin(reward + risk)
    return {"expected_value_pct": _r(p * reward - (1 - p) * risk), "break_even_p": _r(risk / total)}


def score_total(components):
    if not isinstance(components, dict) or not components:
        raise AnalystsError("components must be a JSON object of name: 0, 1, 2 or N/A")
    if len(components) > MAX_COMPONENTS:
        raise AnalystsError(f"at most {MAX_COMPONENTS} components")
    seen = {}
    for name in components:
        if isinstance(name, str):
            key = name.strip().lower()
            if key in seen:
                raise AnalystsError(f"component names {seen[key]!r} and {name!r} are the same name")
            seen[key] = name
    points, applicable, na = 0, 0, []
    for name, v in components.items():
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME:
            raise AnalystsError(f"a component name must be 1 to {MAX_NAME} characters")
        if v is None or (isinstance(v, str) and v.strip().lower() in NA_WORDS):
            na.append(name)
        elif isinstance(v, int) and not isinstance(v, bool) and v in (0, 1, 2):
            points += v
            applicable += 1
        else:
            raise AnalystsError(f"component {name!r} must be 0, 1, 2 or N/A")
    if applicable == 0:
        raise AnalystsError("every component is N/A: there is no total")
    return {"total": _r(points / (2 * applicable) * 100), "points": points, "max_points": 2 * applicable, "applicable": applicable, "not_applicable": sorted(na)}


def atr_multiple(move_pct, atr_pct):
    move, atr = _num("move_pct", move_pct), _num("atr_pct", atr_pct)
    if atr <= 0:
        raise AnalystsError("atr_pct must be above 0")
    m = _fin(move / atr)
    return {"atr_multiple": _r(m), "abs_atr_multiple": _r(abs(m))}


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise AnalystsError("duplicate component name in the JSON")
    return dict(pairs)


SUBCOMMANDS = ("reward-risk", "pct-change", "expected-value", "score-total", "atr-multiple")


def compute(args, stdin):
    """Dispatch a parsed `calc` command. `stdin` is read only by score-total when --components is absent."""
    sub = args.sub
    if sub == "reward-risk":
        return reward_risk(args.entry_low, args.entry_high, args.stop, args.target, args.direction)
    if sub == "pct-change":
        return pct_change(args.a, args.b)
    if sub == "expected-value":
        return expected_value(args.p, args.reward_pct, args.risk_pct)
    if sub == "atr-multiple":
        return atr_multiple(args.move_pct, args.atr_pct)
    if sub == "score-total":
        raw = args.components if args.components is not None else stdin.read()
        try:
            data = json.loads(raw, object_pairs_hook=_no_duplicates)
        except ValueError:
            raise AnalystsError("components is not valid JSON") from None
        return score_total(data)
    raise AnalystsError(f"unknown calc command {sub}")
