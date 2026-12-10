"""`finn submissions poll` (IF-B5, IF-W19): for each open submission in W7, GET /desk/v1/submissions/{id}; store the new state in W7; on a final state
publish `submission_result` to the private hub (W6) only. Typed fields only: the Server's `result` prose (feedback) is never published or printed."""
import json
import re

from finn import clock
from finn.localhub import LocalHub
from finn.w7 import FINAL_STATES

TOKEN_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}\Z")
STATES = frozenset({"queued", "analyzing"}) | FINAL_STATES


def run(config, server, w7, out, err):
    hub = LocalHub(config)
    hub._target()                                   # a bad private-hub address stops before any Server request
    polled = unknown = 0
    finished = []
    for sid, symbol, _last in w7.open_submissions():
        status, body = server.get("desk", f"/v1/submissions/{sid}")
        polled += 1
        state = body.get("state")
        if status != 200 or state not in STATES:        # 404 (not ours) or anything unexpected: count it, say nothing about it
            unknown += 1
            continue
        w7.add_state(sid, state, None, clock.stamp())
        if state in FINAL_STATES:
            payload = {"submission_id": sid, "state": state}
            thesis = body.get("thesis_id")
            if isinstance(thesis, str) and TOKEN_RE.fullmatch(thesis):
                payload["thesis_id"] = thesis
            hub.publish({"kind": "submission_result", "subject": symbol, "ref": f"submission:{sid}", "event_time": clock.stamp(), "payload": payload})
            finished.append({"submission_id": sid, "symbol": symbol, "state": state})
    out.write(json.dumps({"polled": polled, "finished": finished, "unknown": unknown}, sort_keys=True) + "\n")
    return 0
