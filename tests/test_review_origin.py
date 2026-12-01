"""Review of the person's ideas and filter picks (2026-11-30): nothing accepted is silently lost, a skipped submission can be sent again, a pick is
never reviewed twice, and the exemptions of what the person sent cannot be claimed by the model."""
import copy
import json
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from analysts import feeders, idea, levels, waker
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore
from test_filter_picks import REF, REF2, draft_of, pick_msg, save_run
from test_idea import hub, ref_of, run  # noqa: F401  (fixtures)
from test_person_ideas import counsel_ready, idea_thesis, person_msg, used_up
from test_waker_engine import Launch, configure, engine, msg

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
REF3 = "idea-20261110T150000Z-0a0a0a"


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 3, actor="test")
    yield s
    s.close()


@pytest.fixture
def desk(run, hub, clock):
    """The CLI's instance with a hub that keeps what is posted, a listed run of three picks, and the store open."""
    hub.keep = True
    s = AnalystStore(run.instance.db_path, clock)
    save_run(s, "NVDA", "AMD", "MU")
    yield s
    s.close()


def limits(s, cap=1, cost=50):
    s.set_setting("max_daily_cost_usd", cap, actor="person")
    s.set_setting("wake_cost_cents", cost, actor="person")


def send(run, *args):
    return run("idea", "submit", *args)


def shown(run, ref):
    code, out, err = run("idea", "show", ref)
    assert out, err
    return json.loads(out)


def deliver(s, clock, hub, launch=None, at=-1):
    """The waker reads one event of the hub and decides."""
    launch = launch or Launch()
    e = engine(s, clock, launch)
    e.offer(hub.events[at])
    e.tick()
    return e, launch


def pick_refs(s):
    return [r["ref"] for r in s.db.execute("SELECT ref FROM earnings_pick_ideas ORDER BY id")]


# ---- 1. what waits counts, and the submit refuses whatever the waker would skip ------------------------------------------
@pytest.mark.parametrize("kind", ["pick", "idea"])
def test_waiting_submissions_count_in_the_refusal_and_the_warning(run, desk, hub, kind):
    limits(desk)                                        # room for two wakes
    args = [("--pick", s) for s in ("NVDA", "AMD", "MU")] if kind == "pick" else [(f"idea number {i}",) for i in range(3)]
    first, second, third = (send(run, *a) for a in args)
    assert first[0] == 0 and "warning:" not in first[1]
    assert second[0] == 0 and "warning:" in second[1] and "waiting" in second[1]
    assert third[0] == 1 and "max_daily_cost_usd" in third[2] and "2 accepted" in third[2]
    assert len(hub.posts) == 2
    assert len(pick_refs(desk)) == (2 if kind == "pick" else 0)


def test_a_launched_submission_is_counted_once(run, desk, hub, clock):
    limits(desk, cap=1, cost=50)
    assert send(run, "first")[0] == 0
    deliver(desk, clock, hub)                           # launched: its cost is counted, nothing waits
    assert send(run, "second")[0] == 0
    assert send(run, "third")[0] == 1


def test_a_submission_waiting_for_a_retry_still_counts(run, desk, hub, clock):
    limits(desk, cap=1, cost=50)
    assert send(run, "first")[0] == 0
    deliver(desk, clock, hub, Launch(code=1))           # one wake paid, the retry will cost the second
    assert send(run, "second")[0] == 1


def test_a_counsel_round_still_to_run_counts(run, desk, hub, clock, valid):
    limits(desk, cap=1, cost=50)
    counsel_ready(desk)
    t = desk.draft(copy.deepcopy(valid), author="analyst")
    desk.request_counsel(t["id"], actor="analyst")
    assert send(run, "first")[0] == 0
    assert send(run, "second")[0] == 1


def test_an_event_that_never_reached_the_hub_does_not_count(run, desk, hub, monkeypatch):
    limits(desk, cap=1, cost=100)                       # room for one wake only

    def boom(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr(idea, "_post", boom)
    with pytest.raises(KeyboardInterrupt):
        send(run, "lost on the way")
    monkeypatch.undo()
    monkeypatch.setenv("EVENTHUB_PORT", str(hub.port))
    assert send(run, "next")[0] == 0


def test_with_an_unreadable_hub_todays_submissions_still_count(run, desk, hub):
    limits(desk, cap=1, cost=100)
    assert send(run, "first")[0] == 0
    (run.instance.secrets_dir / "eventhub.token").unlink()
    code, _, err = send(run, "second")
    assert code == 1 and "max_daily_cost_usd" in err


def test_a_waiting_search_request_counts(run, desk, hub):
    limits(desk, cap=1, cost=100)
    desk.add_rule({"match": {"topic": "ideas_request"}, "profile": "analyst", "template": "idea_search"})
    counsel_ready(desk)
    limits(desk, cap=2, cost=100)
    assert run("idea", "request")[0] == 0
    assert send(run, "first")[0] == 0
    assert send(run, "second")[0] == 1


def spoil(s, how, tmp_path):
    if how == "no_rule":
        s.remove_rule(s.rules()[0]["id"])
    elif how == "rule_shadowed":
        s.remove_rule(s.rules()[0]["id"])
        s.add_rule({"match": {"kind": "message"}, "profile": "analyst", "template": "event_digest"})
        s.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    elif how == "launcher":
        s.set_config("launcher.analyst", None)
    elif how == "lens":
        s.set_config("lens_file", str(tmp_path / "no-such-lens.md"))
    else:
        s.db.execute("DELETE FROM settings WHERE name=?", (how,))


@pytest.mark.parametrize("how,words", [
    ("no_rule", ("no wake rule", "analysts waker rules add --topic idea --profile analyst --template user_idea")),
    ("rule_shadowed", ("event_digest", "analysts waker rules list")),
    ("launcher", ("unset:launcher", "analysts waker launcher set")),
    ("debounce_seconds", ("unset:debounce_seconds", "analysts settings set")),
    ("max_wakes_per_day", ("unset:max_wakes_per_day",)),
    ("lens", ("lens", "analysts waker lens set"))])
@pytest.mark.parametrize("args", [("x" * 600,), ("--pick", "NVDA")])
def test_submit_refuses_what_the_waker_would_skip(run, desk, hub, tmp_path, how, words, args):
    spoil(desk, how, tmp_path)
    code, _, err = send(run, *args)
    assert code == 1 and "not sent" in err
    for w in words:
        assert w in err, (w, err)
    assert hub.posts == [] and pick_refs(desk) == [] and not list(run.instance.notes_dir.glob("*.md"))


# ---- 1. skipped is reported, and can be sent again ---------------------------------------------------------------------
def make_skipped(s, clock, hub, how):
    if how == "skipped":
        s.set_config("paused", True)
        deliver(s, clock, hub)
        s.set_config("paused", False)
    elif how == "abandoned":
        e = engine(s, clock, Launch(code=1), max_attempts=1)
        e.offer(hub.events[-1])
        e.tick()
    elif how == "ignored":
        rule = s.rules()[0]
        s.remove_rule(rule["id"])
        deliver(s, clock, hub)
        s.add_rule({k: rule[k] for k in ("match", "profile", "template")})
    else:
        s.audit("info", f"skipped_backlog:0->{hub.events[-1]['id']}")


@pytest.mark.parametrize("how", ["skipped", "abandoned", "ignored", "backlog"])
def test_a_skipped_pick_is_reported_and_can_be_sent_again(run, desk, hub, clock, how):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    make_skipped(desk, clock, hub, how)
    d = shown(run, old)
    assert d["status"] == ("abandoned" if how == "abandoned" else "skipped") and d["waker_reason"]
    assert d["send_again"] == "analysts idea submit --pick NVDA"
    code, out, _ = run("idea", "wait", old, "--timeout", "0")
    assert code == 0 and json.loads(out)["finished"] and json.loads(out)["send_again"]
    code, out, err = send(run, "--pick", "NVDA")
    assert code == 0, err
    new = ref_of(out)
    assert new != old and old in out and pick_refs(desk) == [old, new]
    again = shown(run, old)
    assert again["sent_again_as"] == new and "send_again" not in again
    assert send(run, "--pick", "NVDA")[0] == 1          # the new one is in flight


def test_a_skipped_idea_of_the_persons_says_it_can_be_sent_again(run, desk, hub, clock):
    ref = ref_of(send(run, "oil leads")[1])
    make_skipped(desk, clock, hub, "skipped")
    d = shown(run, ref)
    assert d["status"] == "skipped" and d["waker_reason"] == "paused" and d["send_again"].startswith("analysts idea submit")


@pytest.mark.parametrize("how,word", [("queued", "waiting"), ("running", "analysed now"), ("retrying", "try it again"),
                                      ("thesis", "thesis"), ("thesis_then_skipped", "thesis"), ("hub_unreadable", "cannot")])
def test_a_pick_is_never_reviewed_twice(run, desk, hub, clock, valid, how, word):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    if how == "running":
        desk.record_idea_event(hub.events[-1])
        desk.audit("launch", waker.PERSON_LAUNCH_REASON, profile="analyst", template="user_idea", event_ids=[1])
    elif how == "retrying":
        deliver(desk, clock, hub, Launch(code=1))
    elif how.startswith("thesis"):
        desk.draft(draft_of(valid, ref=old), author="analyst")
        if how == "thesis_then_skipped":
            make_skipped(desk, clock, hub, "skipped")
        assert "send_again" not in shown(run, old)
    elif how == "hub_unreadable":
        (run.instance.secrets_dir / "eventhub.token").unlink()
    code, _, err = send(run, "--pick", "NVDA")
    assert code == 1 and old in err and word in err, err
    assert len(hub.posts) == 1 and pick_refs(desk) == [old]


# ---- a pick reviewed with no thesis written can be sent again (decided 2026-11-30) ----------------------------------------
@pytest.mark.parametrize("failures", [0, 1])
def test_a_pick_reviewed_without_a_thesis_can_be_sent_again(run, desk, hub, clock, failures):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    e = engine(desk, clock, Launch(code=1) if failures else Launch())
    e.offer(hub.events[-1])
    e.tick()
    if failures:                                        # not while a retry is due ...
        assert "send_again" not in shown(run, old) and send(run, "--pick", "NVDA")[0] == 1
        e._launch = Launch()
        clock.advance(timedelta(hours=1))
        e.tick()                                        # ... which then ends with no thesis
    d = shown(run, old)
    assert d["status"] == "analysed_no_thesis" and d["theses"] == []
    assert d["send_again"] == "analysts idea submit --pick NVDA"
    code, out, _ = run("idea", "wait", old, "--timeout", "0")
    w = json.loads(out)
    assert code == 0 and w["finished"] and w["send_again"] == d["send_again"]
    code, out, err = send(run, "--pick", "NVDA")
    assert code == 0, err
    new = ref_of(out)
    assert new != old and old in out and "no thesis" in out and "will not be reviewed" not in out
    assert pick_refs(desk) == [old, new] and desk.submission_closed(old)
    again = shown(run, old)
    assert again["status"] == "analysed_no_thesis" and again["sent_again_as"] == new and "send_again" not in again
    code, _, err = send(run, "--pick", "NVDA")           # never two reviews at once: the new one is in flight
    assert code == 1 and new in err and len(hub.posts) == 2
    deliver(desk, clock, hub)                            # it ends without a thesis too: once more
    assert shown(run, new)["send_again"] and send(run, "--pick", "NVDA")[0] == 0


def test_the_closed_review_can_file_nothing_afterwards(run, desk, hub, clock, valid):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    deliver(desk, clock, hub)
    assert send(run, "--pick", "NVDA")[0] == 0
    with pytest.raises(StoreError, match="was closed"):
        desk.draft(draft_of(valid, ref=old), author="analyst")


@pytest.mark.parametrize("why", ["paused", "cost"])
def test_sending_a_reviewed_pick_again_keeps_every_refusal(run, desk, hub, clock, why):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    deliver(desk, clock, hub)
    if why == "paused":
        desk.set_config("paused", True)
    else:
        limits(desk, cap=1, cost=100)                    # the first review used the day's room
    code, _, err = send(run, "--pick", "NVDA")
    assert code == 1 and ("paused" if why == "paused" else "max_daily_cost_usd") in err
    assert len(hub.posts) == 1 and pick_refs(desk) == [old] and not desk.submission_closed(old)


def test_a_reviewed_pick_that_is_no_longer_listed_says_why(run, desk, hub, clock):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    deliver(desk, clock, hub)
    save_run(desk, "AMD")
    d = shown(run, old)
    assert "send_again" not in d and "no longer a listed pick" in d["send_again_blocked"]


def test_with_the_hub_unreadable_the_wakers_record_still_reports_the_review(run, desk, hub, clock):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    deliver(desk, clock, hub)
    (run.instance.secrets_dir / "eventhub.token").unlink()
    d = shown(run, old)
    assert d["status"] == "analysed_no_thesis" and d["send_again"] == "analysts idea submit --pick NVDA"


def test_an_idea_of_the_persons_reviewed_without_a_thesis_is_not_offered_again(run, desk, hub, clock):
    ref = ref_of(send(run, "oil leads")[1])
    deliver(desk, clock, hub)
    d = shown(run, ref)
    assert d["status"] == "analysed_no_thesis" and "send_again" not in d


def test_a_command_killed_before_the_post_does_not_block_the_pick(run, desk, hub, monkeypatch):
    def boom(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr(idea, "_post", boom)
    with pytest.raises(KeyboardInterrupt):
        send(run, "--pick", "NVDA")
    monkeypatch.undo()
    monkeypatch.setenv("EVENTHUB_PORT", str(hub.port))
    old = pick_refs(desk)[0]
    d = shown(run, old)
    assert d["status"] == "unknown" and d["send_again"] == "analysts idea submit --pick NVDA"
    code, out, err = send(run, "--pick", "NVDA")
    assert code == 0, err
    assert len(hub.posts) == 1


def test_the_waker_skips_a_submission_that_was_replaced(run, desk, hub, clock, valid):
    old = ref_of(send(run, "--pick", "NVDA")[1])
    late = dict(hub.events[-1])
    hub.events.clear()                                  # the hub does not have it: it is sent again
    assert send(run, "--pick", "NVDA")[0] == 0
    launch = Launch()
    e = engine(desk, clock, launch)
    e.offer({**late, "id": 99})                         # ... and the old one turns up after all
    e.tick()
    assert launch.calls == [] and desk.audit_rows()[-1]["reason"] == "submission_replaced"
    with pytest.raises(StoreError, match="sent again"):
        desk.draft(draft_of(valid, ref=old), author="analyst")


def test_two_submits_cannot_send_one_pick_twice(run, desk, hub, monkeypatch):
    """The second command waits for the first to finish recording and posting."""
    order, real = [], idea._post
    gate, inside = threading.Event(), threading.Event()

    def slow(*a):
        inside.set()
        gate.wait(5)
        order.append("posted")
        return real(*a)
    monkeypatch.setattr(idea, "_post", slow)
    results = []
    first = threading.Thread(target=lambda: results.append(send(run, "--pick", "NVDA")))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=lambda: results.append(send(run, "--pick", "NVDA")))
    second.start()
    time.sleep(0.3)
    assert len(results) == 0
    gate.set()
    first.join(10)
    second.join(10)
    assert sorted(r[0] for r in results) == [0, 1] and len(hub.posts) == 1


# ---- 2. only a recorded submission is exempt, once ----------------------------------------------------------------------
def wake(store, template="user_idea", ids=(7,)):
    return str(store.audit("launch", "attempt", profile="analyst", template=template, event_ids=list(ids)))


def numbered(content, i):
    content["claim"] += f" {i}"
    return content


@pytest.mark.parametrize("template", ["daily_scan", "event_digest", "candidate_review", "idea_search", "analysis_request"])
def test_no_other_analyst_wake_may_label_a_draft_user(store, valid, template):
    store.record_idea_event(person_msg(7))
    w = wake(store, template, ids=() if template == "daily_scan" else (7,))
    for ref in ("made-up", "event:7", REF):
        with pytest.raises(StoreError, match="origin user"):
            store.draft(idea_thesis(valid, ref=ref), author="analyst", wake_id=w)
    assert store.list() == []


def test_a_made_up_ref_counts_toward_the_daily_cap(store, valid):
    store.set_setting("max_drafts_per_day", 1, actor="person")
    store.draft(numbered(idea_thesis(valid, ref="made-up-0"), 0), author="analyst")
    for i in (1, 2):
        with pytest.raises(StoreError, match="max_drafts_per_day"):
            store.draft(numbered(idea_thesis(valid, ref=f"made-up-{i}"), i), author="analyst")


@pytest.mark.parametrize("inside", [True, False])
def test_one_submission_exempts_one_thesis(store, valid, inside):
    store.set_setting("max_drafts_per_day", 1, actor="person")
    store.record_idea_event(person_msg(7))
    w = wake(store) if inside else None
    store.draft(copy.deepcopy(valid), author="analyst")                          # the Analyst's own: the cap is now used up
    first = store.draft(idea_thesis(valid, ref="event:7"), author="analyst", wake_id=w)
    for i, ref in enumerate(("event:7", "7", REF)):
        with pytest.raises(StoreError, match=f"already has thesis {first['id']}"):
            store.draft(numbered(idea_thesis(valid, ref=ref), i), author="analyst", wake_id=w)


def test_inside_an_idea_wake_only_its_own_event_is_exempt(store, valid):
    store.set_setting("max_drafts_per_day", 1, actor="person")
    store.record_idea_event(person_msg(7))
    store.record_idea_event(person_msg(8, ref=REF2))
    w = wake(store)
    store.draft(copy.deepcopy(valid), author="analyst")
    for ref in ("event:8", REF2, "made-up"):
        with pytest.raises(StoreError, match="max_drafts_per_day"):
            store.draft(idea_thesis(valid, ref=ref), author="analyst", wake_id=w)
    store.draft(idea_thesis(valid, ref=REF), author="analyst", wake_id=w)


def test_an_automatic_idea_event_is_no_submission(store, valid):
    store.set_setting("max_drafts_per_day", 1, actor="person")
    store.record_idea_event(msg(7))                                              # not the shape `idea submit` publishes
    store.draft(copy.deepcopy(valid), author="analyst")
    for w in (wake(store), None):
        with pytest.raises(StoreError, match="max_drafts_per_day"):
            store.draft(idea_thesis(valid, ref="event:7"), author="analyst", wake_id=w)


class Many(Launch):
    """The Analyst drafts several theses on one idea and asks Counsel for none."""

    def __init__(self, store, contents):
        super().__init__()
        self.store, self.contents, self.made = store, contents, []

    def __call__(self, argv, prompt, *, wake_id, profile, stop=None):
        if profile == "analyst":
            for c in self.contents:
                self.made.append(self.store.draft(c, author="analyst", wake_id=str(wake_id))["id"])
        return super().__call__(argv, prompt, wake_id=wake_id, profile=profile, stop=stop)


def test_one_idea_buys_one_counsel_launch_past_the_counts(store, clock, valid):
    configure(store, hour=1, day=1, cap=100)
    counsel_ready(store)
    drafts = [numbered(idea_thesis(valid, subject=s), i) for i, s in enumerate(("NVDA", "AMD", "MU", "TSLA"))]
    launch = Many(store, drafts)
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    for _ in range(3):
        e.tick()
    assert [c["profile"] for c in launch.calls] == ["analyst", "counsel"]
    assert "thesis 1," in launch.calls[1]["prompt"]


# ---- 3. a pick ref only in its own wake, once ----------------------------------------------------------------------------
@pytest.fixture
def picked(store):
    store.record_pick_idea(REF, "NVDA", save_run(store, "NVDA", "AMD"))
    return store


@pytest.mark.parametrize("template,ids", [("user_idea", (8,)), ("event_digest", (7,)), ("daily_scan", ())])
def test_a_pick_ref_is_refused_in_any_other_wake(picked, valid, template, ids):
    picked.record_idea_event(pick_msg(7))
    picked.record_idea_event(person_msg(8, ref=REF2))
    w = wake(picked, template, ids)
    for ref in (REF, "event:7"):
        with pytest.raises(StoreError, match="its own wake"):
            picked.draft(draft_of(valid, ref=ref, origin="analyst"), author="analyst", wake_id=w)
    assert picked.list() == []


@pytest.mark.parametrize("inside", [True, False])
def test_one_thesis_per_pick(picked, valid, inside):
    picked.record_idea_event(pick_msg(7))
    w = wake(picked) if inside else None
    first = picked.draft(draft_of(valid, ref="event:7"), author="analyst", wake_id=w)
    for i, ref in enumerate(("event:7", "7") if inside else ("event:7", REF, REF.lower())):
        with pytest.raises(StoreError, match=f"already has thesis {first['id']}"):
            picked.draft(numbered(draft_of(valid, ref=ref), i), author="analyst", wake_id=w)
    picked.revise(first["id"], numbered(draft_of(valid, ref="event:7"), 9), author="analyst")


# ---- 5. the idea ID as trigger in an idea wake ----------------------------------------------------------------------------
@pytest.mark.parametrize("ref", [REF, REF.lower(), f"event:{REF}"])
@pytest.mark.parametrize("asks", [True, False])
def test_the_idea_id_as_trigger_keeps_the_exemption_and_goes_to_counsel(store, clock, valid, ref, asks):
    configure(store, hour=1, day=50, cap=100)
    counsel_ready(store)
    used_up(store)

    class D(Launch):
        def __call__(self, *a, **kw):
            if kw["profile"] == "analyst":
                t = store.draft(idea_thesis(valid, ref=ref), author="analyst", wake_id=str(kw["wake_id"]))
                if asks:
                    store.request_counsel(t["id"], actor="analyst")
            return super().__call__(*a, **kw)
    launch = D()
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    e.tick()
    assert [c["profile"] for c in launch.calls] == ["analyst", "counsel"]


# ---- 7. only the person's own pick event is a pick -------------------------------------------------------------------------
@pytest.mark.parametrize("change", [dict(source="newsfeeder"), dict(payload={"topic": "idea", "origin": "agent", "text": "x"}), dict(kind="news")])
def test_a_foreign_event_carrying_a_pick_ref_is_no_pick(picked, clock, change):
    configure(picked)
    event = {**pick_msg(9), **change}
    assert picked.event_pick(event) is None
    e = engine(picked, clock, Launch())
    e.offer(event)
    e.tick()
    assert picked.idea_pick("9") is None


def test_a_digest_wake_that_holds_a_pick_event_is_not_held_to_it(picked, valid):
    picked.record_idea_event(pick_msg(7))
    w = wake(picked, "event_digest", (5, 7))
    c = draft_of(valid, origin="analyst", subject="AMD")
    c["trigger"] = {"kind": "event", "ref": "5"}
    picked.draft(c, author="analyst", wake_id=w)


# ---- an older waker still running --------------------------------------------------------------------------------------------
def test_an_older_wakers_pick_wake_files_nothing(picked, valid):
    w = wake(picked)                                    # the old waker writes the launch row and records no event
    for origin in ("user", "analyst"):
        with pytest.raises(StoreError, match="older than this code"):
            picked.draft(draft_of(valid, ref="event:7", origin=origin), author="analyst", wake_id=w)
    picked.draft(draft_of(valid, ref="event:7", subject="TSLA"), author="analyst", wake_id=w)     # another subject: an ordinary idea


def test_the_docs_say_to_stop_the_waker_around_an_update():
    text = (ROOT / "docs/analyst.md").read_text()
    assert "analysts waker stop" in text and "before the code is updated" in text


@pytest.mark.parametrize("path", ["skills/operator/SKILL.md", "deploy/operator_workspace/CLAUDE.md"])
def test_the_operator_is_told_about_skipped_and_sending_again(path):
    text = (ROOT / path).read_text()
    assert "send_again" in text and "sent again" in text
    assert "analysed_no_thesis" in text


# ---- R3. New York dates ---------------------------------------------------------------------------------------------------------
def test_the_future_date_refusal_names_new_york():
    with pytest.raises(AnalystsError, match=r"today is 2026-11-10 in New York"):
        levels.validate(symbol="NVDA", as_of="2026-11-11", benchmark=None, today="2026-11-10")


@pytest.mark.parametrize("template", ["daily_scan", "user_idea", "counsel_review"])
def test_every_wake_prompt_states_the_new_york_session_date(template):
    from analysts import thesis
    now = thesis.parse_time("2026-11-11T02:30:00Z")             # still the 10th in New York (and the evening in Mexico City)
    h = "a" * 64
    prompt = waker.build_prompt(template, [], None, now, round_=(1, 1, h))
    assert "2026-11-11T02:30:00" in prompt and "New York date 2026-11-10" in prompt


# ---- R4. a wake launch and a DataFeeder stop ------------------------------------------------------------------------------------
def test_no_feeder_job_starts_between_the_busy_check_and_the_launch_row(store, clock, monkeypatch):
    configure(store)
    taken = []
    real = waker.build_prompt

    def probe(*a, **kw):
        with feeders.lock(store.path) as held:
            taken.append(held)
        return real(*a, **kw)
    monkeypatch.setattr(waker, "build_prompt", probe)
    monkeypatch.setattr(feeders, "SHARED_WAIT_S", 0.1, raising=False)

    class After(Launch):
        def __call__(self, *a, **kw):
            with feeders.lock(store.path) as held:      # the launch row is written: the lock is free again
                taken.append(held)
            return super().__call__(*a, **kw)
    e = engine(store, clock, After())
    e.offer(msg(1))
    e.tick()
    assert taken == [False, True]


def test_a_feeder_job_waits_out_a_wakes_short_shared_hold(store):
    holding, release = threading.Event(), threading.Event()

    def wake_side():
        with feeders.shared(store.path) as free:
            assert free
            holding.set()
            release.wait(5)
    t = threading.Thread(target=wake_side)
    t.start()
    assert holding.wait(5)
    threading.Timer(0.3, release.set).start()
    with feeders.lock(store.path) as held:
        assert held
    t.join(5)


def test_a_wake_does_not_start_while_a_feeder_job_holds_the_lock(store):
    with feeders.lock(store.path) as held:
        assert held
        with feeders.shared(store.path) as free:
            assert not free


def test_after_a_hub_wipe_a_reused_event_id_keeps_its_own_exemption(store, clock, valid):
    configure(store, hour=1, day=1, cap=100)
    counsel_ready(store)
    first = Many(store, [idea_thesis(valid)])
    e = engine(store, clock, first)
    e.offer(person_msg(7))
    e.tick()
    e.tick()
    clock.advance(timedelta(hours=2))
    second = Many(store, [numbered(idea_thesis(valid, subject="AMD"), 2)])
    e = engine(store, clock, second)
    again = {**person_msg(7, ref=REF2), "event_time": "2026-11-10T17:00:00Z", "ingest_time": "2026-11-10T17:00:00Z"}
    e.offer(again)
    e.tick()
    e.tick()
    assert [c["profile"] for c in second.calls] == ["analyst", "counsel"]
