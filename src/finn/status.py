"""`finn status` (IF-W17): one line per Workstation component: state, last start, restarts, last error. No secrets.

The supervisor (the container's init, W11) writes <FINN_HOME>/status.json; it does not exist yet, so a component with no report is `unknown`, never assumed running.
"""
import json
import re

COMPONENTS = ("W1", "W5", "W6", "W7", "W8", "W9", "W10", "W11", "W12", "W13")
STATES = {"running", "stopped", "failed", "starting", "unknown", "available"}
SECRETISH = re.compile(r"(\b[a-z]{2,12}_[A-Za-z0-9_]{6,}|https?://\S+|/\S*(secrets|\.token|\.dsn)\S*|postgres\S*://\S+|[A-Za-z0-9+/=_-]{32,})")


def clean(text):
    if not isinstance(text, str):
        return "-"
    return SECRETISH.sub("[hidden]", " ".join(text.split()))[:120] or "-"


def run(config, out):
    try:
        reported = json.loads((config.home / "status.json").read_text()).get("components", {})
    except (OSError, ValueError, AttributeError):
        reported = {}
    reported = reported if isinstance(reported, dict) else {}
    for c in COMPONENTS:
        r = reported.get(c) if isinstance(reported.get(c), dict) else {}
        if c == "W13":
            r = {"state": "available", **{k: v for k, v in r.items() if k != "state"}}
        state = r.get("state") if r.get("state") in STATES else "unknown"
        restarts = r.get("restarts") if isinstance(r.get("restarts"), int) and not isinstance(r.get("restarts"), bool) else "-"
        start = r.get("last_start") if isinstance(r.get("last_start"), str) and re.fullmatch(r"[0-9T:\-Z.+]{10,32}", r["last_start"]) else "-"
        out.write(f"{c} {state} last_start={start} restarts={restarts} last_error={clean(r.get('last_error'))}\n")
    return 0
