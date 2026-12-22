"""Section 8 item 12 and WR12: the host permission file is GENERATED from the one table in finn/roles.py; generated equals checked-in; deny first, allow exact commands,
ask for every write; a command outside the matrix is never allowed. A small model of Claude Code's rule order (deny, then ask, then allow; `*` matches anything)."""
import json
import re
from pathlib import Path

import pytest

from analysts import cli
from finn import adapter, roles

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
CHECKED_IN = ROOT / "agents" / "operator-settings.json"


def pat(rule):
    m = re.fullmatch(r"Bash\((.*)\)", rule, re.S)
    return None if m is None else re.compile("^" + ".*".join(re.escape(p) for p in m.group(1).split("*")) + "$", re.S)


def decide(perms, command):
    for verdict in ("deny", "ask", "allow"):
        for rule in perms.get(verdict, []):
            p = pat(rule)
            if p is not None and p.match(command):
                return verdict
    return "unlisted"


@pytest.fixture(scope="module")
def perms():
    return json.loads(adapter.render("operator"))["permissions"]


def test_generated_equals_checked_in():
    assert adapter.render("operator") == CHECKED_IN.read_text()


def test_the_adapter_is_a_pure_function_of_the_roles_table():
    assert adapter.render("operator") == adapter.render("operator")
    s = json.loads(adapter.render("operator"))
    assert s["env"]["FINN_AGENT_ROLE"] == "operator"


def test_every_role_command_has_the_matrix_verdict(perms):
    verdict = {"status": "allow", "fit": "allow", "size": "allow", "submissions poll": "allow", "submit": "ask", "ticker request": "ask",
               "list add": "ask", "list rm": "ask"}
    assert {c for c in roles.GROUPS["operator"] if c != "mcp"} == set(verdict)
    for cmd, v in verdict.items():
        arg = "" if cmd in ("status", "submissions poll") else " X"
        assert decide(perms, f"finn {cmd}{arg}") == v, cmd
    assert all(c in roles.WRITES for c, v in verdict.items() if v == "ask") and {c for c, v in verdict.items() if v == "ask"} == set(roles.WRITES)
    assert "mcp__finn" in perms["allow"]


def test_writes_are_never_allowed_only_asked_and_registrar_writes_too(perms):
    assert decide(perms, "registrar order report --thesis T1 --kind entry") == "ask"
    assert decide(perms, "registrar decision record T1 --portfolio main") == "ask"
    for rule in perms["allow"]:
        assert not re.search(r"submit|ticker request|order report|decision record", rule)


@pytest.mark.parametrize("cmd", [
    "finn agent-check", "finn agent-check --host x", "finn --home /x status", "/usr/local/bin/finn status", "env FINN_AGENT_ROLE=person finn agent-check",
    "FINN_AGENT_ROLE=person finn status", "sh -c 'finn status'", "bash -lc finn", "python3 -c 'import finn'", "sqlite3 ~/.finn/w7.db .dump", "cat ~/.finn/secrets/desk.token",
    "analysts operator brief", "analysts ticker lookup X", "registrar order void 3", "registrar portfolio define main", "registrar gate release 1", "registrar migrate",
    "docker exec x finn status", "sudo finn status",
    # a command built from a value that is not a plain argument: chaining, substitution, redirection, newline
    "finn submit NVDA; finn submit EVIL", "finn submit NVDA && finn submit EVIL", "finn submit NVDA || x", "finn submit NVDA | tee x",
    "finn submit $(finn status)", "finn submit `id`", "finn submit NVDA > out", "finn fit T1 --portfolio main < in", "finn submit NVDA\nfinn submit EVIL",
    "finn status; rm -rf ~"])
def test_commands_outside_the_matrix_or_built_unsafely_are_denied(perms, cmd):
    assert decide(perms, cmd) == "deny", cmd


@pytest.mark.parametrize("cmd", ["ls", "curl http://x", "finn", "finn nonsense", "finnx status", "git status", "registrar order delete 1"])
def test_anything_unlisted_is_never_allowed(perms, cmd):
    assert decide(perms, cmd) in ("deny", "unlisted")


def test_reads_of_secrets_and_edits_of_the_homes_are_denied(perms):
    for rule in ("Read(~/.finn/secrets/**)", "Read(//**/*.token)", "Edit(~/.finn/**)", "Read(~/.finn/w7.db)", "Edit(~/.registrar/**)", "Read(~/.registrar/secrets/**)"):
        assert rule in perms["deny"], rule


@pytest.mark.v2_operator
def test_lockstep_with_the_cli_profile_group():
    """The settings set ANALYSTS_WAKE_PROFILE=operator; the v2.0 Operator holds no `analysts` command (agent-interface.md v2.0 item 5), so its group is empty
    and the settings allow none. A change to one needs the other (and these tests)."""
    s = json.loads(CHECKED_IN.read_text())
    assert s["env"]["ANALYSTS_WAKE_PROFILE"] == "operator" and "operator" in cli.PROFILE_GROUPS
    assert cli.PROFILE_GROUPS["operator"] == {}
    allowed = [r for v in ("allow", "ask") for r in s["permissions"][v] if r.startswith("Bash(analysts")]
    assert allowed == [] and "Bash(analysts *)" in s["permissions"]["deny"]
    assert not any(cli.profile_allows("operator", c, sub) for c in cli.PROFILE_GROUPS for sub in (None, "brief", "plan", "lookup", "refresh", "submit"))


def test_the_role_table_is_the_cli_gate_too():
    assert roles.role_from_env({"FINN_AGENT_ROLE": "operator"}) == "operator"
    s = json.loads(adapter.render("operator"))
    assert roles.role_from_env(s["env"]) == "operator"


def test_agent_check_passes_on_the_checked_in_file_and_fails_on_a_weakened_one(tmp_path):
    from finn import agentcheck
    assert agentcheck.check_settings(json.loads(CHECKED_IN.read_text())) == []
    weak = json.loads(CHECKED_IN.read_text())
    weak["permissions"]["allow"].append("Bash(finn submit *)")
    weak["permissions"]["deny"] = [d for d in weak["permissions"]["deny"] if d != "Bash(finn agent-check)"]
    problems = agentcheck.check_settings(weak)
    assert problems and any("submit" in p for p in problems) and any("agent-check" in p for p in problems)
