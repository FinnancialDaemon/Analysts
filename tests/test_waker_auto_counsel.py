"""After a successful event_digest or daily_scan wake the waker sends the Analyst's still-draft theses (origin analyst, made during the wake) to Counsel,
audited; user-idea drafts keep their own path; prompt texts carry the 2026-11-24 review changes."""
import copy
from datetime import timedelta

import pytest

from analysts import waker
from test_user_idea_counsel import Drafting, idea_thesis, states
from test_waker_engine import bar, configure, engine
from analysts.store import AnalystStore

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    yield s
    s.close()


def own(valid, subject="NVDA"):
    c = copy.deepcopy(valid)
    c["origin"] = "analyst"
    c["subject"] = subject
    return c


def digest_rule(store):
    store.add_rule({"match": {"kind": "bar"}, "profile": "analyst", "template": "event_digest"})


def test_event_digest_drafts_are_sent_to_counsel_with_audit(store, clock, valid):
    configure(store, rule=False)
    digest_rule(store)
    launch = Drafting(store, [own(valid)])
    e = engine(store, clock, launch)
    e.offer(bar(8))
    e.tick()
    assert states(store, launch.made) == ["submitted_to_counsel"]
    rows = [r for r in store.audit_rows() if r["decision"] == "counsel_requested"]
    assert len(rows) == 1 and rows[0]["reason"] == "event_digest_auto" and rows[0]["thesis_id"] == launch.made[0]


def test_daily_scan_drafts_are_sent_to_counsel(store, clock, valid):
    configure(store, rule=False)
    store.enqueue_scan()
    launch = Drafting(store, [own(valid)])
    e = engine(store, clock, launch)
    e.tick()
    assert states(store, launch.made) == ["submitted_to_counsel"]
    rows = [r for r in store.audit_rows() if r["decision"] == "counsel_requested"]
    assert rows and rows[0]["reason"] == "daily_scan_auto"


def test_old_drafts_user_drafts_and_failed_wakes_are_not_touched(store, clock, valid):
    configure(store, rule=False)
    digest_rule(store)
    before = store.draft(own(valid, "AMD"), author="analyst")
    clock.advance(timedelta(minutes=5))
    launch = Drafting(store, [idea_thesis(copy.deepcopy(valid), ref="event:8", subject="MSFT"), own(valid, "TSLA")], code=1)
    e = engine(store, clock, launch, max_attempts=3)
    e.offer(bar(8))
    e.tick()
    assert states(store, [before["id"]] + launch.made) == ["draft", "draft", "draft"]


def test_user_drafts_stay_drafts_in_a_digest_wake(store, clock, valid):
    configure(store, rule=False)
    digest_rule(store)
    launch = Drafting(store, [idea_thesis(copy.deepcopy(valid), ref="event:99", subject="MSFT"), own(valid)])
    e = engine(store, clock, launch)
    e.offer(bar(8))
    e.tick()
    assert states(store, launch.made) == ["draft", "submitted_to_counsel"]


def test_prompt_changes(clock):
    t = waker.TASKS
    for k in ("event_digest", "daily_scan"):
        assert "analysts thesis request-counsel ID" in t[k] and "never tracked or graded" in t[k]
    assert "writes nothing" not in t["daily_scan"] and "Always save the sweep report" in t["daily_scan"]
    assert "3c)" in t["user_idea"] and "get_levels" in t["user_idea"] and "reward-risk" in t["user_idea"] and "avoid" in t["user_idea"] and "lens" in t["user_idea"]
    assert "Never weaken" not in waker.REVISE_TASK and "anchored to a measured level" in waker.REVISE_TASK
    assert "request-counsel" not in t["user_idea"].lower()
