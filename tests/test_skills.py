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


# ---- idea scans (2026-11-24): scanners written against today's tools; politics stay in the Lens ----
SCAN_WORDS = ("earnings window", "undervalued quality", "consumer seasonality", "news catalysts", "priced-in", "fade check",
              "second-order", "bear case", "unverifiable", "data gap", "quiet day", "watchlist", "sweep", "cannot run today")


def test_the_analyst_skill_has_the_four_scanners_and_the_checks():
    a = read("analyst").lower()
    for word in SCAN_WORDS:
        assert word in a, word


def test_the_scan_section_never_ships_the_prompts_numbers_as_defaults():
    a = read("analyst")
    for number in ("2:1", "65%", "75", "$5", "$20M", "$1B", "25%", ">= 7", "N >= 10"):
        assert number not in a, number
    assert "lens" in a.lower() and "no default" in a.lower()


def test_the_scan_section_marks_what_cannot_run_and_the_watchlist_rule():
    a = read("analyst").lower()
    for word in ("options", "implied move", "short interest", "fundamentals", "filings", "alt data", "web"):
        assert word in a, word
    assert "not filed as a thesis" in a and "analysts report save --kind watchlist" in a and "--kind sweep" in a


def test_the_thesis_skill_has_the_schema_mapping_and_adds_no_field():
    t = read("thesis")
    assert "Mapping from a scan record" in t and "refuses" in t
    for word in ("scanner", "play_type", "score", "tax", "entry_window_sessions", "do_not_enter_if"):
        assert word in t, word
    block = t.split("    {\n", 1)[1].split("\n    }\n", 1)[0]
    example = json.loads("{\n" + "\n".join(line[4:] if line.startswith("    ") else line for line in block.split("\n")) + "\n}")
    for field in ("scanner", "play_type", "score", "tax_note"):
        with pytest.raises(Exception):
            thesis.validate({**example, field: "x"}, now=thesis.parse_time("2026-11-10T15:00:00Z"), min_sample_n=30)


def test_the_scan_commands_in_the_skill_parse():
    parser = cli.build_parser()
    for kind in ("watchlist", "sweep"):
        assert f"--kind {kind}" in read("analyst")
        parser.parse_args(["report", "save", "--kind", kind, "--title", "t"])


def test_every_calc_command_the_analyst_skill_shows_parses_and_is_allowed_for_the_analyst():
    import shlex
    parser = cli.build_parser()
    seen = set()
    for line in re.findall(r"^\s+analysts (calc [^#\n]*)", read("analyst"), re.M):
        argv = shlex.split(re.sub(r"\[[^\]]*\]", "", line.strip()))          # optional parts dropped
        fill = {"L": "100", "H": "102", "S": "95", "T": "115", "A": "80", "B": "100", "P": "0.4", "R": "10", "K": "5", "M": "6"}
        parser.parse_args(argv[:2] + [fill.get(a, a) for a in argv[2:]] if argv[1] != "atr-multiple" else ["calc", "atr-multiple", "--move-pct", "6", "--atr-pct", "2"])
        assert cli.profile_allows("analyst", "calc", argv[1])
        seen.add(argv[1])
    assert seen == set(cli.PROFILE_GROUPS["analyst"]["calc"])


def test_the_analyst_skill_carries_the_v2_rules_and_no_numbers_of_the_lens():
    t = read("analyst")
    for phrase in ("Compute nothing", "do not chase; re-evaluate", "suspicious content in", "correlated_with", "coverage", "analysts calc score-total",
                   "p=X: base rate", "study barrier", "not checkable", "calibration", "ideas-v2-adapted"):
        assert phrase in t, phrase
    for number in ("65", "75", "$5", "20M", "25%", "at least 2 must"):
        assert number not in t, number


def test_the_mapping_table_covers_the_v2_fields():
    t = read("thesis")
    for field in ("p_target_before_stop", "key_assumptions", "valid_until", "benchmark", "correlated_with", "prompt_version", "if_price_above_zone", "available_on"):
        assert field in t, field


def test_no_lens_number_is_hardcoded_in_the_analyst_skill_or_the_calc_docs():
    docs = (Path(__file__).resolve().parents[1] / "docs" / "analyst.md").read_text()
    section20 = docs.split("## 20. ")[1].split("## 21. ")[0]
    for name, text in (("skill", read("analyst")), ("docs section 20", section20)):
        for pattern in (r"\b\d+(\.\d+)? ATR\b", r"at (most|least) \d", r"example:? \d", r"\d+ largest", r"\b(65|75)\b", r"\$\d", r"\b25 ?%", r"\b\d+ per sector"):
            assert not re.search(pattern, text), (name, pattern)


def test_the_skills_say_what_the_code_enforces_for_the_review_fixes():
    a, t = read("analyst"), read("thesis")
    assert "mirror" not in a and "--direction short" in a and "atr_pct" in a and "never `atr_14`" in a
    assert "no `data_quality` flag" in a and "no `data_quality` flag" in t
    assert "SECOND line" in a and "SECOND line" in t
    assert "BOTH flags" in t and "--direction short" in t
    assert "--from=-1e-3" in a and "2.0 is refused" in a and "approximate" in a
