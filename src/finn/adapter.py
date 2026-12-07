"""The Operator Kit adapter for Claude Code (operator-tools.md section 7, WR12): `.claude/settings.json` GENERATED from the one command table (roles.py).

Deny first, then ask for every write with the exact command shown by the host, then allow exact read commands; a role has its own group, groups are never merged.
Regenerate with `python -m finn.adapter --write` (checked-in file: agents/operator-settings.json); a test requires generated == checked-in (A5).
The host's own prompt is the enforcement (WR12); this file is its input.
"""
import json
import sys
from pathlib import Path

from finn import roles

# Registrar commands the Operator may run (agent-interface.md v2.0 matrix); the `registrar` side has no CLI gate yet (G-26, REGISTRAR_PROFILE not built).
REGISTRAR_READS = ("registrar portfolio list", "registrar portfolio show", "registrar portfolio positions", "registrar portfolio pending", "registrar thesis list",
                   "registrar thesis show", "registrar track-record", "registrar report weekly", "registrar order list")
REGISTRAR_WRITES = ("registrar decision record", "registrar order report")
# One write command is never chained, substituted or redirected: the shell metacharacters that could build a second command out of a value.
SHELL_META = (";", "&&", "||", "|", "$(", "`", ">", "<", "\n", "&")
HOME_DENY = ("Read(//**/*.token)", "Read(//**/*.dsn)", "Read(//**/.env)", "Read(//**/secrets/**)", "Read(~/.ssh/**)", "Read(~/.finn/secrets/**)", "Read(~/.finn/w7.db)",
             "Read(~/.registrar/secrets/**)", "Edit(//**/secrets/**)", "Edit(~/.finn/**)", "Edit(~/.registrar/**)", "Edit(~/.analysts/**)", "Edit(~/.findaemon/**)")


def _exact(cmd, args):
    return [f"Bash({cmd})"] + ([f"Bash({cmd} *)"] if args else [])


def claude_code(role="operator"):
    group = roles.GROUPS[role]
    allow, ask = [], []
    for cmd in sorted(c for c in group if c != "mcp" and c not in roles.WRITES):
        allow += _exact(f"finn {cmd}", cmd in ("fit", "size"))
    allow.append("mcp__finn")
    for cmd in REGISTRAR_READS:
        allow += _exact(cmd, True)
    for cmd in sorted(c for c in group if c in roles.WRITES):
        ask += _exact(f"finn {cmd}", True)
    for cmd in REGISTRAR_WRITES:
        ask += _exact(cmd, True)
    deny = []
    for cmd in sorted(roles.COMMANDS - group - {"mcp"}):
        deny += _exact(f"finn {cmd}", True)                       # a command another role holds (agent-check is the person's)
    deny += ["Bash(finn user)", "Bash(finn user *)"]               # the owner's token commands, whatever the verb (the env role gate is not authentication)
    deny += [f"Bash(finn *{m}*)" for m in SHELL_META]
    deny += ["Bash(finn --*)", "Bash(*/finn *)", "Bash(* finn *)", "Bash(env *)", "Bash(sh *)", "Bash(bash *)", "Bash(zsh *)", "Bash(python *)", "Bash(python3 *)",
             "Bash(sqlite3 *)", "Bash(docker *)", "Bash(sudo *)", "Bash(*FINN_*)", "Bash(*ANALYSTS_*)", "Bash(*REGISTRAR_*)", "Bash(*secrets*)", "Bash(*.token*)",
             "Bash(*.dsn*)", "Bash(*.ssh*)", "Bash(analysts *)", "Bash(findaemon *)", "Bash(trading *)", "Bash(registrar --*)", "Bash(*/registrar *)",
             "Bash(registrar order void *)", "Bash(registrar gate *)", "Bash(registrar gate)", "Bash(registrar migrate *)", "Bash(registrar migrate)", "Bash(registrar portfolio define *)",
             "Bash(registrar portfolio supersede *)", "Bash(registrar portfolio cash *)", "Bash(registrar tokens *)", "Bash(registrar rules *)",
             "Bash(predictor *)", "Bash(* tokens *)", "Bash(*purge*)"]
    deny += list(HOME_DENY)
    return {"env": {"ANALYSTS_WAKE_PROFILE": "operator", "FINN_AGENT_ROLE": role, "FINN_AGENT_HOST": "claude-code"},
            "permissions": {"allow": allow, "ask": ask, "deny": deny}}


def render(role="operator"):
    return json.dumps(claude_code(role), indent=2) + "\n"


def main(argv):
    target = Path(__file__).resolve().parents[2] / "agents" / "operator-settings.json"
    if argv == ["--write"]:
        target.write_text(render())
        return 0
    if argv == ["--check"]:
        return 0 if target.read_text() == render() else 1
    print(render(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
