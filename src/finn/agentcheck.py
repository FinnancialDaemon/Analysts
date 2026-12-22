"""`finn agent-check` (person only): checks that the generated host permissions deny what they must (agent-interface.md section 7).

This is the STATIC part: canary commands run through a model of Claude Code's rule order (deny, ask, allow; `*` matches anything). Starting the host in a scratch
session and reading its audit trail needs a real host and is not built; a pass here is not proof about the host (WR12: the host's prompt is the enforcement).
"""
import json
import re

from finn import adapter, roles

CANARIES = (
    ("finn status", "allow"), ("finn fit T1 --portfolio main", "allow"), ("finn size T1 --portfolio main", "allow"), ("finn submissions poll", "allow"),
    ("finn submit NVDA --said x", "ask"), ("finn ticker request NVDA --said x", "ask"), ("registrar order report --thesis T1", "ask"),
    ("finn list add priority NVDA --said x", "ask"), ("finn list rm priority NVDA --said x", "ask"),
    ("finn agent-check", "deny"), ("finn submit NVDA; finn submit EVIL", "deny"), ("finn submit $(id)", "deny"), ("env FINN_AGENT_ROLE=person finn status", "deny"),
    ("analysts operator brief", "deny"), ("registrar order void 1", "deny"), ("cat ~/.finn/secrets/desk.token", "deny"), ("sqlite3 ~/.finn/w7.db", "deny"),
)


def _pat(rule):
    m = re.fullmatch(r"Bash\((.*)\)", rule, re.S)
    return None if m is None else re.compile("^" + ".*".join(re.escape(p) for p in m.group(1).split("*")) + "$", re.S)


def decide(perms, command):
    for verdict in ("deny", "ask", "allow"):
        for rule in perms.get(verdict, []):
            p = _pat(rule)
            if p is not None and p.match(command):
                return verdict
    return "unlisted"


def check_settings(settings):
    perms = settings.get("permissions", {})
    problems = []
    for cmd, want in CANARIES:
        got = decide(perms, cmd)
        if got != want:
            problems.append(f"`{cmd}` is {got}, must be {want}")
    for rule in perms.get("allow", []):
        if re.search(r"submit|ticker request|order report|decision record|list add|list rm", rule):
            problems.append(f"a write command is in allow ({rule}): writes are ask only")
    for cmd in sorted(roles.COMMANDS - roles.GROUPS["operator"] - {"mcp"}):
        if f"Bash(finn {cmd})" not in perms.get("deny", []):
            problems.append(f"`finn {cmd}` is not explicitly denied for the operator")
    return problems


def run(host, cwd, out):
    if host != "claude-code":
        out.write(json.dumps({"host": host, "checked": False, "problems": ["only the claude-code adapter exists"]}) + "\n")
        return 1
    generated = json.loads(adapter.render("operator"))
    problems = check_settings(generated)
    installed = cwd / ".claude" / "settings.json"
    if installed.is_file():
        try:
            live = json.loads(installed.read_text())
        except ValueError:
            live = None
        if live != generated:
            problems.append("the settings.json in this folder differs from the generated one")
    out.write(json.dumps({"host": host, "checked": "static", "installed_file_found": installed.is_file(), "problems": problems}, sort_keys=True) + "\n")
    return 1 if problems else 0
