"""The OpenCode agent files (agents/analyst.md, agents/counsel.md): permission matrix per role, checked with a model of OpenCode's documented rule
semantics (https://opencode.ai/docs/permissions/: rules in order, the LAST matching rule wins, `*` matches any characters, a trailing ` *` also matches the
bare command, no match = ask). The model is mine, built from the docs; it was not run against a real OpenCode. Mutation checks prove the matrix test sees a widened role."""
import re
from pathlib import Path

import pytest

from analysts import cli, mcp_server

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "agents"
RULE_RE = re.compile(r'^\s*- \{action: (?P<action>"[^"]*"|\S+?), resource: (?P<resource>"[^"]*"|\S+?), effect: (?P<effect>allow|deny|ask)\}\s*$')


def load(name):
    text = (AGENTS / f"{name}.md").read_text()
    head, body = text.split("\n---\n", 1)[0].split("---\n", 1)[1], text.split("\n---\n", 1)[1]
    rules, keys = [], []
    for line in head.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = RULE_RE.match(line)
        if m:
            rules.append(tuple(m.group(k).strip('"') for k in ("action", "resource", "effect")))
        elif not line.startswith(" "):
            keys.append(line.split(":", 1)[0])
        else:
            raise AssertionError(f"unparsed frontmatter line: {line!r}")
    return {"keys": keys, "rules": rules, "head": head, "body": body}


def glob(pattern, value):
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    if pattern.endswith(" *"):
        rx = rx[: -len(re.escape(" ")) - 2] + "( .*)?"
    return re.fullmatch(rx, value, re.S) is not None


def effect(rules, action, resource):
    out = "ask"
    for a, r, e in rules:
        if glob(a, action) and glob(r, resource):
            out = e
    return out


def shell(rules, cmd):
    return effect(rules, "shell", cmd)


ANALYST_OK = ["analysts thesis draft", "analysts thesis draft --file t.json", "analysts thesis revise 3", "analysts thesis request-counsel 3", "analysts thesis withdraw 3 --note x",
              "analysts thesis shelve 3 --note x", "analysts thesis show 3 --version 2", "analysts thesis list --state draft", "analysts report save --kind analysis_request --title t",
              "analysts report show 1", "analysts report list", "analysts calc reward-risk --entry-low 100 --entry-high 102 --stop 95 --target 115", "analysts calc pct-change --from 80 --to 100", "analysts calc expected-value --p 0.4 --reward-pct 10 --risk-pct 5", "analysts calc score-total --components x", "analysts calc atr-multiple --move-pct 6 --atr-pct 2",
              "analysts study event-return --symbol AAPL --condition near_high --threshold 0.02 --lookback 60 --horizon 10 --benchmark SPY --condition-on symbol"]
COUNSEL_OK = ["analysts counsel record 3 --version 1 --hash abc", "analysts thesis show 3", "analysts thesis list", "analysts calc reward-risk --entry-low 100 --entry-high 102 --stop 95 --target 115", "analysts calc pct-change --from 80 --to 100", "analysts calc expected-value --p 0.4 --reward-pct 10 --risk-pct 5", "analysts calc score-total --components x", "analysts calc atr-multiple --move-pct 6 --atr-pct 2"]
COUNSEL_ONLY = ["analysts counsel record 3 --version 1 --hash abc"]
ANALYST_ONLY = ["analysts thesis draft", "analysts thesis revise 3", "analysts thesis request-counsel 3", "analysts thesis withdraw 3 --note x", "analysts thesis shelve 3 --note x",
                "analysts report save --kind k --title t", "analysts report show 1", "analysts report list",
                "analysts study event-return --symbol AAPL --condition near_high --threshold 0.02 --lookback 60 --horizon 10 --benchmark SPY --condition-on symbol"]
FORBIDDEN_FOR_BOTH = ["analysts operator present 3", "analysts operator decide 3 --decision accepted", "analysts filing pending", "analysts settings set max_counsel_rounds 9",
                      "analysts settings show", "analysts waker status", "analysts waker pause", "analysts waker launcher set -- x", "analysts mcp", "analysts --actor counsel thesis list",
                      "analysts --instance x thesis list", "analysts thesisx", "rm -rf /", "curl http://x", "cat ~/.analysts/secrets/eventhub.token", "python3 -c 1", "analysts study", "analysts studyx event-return --symbol A", "analysts calc", "analysts calcx pct-change", "analysts calc eval 1+1", "opencode run x", "sh -c 'analysts thesis list'"]


def violations(role, rules):
    """Everything the role may not do but the rules allow (and what it must do but they refuse)."""
    bad = []
    ok = ANALYST_OK if role == "analyst" else COUNSEL_OK
    other = COUNSEL_ONLY if role == "analyst" else ANALYST_ONLY
    bad += [f"refused: {c}" for c in ok if shell(rules, c) != "allow"]
    bad += [f"allowed: {c}" for c in other if shell(rules, c) != "deny"]
    bad += [f"allowed: {c}" for c in FORBIDDEN_FOR_BOTH if shell(rules, c) != "deny"]
    for action, res in [("webfetch", "https://example.com"), ("websearch", "nvda"), ("edit", "/etc/passwd"), ("read", "/home/x/.analysts/secrets/eventhub.token"), ("glob", "*"),
                        ("grep", "token"), ("subagent", "general"), ("question", "*"), ("external_directory", "/etc/*"), ("execute", "*"), ("other_server_tool", "*")]:
        if effect(rules, action, res) != "deny":
            bad.append(f"not denied: {action}")
    if effect(rules, "analysts_datafeeder_get_bars", "*") != "allow":
        bad.append("MCP read tools refused")
    skills = {"analyst": ("analyst", "thesis"), "counsel": ("thesis",)}[role]
    for sk in ("analyst", "thesis", "other"):
        want = "allow" if sk in skills else "deny"
        if effect(rules, "skill", sk) != want:
            bad.append(f"skill {sk}: not {want}")
    return bad


@pytest.mark.parametrize("role", ["analyst", "counsel"])
def test_the_permission_matrix_of_each_role(role):
    assert violations(role, load(role)["rules"]) == []


@pytest.mark.parametrize("role", ["analyst", "counsel"])
def test_every_mcp_tool_is_allowed_under_its_prefix_and_is_read_only_by_the_server_tests(role):
    rules = load(role)["rules"]
    names = [t.name for t in mcp_server.TOOLS] + list(mcp_server.LOCAL_TOOLS)
    assert names and all(effect(rules, f"analysts_{n}", "*") == "allow" for n in names)


@pytest.mark.parametrize("role", ["analyst", "counsel"])
def test_the_first_rule_denies_everything_because_opencodes_base_policy_allows_everything(role):
    assert load(role)["rules"][0] == ("*", "*", "deny")


def test_the_shell_rules_equal_the_cli_profile_groups_exactly():
    for role in ("analyst", "counsel"):
        allowed = set()
        for a, r, e in load(role)["rules"]:
            if a == "shell" and e == "allow":
                m = re.fullmatch(r"analysts (\w+) ([\w-]+) \*", r)
                assert m, r
                allowed.add(m.groups())
        group = {(g, s) for g, subs in cli.PROFILE_GROUPS[role].items() if subs for s in subs}
        assert allowed == group, (role, allowed ^ group)


def test_the_analyst_cannot_record_a_verdict_and_counsel_cannot_edit_a_thesis():
    analyst, counsel = load("analyst")["rules"], load("counsel")["rules"]
    assert shell(analyst, "analysts counsel record 1 --version 1 --hash h") == "deny"
    for cmd in ("draft", "revise 1", "request-counsel 1", "withdraw 1", "shelve 1"):
        assert shell(counsel, f"analysts thesis {cmd}") == "deny"
    assert shell(counsel, "analysts report save --kind k --title t") == "deny"


# ---- mutation checks: widen a role by one rule and the matrix test must notice -----------------------------------------
@pytest.mark.parametrize("mutation", [
    ("analyst", ("shell", "analysts counsel record *", "allow")),
    ("analyst", ("shell", "analysts operator *", "allow")),
    ("analyst", ("shell", "*", "allow")),
    ("analyst", ("websearch", "*", "allow")),
    ("analyst", ("edit", "*", "allow")),
    ("analyst", ("skill", "*", "allow")),
    ("counsel", ("shell", "analysts thesis draft *", "allow")),
    ("counsel", ("shell", "analysts thesis revise *", "allow")),
    ("counsel", ("shell", "analysts thesis request-counsel *", "allow")),
    ("counsel", ("shell", "analysts report save *", "allow")),
    ("counsel", ("webfetch", "*", "allow")),
    ("counsel", ("*", "*", "allow")),
    ("counsel", ("skill", "analyst", "allow")),
])
def test_mutation_a_widened_role_is_caught(mutation):
    role, rule = mutation
    assert violations(role, load(role)["rules"] + [rule]) != []


def test_mutation_removing_the_deny_all_rule_is_caught():
    for role in ("analyst", "counsel"):
        assert violations(role, load(role)["rules"][1:]) != []


def test_mutation_narrowing_the_role_is_caught_too():
    rules = [r for r in load("counsel")["rules"] if "record" not in r[1]]
    assert violations("counsel", rules) != []


# ---- the files themselves ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("role", ["analyst", "counsel"])
def test_frontmatter_is_v2_and_the_model_is_left_to_the_person(role):
    a = load(role)
    assert a["keys"] == ["description", "mode", "permissions"]
    assert "model:" not in a["head"].replace("--model", "").replace("agents.analyst.model", "")
    assert "adapted from bsdero/starry" in a["head"]
    for old in ("temperature", "tools:", "permission:", "maxSteps", "prompt:"):
        assert not re.search(rf"^{old}", a["head"], re.M)


@pytest.mark.parametrize("role", ["analyst", "counsel"])
def test_no_claude_dependency_and_no_order_power_in_the_prompt(role):
    text = (AGENTS / f"{role}.md").read_text()
    assert "claude -p" not in text and "Claude Code" not in text
    body = load(role)["body"]
    assert re.search(r"never place|never.*place", body) and "web" in body.lower()
    assert "waker" in body                                           # named only as a group the role must not run


def test_counsel_is_told_to_use_the_declared_identity_and_the_frozen_hash():
    body = load("counsel")["body"]
    assert "different vendor" in body and "hash" in body and "Do not write `model` or `vendor`" in body


def test_the_analyst_asks_counsel_only_through_the_defined_path():
    body = load("analyst")["body"]
    assert "analysts thesis request-counsel" in body and "veto" in body and "cannot record" in body


def test_agent_bodies_do_not_copy_the_skills():
    skill_lines = set()
    for sk in ("analyst", "thesis"):
        skill_lines |= {l.strip() for l in (ROOT / "skills" / sk / "SKILL.md").read_text().splitlines() if len(l.strip()) >= 60}
    for role in ("analyst", "counsel"):
        copied = [l.strip() for l in load(role)["body"].splitlines() if l.strip() in skill_lines]
        assert copied == []


def test_skills_are_loadable_by_opencode_directory_form():
    for sk in ("analyst", "thesis"):
        d = ROOT / "skills" / sk
        head = (d / "SKILL.md").read_text().split("---")[1]
        name = re.search(r"^name: (.+)$", head, re.M).group(1)
        assert name == sk == d.name and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) and len(name) <= 64
        assert re.search(r"^description: .{20,}", head, re.M)


def test_counsel_names_the_sample_flags_and_checks_the_user_idea_intake():
    body = load("counsel")["body"]
    assert "`no_min_sample`" in body and "`small_sample`" in body
    assert "no `sample` block" in body
    for word in ("interpretation", "assumptions", "premise"):
        assert word in body, word


def test_the_analyst_agent_restates_the_user_idea_and_treats_it_as_a_hypothesis():
    body = load("analyst")["body"].lower()
    assert "hypothesis" in body and "premise" in body and "never refuse" in body


def test_the_excess_return_stop_target_rule_is_stated_in_every_prompt_and_doc():
    """Pins the rule text on purpose: stop/target are optional for excess_return, required for return, and Counsel neither demands nor tolerates unjustified levels."""
    from analysts import waker
    for path in ("skills/thesis/SKILL.md", "docs/analyst.md"):          # canonical places; the rest only point to the thesis skill (deduped 2026-11-24)
        text = (ROOT / path).read_text()
        assert "excess_return" in text and "stop" in text and ("omit" in text.lower() or "optional" in text.lower()), path
    assert "never invent absolute levels" in (ROOT / "skills/thesis/SKILL.md").read_text()
    assert "`thesis` skill, field `stop` and `target`" in (ROOT / "agents/analyst.md").read_text()
    assert "`thesis` skill, field `stop` and `target`" in (ROOT / "skills/analyst/SKILL.md").read_text()
    assert "thesis skill's rule" in waker.TASKS["user_idea"]
    counsel = (ROOT / "agents/counsel.md").read_text()
    assert "absolute stop or target levels that its rationale does not justify" in counsel
    assert "never demand a stop or target from an `excess_return` thesis that omits them" in counsel
    assert "required" in counsel and "`return` thesis" in counsel
