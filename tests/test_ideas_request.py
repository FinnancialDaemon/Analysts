""""Any ideas?": the Operator asks the Analyst for fresh ideas through the hub (topic ideas_request), the waker searches and sends the drafts to
Counsel, and the Operator waits for the answer (`idea request`, `idea show`, `idea wait`)."""
import copy
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from analysts import cli, contract, idea, waker, waker_store
from analysts.store import AnalystStore
from test_idea import FakeHub, TOKEN
from test_user_idea_counsel import Drafting, idea_thesis, states
from test_waker_engine import configure, engine
from test_cli import Run

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent.parent
REF_PAT = re.compile(r"^ask-\d{8}T\d{6}Z-[0-9a-f]{6}$")
RULE = {"match": {"topic": "ideas_request"}, "profile": "analyst", "template": "idea_search"}


def ask_event(eid, ref="ask-20261110T150000Z-abcdef", text="any ideas?"):
    return {"id": eid, "kind": "message", "source": "manual", "subject": "", "ref": ref, "event_time": "2026-11-10T15:00:00Z",
            "ingest_time": "2026-11-10T15:00:00Z", "payload": {"topic": "ideas_request", "origin": "user", "text": text}}


def own(valid, subject="NVDA"):
    c = copy.deepcopy(valid)
    c["origin"] = "analyst"
    c["subject"] = subject
    return c


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    yield s
    s.close()


# ---- the waker ------------------------------------------------------------------------------------------------------------
def test_template_and_topic_are_registered():
    assert "idea_search" in waker_store.TEMPLATES and "ideas_request" in contract.USER_TOPICS
    task = waker.TASKS["idea_search"]
    assert "analysts report save" in task and "origin analyst" in task and "never tracked or graded" in task
    assert task.format() == task


def test_request_wakes_at_once_even_with_a_debounce(store, clock, valid):
    configure(store, rule=False, debounce=300)
    store.add_rule(RULE)
    launch = Drafting(store, [own(valid)])
    e = engine(store, clock, launch)
    e.offer(ask_event(7, text="any ideas in semis?"))
    e.tick()
    assert states(store, launch.made) == ["submitted_to_counsel"]
    rows = [r for r in store.audit_rows() if r["decision"] == "counsel_requested"]
    assert [r["reason"] for r in rows] == ["idea_search_auto"]
    assert "any ideas in semis?" in launch.calls[0]["prompt"] and "fresh ideas" in launch.calls[0]["prompt"]


def test_request_prompt_carries_waiting_candidates(store, clock):
    store.add_candidate(subject="XLE", kind="top_rs", as_of="2026-11-09", facts={"rank": 1}, review_expires_at=None, actor="test")
    configure(store, rule=False)
    store.add_rule(RULE)
    launch = Drafting(store, [])
    e = engine(store, clock, launch)
    e.offer(ask_event(7))
    e.tick()
    assert "candidate 1 | subject XLE" in launch.calls[0]["prompt"] and waker.CANDIDATE_TASK.format() in launch.calls[0]["prompt"]


# ---- request, show, wait --------------------------------------------------------------------------------------------------
@pytest.fixture
def hub(monkeypatch):
    h = FakeHub()
    monkeypatch.setenv("EVENTHUB_PORT", str(h.port))
    yield h
    h.close()


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    sec = r.instance.secrets_dir
    sec.mkdir(parents=True)
    for name in ("eventhub-manual.token", "eventhub.token"):
        (sec / name).write_text(TOKEN + "\n")
        (sec / name).chmod(0o600)
    return r


def opened(run, clock):
    return AnalystStore(run.instance.db_path, clock)


def ready(run, clock, **settings):
    s = opened(run, clock)
    configure(s, rule=False, **settings)
    s.add_rule(RULE)
    s.set_configs([("launcher.counsel", ["/bin/true"]), ("vendor.analyst", "one"), ("vendor.counsel", "other"), ("model.counsel", "m")])
    return s


def put_on_hub(hub, eid=7):
    body = hub.posts[-1][2]
    hub.events.append({**ask_event(eid, ref=body["ref"], text=body["payload"]["text"])})
    return body["ref"]


def test_request_publishes_the_message(run, clock, hub, monkeypatch):
    ready(run, clock).close()
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    code, out, err = run("idea", "request", "algo en semis?", "--subject", "SMH")
    data = json.loads(out)
    assert code == 0 and err == "" and TOKEN not in out
    assert data["status"] == "sent" and REF_PAT.match(data["ref"]) and data["waker_running"] is False
    assert data["person_command"] == f"analysts waker start --token-file {run.instance.secrets_dir / 'waker.token'}"
    body = hub.posts[0][2]
    assert body["ref"] == data["ref"] and body["subject"] == "SMH" and body["kind"] == "message"
    assert body["payload"] == {"topic": "ideas_request", "origin": "user", "text": "algo en semis?"}


def test_request_without_words_and_too_long(run, clock, hub):
    ready(run, clock).close()
    assert run("idea", "request")[0] == 0
    assert hub.posts[0][2]["payload"]["text"] == "any ideas?"
    assert run("idea", "request", "x" * 513)[0] == 1 and len(hub.posts) == 1


def test_request_without_a_wake_rule_sends_nothing(run, clock, hub):
    s = opened(run, clock)
    configure(s, rule=False)
    s.close()
    code, out, _ = run("idea", "request")
    data = json.loads(out)
    assert code == 1 and data["status"] == "blocked" and data["reason"] == "no_rule" and not hub.posts
    assert data["person_command"] == "analysts waker rules add --topic ideas_request --profile analyst --template idea_search"


@pytest.mark.parametrize("settings, paused, reason", [({"max_daily_cost_usd": 0}, False, "max_daily_cost_usd"), ({}, True, "paused")])
def test_request_blocked_by_limits_or_pause_sends_nothing(run, clock, hub, settings, paused, reason):
    s = ready(run, clock)
    for k, v in settings.items():
        s.db.execute("UPDATE settings SET value=? WHERE name=?", (json.dumps(v), k))
    if paused:
        s.set_config("paused", True)
    s.close()
    code, out, _ = run("idea", "request")
    data = json.loads(out)
    assert code == 1 and data["status"] == "blocked" and data["reason"] == reason and not hub.posts
    if reason == "max_daily_cost_usd":
        assert data["spent_today_usd"] == 0.0 and data["max_daily_cost_usd"] == 0
        assert data["person_command"] == "analysts settings set max_daily_cost_usd N"


def test_request_succeeds_when_hourly_and_daily_wake_counts_are_exhausted(run, clock, hub):
    s = ready(run, clock, hour=1, day=1, cost=50, cap=5)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=50)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=50)
    s.close()
    code, out, _ = run("idea", "request", "any semis?")
    data = json.loads(out)
    assert code == 0 and data["status"] == "sent" and len(hub.posts) == 1
    assert data["spent_today_usd"] == 1.0 and data["max_daily_cost_usd"] == 5

    # even with zeroed wake-count settings, a person request still goes through
    s2 = opened(run, clock)
    for k in ("max_wakes_per_hour", "max_wakes_per_day"):
        s2.db.execute("UPDATE settings SET value='0' WHERE name=?", (k,))
    s2.close()
    hub.events.clear()
    code2, out2, _ = run("idea", "request", "zero caps")
    data2 = json.loads(out2)
    assert code2 == 0 and data2["status"] == "sent" and len(hub.posts) == 2
    assert data2["spent_today_usd"] == 1.0 and data2["max_daily_cost_usd"] == 5


def test_already_in_progress_returns_spending_and_cap(run, clock, hub):
    s = ready(run, clock, cost=75, cap=5)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=75)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=75)
    s.close()
    first = json.loads(run("idea", "request")[1])["ref"]
    put_on_hub(hub)
    code, out, _ = run("idea", "request", "again")
    data = json.loads(out)
    assert code == 0 and data["status"] == "already_in_progress" and data["ref"] == first and len(hub.posts) == 1
    assert data["spent_today_usd"] == 1.5 and data["max_daily_cost_usd"] == 5


def test_request_blocked_by_cost_cap_reports_spending_and_command(run, clock, hub):
    s = ready(run, clock, hour=100, day=100, cost=200, cap=5)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=200)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=200)
    s.close()
    code, out, _ = run("idea", "request")
    data = json.loads(out)
    assert code == 1 and not hub.posts
    assert data["status"] == "blocked" and data["reason"] == "max_daily_cost_usd"
    assert data["spent_today_usd"] == 4.0 and data["max_daily_cost_usd"] == 5
    assert data["person_command"] == "analysts settings set max_daily_cost_usd N"


def test_a_second_request_joins_the_one_in_progress(run, clock, hub):
    ready(run, clock).close()
    first = json.loads(run("idea", "request")[1])["ref"]
    put_on_hub(hub)
    data = json.loads(run("idea", "request", "again")[1])
    assert data["status"] == "already_in_progress" and data["ref"] == first and len(hub.posts) == 1


def test_a_finished_request_does_not_block_the_next(run, clock, hub):
    s = ready(run, clock)
    run("idea", "request")
    put_on_hub(hub)
    e = engine(s, clock, Drafting(s, []))
    e.offer(hub.events[-1])
    e.tick()
    s.close()
    assert json.loads(run("idea", "request")[1])["status"] == "sent" and len(hub.posts) == 2


def test_show_follows_the_request_to_counsel_and_done(run, clock, hub, valid):
    s = ready(run, clock)
    run("idea", "request")
    ref = put_on_hub(hub)

    def show():
        code, out, _ = run("idea", "show", ref)
        assert code == 0
        return json.loads(out)
    assert show()["status"] == "queued"
    before = s.draft(own(valid, "AMD"), author="analyst")          # older than the wake: not a result of it
    clock.advance(timedelta(minutes=1))
    launch = Drafting(s, [own(valid)])
    e = engine(s, clock, launch)
    e.offer(hub.events[-1])
    s.audit("launch", "attempt", profile="analyst", template="idea_search", event_ids=[7], cost_cents=0)
    assert show()["status"] == "analysing"
    e.tick()
    data = show()
    tid = launch.made[0]
    assert data["status"] == "with_counsel"
    assert [(t["id"], t["subject"], t["counsel"]) for t in data["theses"]] == [(tid, "NVDA", "pending")]
    assert before["id"] not in [t["id"] for t in data["theses"]]
    row = s.get(tid)
    s.counsel_verdict(tid, version=row["version"], content_hash=row["content_hash"], verdict="approve", concerns=[], reasoning="ok", model="m", vendor="v", actor="counsel")
    data = show()
    assert data["status"] == "done" and data["theses"][0]["counsel"] == "judged" and data["theses"][0]["verdict"] == "approve"
    assert data["theses"][0]["state"] == "approved_by_counsel"
    s.close()


def test_show_reports_nothing_found_with_the_reports(run, clock, hub):
    s = ready(run, clock)
    run("idea", "request")
    ref = put_on_hub(hub)

    def launch(argv, prompt, **kw):
        s.save_report(kind="sweep", title="sweep", body="nothing qualified", author="analyst")
        return 0, ""
    e = engine(s, clock, launch)
    e.offer(hub.events[-1])
    e.tick()
    s.close()
    data = json.loads(run("idea", "show", ref)[1])
    assert data["status"] == "done" and data["theses"] == []
    assert [r["kind"] for r in data["reports"]] == ["sweep"]


def test_show_reports_a_skipped_wake_and_a_stalled_counsel(run, clock, hub, valid):
    s = ready(run, clock, day=1, cost=300, cap=5)
    run("idea", "request")
    ref = put_on_hub(hub)
    launch = Drafting(s, [own(valid)])
    e = engine(s, clock, launch)
    e.offer(hub.events[-1])
    e.tick()
    e.tick()                                                        # the Counsel round meets the daily cost cap
    s.close()
    data = json.loads(run("idea", "show", ref)[1])
    assert data["status"] == "done" and data["theses"][0]["counsel"] == "stalled"
    assert data["theses"][0]["counsel_reason"] == "max_daily_cost_usd"


def test_wait_returns_at_once_when_nothing_can_happen(run, clock, hub):
    ready(run, clock).close()
    run("idea", "request")
    ref = put_on_hub(hub)
    code, out, _ = run("idea", "wait", ref, "--timeout", "100")
    data = json.loads(out)
    assert code == 0 and data["status"] == "queued" and data["waker_running"] is False and data["finished"] is False


def test_wait_polls_until_finished(run, clock, hub, monkeypatch):
    s = ready(run, clock)
    run("idea", "request")
    ref = put_on_hub(hub)
    monkeypatch.setattr(idea, "_waker_running", lambda instance: True)
    e = engine(s, clock, Drafting(s, []))
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        e.offer(hub.events[-1])
        e.tick()
    monkeypatch.setattr(idea.time, "sleep", sleep)
    data = json.loads(run("idea", "wait", ref, "--timeout", "100")[1])
    assert data["status"] == "done" and data["finished"] is True and len(sleeps) == 1
    assert len([g for g in hub.gets]) <= 2                          # the event is looked up once, not on every poll
    s.close()


def test_wait_gives_up_at_the_timeout(run, clock, hub, monkeypatch):
    ready(run, clock).close()
    run("idea", "request")
    ref = put_on_hub(hub)
    monkeypatch.setattr(idea, "_waker_running", lambda instance: True)
    code, out, _ = run("idea", "wait", ref, "--timeout", "0")
    assert code == 0 and json.loads(out)["finished"] is False


def test_wait_works_for_the_persons_own_idea(run, clock, hub, valid):
    s = ready(run, clock)
    s.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    ref = "idea-20261110T150000Z-abcdef"
    hub.events.append({**ask_event(9, ref=ref), "payload": {"topic": "idea", "origin": "user", "text": "x"}})
    e = engine(s, clock, Drafting(s, [idea_thesis(copy.deepcopy(valid), ref="event:9")]))
    e.offer(hub.events[-1])
    e.tick()
    s.close()
    data = json.loads(run("idea", "wait", ref, "--timeout", "0")[1])
    assert data["status"] == "with_counsel" and data["finished"] is False


# ---- the operator profile and its workspace ---------------------------------------------------------------------------------
def test_operator_profile_may_request_and_wait_but_not_run_the_waker():
    for sub in ("request", "wait"):
        assert cli.profile_allows("operator", "idea", sub)
    assert not cli.profile_allows("operator", "waker", "start")
    assert not cli.profile_allows("analyst", "idea", "request")


def test_settings_let_the_operator_ask_without_a_prompt():
    p = json.loads((ROOT / "agents/operator-settings.json").read_text())["permissions"]
    for rule in ("Bash(analysts idea request)", "Bash(analysts idea request *)", "Bash(analysts idea wait *)"):
        assert rule in p["allow"] and rule not in p["ask"] + p["deny"], rule
    assert "Bash(analysts idea submit *)" in p["ask"] and "Bash(analysts waker *)" in p["deny"]
    assert not any(r.startswith("Write(") for r in p["deny"])


@pytest.mark.parametrize("path", ["deploy/operator_workspace/CLAUDE.md", "skills/operator/SKILL.md"])
def test_operator_texts_ask_the_analyst_and_are_cordial(path):
    text = (ROOT / path).read_text()
    assert "analysts idea request" in text and "analysts idea wait" in text
    assert "let me contact the Analyst" in text and "cordial" in text
    assert "you cannot trigger analysis" not in text.lower() and "You cannot trigger analysis" not in text


@pytest.mark.parametrize("path", ["deploy/operator_workspace/CLAUDE.md", "skills/operator/SKILL.md"])
def test_operator_texts_agree_on_the_current_rules(path):
    """The workspace file and the skill are both read by the Operator: neither may lag the other."""
    text = (ROOT / path).read_text()
    assert 'idea request "' not in text and 'idea submit "' not in text and "idea request '" in text and "idea submit '" in text
    assert "single quotes" in text and "about 30 minutes" in text and "about 20 minutes" not in text
    for word in ("no_rule", "rule_shadowed", "paused", "max_daily_cost_usd", "spent_today_usd", "no_publish_token", "counsel_not_ready",
                 "hub_unreadable", "counsel_stalled", "lost", "warning", "person_command", "weekend", "market holiday", "closed market",
                 "last_bar_date", "max_wakes_per_hour", "max_wakes_per_day"):
        assert word in text, word


# ---- found in the person's first test: "paused" came back with no command, so the Operator went searching for one -------------
@pytest.mark.parametrize("running", [True, False])
def test_a_paused_waker_answers_with_the_command_that_lifts_it(run, clock, hub, monkeypatch, running):
    s = ready(run, clock)
    s.set_config("paused", True)
    s.close()
    monkeypatch.setattr(idea, "_waker_running", lambda instance: running)
    data = json.loads(run("idea", "request")[1])
    assert data["reason"] == "paused" and not hub.posts
    start = f"analysts waker start --token-file {run.instance.secrets_dir / 'waker.token'}"
    assert data["person_command"] == ("analysts waker resume" if running else f"analysts waker resume && {start}")


@pytest.mark.parametrize("path", ["deploy/operator_workspace/CLAUDE.md", "skills/operator/SKILL.md"])
def test_operator_texts_say_never_to_search_for_a_command(path):
    text = (ROOT / path).read_text()
    assert "the command in `person_command`" in text and "never search files for a command" in text
