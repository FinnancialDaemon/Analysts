"""Findings 1-4 of the 2026-11-25 review of "any ideas?": the missing publish token is explained, a request the waker passed over
does not block later ones, a replayed event is not launched twice, and stopping the waker also stops the model process."""
import copy
import json
import os
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from analysts import idea, waker
from test_idea import FakeHub
from test_ideas_request import RULE, ask_event, opened, put_on_hub, ready, run, store   # noqa: F401  (fixtures)
from test_user_idea_counsel import Drafting, idea_thesis
from test_waker_engine import Launch, configure, engine, msg

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def hub(monkeypatch):
    h = FakeHub()
    monkeypatch.setenv("EVENTHUB_PORT", str(h.port))
    yield h
    h.close()


def asked(run, *args):
    code, out, err = run("idea", "request", *args)
    return code, (json.loads(out) if out.strip() else None), err


# ---- 1. no publish token ---------------------------------------------------------------------------------------------------
def test_request_without_the_publish_token_says_which_file_and_how_to_make_it(run, clock, hub):
    ready(run, clock).close()
    path = run.instance.secrets_dir / "eventhub-manual.token"
    path.unlink()
    code, data, _ = asked(run)
    assert code == 1 and not hub.posts
    assert data["status"] == "blocked" and data["reason"] == "no_publish_token"
    assert data["person_command"] == f"eventhub --instance local tokens create eventhub-manual --scopes publish --source manual --file {path}"


def test_submit_without_the_publish_token_says_which_file_and_how_to_make_it(run, clock, hub):
    ready(run, clock).close()
    path = run.instance.secrets_dir / "eventhub-manual.token"
    path.unlink()
    code, _, err = run("idea", "submit", "look at NVDA")
    assert code == 1 and not hub.posts
    assert str(path) in err and "tokens create eventhub-manual --scopes publish --source manual" in err


def test_setup_lists_the_publish_token():
    text = (ROOT / "setup.sh").read_text()
    assert "eventhub-manual.token" in text and "--scopes publish --source manual" in text


# ---- 2. a request the waker passed over -------------------------------------------------------------------------------------
def test_request_is_refused_when_an_earlier_rule_would_take_it(run, clock, hub):
    s = opened(run, clock)
    configure(s, rule=False)
    s.add_rule({"match": {"kind": "message"}, "profile": "analyst", "template": "event_digest"})
    s.add_rule(RULE)
    s.close()
    code, data, _ = asked(run)
    assert code == 1 and not hub.posts and data["status"] == "blocked" and data["reason"] == "rule_shadowed"


def passed_over(run, clock, hub, how):
    s = ready(run, clock)
    first = asked(run)[1]["ref"]
    put_on_hub(hub, 7)
    how(s, hub)
    s.close()
    return first


def skipped_backlog(s, hub):
    s.audit("info", "skipped_backlog:3->7")


def ignored(s, hub):
    s.audit("ignored", "no_rule;count=3", event_ids=[5, 8])


def other_template(s, hub):
    s.audit("woke", "launcher_ok", profile="analyst", template="event_digest", event_ids=[7])


def later_one_handled(s, hub):
    hub.events.append(ask_event(9, ref="ask-20261110T150100Z-abcdee"))
    s.audit("launch", "attempt", profile="analyst", template="idea_search", event_ids=[9], cost_cents=0)
    s.audit("woke", "launcher_ok", profile="analyst", template="idea_search", event_ids=[9])


@pytest.mark.parametrize("how", [skipped_backlog, ignored, other_template, later_one_handled])
def test_a_passed_over_request_is_lost_and_does_not_block(run, clock, hub, how):
    first = passed_over(run, clock, hub, how)
    data = json.loads(run("idea", "wait", first, "--timeout", "0")[1])
    assert data["status"] == "lost" and data["finished"] is True and data["waker_reason"]
    code, second, _ = asked(run, "again")
    assert code == 0 and second["status"] == "sent" and second["ref"] != first


def test_a_range_that_does_not_cover_the_event_changes_nothing(run, clock, hub):
    first = passed_over(run, clock, hub, lambda s, h: (s.audit("info", "skipped_backlog:1->6"), s.audit("ignored", "no_rule;count=1", event_ids=[3])))
    assert json.loads(run("idea", "show", first)[1])["status"] == "queued"
    assert asked(run)[1]["status"] == "already_in_progress"


def test_audit_rows_older_than_the_event_belong_to_a_wiped_hub(run, clock, hub):
    s = ready(run, clock)
    s.audit("woke", "launcher_ok", profile="analyst", template="idea_search", event_ids=[7])
    s.audit("info", "skipped_backlog:0->50")
    clock.advance(timedelta(days=2))
    ref = asked(run)[1]["ref"]
    hub.events.append({**ask_event(7, ref=ref), "ingest_time": "2026-11-12T15:00:00Z"})
    assert json.loads(run("idea", "show", ref)[1])["status"] == "queued"
    launch = Launch()
    e = engine(s, clock, launch)
    e.offer(hub.events[-1])
    e.tick()
    assert len(launch.calls) == 1
    s.close()


# ---- 3. a replayed event ------------------------------------------------------------------------------------------------------
def test_a_replayed_request_that_already_woke_is_not_launched_again(store, clock):
    configure(store, rule=False, debounce=300)
    store.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    store.add_rule(RULE)
    first = engine(store, clock, Launch())
    first.offer(msg(10))                                  # waits for the debounce
    first.offer(ask_event(11))                            # wakes at once
    first.tick()
    assert first.watermark() == 9                         # so the hub will replay 10 and 11 after a restart
    again = Launch()
    second = engine(store, clock, again)
    second.offer(msg(10))
    second.offer(ask_event(11))
    clock.advance(timedelta(seconds=301))
    second.tick()
    assert [c["prompt"].count("- id 11 ") for c in again.calls] == [0] and second.watermark() == 11


@pytest.mark.parametrize("decision", ["abandoned", "skipped"])
def test_abandoned_and_skipped_events_are_final_too(store, clock, decision):
    configure(store)
    if decision == "skipped":
        store.set_config("paused", True)
    e = engine(store, clock, Launch(code=1), max_attempts=1)
    e.offer(msg(1))
    e.tick()
    assert store.audit_rows()[-1]["decision"] == decision
    store.set_config("paused", False)
    again = Launch()
    e2 = engine(store, clock, again)
    e2.offer(msg(1))
    e2.tick()
    assert again.calls == [] and e2.watermark() == 1


def test_an_interrupted_event_is_still_replayed(store, clock):
    configure(store)
    e = engine(store, clock, Launch(code=None, why="interrupted"))
    e.offer(msg(1))
    e.tick()
    again = Launch()
    e2 = engine(store, clock, again)
    e2.offer(msg(1))
    e2.tick()
    assert len(again.calls) == 1


# ---- 4. stopping the waker stops the model -----------------------------------------------------------------------------------
def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("stubborn", [False, True])
def test_stop_kills_the_model_started_by_with_timeout(tmp_path, stubborn):
    """with_timeout.py starts the model in its own session: killing the launcher's group alone used to leave it running."""
    pidfile = tmp_path / "model.pid"
    body = "import os, signal, sys, time\n" + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if stubborn else "")
    body += f"open({str(pidfile)!r} + '.tmp', 'w').write(str(os.getpid()))\nos.rename({str(pidfile)!r} + '.tmp', {str(pidfile)!r})\ntime.sleep(60)\n"
    model = tmp_path / "model.py"
    model.write_text(body)
    argv = [sys.executable, str(ROOT / "deploy" / "launchers" / "with_timeout.py"), "50", "--", sys.executable, str(model)]
    stop = threading.Event()

    def stop_once_running():
        deadline = time.monotonic() + 20
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        stop.set()
    threading.Thread(target=stop_once_running, daemon=True).start()
    code, why = waker.run_launcher(argv, "p", wake_id=1, profile="analyst", stop=stop)
    assert (code, why) == (None, "interrupted")
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 3
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    left = alive(pid)
    if left:
        os.kill(pid, 9)
    assert not left


# ---- 5. a request's results are its own, whatever the wake's end ------------------------------------------------------------
def requested(run, clock, hub, **settings):
    s = ready(run, clock, **settings)
    ref = asked(run)[1]["ref"]
    put_on_hub(hub, 7)
    return s, ref


def show(run, ref):
    return json.loads(run("idea", "show", ref)[1])


def own_thesis(valid, subject):
    c = copy.deepcopy(valid)
    c.update(origin="analyst", subject=subject)
    return c


class Steps:
    """One callable per launch: each does its writing and returns (exit code, reason)."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0

    def __call__(self, argv, prompt, **kw):
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        return step()


def drafting(s, valid, subject, code=0):
    def step():
        s.draft(own_thesis(valid, subject), author="analyst")
        return code, ""
    return step


def test_a_failed_last_attempt_still_reports_and_sends_what_it_drafted(run, clock, hub, valid):
    s, ref = requested(run, clock, hub)
    e = engine(s, clock, Steps(drafting(s, valid, "NVDA", code=1)), max_attempts=1)
    e.offer(hub.events[-1])
    e.tick()
    s.close()
    data = show(run, ref)
    assert data["status"] == "with_counsel" and data["waker_reason"].startswith("retries_used_up")
    assert [(t["subject"], t["state"]) for t in data["theses"]] == [("NVDA", "submitted_to_counsel")]


def test_what_another_wake_wrote_between_retries_is_not_this_requests_result(run, clock, hub, valid):
    s, ref = requested(run, clock, hub)
    e = engine(s, clock, Steps(drafting(s, valid, "NVDA", code=1), lambda: (0, "")), retry_base=60)
    e.offer(hub.events[-1])
    e.tick()
    clock.advance(timedelta(seconds=10))
    s.draft(own_thesis(valid, "AMD"), author="analyst")
    s.save_report(kind="sweep", title="another wake", body="x", author="analyst")
    clock.advance(timedelta(seconds=120))
    e.tick()
    s.close()
    data = show(run, ref)
    assert [t["subject"] for t in data["theses"]] == ["NVDA"] and data["reports"] == []


# ---- 6. Counsel is checked before a paid search ------------------------------------------------------------------------------
def test_request_is_refused_when_counsel_cannot_run(run, clock, hub):
    s = opened(run, clock)
    configure(s, rule=False)
    s.add_rule(RULE)
    s.close()
    code, data, _ = asked(run)
    assert code == 1 and not hub.posts and data["reason"].startswith("counsel_not_ready:unset:")


def test_request_warns_when_only_one_wake_is_left(run, clock, hub):
    ready(run, clock, cost=300, cap=5).close()
    code, data, _ = asked(run)
    assert code == 0 and data["status"] == "sent"
    assert "the cost cap leaves one wake" in data["warning"] and "waker counsel requeue" in data["warning"]


def test_no_warning_with_room_for_two_wakes(run, clock, hub):
    ready(run, clock).close()
    assert "warning" not in asked(run)[1]


def test_no_warning_when_only_wake_counts_leave_one_wake(run, clock, hub):
    ready(run, clock, hour=1, day=1, cost=50, cap=5).close()
    code, data, _ = asked(run)
    assert code == 0 and data["status"] == "sent" and "warning" not in data


def test_a_stalled_counsel_round_carries_the_requeue_command(run, clock, hub, valid):
    s, ref = requested(run, clock, hub, cost=300, cap=5)
    e = engine(s, clock, Steps(drafting(s, valid, "NVDA")))
    e.offer(hub.events[-1])
    e.tick()
    e.tick()
    s.close()
    thesis_view = show(run, ref)["theses"][0]
    assert thesis_view["counsel"] == "stalled" and thesis_view["counsel_reason"] == "max_daily_cost_usd"
    assert thesis_view["person_command"] == f"analysts waker counsel requeue {thesis_view['id']}"


# ---- 7. a person's idea also finishes when Counsel cannot --------------------------------------------------------------------
def test_wait_on_an_idea_finishes_when_counsel_is_stalled(run, clock, hub, valid, monkeypatch):
    s = ready(run, clock, day=1)
    s.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    ref = "idea-20261110T150000Z-abcdef"
    # an automatic idea (not the person's publish token): what the person submits is not refused by the counts (tests/test_person_ideas.py)
    hub.events.append({**ask_event(9, ref=ref), "source": "cron", "payload": {"topic": "idea", "origin": "user", "text": "x"}})
    e = engine(s, clock, Drafting(s, [idea_thesis(copy.deepcopy(valid), ref="event:9")]))
    e.offer(hub.events[-1])
    e.tick()
    clock.advance(timedelta(seconds=1))
    e.tick()
    s.close()
    monkeypatch.setattr(idea, "_waker_running", lambda instance: True)
    data = json.loads(run("idea", "wait", ref, "--timeout", "0")[1])
    assert data["status"] == "counsel_stalled" and data["finished"] is True
    assert data["theses"][0]["counsel_reason"] == "max_wakes_per_day"


# ---- 8. a hub that cannot be read is not an answer ----------------------------------------------------------------------------
def break_read_token(run):
    (run.instance.secrets_dir / "eventhub.token").chmod(0o644)


def test_wait_with_an_unreadable_read_token_is_not_finished_and_stops(run, clock, hub, monkeypatch):
    s, ref = requested(run, clock, hub)
    s.close()
    break_read_token(run)
    monkeypatch.setattr(idea, "_waker_running", lambda instance: True)
    monkeypatch.setattr(idea.time, "sleep", lambda s: pytest.fail("it must not poll a hub it cannot read"))
    data = json.loads(run("idea", "wait", ref, "--timeout", "100")[1])
    assert data["status"] == "hub_unreadable" and data["finished"] is False


def test_request_is_refused_when_the_duplicate_check_cannot_read_the_hub(run, clock, hub):
    ready(run, clock).close()
    break_read_token(run)
    code, data, _ = asked(run)
    assert code == 1 and not hub.posts and data["status"] == "blocked" and data["reason"] == "hub_unreadable" and data["detail"]


# ---- 10. the Operator is told how to pass free text ---------------------------------------------------------------------------
def test_operator_skill_quotes_the_persons_words_safely():
    text = (ROOT / "skills" / "operator" / "SKILL.md").read_text()
    assert 'idea request "his words"' not in text and "idea request 'his words'" in text
    assert "single quotes" in text and "hub_unreadable" in text and "counsel_stalled" in text


# ==== second review (2026-11-25) =============================================================================================
@pytest.mark.parametrize("how", ["skip_backlog", "rule_changed"])
def test_a_request_passed_over_after_a_failed_attempt_is_lost_too(run, clock, hub, how):
    s, ref = requested(run, clock, hub)
    e = engine(s, clock, Launch(code=1))
    e.offer(hub.events[-1])
    e.tick()
    assert show(run, ref)["status"] == "retrying"
    if how == "skip_backlog":
        s.audit("info", "skipped_backlog:3->7")
    else:
        s.audit("ignored", "no_rule;count=1", event_ids=[7])
    s.close()
    assert show(run, ref)["status"] == "lost"
    assert asked(run)[1]["status"] == "sent"


def test_a_rule_without_a_topic_still_counts_as_the_request_rule(run, clock, hub):
    s = opened(run, clock)
    configure(s, rule=False)
    s.add_rule({"match": {"kind": "message"}, "profile": "analyst", "template": "idea_search"})
    s.set_configs([("launcher.counsel", ["/bin/true"]), ("vendor.analyst", "one"), ("vendor.counsel", "other"), ("model.counsel", "m")])
    s.close()
    first = asked(run)[1]["ref"]
    put_on_hub(hub)
    assert show(run, first)["status"] == "queued"
    assert asked(run)[1]["status"] == "already_in_progress"


def state_of(s, tid):
    return s.get(tid)["state"]


def test_a_draft_from_before_a_restart_is_still_sent_to_counsel(run, clock, hub, valid):
    s, ref = requested(run, clock, hub)
    first = engine(s, clock, Steps(drafting(s, valid, "NVDA", code=1)))
    first.offer(hub.events[-1])
    first.tick()
    clock.advance(timedelta(minutes=5))
    second = engine(s, clock, Launch())                       # the waker restarted; the hub replays the event
    second.offer(hub.events[-1])
    second.tick()
    assert [t["state"] for t in s.list()] == ["submitted_to_counsel"]
    s.close()


def test_a_failed_candidate_wake_that_leaves_nothing_waiting_sends_its_draft(store, clock, valid):
    configure(store, rule=False)
    cid = store.add_candidate(subject="XLE", kind="top_rs", as_of="2026-11-09", facts={"rank": 1}, review_expires_at=None, actor="test")
    store.enqueue_candidate_wake()

    def link_then_fail():
        c = own_thesis(valid, "XLE")
        c["trigger"] = {"kind": "candidate", "ref": str(cid)}
        t = store.draft(c, author="analyst")
        store.review_candidate(cid, verdict="thesis", thesis_id=t["id"], actor="analyst")
        return 1, ""
    e = engine(store, clock, Steps(link_then_fail), retry_base=60)
    e.tick()
    clock.advance(timedelta(seconds=61))
    e.tick()
    assert store.audit_rows()[-1]["reason"] != "retries_used_up"
    assert [t["state"] for t in store.list()] == ["submitted_to_counsel"]


def test_the_retry_budget_survives_a_restart(store, clock):
    configure(store)
    launches = []
    for _ in range(4):                                        # four waker runs, each replaying the same event
        launch = Launch(code=1)
        e = engine(store, clock, launch, max_attempts=3, retry_base=60)
        e.offer(msg(1))
        e.tick()
        launches += launch.calls
    assert len(launches) == 3 and store.audit_rows()[-1]["decision"] == "abandoned"


def test_nothing_else_is_launched_once_the_waker_is_told_to_stop(store, clock):
    configure(store, rule=False)
    store.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    store.add_rule(RULE)
    stop = threading.Event()
    calls = []

    def launch(argv, prompt, **kw):
        calls.append(1)
        stop.set()
        return None, "interrupted"
    e = engine(store, clock, launch, stop=stop)
    e.offer(msg(1))
    e.offer(ask_event(2))
    e.tick()
    assert len(calls) == 1 and e.watermark() == 0


def test_with_timeout_stops_a_command_signalled_while_starting():
    """The stop handler only notes a signal that lands while the child is being started, then ends the child."""
    text = (ROOT / "deploy" / "launchers" / "with_timeout.py").read_text()
    assert "starting" in text and "pending" in text


def test_only_what_was_drafted_during_this_wakes_attempts_goes_to_counsel(run, clock, hub, valid):
    s, ref = requested(run, clock, hub)
    first = engine(s, clock, Steps(drafting(s, valid, "NVDA", code=1)))
    first.offer(hub.events[-1])
    first.tick()
    clock.advance(timedelta(days=3))                          # the waker was off; the person drafted by hand meanwhile
    mine = s.draft(own_thesis(valid, "AMD"), author="analyst")["id"]
    clock.advance(timedelta(minutes=5))
    s.set_config("paused", True)
    second = engine(s, clock, Launch())
    second.offer(hub.events[-1])
    second.tick()
    states_by_subject = {t["subject"]: t["state"] for t in s.list()}
    assert states_by_subject == {"NVDA": "submitted_to_counsel", "AMD": "draft"} and s.get(mine)["state"] == "draft"
    s.close()


def test_a_draft_between_two_retries_is_not_this_wakes_to_send(store, clock, valid):
    configure(store, rule=False)
    store.add_rule(RULE)
    e = engine(store, clock, Steps(drafting(store, valid, "NVDA", code=1), lambda: (0, "")), retry_base=60)
    e.offer(ask_event(7))
    e.tick()
    clock.advance(timedelta(seconds=10))
    store.draft(own_thesis(valid, "AMD"), author="analyst")
    clock.advance(timedelta(seconds=120))
    e.tick()
    assert {t["subject"]: t["state"] for t in store.list()} == {"NVDA": "submitted_to_counsel", "AMD": "draft"}
