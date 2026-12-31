"""`finn`: JSON on stdout, errors on stderr, exit 0 or 1 (2 for a malformed command line); inputs from arguments or stdin. Files only inside the cwd.
No command accepts a token path, a DSN or a URL. Role gate: FINN_AGENT_ROLE (roles.py).

    submit SYMBOL --said TEXT [--consent yes]          Server write IF-B4, ASK
    ticker request SYMBOL --said TEXT [--consent yes]  Server write IF-B7, ASK
    list add|rm LIST SYMBOL --said TEXT [--consent yes]  DataFeeder list write, Mode C, ASK (D80)
    submissions poll                                   reads DS3 for open submissions; result to the private hub (W6) only
    fit THESIS_REF --portfolio NAME                    deterministic fit check (WR9)
    size THESIS_REF --portfolio NAME                   deterministic sizer (WR9)
    status                                             one line per component plus predictor health, no secrets
    man [TOPIC]                                        built-in operator manual (or detailed help for a topic)
    agent-check [--host H]                             verifies the generated permissions against canary commands
    mcp                                                read-only MCP server on stdio
    user add NAME --ttl D [--out DIR] [--dry-run] [--timeout S]   OWNER, Server shell: the eight tokens of a user (finn/users.py); role `owner`
    user revoke NAME [--out DIR] [--keep-files] [--dry-run] [--timeout S]   OWNER; with --out deletes only finn's own files there
    user list [NAME] [--json] [--all]                  OWNER
    user rotate NAME --grace D [--out DIR] [--timeout S]   OWNER
    user audit NAME [--json] [--timeout S]             OWNER
"""
import argparse
import os
import sys

from finn import roles
from finn.client import Server
from finn.config import Config
from finn.errors import FinnError
from finn.w7 import W7


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise FinnError(f"usage: {message}")


def _seconds(text):
    try:
        v = float(text)
    except ValueError:
        v = 0.0
    if not 0 < v < float("inf"):
        raise argparse.ArgumentTypeError("--timeout must be a positive number of seconds")
    return v


def build_parser():
    p = _Parser(
        prog="finn",
        allow_abbrev=False,
        description="FinnancialDaemon operator CLI (paper only).",
        epilog="Run `finn man` for the full operator manual or `finn man TOPIC` for detailed help.",
    )
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))

    def write_args(sp):
        sp.add_argument("symbol")
        sp.add_argument("--said", required=True, help="the user's own words, quoted")
        sp.add_argument("--consent", choices=["yes"], default=None)

    write_args(sub.add_parser("submit"))
    t = sub.add_parser("ticker").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    write_args(t.add_parser("request"))
    li = sub.add_parser("list").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    for verb in ("add", "rm"):
        lp = li.add_parser(verb)
        lp.add_argument("list_name")
        write_args(lp)
    s = sub.add_parser("submissions").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    s.add_parser("poll")
    for name in ("fit", "size"):
        f = sub.add_parser(name)
        f.add_argument("thesis_ref")
        f.add_argument("--portfolio", required=True)
    sub.add_parser("status")
    mp = sub.add_parser("man", help="show the operator manual or help for a topic")
    mp.add_argument("topic", nargs="?", default=None)
    ac = sub.add_parser("agent-check")
    ac.add_argument("--host", default="claude-code")
    sub.add_parser("mcp")
    u = sub.add_parser("user").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    ua = u.add_parser("add")
    ua.add_argument("name")
    ua.add_argument("--ttl", default=None)                       # required, no default: checked by users.check_ttl (exit 2 with a clear message)
    ua.add_argument("--out", default=None)
    ua.add_argument("--dry-run", action="store_true")
    ua.add_argument("--timeout", type=_seconds, default=None)    # opt-in, seconds per service call
    ur = u.add_parser("revoke")
    ur.add_argument("name")
    ur.add_argument("--keep-files", action="store_true")
    ur.add_argument("--dry-run", action="store_true")
    ur.add_argument("--out", default=None)                       # with --out, delete only finn's own eight files there (prefix-checked, printed)
    ur.add_argument("--timeout", type=_seconds, default=None)
    ul = u.add_parser("list")
    ul.add_argument("name", nargs="?", default=None)
    ul.add_argument("--json", action="store_true")
    ul.add_argument("--all", action="store_true")
    uo = u.add_parser("rotate")
    uo.add_argument("name")
    uo.add_argument("--grace", default=None)                     # required, at most 1d: checked by users.check_grace
    uo.add_argument("--out", default=None)
    uo.add_argument("--timeout", type=_seconds, default=None)
    ud = u.add_parser("audit")
    ud.add_argument("name")
    ud.add_argument("--json", action="store_true")
    ud.add_argument("--timeout", type=_seconds, default=None)
    return p


def command_name(args):
    sub = getattr(args, "sub", None)
    return f"{args.cmd} {sub}" if sub else args.cmd


def main(argv=None, stdin=None, out=None, err=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out, err, env = out or sys.stdout, err or sys.stderr, os.environ if env is None else env
    try:
        try:
            args = build_parser().parse_args(argv)
        except FinnError as e:
            if argv[:1] == ["user"]:
                e.code = 2                                       # multiuser.md 5.1: 2 = usage or validation error
            raise
        if args.cmd == "man":
            from finn import man
            return man.run(args.topic, out, err)
        name = command_name(args)
        role = roles.role_from_env(env)
        if not roles.allows(role, name):
            raise FinnError(f"the {role!r} role may not run `finn {name}` (set by FINN_AGENT_ROLE; unset means the least-privileged role)")
        if args.cmd == "user":
            from finn import users
            return users.run(args, env, out, err)
        config = Config()
        if name in roles.WRITES:
            if name.startswith("list "):
                from finn import listcmd
                return listcmd.run(name, args, argv, env, config, W7(config.w7_path), out, err)
            from finn import writes
            return writes.run(name, args, argv, env, Server(config), W7(config.w7_path), out, err)
        return _other(name, args, config, env, out, err)
    except FinnError as e:
        err.write(f"error: {e}\n")
        return getattr(e, "code", 1)


def _other(name, args, config, env, out, err):
    if name == "submissions poll":
        from finn import poll
        return poll.run(config, Server(config), W7(config.w7_path), out, err)
    if name in ("fit", "size"):
        from finn import fit, size
        return {"fit": fit, "size": size}[name].run(config, Server(config), args.thesis_ref, args.portfolio, out)
    if name == "agent-check":
        from pathlib import Path
        from finn import agentcheck
        return agentcheck.run(args.host, Path.cwd(), out)
    if name == "mcp":
        try:
            from finn import mcp_server
        except ImportError:
            raise FinnError("the mcp package is not installed; run: pip install -e '.[mcp]'") from None
        return mcp_server.run_stdio(config)
    if name == "status":
        from finn import status
        return status.run(config, out)
    raise FinnError(f"`finn {name}` is not built yet")
