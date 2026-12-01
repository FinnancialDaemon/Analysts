"""Decision 1 of 2026-11-27: an idea the person submits (`analysts idea submit`) skips the wake counts, like `idea request`, and so do the
Counsel rounds of its drafts, later versions included. Its launches still count toward the counts; the pause and the daily cost cap still
apply. Each submitted idea is reviewed alone and at once, never batched, and `idea submit` refuses at once when paused or over the cap."""
import copy
from datetime import timedelta

import pytest

from analysts import waker
from analysts.store import AnalystStore
from test_idea import hub, ref_of, run  # noqa: F401  (fixtures)
from test_waker_engine import Launch, bar, configure, engine, msg

pytestmark = pytest.mark.unit

REF = "idea-20261110T150000Z-abc123"
REF2 = "idea-20261110T150000Z-def456"


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 3, actor="test")
    yield s
    s.close()


def person_msg(eid, ref=REF, source="manual", origin="user", topic="idea"):
    e = msg(eid, topic=topic)
    e.update(ref=ref, source=source)
    e["payload"]["origin"] = origin
    return e


def counsel_ready(store):
    store.set_config("launcher.counsel", ["/bin/true"])
    for name, value in (("vendor.analyst", "anthropic"), ("vendor.counsel", "google"), ("model.counsel", "m")):
        store.set_config(name, value)


def idea_thesis(valid, ref="event:7", subject="NVDA", origin="user"):
    c = copy.deepcopy(valid)
    c.update(origin=origin, subject=subject, trigger={"kind": "idea", "ref": ref}, edge_assessment="weak",
             interpretation="the idea as a testable claim", assumptions=["natural reading"])
    return c


class Drafting(Launch):
    def __init__(self, store, contents=()):
        super().__init__()
        self.store, self.contents, self.made = store, list(contents), []

    def __call__(self, *a, **kw):
        if kw["profile"] == "analyst":
            for c in self.contents:
                self.made.append(self.store.draft(c, author="analyst")["id"])
            self.contents = []
        return super().__call__(*a, **kw)

    def profiles(self):
        return [c["profile"] for c in self.calls]


def used_up(store, n=1):
    """`n` automatic launches already made in the last hour."""
    for i in range(n):
        store.audit("launch", "attempt", profile="analyst", template="event_digest", event_ids=[900 + i], cost_cents=50)


def reasons(store, decision):
    return [r["reason"] for r in store.audit_rows(limit=1000) if r["decision"] == decision]


# ---- which events are the person's -------------------------------------------------------------------------------------
def test_a_submitted_idea_is_a_person_request(clock):
    assert waker.person_request(person_msg(7))


@pytest.mark.parametrize("event", [
    msg(7),                                             # ref r7: automatic
    person_msg(7, source="newsfeeder"),
    person_msg(7, origin="agent"),
    person_msg(7, topic="analysis_request"),
    person_msg(7, ref="ask-20261110T150000Z-abc123"),   # a request ref on the idea topic
    person_msg(7, topic="ideas_request"),               # an idea ref on the request topic
    person_msg(7, ref="idea-20261110T150000Z-ABC123"),
    {**person_msg(7), "kind": "news"},
])
def test_every_other_shape_stays_automatic(event):
    assert not waker.person_request(event)


# ---- the Analyst wake -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("limits", [{"hour": 1}, {"day": 1}])
def test_a_submitted_idea_is_not_refused_by_the_wake_counts(store, clock, limits):
    configure(store, **limits)
    used_up(store)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    assert len(launch.calls) == 1
    assert reasons(store, "launch")[-1] == waker.PERSON_LAUNCH_REASON
    assert store.launches_since(clock.now() - timedelta(hours=1)) == 2          # it still counts


def test_an_automatic_idea_still_obeys_the_counts_after_a_persons(store, clock):
    configure(store, hour=1)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    e.offer(msg(8))
    e.tick()
    assert len(launch.calls) == 1 and reasons(store, "skipped") == ["max_wakes_per_hour"]


@pytest.mark.parametrize("how,reason", [("pause", "paused"), ("cap", "max_daily_cost_usd")])
def test_the_pause_and_the_cost_cap_still_apply(store, clock, how, reason):
    configure(store, cap=1)
    if how == "pause":
        store.set_config("paused", True)
    else:
        used_up(store, 2)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    assert launch.calls == [] and reasons(store, "skipped") == [reason]


def test_another_template_gets_no_exemption(store, clock):
    configure(store, hour=1, rule=False)
    store.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "event_digest"})
    used_up(store)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    assert launch.calls == [] and reasons(store, "skipped") == ["max_wakes_per_hour"]


def test_submitted_ideas_are_reviewed_each_alone_and_at_once(store, clock):
    configure(store, debounce=300)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer(msg(1))                                     # automatic: gathered for 300 s
    e.offer(person_msg(2))
    e.offer(person_msg(3, ref=REF2))
    e.tick()                                            # no time passed
    assert len(launch.calls) == 2
    assert "- id 2 |" in launch.calls[0]["prompt"] and "- id 3 |" not in launch.calls[0]["prompt"]
    assert "- id 3 |" in launch.calls[1]["prompt"] and "- id 1 |" not in launch.calls[0]["prompt"]
    clock.advance(timedelta(seconds=300))
    e.tick()
    assert len(launch.calls) == 3 and "- id 1 |" in launch.calls[2]["prompt"]
    assert reasons(store, "launch") == [waker.PERSON_LAUNCH_REASON, waker.PERSON_LAUNCH_REASON, "attempt"]


# ---- the Counsel rounds ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("ref", ["event:7", "7"])
def test_the_counsel_round_of_a_submitted_idea_skips_the_counts(store, clock, valid, ref):
    configure(store, hour=1)
    counsel_ready(store)
    used_up(store)
    launch = Drafting(store, [idea_thesis(valid, ref=ref)])
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    e.tick()
    assert launch.profiles() == ["analyst", "counsel"] and reasons(store, "skipped") == []


def test_later_versions_skip_the_counts_too_also_after_a_restart(store, clock, valid):
    configure(store, hour=1)
    counsel_ready(store)
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    e.tick()
    tid = launch.made[0]
    v = store.get(tid)
    store.counsel_verdict(tid, version=1, content_hash=v["content_hash"], verdict="require_changes", concerns=["c"], reasoning="r",
                          model="m", vendor="google", actor="counsel")
    clock.advance(timedelta(hours=26))                  # long after the idea's wake
    changed = idea_thesis(valid)
    changed["confidence"] = "low"
    store.revise(tid, changed, author="analyst")
    store.request_counsel(tid, actor="analyst")
    used_up(store)
    launch2 = Drafting(store)
    engine(store, clock, launch2).tick()                # a new engine: only the audit tells
    assert launch2.profiles() == ["counsel"] and reasons(store, "skipped") == []


def test_the_counsel_round_still_obeys_the_cost_cap(store, clock, valid):
    configure(store, cap=1, cost=100)
    counsel_ready(store)
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_daily_cost_usd"]


def test_an_automatic_ideas_round_keeps_the_counts(store, clock, valid):
    configure(store, hour=1)
    counsel_ready(store)
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_wakes_per_hour"]


@pytest.mark.parametrize("content", [
    dict(ref="event:99"),                               # another idea's ref
    dict(ref="idea-other"),
])
def test_a_draft_of_another_idea_keeps_the_counts(store, clock, valid, content):
    configure(store, hour=1)
    counsel_ready(store)
    launch = Drafting(store, [idea_thesis(valid, **content)])
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    store.request_counsel(launch.made[0], actor="analyst")
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_wakes_per_hour"]


def test_a_draft_made_after_the_ideas_wake_keeps_the_counts(store, clock, valid):
    configure(store, hour=1)
    counsel_ready(store)
    launch = Drafting(store)
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    clock.advance(timedelta(minutes=5))
    tid = store.draft(idea_thesis(valid), author="analyst")["id"]
    store.request_counsel(tid, actor="analyst")
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_wakes_per_hour"]


def test_a_draft_without_an_idea_trigger_in_an_ideas_wake_keeps_the_counts(store, clock, valid):
    configure(store, hour=1)
    counsel_ready(store)
    plain = copy.deepcopy(valid)                        # origin analyst, no trigger
    launch = Drafting(store, [plain])
    e = engine(store, clock, launch)
    e.offer(person_msg(7))
    e.tick()
    store.request_counsel(launch.made[0], actor="analyst")
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_wakes_per_hour"]


def test_a_search_request_does_not_vouch_for_a_user_origin_draft(store, clock, valid):
    configure(store, hour=1, rule=False)
    store.add_rule({"match": {"topic": "ideas_request"}, "profile": "analyst", "template": "idea_search"})
    counsel_ready(store)
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(person_msg(7, ref="ask-20261110T150000Z-abc123", topic="ideas_request"))
    e.tick()
    store.request_counsel(launch.made[0], actor="analyst")
    e.tick()
    assert launch.profiles() == ["analyst"] and reasons(store, "skipped") == ["max_wakes_per_hour"]


# ---- `idea submit` refuses at once -------------------------------------------------------------------------------------
def set_up(run, *pairs):
    for name, value in pairs:
        assert run("settings", "set", name, str(value))[0] == 0


def spend(run, cents):
    s = AnalystStore(run.instance.db_path, run.clock)
    s.audit("launch", "attempt", profile="analyst", template="event_digest", cost_cents=cents)
    s.close()


def test_submit_refuses_while_paused_and_sends_nothing(run, hub):
    assert run("waker", "pause")[0] == 0
    code, out, err = run("idea", "submit", "x" * 600)
    assert code == 1 and "paused" in err and "analysts waker resume" in err
    assert hub.posts == [] and not list(run.instance.notes_dir.glob("*.md"))


def test_submit_refuses_when_the_cost_cap_has_no_room(run, hub):
    set_up(run, ("max_daily_cost_usd", 1), ("wake_cost_cents", 50))
    spend(run, 60)
    code, out, err = run("idea", "submit", "oil leads")
    assert code == 1 and hub.posts == []
    assert "max_daily_cost_usd" in err and "0.60" in err and "analysts settings set max_daily_cost_usd N" in err


def test_submit_warns_when_the_cap_leaves_one_wake(run, hub):
    set_up(run, ("max_daily_cost_usd", 1), ("wake_cost_cents", 50))
    spend(run, 50)
    code, out, err = run("idea", "submit", "oil leads")
    assert code == 0 and len(hub.posts) == 1
    assert "warning:" in out and "counsel requeue" in out


def test_submit_with_room_for_both_wakes_says_nothing_more(run, hub):
    set_up(run, ("max_daily_cost_usd", 5), ("wake_cost_cents", 50))
    code, out, err = run("idea", "submit", "oil leads")
    assert code == 0 and "warning:" not in out and err == ""


def test_the_wake_counts_never_refuse_a_submit(run, hub):
    set_up(run, ("max_daily_cost_usd", 50), ("wake_cost_cents", 50), ("max_wakes_per_hour", 1), ("max_wakes_per_day", 1))
    spend(run, 50)
    assert run("idea", "submit", "oil leads")[0] == 0


def test_a_submitted_ref_is_what_the_waker_calls_the_persons(run, hub):
    code, out, err = run("idea", "submit", "oil leads")
    fact = hub.posts[0][2]
    assert waker.person_request({**fact, "source": "manual"}) and fact["ref"] == ref_of(out)
