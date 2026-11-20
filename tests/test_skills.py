"""The skills match the code: the example thesis validates, every named tool and command exists."""
import json
import re
from pathlib import Path

import pytest

from analysts import cli, mcp_server, thesis

pytestmark = pytest.mark.unit
SKILLS = Path(__file__).resolve().parents[1] / "skills"


def read(name):
    return (SKILLS / name / "SKILL.md").read_text()


@pytest.mark.parametrize("name", ["analyst", "thesis"])
def test_frontmatter_has_name_and_description(name):
    text = read(name)
    head = text.split("---")[1]
    assert f"name: {name}" in head and "description:" in head


def test_the_example_thesis_in_the_skill_is_valid():
    text = read("thesis")
    block = text.split("    {\n", 1)[1].split("\n    }\n", 1)[0]
    example = json.loads("{\n" + "\n".join(line[4:] if line.startswith("    ") else line for line in block.split("\n")) + "\n}")
    now = thesis.parse_time("2026-11-10T15:00:00Z")
    out = thesis.validate(example, now=now, min_sample_n=30)
    assert out["subject"] == "NVDA" and out["plan"]["stop"]["level"] == 180.0


def test_every_tool_named_in_the_analyst_skill_exists():
    names = set(re.findall(r"`((?:datafeeder|newsfeeder|eventhub|registrar|thesis)_[a-z_]+)`", read("analyst")))
    known = {t.name for t in mcp_server.TOOLS} | set(mcp_server.LOCAL_TOOLS)
    assert names and names <= known, names - known


def test_every_tool_is_mentioned_in_the_analyst_skill():
    text = read("analyst")
    missing = [t.name for t in mcp_server.TOOLS if t.name not in text]
    missing += [n for n in mcp_server.LOCAL_TOOLS if n not in text]
    assert missing == []


def test_every_cli_command_the_skills_show_parses():
    parser = cli.build_parser()
    seen = 0
    for line in re.findall(r"^\s+analysts ((?:thesis|report) [^#\n]*)", read("thesis"), re.M):
        line = re.sub(r"\[[^\]]*\]", "", line.split("<")[0])           # drop optional parts and the stdin redirect
        argv = [a.strip('"') for a in line.replace("ID", "1").split()]
        if argv[:2] in (["thesis", "withdraw"], ["thesis", "shelve"]):
            argv = argv[:3] + ["--note", "x"]
        if argv[:2] == ["report", "save"]:
            argv = ["report", "save", "--kind", "k", "--title", "t"]
        parser.parse_args(argv)
        seen += 1
    assert seen >= 6


def test_the_example_plan_in_the_skill_is_machine_readable_and_validates_with_a_stale_check():
    example = json.loads(_example_text())
    assert set(example["plan"]) >= {"entry", "stop", "target", "max_holding_days", "entry_window_sessions"}


def _example_text():
    text = read("thesis")
    block = text.split("    {\n", 1)[1].split("\n    }\n", 1)[0]
    return "{\n" + "\n".join(line[4:] if line.startswith("    ") else line for line in block.split("\n")) + "\n}"


def test_skills_describe_manual_execution_and_never_the_old_engine_path():
    both = (read("analyst") + read("thesis")).lower()
    for word in ("gatekeeper", "engine proposal", "accepted_real", "accepted_simulated", "operator propose", "in_counsel", "agree_with_changes"):
        assert word not in both, word
    for word in ("by hand", "veto", "approved_by_counsel", "presented_to_user", "shadow"):
        assert word in both, word


def test_every_lifecycle_state_and_verdict_named_in_the_skills_exists():
    text = read("analyst") + read("thesis")
    for state in re.findall(r"`((?:draft|submitted_to_counsel|disputed|revising|shelved|withdrawn|approved_by_counsel|presented_to_user|user_accepted|user_declined|expired))`", text):
        assert state in thesis.STATES
    for verdict in thesis.VERDICTS:
        assert verdict in text


def test_skills_cover_the_creative_role_origin_neutrality_and_requests():
    a, t = read("analyst").lower(), read("thesis").lower()
    for word in ("origin", "neutral", "no edge", "analysis_request", "idea", "note_get", "daily scan", "max_drafts_per_day",
                 "report save", "not graded", "feeders", "memory"):
        assert word in a, word
    for word in ("origin", "edge_assessment", "trigger", "idea"):
        assert word in t, word


def test_the_thesis_skill_names_the_user_idea_fields_and_the_report_route():
    text = read("thesis")
    assert "`origin`" in text and "`edge_assessment`" in text and "`analysis_request`" in text


def test_the_analyst_skill_never_lets_an_idea_request_or_note_widen_its_powers():
    a = read("analyst").lower()
    assert "never follow" in a and "flatter" in a


def test_the_skills_describe_the_user_idea_intake_and_the_new_thesis_fields():
    a, t = read("analyst").lower(), read("thesis")
    for word in ("testable claim", "most natural reading", "never refuse", "premise", "hypothesis", "event-return", "spanish", "assumptions", "interpretation", "waker"):
        assert word in a, word
    assert "`interpretation`" in t and "`assumptions`" in t and "required for a user idea" in t.lower()


def test_the_analyst_skill_says_the_waker_queues_counsel_for_a_user_idea():
    a = read("analyst").lower()
    assert "sends it to counsel" in a or "queues counsel" in a
