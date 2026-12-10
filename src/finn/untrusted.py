"""WR10: free text of Server origin is returned only inside fields named `untrusted_text`.

Allow-list, not deny-list: a string value stays where it is only if its KEY is a typed field and the value matches that type (symbol, id, date, enum token) or it is
a plain decimal. Every other string (titles, bodies, prose, rationale, feedback, provider details, any field nobody classified) moves into one `untrusted_text`
object of its parent, keyed by its original name. Numbers, booleans and null pass. Nothing is ever concatenated into another field.
"""
import re

SYMBOL_KEYS = {"symbol", "ticker", "subject", "resolved_symbol", "benchmark", "symbols", "tickers"}
SYMBOL = re.compile(r"^[A-Z0-9.\-^=_]{1,15}(:[A-Za-z0-9.\-]{1,20}){0,2}\Z")      # futures: ES:FUT:front, ES:FUT:2026-12
ID_KEYS = {"id", "ref", "cursor", "next_cursor", "before", "after", "next_after", "idea_id", "thesis_id", "submission_id", "event_id", "run_id", "model_version"}
ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}\Z")
DATE_KEYS = {"as_of", "ts", "date", "since", "until", "from", "to", "time", "asof", "first_bar", "last_bar", "plan_date", "event_time", "ingest_time", "trained_through", "trained_from"}
DATE_SUFFIX = ("_at", "_date", "_time", "_until", "_since", "_bar")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ][0-9:.+\-Z]{1,40})?\Z")
ENUM_KEYS = {"state", "status", "kind", "quality", "origin", "horizon", "horizon_class", "timeframe", "code", "side", "type", "currency", "instrument",
             "version", "service", "mode", "metric", "outcome", "label", "window"}
ENUM = re.compile(r"^[A-Za-z0-9_\-]{1,40}\Z")
GATE = re.compile(r"^(open|closed)(: (unset|criteria|no snapshot yet))?\Z")
DECIMAL = re.compile(r"^-?\d{1,18}(\.\d{1,18})?([eE][+-]?\d{1,3})?\Z")


def _typed(key, value):
    if DECIMAL.fullmatch(value):
        return True
    if key in SYMBOL_KEYS:
        return bool(SYMBOL.fullmatch(value))
    if key in ID_KEYS or key.endswith("_id"):
        return bool(ID.fullmatch(value))
    if key in DATE_KEYS or key.endswith(DATE_SUFFIX):
        return bool(DATE.fullmatch(value))
    if key in ENUM_KEYS:
        return bool(ENUM.fullmatch(value) or GATE.fullmatch(value) or (key == "quality" and value == "n/a"))     # design D6: quality may be n/a
    return False


def sanitize(value):
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if not isinstance(value, dict):
        return value
    out, free = {}, {}
    for k, v in value.items():
        k = str(k)
        if k == "untrusted_text":                       # a Server that already used the marker: keep its content inside the marker
            free.update(v if isinstance(v, dict) else {"text": v})
        elif isinstance(v, (dict, list)) and not _flat_strings(v):
            out[k] = sanitize(v)
        elif isinstance(v, str):
            if _typed(k, v):
                out[k] = v
            else:
                free[k] = v
        elif _flat_strings(v):
            if all(_typed(k, s) for s in v):
                out[k] = list(v)
            else:
                free[k] = list(v)
        else:
            out[k] = v
    if free:
        out["untrusted_text"] = free
    return out


def _flat_strings(v):
    return isinstance(v, list) and bool(v) and all(isinstance(s, str) for s in v)
