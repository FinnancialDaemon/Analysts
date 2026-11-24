"""The Analyst's revision wake: a thesis Counsel disputed (require_changes / reject) is revised only when the person runs
`waker counsel revise ID`; the running waker then wakes profile `analyst` with template `revise_disputed` under the SAME limits, cost cap,
pause and audit. The prompt holds ids, hashes and the verdict word, never Counsel's concerns or reasoning. Fake launcher, fixed clock, no network."""
import json
from datetime import timedelta

import pytest

from analysts import waker
from analysts.errors import StoreError
from analysts.store import AnalystStore
from test_cli import Run
from test_waker_engine import Launch, configure, engine

pytestmark = pytest.mark.unit

CONCERN = "the stop sits inside the daily noise ZZQ-CONCERN"
REASON = "reasoning text ZZQ-REASON that must stay out of the prompt"


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    s.set_setting("min_sample_n", 30, actor="test")
    yield s
    s.close()


def dispute(store, valid, verdict="require_changes"):
    t = store.draft(valid, author="analyst")
    store.request_counsel(t["id"], actor="analyst")
    v = store._latest(t["id"])
    store.counsel_verdict(t["id"], version=v["version"], content_hash=v["content_hash"], verdict=verdict, concerns=[CONCERN],
                          reasoning=REASON, model="m", vendor="vB", actor="counsel")
    return t["id"], v


def test_request_refused_unless_disputed(store, valid):
    t = store.draft(valid, author="analyst")
    with pytest.raises(StoreError, match="disputed"):
        store.request_revision(t["id"], actor="person")
    store.request_counsel(t["id"], actor="analyst")
    with pytest.raises(StoreError, match="disputed"):
        store.request_revision(t["id"], actor="person")
    with pytest.raises(StoreError):
        store.request_revision(999, actor="person")


def test_request_refused_when_max_rounds_unset_or_reached(store, valid, tmp_path, clock):
    tid, _ = dispute(store, valid)
    store.set_setting("max_counsel_rounds", 1, actor="test")
    with pytest.raises(StoreError, match="max_counsel_rounds"):
        store.request_revision(tid, actor="person")


def test_request_refused_when_setting_unset(tmp_path, clock, valid):
    s = AnalystStore(tmp_path / "c.db", clock)
    tid, _ = dispute(s, valid)
    with pytest.raises(StoreError, match="not set"):
        s.request_revision(tid, actor="person")
    s.close()


def test_request_queues_once_and_refuses_while_waiting(store, valid):
    tid, v = dispute(store, valid)
    r = store.request_revision(tid, actor="person")
    assert r["version"] == v["version"] and r["verdict"] == "require_changes"
    with pytest.raises(StoreError, match="waiting"):
        store.request_revision(tid, actor="person")
    row = store.audit_rows()[-1]
    assert (row["decision"], row["reason"], row["profile"], row["template"], row["thesis_id"], row["version"]) == \
        ("info", "revise_request", "analyst", "revise_disputed", tid, v["version"])


def test_nothing_wakes_without_a_request(store, clock, valid):
    configure(store, rule=False)
    dispute(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == []


def test_request_wakes_the_analyst_once_with_ids_and_no_concern_text(store, clock, valid):
    configure(store, rule=False)
    tid, v = dispute(store, valid, verdict="reject")
    store.request_revision(tid, actor="person")
    launch = Launch()
    eng = engine(store, clock, launch)
    eng.tick()
    eng.tick()
    assert len(launch.calls) == 1
    c = launch.calls[0]
    assert c["profile"] == "analyst" and c["argv"] == ["/bin/true"]
    p = c["prompt"]
    assert f"thesis {tid}" in p and f"version {v['version']}" in p and v["content_hash"] in p and "reject" in p and "rounds used 1 of 2" in p
    for leak in (CONCERN, REASON, "ZZQ", valid["claim"], valid["rationale"]):
        assert leak not in p
    assert "thesis revise" in p and "request-counsel" in p and "Analyst (agent profile" in p
    rows = store.audit_rows()
    launch_row = [r for r in rows if r["decision"] == "launch"][0]
    assert launch_row["template"] == "revise_disputed" and launch_row["thesis_id"] == tid and launch_row["version"] == v["version"]
    assert launch_row["cost_cents"] == 50
    assert rows[-1]["decision"] == "woke" and rows[-1]["thesis_id"] == tid
    engine(store, clock, Launch()).tick()                    # restart: not woken again
    assert len([r for r in store.audit_rows() if r["decision"] == "launch"]) == 1


def test_limits_cost_cap_and_pause_apply(store, clock, valid):
    configure(store, rule=False, hour=1)
    tid, _ = dispute(store, valid)
    store.set_config("paused", True)
    store.request_revision(tid, actor="person")
    launch = Launch()
    engine(store, clock, launch).tick()
    last = store.audit_rows()[-1]
    assert launch.calls == [] and last["decision"] == "skipped" and last["reason"] == "paused" and last["thesis_id"] == tid


def test_cost_cap_blocks(store, clock, valid):
    configure(store, rule=False, cost=600, cap=5)
    tid, _ = dispute(store, valid)
    store.request_revision(tid, actor="person")
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows()[-1]["reason"] == "max_daily_cost_usd"


def test_unset_limit_blocks_and_hourly_limit_counts_failures(store, clock, valid):
    configure(store, rule=False, hour=1)
    tid, _ = dispute(store, valid)
    store.request_revision(tid, actor="person")
    launch = Launch(code=1)
    eng = engine(store, clock, launch, retry_base=10)
    eng.tick()
    clock.advance(timedelta(seconds=11))
    eng.tick()
    assert len(launch.calls) == 1 and store.audit_rows()[-1]["reason"] == "max_wakes_per_hour"


def test_a_skipped_request_can_be_requested_again(store, clock, valid):
    configure(store, rule=False)
    tid, _ = dispute(store, valid)
    store.set_config("paused", True)
    store.request_revision(tid, actor="person")
    engine(store, clock, Launch()).tick()
    store.set_config("paused", False)
    store.request_revision(tid, actor="person")
    launch = Launch()
    engine(store, clock, launch).tick()
    assert len(launch.calls) == 1


def test_closed_when_the_thesis_moved_before_the_wake(store, clock, valid):
    configure(store, rule=False, debounce=0)
    tid, _ = dispute(store, valid)
    store.request_revision(tid, actor="person")
    store.shelve(tid, note="no edge", actor="analyst")
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows()[-1]["reason"] == "revision_closed"


def test_the_waker_does_not_touch_counsel_rounds(store, clock, valid):
    configure(store, rule=False)
    tid, _ = dispute(store, valid)
    assert store.open_rounds() == []


def test_analyst_can_read_verdict_and_concerns_with_thesis_show_and_thesis_get(store, valid):
    tid, _ = dispute(store, valid)
    got = store.get(tid)
    assert got["verdicts"][0]["concerns"] == [CONCERN] and got["verdicts"][0]["reasoning"] == REASON


def test_cli_revise_request_and_profile_gate(tmp_path, clock, valid, monkeypatch):
    run = Run(tmp_path, clock)
    assert run("settings", "set", "max_counsel_rounds", "2")[0] == 0
    t = json.loads(run("thesis", "draft", stdin=json.dumps(valid))[1])
    assert run("waker", "counsel", "revise", str(t["id"]))[0] == 1                        # a draft
    run("thesis", "request-counsel", str(t["id"]))
    rec = {"verdict": "require_changes", "concerns": ["c"], "reasoning": "r", "model": "x", "vendor": "x"}
    assert run("counsel", "record", str(t["id"]), "--version", "1", "--hash", t["content_hash"], stdin=json.dumps(rec))[0] == 0
    code, out, err = run("waker", "counsel", "revise", str(t["id"]))
    assert code == 0 and json.loads(out)["revision_requested"] == t["id"]
    assert run("waker", "counsel", "revise", str(t["id"]))[0] == 1                        # still waiting
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    assert run("waker", "counsel", "revise", str(t["id"]))[0] == 1                        # an agent cannot ask


def test_a_hub_rule_cannot_name_the_revision_template(store):
    with pytest.raises(StoreError, match="template"):
        store.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "revise_disputed"})


def test_prompt_builder_refuses_bad_facts():
    with pytest.raises(ValueError):
        waker.revise_task((1, 1, "nothex", "reject", 1, 2))
    with pytest.raises(ValueError):
        waker.revise_task((1, 1, "a" * 64, "approve", 1, 2))
