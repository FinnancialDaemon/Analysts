"""The two Server writes: `finn submit SYMBOL` (IF-B4) and `finn ticker request SYMBOL` (IF-B7).

Order, fixed by WR8 and WR12 and tested with a socket capture: validate -> (no consent yet: show the disclosure, stop) -> approval row (fail closed)
-> consent row (fail closed) -> the request. Nothing leaves the machine before both rows exist. The body is byte-exact {"symbol": "XYZ"}.
"""
import json
import re
import shlex

from finn import clock, disclosure
from finn.errors import FinnError
from finn.symbols import check_said, check_symbol

CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}\Z")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}\Z")
ROUTES = {"submit": ("desk", "/v1/submissions"), "ticker request": ("screener", "/v1/ticker-requests")}


def _label(value):
    return value if isinstance(value, str) and TOKEN_RE.fullmatch(value) else "unknown"


def run(command, args, argv, env, server, w7, out, err):
    symbol = check_symbol(args.symbol)
    said = check_said(args.said, symbol)
    if command == "submit" and re.search(r"\b(watchlist|favorites)\b", said, re.I):
        # D81: "watchlist"/"favorites" name the ticker list groups (finn list
        # add|rm), never an idea. A submission is an idea for the Desk only.
        raise FinnError("'watchlist'/'favorites' name the ticker list groups, not an "
                        "idea: use `finn list add|rm watchlist SYMBOL` (D80); "
                        "`finn submit` sends an idea to the Desk and is not run for "
                        "a list mention")
    if args.consent != "yes":
        out.write(json.dumps({"consent_required": True, "command": command, "symbol": symbol, "disclosure": disclosure.TEXT[command],
                              "disclosure_version": disclosure.VERSION,
                              "next": "Show this to the user. Only after the user's explicit yes in the session, run the same command with --consent yes."}, sort_keys=True) + "\n")
        return 1
    at = clock.stamp()
    exact = "finn " + shlex.join(argv)
    try:
        w7.append_approval(exact, said, _label(env.get("FINN_AGENT_HOST")), _label(env.get("FINN_SESSION")), at)      # WR12: first; failure = no command
        w7.append_consent(command, symbol, disclosure.VERSION, at)                                                    # WR8: before any socket
    except Exception:
        raise FinnError("the approval log could not be written: the command did not run (fail closed)") from None
    service, path = ROUTES[command]
    status, body = server.post(service, path, json.dumps({"symbol": symbol}).encode())
    if status not in (200, 201, 202):
        code = body.get("code")
        err.write(f"error: the Server answered HTTP {status}" + (f" ({code})" if isinstance(code, str) and CODE_RE.fullmatch(code) else "") + "\n")
        return 1
    if command == "submit":
        sid = body.get("submission_id")
        if not isinstance(sid, str) or not TOKEN_RE.fullmatch(sid):
            raise FinnError("the Server's answer carried no valid submission_id")
        w7.record_submission(symbol, sid, at)
        out.write(json.dumps({"submission_id": sid, "symbol": symbol, "state": "queued"}, sort_keys=True) + "\n")
    else:
        w7.record_request(symbol, at)
        out.write(json.dumps({"requested": symbol}, sort_keys=True) + "\n")
    return 0
