"""`analysts waker ...` at the CLI: the person's politics, no defaults, nothing shipped enabled, nothing printed that is secret."""
import json

import pytest

from analysts import cli
from analysts.store import AnalystStore
from test_cli import Run

pytestmark = pytest.mark.unit


@pytest.fixture
def run(tmp_path, clock):
    return Run(tmp_path, clock)


def j(res):
    assert res[0] == 0, res[2]
    return json.loads(res[1])


def test_nothing_is_set_or_enabled_on_a_new_install(run):
    st = j(run("waker", "status"))
    assert st["rules"] == 0 and st["launcher_set"] is False and st["lens_set"] is False and st["paused"] is False and st["running"] is False
    assert set(st["settings"].values()) == {None}
    assert j(run("waker", "rules", "list")) == {"rules": []}
    assert j(run("waker", "launcher", "show")) == {"launcher": None}
    assert j(run("waker", "audit")) == {"audit": []}


def test_rules_add_list_remove(run):
    r = j(run("waker", "rules", "add", "--topic", "idea", "--profile", "analyst", "--template", "user_idea", "--note", "example, not a recommendation"))
    assert r["added"]["id"] == 1 and r["added"]["match"] == {"topic": "idea"}
    j(run("waker", "rules", "add", "--kind", "bar", "--subject", "nvda", "--source", "datafeeder", "--profile", "analyst", "--template", "event_digest"))
    rules = j(run("waker", "rules", "list"))["rules"]
    assert [x["id"] for x in rules] == [1, 2] and rules[1]["match"] == {"kind": "bar", "source": "datafeeder", "subject": "NVDA"}
    assert j(run("waker", "rules", "remove", "1")) == {"removed": 1}
    assert [x["id"] for x in j(run("waker", "rules", "list"))["rules"]] == [2]
    assert run("waker", "rules", "remove", "1")[0] == 1


def test_a_rule_needs_a_match_field_and_a_valid_profile_and_template(run):
    assert run("waker", "rules", "add", "--profile", "analyst", "--template", "user_idea")[0] == 1
    with pytest.raises(SystemExit):
        run("waker", "rules", "add", "--topic", "idea", "--profile", "counsel", "--template", "user_idea")
    with pytest.raises(SystemExit):
        run("waker", "rules", "add", "--topic", "idea", "--profile", "analyst", "--template", "daily_scan")
    assert run("waker", "rules", "add", "--topic", "Bad Topic", "--profile", "analyst", "--template", "user_idea")[0] == 1


def test_launcher_set_show_clear_keeps_the_arguments_without_a_shell(run):
    out = j(run("waker", "launcher", "set", "--", "claude", "-p", "--mcp-config", "/x/mcp.json"))
    assert out["launcher"] == ["claude", "-p", "--mcp-config", "/x/mcp.json"]
    assert j(run("waker", "launcher", "show"))["launcher"] == out["launcher"]
    assert j(run("waker", "launcher", "clear"))["launcher"] is None
    assert run("waker", "launcher", "set")[0] == 1


def test_lens_set_records_name_and_version_and_refuses_a_missing_file(run, tmp_path):
    f = tmp_path / "lens.txt"
    f.write_text("my lens")
    out = j(run("waker", "lens", "set", str(f)))
    assert out["name"] == "lens" and len(out["version"]) == 12 and out["lens_file"] == str(f)
    assert j(run("waker", "lens", "show"))["lens_file"] == str(f)
    assert run("waker", "lens", "set", str(tmp_path / "nope"))[0] == 1
    assert j(run("waker", "lens", "clear"))["lens_file"] is None


def test_pause_and_resume_are_recorded_in_the_settings_history(run):
    assert j(run("waker", "pause")) == {"paused": True} and j(run("waker", "status"))["paused"] is True
    assert j(run("waker", "resume")) == {"paused": False} and j(run("waker", "status"))["paused"] is False
    st = AnalystStore(run.instance.db_path, run.clock)
    rows = st.db.execute("SELECT before, after, actor FROM settings_history WHERE name='waker.paused' ORDER BY id").fetchall()
    st.close()
    assert [(r["after"], r["actor"]) for r in rows] == [("true", "person"), ("false", "person")]


def test_scan_queues_once_per_day_and_warns_when_no_waker_runs(run):
    code, out, err = run("waker", "scan")
    assert code == 0 and json.loads(out) == {"queued": True, "scan_id": 1, "waker_running": False} and "no waker is running" in err
    assert json.loads(run("waker", "scan")[1])["queued"] is False
    assert j(run("waker", "status"))["pending_scans"] == [1]


def test_the_new_limits_are_person_settings_with_no_default(run):
    shown = j(run("settings", "show"))
    for k in ("debounce_seconds", "max_wakes_per_hour", "max_wakes_per_day", "wake_cost_cents", "max_daily_cost_usd"):
        assert shown[k] is None
    assert run("settings", "set", "debounce_seconds", "0")[0] == 0 and j(run("settings", "show"))["debounce_seconds"] == 0
    assert run("settings", "set", "max_wakes_per_hour", "0")[0] == 1


def test_help_labels_the_examples_and_the_group_is_the_persons(run):
    parser = cli.build_parser()
    text = parser.format_help()
    assert "waker" in text
    import argparse
    sub = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)][0].choices["waker"]
    helptext = sub.format_help() + "".join(a.format_help() for a in [c for x in sub._actions if isinstance(x, argparse._SubParsersAction) for c in x.choices.values()])
    assert helptext.count("example, not a recommendation") >= 1
    src = (__import__("pathlib").Path(cli.__file__)).read_text()
    assert src.count("example, not a recommendation") >= 2


def test_no_skill_gives_an_agent_the_waker_group():
    from pathlib import Path
    for p in (Path(cli.__file__).resolve().parents[2] / "skills").glob("*/SKILL.md"):
        text = p.read_text()
        if p.parent.name == "evaluar-idea":          # the one read-only exception: `analysts waker rules list` (duplicate-thesis check)
            text = text.replace("analysts waker rules list", "")
        assert "analysts waker" not in text
