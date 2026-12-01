"""The `evaluar-idea` skill and the prompt rules for levels and the call.

The skill's commands must parse with the real CLI and stay inside what an
interactive Analyst may run (no counsel, operator, filing, settings or
waker commands). The prompts must ask for measured levels, an explicit
recommendation and the earnings date, and Counsel must check them.
"""
import re
import shlex
from pathlib import Path

import pytest

from analysts import cli

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "evaluar-idea" / "SKILL.md"


def commands(text):
    """Every `analysts ...` command line of the skill's code blocks."""
    joined = text.replace("\\\n", " ")
    return [line.strip()[len("analysts "):] for line in joined.splitlines()
            if line.startswith("       analysts ")]


def test_frontmatter_matches_the_directory():
    head = SKILL.read_text().split("---")[1]
    name = re.search(r"^name: (.+)$", head, re.M).group(1)
    assert name == SKILL.parent.name == "evaluar-idea"
    assert re.search(r"^description: .{20,}", head, re.M)


def test_every_command_in_the_skill_parses():
    parser = cli.build_parser()
    found = commands(SKILL.read_text())
    assert len(found) >= 5
    for line in found:
        argv = [a.replace("ID", "1") for a in shlex.split(line)]
        parser.parse_args(argv)


def test_the_skill_names_the_whole_path():
    text = SKILL.read_text()
    for part in ("analysts idea submit", "analysts idea submit --pick", "analysts idea show", "analysts idea wait", "analysts idea card",
                 "counsel_not_ready", "send_again", "recommendation", "earnings", "wait_for", "avoid"):
        assert part in text, part


def test_the_session_never_writes_a_thesis_of_what_the_waker_reviews():
    """The user's decision (2026-11-30): the session stops when `idea submit` refuses. An accepted submission is always reviewed by the waker, so a
    thesis written in the session would be paid for a second time: the skill offers no such path."""
    text = SKILL.read_text()
    run = {tuple(shlex.split(c)[:2]) for c in commands(text)}
    assert run <= {("idea", "submit"), ("idea", "show"), ("idea", "wait"), ("idea", "card")}
    for gone in ("thesis draft", "thesis request-counsel", "analysts levels", "analysts study", "sesión interactiva el `trigger`"):
        assert gone not in text, gone
    flat = " ".join(text.split())
    assert "No redactes la tesis" in flat and "para" in flat


def test_the_skill_runs_no_other_roles_commands():
    text = SKILL.read_text()
    assert {shlex.split(c)[0] for c in commands(text)} == {"idea"}
    assert "settings set" not in text and "counsel record" not in text


def test_the_analyst_prompts_ask_for_levels_and_an_explicit_call():
    for path in ("agents/analyst.md", "skills/analyst/SKILL.md"):
        text = " ".join((ROOT / path).read_text().split())
        for part in ("get_levels", "recommendation", "earnings", "ATR",
                     "swing", "not a system default", "wait_for"):
            assert part in text, (path, part)
    assert "first-class" in (ROOT / "skills/analyst/SKILL.md").read_text()


def test_counsel_checks_levels_reward_to_risk_atr_and_earnings():
    text = " ".join((ROOT / "agents/counsel.md").read_text().split())
    for part in ("get_levels", "round numbers", "reward-to-risk", "ATR14",
                 "earnings.inside_window", "`recommendation`",
                 "edge_assessment"):
        assert part in text, part
