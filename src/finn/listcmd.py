"""`finn list add|rm LIST SYMBOL` (D80, 2026-12-22): the Operator's write on a named
DataFeeder list group — the owner's own groups such as `watchlist` and `favorites`,
plus the public universe/priority/benchmarks. "watchlist"/"favorites" in the user's
words mean exactly those list names.

The feeders stay GET-only over REST, so a list change goes through the feeder's own
CLI named in the owner's config.json (`local_clis`), run as an argv list — never a
shell, never a token, no network call. Mode C only: on a Mode R Workstation there is
no local_clis block and the command refuses. `lists add|remove` is a plain settings
write in the feeder (no single-writer lock, no daemon stop needed); the list must
exist (`datafeeder lists create NAME`, an owner CLI command).

Same order as writes.py (WR8/WR12): validate -> disclosure -> approval row -> consent
row -> only then the subprocess. If the approval log cannot be written, nothing runs
(fail closed).
"""
import json
import re
import shlex
import subprocess

from finn import clock, disclosure
from finn.errors import FinnError
from finn.symbols import check_said, check_symbol
from finn.writes import _label

SERVICE = "datafeeder"
VERB = {"add": "add", "rm": "remove"}
LIST_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")   # the feeder's lists.NAME_RE
RESERVED = frozenset({"default"})   # the legacy flat watchlist: owner CLI `watch` only


def run(command, args, argv, env, config, w7, out, err):
    action = command.split()[1]                        # add | rm
    list_name = args.list_name
    if not LIST_NAME_RE.fullmatch(list_name):
        raise FinnError("the list name must be 1-32 chars of a-z 0-9 _ -, "
                        "starting with a letter")
    if list_name in RESERVED:
        raise FinnError("'default' is the legacy flat watchlist, an owner CLI "
                        "command (`datafeeder watch ...`), not a list")
    symbol = check_symbol(args.symbol)
    said = check_said(args.said, symbol)
    if args.consent != "yes":
        out.write(json.dumps({
            "consent_required": True, "command": command, "list": list_name,
            "symbol": symbol, "disclosure": disclosure.TEXT[command],
            "disclosure_version": disclosure.VERSION,
            "next": "Show this to the user. Only after the user's explicit yes "
                    "in the session, run the same command with --consent yes.",
        }, sort_keys=True) + "\n")
        return 1
    at = clock.stamp()
    exact = "finn " + shlex.join(argv)
    try:
        w7.append_approval(exact, said, _label(env.get("FINN_AGENT_HOST")),
                           _label(env.get("FINN_SESSION")), at)          # WR12: first
        w7.append_consent(command, symbol, disclosure.VERSION, at)      # WR8: before any run
    except Exception:
        raise FinnError("the approval log could not be written: the command did "
                        "not run (fail closed)") from None
    cli = config.local_cli(SERVICE)
    argv_cli = [cli["bin"], "--home", cli["home"], "--instance", cli["instance"],
                "lists", VERB[action], list_name, symbol]
    try:
        cp = subprocess.run(argv_cli, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise FinnError(f"the {SERVICE} CLI could not be run (missing binary or "
                        "timeout); the list was not changed") from None
    if cp.returncode != 0:
        err.write(f"error: {SERVICE} lists {VERB[action]} {list_name} {symbol} "
                  f"failed (exit {cp.returncode}); the list was not changed\n")
        return 1
    w7.record_list_change(command, list_name, symbol, at)
    out.write(json.dumps({"list": list_name, "symbol": symbol, "action": action,
                          "service": SERVICE}, sort_keys=True) + "\n")
    return 0
