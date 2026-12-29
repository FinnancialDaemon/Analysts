"""D82: the OpenCode Operator workspace permissions (deploy/operator_workspace_opencode/opencode.json).

OpenCode resolves rules LAST-match-wins, so the specific allow/ask rules must
sit after the broad `ask shell *` and the `deny finn *` catch-all, and the
injection denies must sit after the write asks. The Operator runs the write
commands itself (host ask = WR12 enforcement); it never sends the person to
his own terminal for them.
"""
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
CFG = json.loads((ROOT / "deploy" / "operator_workspace_opencode" / "opencode.json").read_text())


def match(pat, val):
    pats = [pat] + ([pat[:-2]] if pat.endswith(" *") else [])
    return any(re.fullmatch(".*".join(re.escape(x) for x in p.split("*")), val, re.S) for p in pats)


def resolve(cmd, perms=CFG["permissions"]):
    eff = "ask"                                   # OpenCode default when nothing matches
    for r in perms:
        if r["action"] == "shell" and match(r["resource"], cmd):
            eff = r["effect"]
    return eff


@pytest.mark.parametrize("cmd,want", [
    ("finn status", "allow"), ("finn fit T1 --portfolio main", "allow"),
    ("finn submissions poll", "allow"), ("registrar thesis list", "allow"),
    ("finn submit COST --said x --consent yes", "ask"),
    ("finn ticker request COST --said x --consent yes", "ask"),
    ("finn list add watchlist MRVL --said x --consent yes", "ask"),
    ("finn list rm favorites MU --said x --consent yes", "ask"),
    ("registrar decision record t1 --said x", "ask"),
    ("registrar order report t1 --said x", "ask"),
    ("finn agent-check", "deny"), ("finn user add bob --ttl 30d", "deny"),
    ("finn list", "deny"), ("finn --help", "deny"),
    ("finn submit COST; rm -rf /", "deny"), ("finn submit $(id)", "deny"),
    ("finn submit X `id`", "deny"), ("finn list add watchlist X && rm y", "deny"),
    # single-& must be denied even though it matches an allow/ask rule earlier
    ("finn status & rm y", "deny"), ("finn submit COST --said x & rm y", "deny"),
    ("registrar portfolio list main & rm y", "deny"),
    ("registrar decision record t1 --said x & rm y", "deny"),
    ("bash", "deny"), ("sh -c x", "deny"), ("sudo rm x", "deny"),
    ("python3 x.py", "deny"), ("docker ps", "deny"),
    ("cat ~/.analysts/secrets/screener.token", "deny"),
    ("env FINN_AGENT_ROLE=person finn status", "deny"),
    ("FINN_AGENT_ROLE=person finn status", "deny"),
    ("registrar order void 1", "deny"), ("registrar gate", "deny"),
    ("registrar tokens list", "deny"),
    ("git status", "deny"),
])
def test_shell_permission_resolution(cmd, want):
    assert resolve(cmd) == want, cmd


def test_mcp_tools_and_skill_are_allowed_and_execute_is_denied():
    eff = {}
    for r in CFG["permissions"]:
        eff[(r["action"], r["resource"])] = r["effect"]
    assert eff[("finn_*", "*")] == "allow"
    assert eff[("skill", "operator")] == "allow"
    assert eff[("execute", "*")] == "deny"


def test_template_has_the_two_placeholders():
    raw = (ROOT / "deploy" / "operator_workspace_opencode" / "opencode.json").read_text()
    assert raw.count("@@FINN_BIN@@") == 1 and raw.count("@@FINN_HOME@@") == 1
    assert raw.count("@@") == 4


def test_read_edit_denies_cover_secrets_and_homes():
    denies = {(r["action"], r["resource"]) for r in CFG["permissions"] if r["effect"] == "deny"}
    for a, res in [("read", "**/secrets/**"), ("read", "**/*.token"), ("read", "**/*.dsn"),
                   ("edit", "**/secrets/**"), ("edit", "~/.analysts/**"), ("read", "~/.analysts/**")]:
        assert (a, res) in denies, (a, res)
