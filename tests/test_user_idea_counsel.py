"""Counsel is mandatory for a user idea: after a `user_idea` wake that exits 0 the waker itself sends every still-draft thesis created during that
wake with trigger {kind: idea, ref: one of the wake's event ids} to Counsel (actor `waker`, audited). No other template, no failed wake."""
from datetime import timedelta

import pytest

from analysts import waker
from analysts.errors import StoreError
from analysts.store import AnalystStore
from test_waker_engine import Launch, bar, configure, engine, msg

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    yield s
    s.close()


def idea_thesis(valid, ref="event:7", subject=None):
    valid.update(origin="user", trigger={"kind": "idea", "ref": ref}, edge_assessment="weak",
                 interpretation="the idea as a testable claim", assumptions=["natural reading"])
    if subject:
        valid["subject"] = subject
    return valid


class Drafting(Launch):
    """A fake Analyst: during the wake it drafts the given theses (and may request Counsel itself)."""
    def __init__(self, store, contents, request=(), code=0):
        super().__init__(code=code)
        self.store, self.contents, self.request, self.made = store, contents, request, []

    def __call__(self, *a, **kw):
        for i, c in enumerate(self.contents):
            t = self.store.draft(c, author="analyst")
            self.made.append(t["id"])
            if i in self.request:
                self.store.request_counsel(t["id"], actor="analyst")
        return super().__call__(*a, **kw)


def states(store, ids):
    return [store.get(i)["state"] for i in ids]


def test_a_draft_made_during_a_user_idea_wake_is_sent_to_counsel_by_the_waker(store, clock, valid):
    configure(store)
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    t = store.get(launch.made[0])
    assert t["state"] == "submitted_to_counsel"
    last = [x for x in t["transitions"] if x["to_state"] == "submitted_to_counsel"][0]
    assert last["actor"] == "waker" and last["actor_role"] == "analyst"
    rows = [r for r in store.audit_rows() if r["decision"] == "counsel_requested"]
    assert len(rows) == 1 and rows[0]["thesis_id"] == t["id"] and rows[0]["template"] == "user_idea" and rows[0]["event_ids"] == [7]
    assert [r["thesis_id"] for r in store.open_rounds()] == [t["id"]]               # exactly what Engine.pull_rounds reads
    assert any(f["kind"] == "frozen_thesis" for f in store.pending_filings())


def test_the_bare_event_id_form_of_the_ref_matches_too(store, clock, valid):
    configure(store)
    launch = Drafting(store, [idea_thesis(valid, ref="7")])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    assert states(store, launch.made) == ["submitted_to_counsel"]


def test_no_double_request_when_the_analyst_already_asked(store, clock, valid):
    configure(store)
    launch = Drafting(store, [idea_thesis(valid)], request=(0,))
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    t = store.get(launch.made[0])
    assert [x["to_state"] for x in t["transitions"]].count("submitted_to_counsel") == 1
    assert [x["actor"] for x in t["transitions"] if x["to_state"] == "submitted_to_counsel"] == ["analyst"]
    assert not [r for r in store.audit_rows() if r["decision"] in ("counsel_requested", "counsel_refused")]


def test_only_theses_of_this_wake_and_these_events_are_touched(store, clock, valid):
    import copy
    configure(store)
    before = store.draft(idea_thesis(copy.deepcopy(valid)), author="analyst")      # older draft with a matching ref, made before the wake
    clock.advance(timedelta(minutes=5))
    other = idea_thesis(copy.deepcopy(valid), ref="event:99", subject="AMD")        # this wake, but another idea's ref
    own = idea_thesis(copy.deepcopy(valid), subject="MSFT")
    plain = copy.deepcopy(valid)                                                    # this wake, no idea trigger
    plain["subject"] = "TSLA"
    launch = Drafting(store, [other, own, plain])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    other_id, own_id, plain_id = launch.made
    assert states(store, [before["id"], other_id, own_id, plain_id]) == ["draft", "draft", "submitted_to_counsel", "draft"]


def test_other_templates_are_never_auto_requested(store, clock, valid):
    configure(store, rule=False)
    store.add_rule({"match": {"kind": "bar"}, "profile": "analyst", "template": "event_digest"})
    launch = Drafting(store, [idea_thesis(valid, ref="event:8")])
    e = engine(store, clock, launch)
    e.offer(bar(8))
    e.tick()
    assert states(store, launch.made) == ["draft"]


def test_a_failed_wake_requests_nothing(store, clock, valid):
    configure(store)
    launch = Drafting(store, [idea_thesis(valid)], code=1)
    e = engine(store, clock, launch, max_attempts=3)
    e.offer(msg(7))
    e.tick()
    assert states(store, launch.made) == ["draft"]


def test_a_refusal_is_audited_not_raised_and_the_other_drafts_still_go(store, clock, valid, monkeypatch):
    import copy
    configure(store)
    real = store.request_counsel

    def flaky(tid, *, actor):
        if store.get(tid)["subject"] == "AMD":
            raise StoreError("refused for the test")
        return real(tid, actor=actor)
    monkeypatch.setattr(store, "request_counsel", flaky)
    a = idea_thesis(copy.deepcopy(valid), subject="AMD")
    b = idea_thesis(copy.deepcopy(valid), subject="MSFT")
    launch = Drafting(store, [a, b])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    assert states(store, launch.made) == ["draft", "submitted_to_counsel"]
    refused = [r for r in store.audit_rows() if r["decision"] == "counsel_refused"]
    assert len(refused) == 1 and refused[0]["thesis_id"] == launch.made[0] and "refused for the test" in refused[0]["reason"]
    assert any(r["decision"] == "woke" for r in store.audit_rows())


def test_the_counsel_round_is_then_woken_under_the_usual_limits(store, clock, valid):
    configure(store)
    store.set_config("launcher.counsel", ["/bin/true"])
    store.set_config("vendor.analyst", "vendorA")
    store.set_config("vendor.counsel", "vendorA")                       # the same vendor: the round is skipped, as for a round the Analyst requested
    store.set_config("model.counsel", "m")
    launch = Drafting(store, [idea_thesis(valid)])
    e = engine(store, clock, launch)
    e.offer(msg(7))
    e.tick()
    e.tick()
    assert any(r["reason"] == "counsel_vendor_not_different" for r in store.audit_rows())
    assert [c["profile"] for c in launch.calls] == ["analyst"]


def test_a_draft_made_by_a_failed_attempt_is_still_sent_when_a_retry_succeeds(store, clock, valid):
    """The first attempt drafts and then fails; the retry finds nothing more to write. The draft must not stay without Counsel."""
    configure(store)

    class Flaky(Drafting):
        def __call__(self, *a, **kw):
            n = len(self.calls)
            if n == 0:
                Drafting.__call__(self, *a, **kw)
                self.code = 1
            else:
                self.calls.append({})
                self.code = 0
                return 0, ""
            return self.code, self.why

    launch = Flaky(store, [idea_thesis(valid)])
    e = engine(store, clock, launch, retry_base=30)
    e.offer(msg(7))
    e.tick()
    assert states(store, launch.made) == ["draft"]
    clock.advance(timedelta(seconds=31))
    e.tick()
    assert states(store, launch.made) == ["submitted_to_counsel"]
