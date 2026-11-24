"""`analysts operator ideas`, the Operator skill and settings, the
launchers, the nightly script and the docs for idea candidates."""
import json
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from analysts import candidates, cli
from analysts.store import AnalystStore
from test_cli import Run, verdict_json
from test_candidates import RC3, TOP1, seed, signals
from test_radar_cron_script import SCRIPT, _env, _run

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
REAL = Path("/Users/example/agentic_trading")
COPY = REAL / "design_docs/real_instance_copy"
MONEY = ("shares", "capital", "broker", "max_loss", "exposure", "budget",
         "titulos", "títulos")


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    return r


def j(res):
    assert res[0] == 0, res[2]
    return json.loads(res[1])


def vetted(run, clock, valid, cid, subject, action="enter", verdict="approve",
           **extra):
    """Candidate `cid` linked to a fresh thesis that Counsel decided."""
    clock.advance(timedelta(minutes=5))
    valid["success"]["metric"] = "return"
    valid.update(subject=subject, recommendation={
        "action": action, "reason": "numeros"}, **extra)
    if action == "wait":
        valid["recommendation"]["wait_for"] = "cierre sobre 190"
    valid["trigger"] = {"kind": "candidate", "ref": str(cid)}
    t = j(run("thesis", "draft", stdin=json.dumps(valid)))
    j(run("candidate", "review", str(cid), "--verdict", "thesis",
          "--thesis", str(t["id"]), "--reason", "otro nombre del sector"))
    h = j(run("thesis", "request-counsel", str(t["id"])))["content_hash"]
    j(run("counsel", "record", str(t["id"]), "--version", "1", "--hash", h,
          stdin=verdict_json(verdict, [] if verdict == "approve" else ["c"])))
    return t["id"]


def queue(run, clock):
    s = AnalystStore(run.instance.db_path, clock)
    seed(s, clock)
    signals(s, RC3, TOP1)
    s.close()
    return j(run("radar", "enqueue"))


def ideas(run, *extra):
    return j(run("operator", "ideas", "--json", *extra))


def test_no_ideas_says_so_with_the_counts(run, clock):
    queue(run, clock)
    out = ideas(run)
    assert out["ideas"] == [] and out["no_lo_recomendamos"] == []
    assert out["counts"]["queued"] == 3 and out["counts"]["under_review"] == 3
    assert "0 ideas vetted" in out["header"]
    text = run("operator", "ideas")[1]
    assert "Ninguna idea vetada" in text and "3 en cola" in text


def test_a_vetted_idea_is_listed_with_everything_but_money(run, clock, valid):
    queue(run, clock)
    run("settings", "capital", "IBKR", "1000", "USD")
    run("settings", "set", "vetted_idea_ttl_days", "3")
    tid = vetted(run, clock, valid, 1, "NVDA")
    out = ideas(run)
    (i,) = out["ideas"]
    assert i["candidate_id"] == 1 and i["subject"] == "AAA"
    assert i["kind"] == "rank_change" and i["facts"]["rank_change"] == 4
    assert i["thesis_id"] == tid and i["thesis_subject"] == "NVDA"
    assert i["stance"] == "recommended"
    assert i["counsel"]["verdict"] == "approve"
    assert i["rr"] is not None and i["stop_distance_pct"] < 0
    assert i["target_distance_pct"] > 0 and "base_rate" in i
    assert i["earnings"]["status"] == "unknown"
    assert "earnings_unknown" in i["warnings"]
    assert i["hours_left"] == 72.0
    assert out["counts"]["vetted_listed"] == 1
    assert out["counts"]["vetted_today"] == 1
    assert out["counts"]["under_review"] == 2
    assert out["text_trust"]["reason"] == "llm_authored"
    assert out["text_trust"]["facts"].startswith("outside")
    blob = (json.dumps(out) + run("operator", "ideas")[1]).lower()
    for word in MONEY:
        assert word not in blob, word
    assert "1000" not in blob


def test_avoid_is_listed_apart_not_hidden(run, clock, valid):
    queue(run, clock)
    vetted(run, clock, valid, 1, "NVDA", action="avoid")
    out = ideas(run)
    assert out["ideas"] == [] and len(out["no_lo_recomendamos"]) == 1
    assert out["no_lo_recomendamos"][0]["no_recommend"].startswith(
        "NO LO RECOMENDAMOS")
    text = run("operator", "ideas")[1]
    assert "NO LO RECOMENDAMOS (se listan aparte" in text


def test_wait_stays_in_the_list_with_its_text(run, clock, valid):
    queue(run, clock)
    vetted(run, clock, valid, 1, "NVDA", action="wait")
    (i,) = ideas(run)["ideas"]
    assert i["stance"] == "wait" and "ESPERAR" in i["no_recommend"]


def test_disputed_and_unlinked_candidates_are_not_ideas(run, clock, valid):
    queue(run, clock)
    run("settings", "set", "max_counsel_rounds", "1")
    vetted(run, clock, valid, 1, "NVDA", verdict="reject")
    out = ideas(run)
    assert out["ideas"] == []
    assert j(run("candidate", "show", "1"))["state"] == "drop"


def test_expired_vetted_ideas_leave_the_list(run, clock, valid):
    queue(run, clock)
    run("settings", "set", "vetted_idea_ttl_days", "2")
    vetted(run, clock, valid, 1, "NVDA")
    clock.advance(timedelta(days=2, minutes=10))
    out = ideas(run)                         # due, even before expire-due
    assert out["ideas"] == []
    j(run("candidate", "expire-due"))
    assert ideas(run)["counts"]["expired"] == 1


def test_accepted_or_declined_ideas_are_not_offered_again(run, clock,
                                                          valid):
    queue(run, clock)
    tid = vetted(run, clock, valid, 1, "NVDA")
    j(run("operator", "present", str(tid)))
    assert len(ideas(run)["ideas"]) == 1          # presented: still open
    j(run("operator", "decide", str(tid), "--decision", "user_declined"))
    assert ideas(run)["ideas"] == []


def test_the_idea_listing_is_read_only(run, clock, valid):
    queue(run, clock)
    vetted(run, clock, valid, 1, "NVDA")
    path = run.instance.db_path
    before = path.read_bytes()
    run("operator", "ideas", "--json")
    assert path.read_bytes() == before


def test_the_operator_profile_gets_ideas_and_cards_stay_money_blind(
        run, clock, valid, monkeypatch):
    queue(run, clock)
    tid = vetted(run, clock, valid, 1, "NVDA")
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    assert len(ideas(run)["ideas"]) == 1
    code, out, err = run("thesis", "card", str(tid), "--no-money")
    assert code == 0, err


# ---- the Operator skill and its workspace ---------------------------------
SKILL = (ROOT / "skills/operator/SKILL.md").read_text()


def test_the_skill_handles_any_ideas():
    assert "analysts operator ideas --json" in SKILL
    for phrase in ("any ideas", "hoy traigo", "No lo recomendamos",
                   "thesis card ID --no-money", "never invent",
                   "cannot trigger", "still queued"):
        assert phrase.lower() in SKILL.lower(), phrase
    flow = SKILL.split("## Flow A")[1].split("1. Get the live")[0]
    assert "operator ideas" in flow


def test_the_skill_never_offers_money_before_go():
    section = SKILL.split("## Ideas the Analyst vetted")[1].split("\n## ")[0]
    assert "operator plan" not in section.replace("never", "")
    assert "--no-money" in section


def test_the_ideas_command_in_the_skill_parses_in_the_operator_profile():
    parser = cli.build_parser()
    args = parser.parse_args(["operator", "ideas", "--json"])
    assert cli.profile_allows("operator", args.cmd, args.sub)


def settings_json(path):
    return json.loads(Path(path).read_text())


def test_operator_settings_allow_ideas_and_keep_the_money_asks():
    s = settings_json(ROOT / "agents/operator-settings.json")["permissions"]
    for rule in ("Bash(analysts operator ideas)",
                 "Bash(analysts operator ideas *)",
                 "Bash(analysts candidate list)",
                 "Bash(analysts candidate show *)"):
        assert rule in s["allow"], rule
    for rule in ("Bash(analysts operator plan *)",
                 "Bash(analysts operator decide *)"):
        assert rule in s["ask"], rule
    assert "Bash(analysts report save *)" in s["deny"]
    assert "Bash(analysts candidate review *)" in s["deny"]
    assert "Bash(analysts candidate expire-due *)" in s["deny"]
    assert not any("ideas" in r for r in s["ask"] + s["deny"])


def test_the_workspace_claude_md_mentions_ideas():
    text = (COPY / "operator_workspace/CLAUDE.md").read_text()
    assert "operator ideas" in text and "any ideas" in text.lower()


# ---- the launchers, the nightly script ------------------------------------
LAUNCHERS = (REAL / "pilot_s7/launchers/analyst_launcher.sh",
             COPY / "analysts_bin/analyst_launcher.sh",
             ROOT / "deploy/launchers/analyst_launcher.sh")


@pytest.mark.parametrize("path", LAUNCHERS)
def test_the_analyst_launcher_may_review_but_not_expire(path):
    text = path.read_text()
    for rule in ("Bash(analysts candidate review *)",
                 "Bash(analysts candidate list *)",
                 "Bash(analysts candidate show *)"):
        assert rule in text, rule
    assert "candidate expire-due" not in text.split("DENY=")[0]
    assert "analysts candidate" in text.split("ALLOW=")[0]
    assert subprocess.run(["bash", "-n", str(path)]).returncode == 0


def test_the_old_launcher_copies_agree():
    assert LAUNCHERS[0].read_text() == LAUNCHERS[1].read_text()


def test_the_deploy_launcher_keeps_the_allow_and_deny_lines():
    def rules(p):
        return [x for x in p.read_text().splitlines()
                if x.startswith(("ALLOW=", "DENY="))]
    assert rules(LAUNCHERS[2]) == rules(LAUNCHERS[1])


def test_the_analyst_agent_file_lists_the_candidate_commands():
    text = (ROOT / "agents/analyst.md").read_text()
    for sub in ("review", "list", "show"):
        rule = f'resource: "analysts candidate {sub} *", effect: allow'
        assert rule in text, sub


def test_the_analyst_skill_names_the_candidate_flow():
    text = (ROOT / "skills/analyst/SKILL.md").read_text()
    assert "candidate_list" in text and "candidate review" in text
    assert "only code" in text.lower()


def test_the_nightly_script_enqueues_and_expires(tmp_path):
    env, home = _env(tmp_path)
    assert _run(env).returncode == 0
    calls = (tmp_path / "analysts_calls").read_text()
    assert "radar enqueue" in calls and "candidate expire-due" in calls
    assert "waker candidates" not in calls          # the person's choice
    order = [calls.index(x) for x in ("radar run", "radar digest",
                                      "radar enqueue",
                                      "candidate expire-due")]
    assert order == sorted(order)


def test_expiry_still_runs_when_the_radar_dependency_is_down(tmp_path):
    env, home = _env(tmp_path, feeder=False)
    assert _run(env).returncode != 0
    calls = (tmp_path / "analysts_calls").read_text()
    assert "candidate expire-due" in calls and "radar enqueue" not in calls
    assert SCRIPT.exists()


# ---- docs ------------------------------------------------------------------
def test_docs_have_the_section_and_a_labelled_example():
    text = (ROOT / "docs/analyst.md").read_text()
    sec = text.split("## 21. Idea candidates")[1]
    for word in ("candidate_signals", "candidate_review_ttl_hours",
                 "vetted_idea_ttl_days", "max_candidates_per_day",
                 "waker candidates", "operator ideas", "expire-due"):
        assert word in sec, word
    assert "example, not a recommendation" in sec
    ex = re.search(r"candidate_signals '(\[.*?\])'", sec)
    assert ex and candidates.validate_signals(json.loads(ex.group(1)))


def test_the_settings_help_names_no_shipped_default():
    from analysts import store
    for n in candidates.SETTING_NAMES:
        assert "unset" in store.SETTINGS[n][1]
