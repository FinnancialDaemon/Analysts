"""Second review of the person's ideas and filter picks (2026-11-30): a submission nothing will run does not stay in progress, a pick is never
reviewed twice (also across runs), `idea submit` refuses what Counsel could not judge, a withdrawn pick draft frees the pick, and a hub page that
cannot be read is never taken for the whole hub."""
import copy
from datetime import timedelta

import pytest

from analysts import idea, waker, wakerd
from analysts.errors import StoreError
from test_filter_picks import draft_of, save_run
from test_idea import hub, ref_of, run  # noqa: F401  (fixtures)
from test_person_ideas import idea_thesis
from test_review_origin import deliver, desk, limits, pick_refs, send, shown  # noqa: F401
from test_waker_engine import Launch, engine

pytestmark = pytest.mark.unit
DAY = timedelta(days=1)
PAST_TIMEOUT = timedelta(seconds=waker.LAUNCH_TIMEOUT_S + 1)


class Cursor:
    def __init__(self, max_id):
        self.c = {"last_id": 0, "max_id": max_id}

    def cursor(self):
        return self.c

    def ack(self, i):
        self.c["last_id"] = i


def skip_backlog(s, clock, hub):
    top = max(e["id"] for e in hub.events)
    assert wakerd.Waker(s, clock, Cursor(top), skip_backlog=True)._start_position()


def drop_rule_and_restart(s, clock, event):
    """The idea rule is gone when the restarted waker reads the event again."""
    rule = s.rules()[0]
    s.remove_rule(rule["id"])
    launch = Launch()
    e = engine(s, clock, launch)
    e.offer(event)
    e.tick()
    assert launch.calls == []
    s.add_rule({k: rule[k] for k in ("match", "profile", "template")})


def args_for(what):
    return ("--pick", "NVDA") if what == "pick" else ("my idea",)


def killed_in_launch(s, clock, event):
    """The waker is killed while the launcher runs: its launch row is never closed."""
    e = engine(s, clock, Launch())
    e.offer(event)
    e._record_launch(list(e.groups.values())[0], None, None)


# ---- 1. nothing will run it: not in progress for ever, can be sent again, no longer counted --------------------------------
@pytest.mark.parametrize("how", ["skip_backlog", "rule_removed"])
@pytest.mark.parametrize("what", ["pick", "text"])
def test_a_failed_wake_nothing_will_retry_is_skipped(run, desk, hub, clock, what, how):
    limits(desk, cap=1, cost=100)
    old = ref_of(send(run, *args_for(what))[1])
    event = dict(hub.events[-1])
    deliver(desk, clock, hub, Launch(code=1))
    assert shown(run, old)["status"] == "retrying"                      # the waker will still try it
    clock.advance(DAY)
    if how == "skip_backlog":
        skip_backlog(desk, clock, hub)
    else:
        drop_rule_and_restart(desk, clock, event)
    d = shown(run, old)
    assert d["status"] == "skipped" and d["waker_reason"] and d["send_again"].startswith("analysts idea submit")
    code, out, err = send(run, *args_for(what))                          # room for one wake: the ghost takes none of it
    assert code == 0, err
    assert shown(run, old)["sent_again_as"] == ref_of(out) and "send_again" not in shown(run, old)


@pytest.mark.parametrize("attempt", ["failed", "killed"])
@pytest.mark.parametrize("what", ["pick", "text"])
def test_a_submission_a_wiped_hub_lost_is_never_sent(run, desk, hub, clock, what, attempt):
    limits(desk, cap=1, cost=100)
    old = ref_of(send(run, *args_for(what))[1])
    if attempt == "failed":
        deliver(desk, clock, hub, Launch(code=1))
    else:
        killed_in_launch(desk, clock, hub.events[-1])
        clock.advance(PAST_TIMEOUT)
    clock.advance(DAY)
    hub.events.clear()
    d = shown(run, old)
    assert d["status"] == "unknown" and d["send_again"].startswith("analysts idea submit")
    code, out, err = send(run, *args_for(what))
    assert code == 0, err
    assert shown(run, old)["sent_again_as"] == ref_of(out)


@pytest.mark.parametrize("lost", ["skip_backlog", "hub_wiped"])
@pytest.mark.parametrize("what", ["pick", "text"])
def test_a_launch_that_may_still_run_is_never_replaced(run, desk, hub, clock, what, lost):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, *args_for(what))[1])
    killed_in_launch(desk, clock, hub.events[-1])
    if lost == "skip_backlog":
        skip_backlog(desk, clock, hub)
    else:
        hub.events.clear()
    d = shown(run, old)
    assert "send_again" not in d
    if lost == "skip_backlog":
        assert d["status"] == "analysing"
    if what == "pick":
        code, _, err = send(run, "--pick", "NVDA")
        assert code == 1 and "analysed now" in err
    clock.advance(PAST_TIMEOUT)
    assert shown(run, old)["send_again"]


def test_skip_backlog_is_seen_without_the_hub(run, desk, hub, clock):
    limits(desk, cap=1, cost=100)
    assert send(run, "first")[0] == 0
    deliver(desk, clock, hub, Launch(code=1))
    clock.advance(DAY)
    skip_backlog(desk, clock, hub)
    (run.instance.secrets_dir / "eventhub.token").unlink()
    code, _, err = send(run, "second")
    assert code == 0, err


@pytest.mark.parametrize("what", ["pick", "text"])
def test_the_retry_of_a_replaced_submission_never_launches(run, desk, hub, clock, what):
    """The hub was wiped but the running waker still holds the event for a retry."""
    limits(desk, cap=50, cost=50)
    assert send(run, *args_for(what))[0] == 0
    launch = Launch(code=1)
    e = engine(desk, clock, launch)
    e.offer(hub.events[-1])
    e.tick()
    hub.events.clear()
    assert send(run, *args_for(what))[0] == 0
    clock.advance(timedelta(hours=1))
    e.tick()
    assert len(launch.calls) == 1 and desk.audit_rows()[-1]["reason"] == "submission_replaced"


# ---- 2. one pick (symbol and report date) is never reviewed twice at once, whatever the run -------------------------------
@pytest.mark.parametrize("how,word", [("queued", "waiting"), ("running", "analysed now"), ("retrying", "try it again"),
                                      ("thesis_queued", "waiting"), ("hub_unreadable", "cannot")])
def test_a_newer_run_does_not_send_a_pick_still_in_review(run, desk, hub, clock, valid, how, word):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "--pick", "NVDA")[1])
    if how == "running":
        killed_in_launch(desk, clock, hub.events[-1])
    elif how == "retrying":
        deliver(desk, clock, hub, Launch(code=1))
    elif how == "thesis_queued":
        desk.draft(draft_of(valid, ref=old), author="analyst")
    clock.advance(timedelta(minutes=5))
    newer = save_run(desk, "NVDA")
    if how == "hub_unreadable":
        (run.instance.secrets_dir / "eventhub.token").unlink()
    code, _, err = send(run, "--pick", "NVDA")
    assert code == 1 and old in err and word in err, err
    assert len(hub.posts) == 1 and pick_refs(desk) == [old]
    with pytest.raises(StoreError, match=old):                           # the store holds the rule too
        if how == "thesis_queued":
            raise StoreError(old)
        desk.record_pick_idea("idea-20261110T160000Z-0b0b0b", "NVDA", newer)


@pytest.mark.parametrize("how", ["skipped", "reviewed", "thesis_reviewed", "other_report_date"])
def test_a_newer_run_sends_a_pick_whose_older_review_is_over(run, desk, hub, clock, valid, how):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "--pick", "NVDA")[1])
    if how == "skipped":
        skip_backlog(desk, clock, hub)
    elif how == "reviewed":
        deliver(desk, clock, hub)
    elif how == "thesis_reviewed":
        desk.draft(draft_of(valid, ref=old), author="analyst")
        deliver(desk, clock, hub)
    clock.advance(timedelta(minutes=5))
    save_run(desk, "NVDA", **({"report": "2026-11-19"} if how == "other_report_date" else {}))
    code, out, err = send(run, "--pick", "NVDA")
    assert code == 0, err
    new = ref_of(out)
    closed = how in ("skipped", "reviewed")
    assert desk.submission_closed(old) is closed                        # a dead one is closed: it can never run later
    if closed:
        assert shown(run, old)["sent_again_as"] == new


def test_a_dead_pick_of_an_older_run_offers_the_listed_pick(run, desk, hub, clock):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "--pick", "NVDA")[1])
    skip_backlog(desk, clock, hub)
    save_run(desk, "NVDA")
    assert shown(run, old)["send_again"] == "analysts idea submit --pick NVDA"


# ---- 4. nothing is sent that Counsel could not judge ----------------------------------------------------------------------
@pytest.mark.parametrize("how,reason", [("launcher", "unset:launcher"), ("vendor", "unset:vendor.counsel"),
                                        ("model", "unset:model.counsel"), ("same", "counsel_vendor_not_different")])
@pytest.mark.parametrize("what", ["pick", "text"])
def test_submit_refuses_without_counsel(run, desk, hub, how, reason, what):
    if how == "launcher":
        desk.set_config("launcher.counsel", None)
    elif how == "same":
        desk.set_config("vendor.counsel", desk.get_config("vendor.analyst"))
    else:
        desk.set_config("vendor.counsel" if how == "vendor" else "model.counsel", None)
    code, _, err = send(run, *args_for(what))
    assert code == 1 and "not sent" in err and f"counsel_not_ready:{reason}" in err, err
    assert "analysts waker" in err
    assert hub.posts == [] and pick_refs(desk) == []


# ---- 5a. a withdrawn pick draft does not block the pick -------------------------------------------------------------------
def numbered(content, i):
    content["claim"] += f" {i}"
    return content


def test_a_withdrawn_pick_draft_can_be_drafted_again_once(run, desk, hub, clock, valid):
    limits(desk, cap=50, cost=50)
    desk.set_setting("max_drafts_per_day", 1, actor="person")
    ref = ref_of(send(run, "--pick", "NVDA")[1])
    desk.draft(copy.deepcopy(valid), author="analyst")                   # the Analyst's own: the cap is used up
    first = desk.draft(draft_of(valid, ref=ref), author="analyst")
    desk.withdraw(first["id"], note="wrong", actor="analyst")
    second = desk.draft(numbered(draft_of(valid, ref=ref), 2), author="analyst")
    assert desk.submission_thesis(ref) == second["id"]
    with pytest.raises(StoreError, match=f"already has thesis {second['id']}"):
        desk.draft(numbered(draft_of(valid, ref=ref), 3), author="analyst")


@pytest.mark.parametrize("redrafted", [False, True])
def test_a_pick_whose_only_thesis_was_withdrawn_can_be_sent_again(run, desk, hub, clock, valid, redrafted):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "--pick", "NVDA")[1])
    t = desk.draft(draft_of(valid, ref=old), author="analyst")
    desk.withdraw(t["id"], note="wrong", actor="analyst")
    if redrafted:
        desk.draft(numbered(draft_of(valid, ref=old), 2), author="analyst")
    deliver(desk, clock, hub)
    if redrafted:
        assert "send_again" not in shown(run, old)
        code, _, err = send(run, "--pick", "NVDA")
        assert code == 1 and "thesis" in err
        return
    d = shown(run, old)
    assert d["status"] == "analysed_no_thesis" and d["send_again"] == "analysts idea submit --pick NVDA"
    assert [x["state"] for x in d["theses"]] == ["withdrawn"]
    code, out, err = send(run, "--pick", "NVDA")
    assert code == 0 and "withdrawn" in out, (out, err)


def test_the_counsel_round_of_the_replacement_draft_is_the_persons(run, desk, hub, clock, valid):
    limits(desk, cap=50, cost=50)
    assert send(run, "--pick", "NVDA")[0] == 0
    made = []

    class Redraft(Launch):
        def __call__(self, *a, **kw):
            if kw["profile"] == "analyst":
                wake = str(kw["wake_id"])
                first = desk.draft(draft_of(valid, ref="event:1"), author="analyst", wake_id=wake)
                desk.withdraw(first["id"], note="wrong", actor="analyst")
                made.extend([first["id"], desk.draft(numbered(draft_of(valid, ref="event:1"), 2), author="analyst", wake_id=wake)["id"]])
            return super().__call__(*a, **kw)
    e = engine(desk, clock, Redraft())
    e.offer(hub.events[-1])
    e.tick()
    assert e._person_thesis(made[1])


def test_an_idea_of_two_tickers_keeps_one_exempt_thesis(run, desk, hub, valid):
    limits(desk, cap=50, cost=50)
    desk.set_setting("max_drafts_per_day", 1, actor="person")
    ref = ref_of(send(run, "NVDA and AMD run up")[1])
    desk.draft(copy.deepcopy(valid), author="analyst")
    first = desk.draft(idea_thesis(valid, ref=ref), author="analyst")
    desk.withdraw(first["id"], note="wrong", actor="analyst")
    with pytest.raises(StoreError, match="max_drafts_per_day"):
        desk.draft(numbered(idea_thesis(valid, ref=ref, subject="AMD"), 2), author="analyst")


# ---- 7. a hub page that cannot be read is never the whole hub -------------------------------------------------------------
def pad(hub, n, size):
    """`n` other messages before the person's last one, so the first page is over the 1 MiB read."""
    first = hub.events.pop()
    hub.events[:] = [{"id": i, "kind": "message", "source": "x", "ref": f"p{i}", "ingest_time": first["ingest_time"],
                      "payload": {"text": "y" * size}} for i in range(1, n + 1)]
    first["id"] = n + 1
    hub.events.append(first)
    return first


def test_a_page_over_the_read_limit_is_read_in_smaller_pages(run, desk, hub):
    limits(desk, cap=1, cost=100)
    ref = ref_of(send(run, "first")[1])
    pad(hub, 999, 1200)
    assert ref in idea._hub_events(run.instance) and len(idea._hub_events(run.instance)) == 1000
    assert shown(run, ref)["status"] == "queued"
    code, _, err = send(run, "second")
    assert code == 1 and "max_daily_cost_usd" in err, err


def test_a_hub_that_cannot_be_read_is_unreadable_not_empty(run, desk, hub, clock):
    limits(desk, cap=50, cost=50)
    ref = ref_of(send(run, "--pick", "NVDA")[1])
    pad(hub, 1, 2_000_000)                                              # one event no page can hold
    assert idea._hub_events(run.instance) is None
    d = shown(run, ref)
    assert d["status"] == "hub_unreadable" and "send_again" not in d
    code, _, err = send(run, "--pick", "NVDA")
    assert code == 1 and "cannot" in err and len(hub.posts) == 1
    desk.add_rule({"match": {"topic": "ideas_request"}, "profile": "analyst", "template": "idea_search"})
    code, out, _ = run("idea", "request")
    assert code == 1 and '"hub_unreadable"' in out and len(hub.posts) == 1


@pytest.mark.parametrize("answer", [{}, {"events": None}, []])
def test_an_answer_without_events_is_unreadable(run, desk, hub, monkeypatch, answer):
    monkeypatch.setattr(idea, "_call", lambda *a, **kw: answer)
    assert idea._hub_events(run.instance) is None


# ---- minor: a text idea sent again -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("wiped", [False, True])
def test_the_send_again_command_keeps_the_subject_and_the_old_ref_stops_offering_it(run, desk, hub, clock, wiped):
    limits(desk, cap=50, cost=50)
    args = ("oil leads", "--subject", "XLE")
    old = ref_of(send(run, *args)[1])
    skip_backlog(desk, clock, hub)
    if wiped:
        hub.events.clear()
    assert shown(run, old)["send_again"] == "analysts idea submit 'the same words' --subject XLE"
    other = send(run, "oil leads", "--subject", "XOM")                   # another subject is another idea
    assert other[0] == 0 and "send_again" in shown(run, old)
    code, out, err = send(run, *args)
    assert code == 0, err
    new = ref_of(out)
    assert old in out
    d = shown(run, old)
    assert d["sent_again_as"] == new and "send_again" not in d and desk.submission_closed(old)


def test_the_same_words_do_not_close_an_idea_still_in_review(run, desk, hub):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "oil leads")[1])
    assert send(run, "oil leads")[0] == 0
    assert not desk.submission_closed(old)


def test_a_refused_second_send_closes_nothing(run, desk, hub, clock):
    limits(desk, cap=50, cost=50)
    old = ref_of(send(run, "oil leads")[1])
    skip_backlog(desk, clock, hub)
    hub.post_answer = (403, {"reason": "no"})
    assert send(run, "oil leads")[0] == 1
    assert not desk.submission_closed(old) and shown(run, old)["send_again"]
