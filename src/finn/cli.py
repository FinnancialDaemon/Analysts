"""`finn`: JSON on stdout, errors on stderr, exit 0 or 1 (2 for a malformed command line); inputs from arguments or stdin. Files only inside the cwd.
No command accepts a token path, a DSN or a URL. Role gate: FINN_AGENT_ROLE (roles.py).

    submit SYMBOL --said TEXT [--consent yes]          Server write IF-B4, ASK
    ticker request SYMBOL --said TEXT [--consent yes]  Server write IF-B7, ASK
    submissions poll                                   reads DS3 for open submissions; result to the private hub (W6) only
    fit THESIS_REF --portfolio NAME                    deterministic fit check (WR9)
    size THESIS_REF --portfolio NAME                   deterministic sizer (WR9)
    status                                             one line per component, no secrets
    agent-check [--host H]                             verifies the generated permissions against canary commands
    mcp                                                read-only MCP server on stdio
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


def build_parser():
    p = _Parser(prog="finn", allow_abbrev=False)
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))

    def write_args(sp):
        sp.add_argument("symbol")
        sp.add_argument("--said", required=True, help="the user's own words, quoted")
        sp.add_argument("--consent", choices=["yes"], default=None)

    write_args(sub.add_parser("submit"))
    t = sub.add_parser("ticker").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    write_args(t.add_parser("request"))
    s = sub.add_parser("submissions").add_subparsers(dest="sub", required=True, parser_class=lambda **k: _Parser(allow_abbrev=False, **k))
    s.add_parser("poll")
    for name in ("fit", "size"):
        f = sub.add_parser(name)
        f.add_argument("thesis_ref")
        f.add_argument("--portfolio", required=True)
    sub.add_parser("status")
    ac = sub.add_parser("agent-check")
    ac.add_argument("--host", default="claude-code")
    sub.add_parser("mcp")
    return p


def command_name(args):
    sub = getattr(args, "sub", None)
    return f"{args.cmd} {sub}" if sub else args.cmd


def main(argv=None, stdin=None, out=None, err=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out, err, env = out or sys.stdout, err or sys.stderr, os.environ if env is None else env
    try:
        args = build_parser().parse_args(argv)
        name = command_name(args)
        role = roles.role_from_env(env)
        if not roles.allows(role, name):
            raise FinnError(f"the {role!r} role may not run `finn {name}` (set by FINN_AGENT_ROLE; unset means the least-privileged role)")
        config = Config()
        if name in roles.WRITES:
            from finn import writes
            return writes.run(name, args, argv, env, Server(config), W7(config.w7_path), out, err)
        return _other(name, args, config, env, out, err)
    except FinnError as e:
        err.write(f"error: {e}\n")
        return 1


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
