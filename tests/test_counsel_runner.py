"""The Counsel runner: a frozen version submitted to Counsel is a round; the waker wakes profile `counsel` for it under the same limits, audit
and cost rules as the Analyst, with its own launcher and a person-declared (different) vendor. Fake launcher, fixed clock, no network."""
import re
from datetime import timedelta

import pytest

from analysts import waker
from analysts.errors import StoreError
from analysts.store import AnalystStore
from test_waker_engine import Launch, configure, engine

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    s.set_setting("min_sample_n", 30, actor="test")
    yield s
    s.close()


def counsel_politics(store, *, analyst="vendorA", counsel="vendorB", model="big-model", launcher=("/bin/true",), **kw):
    configure(store, rule=False, **kw)
    if launcher:
        store.set_config("launcher.counsel", list(launcher))
    if analyst:
        store.set_config("vendor.analyst", analyst)
    if counsel:
        store.set_config("vendor.counsel", counsel)
    if model:
        store.set_config("model.counsel", model)


def submit(store, valid):
    t = store.draft(valid, author="analyst")
    store.request_counsel(t["id"], actor="analyst")
    return t


def test_nothing_is_pulled_until_the_counsel_launcher_is_set(store, clock, valid):
    counsel_politics(store, launcher=None)
    submit(store, valid)
    launch = Launch()
    eng = engine(store, clock, launch)
    eng.tick()
    assert launch.calls == [] and store.audit_rows() == []


def test_a_submitted_round_wakes_counsel_once_with_the_counsel_launcher(store, clock, valid):
    counsel_politics(store, launcher=("/opt/counsel-run", "--x"))
    t = submit(store, valid)
    launch = Launch()
    eng = engine(store, clock, launch)
    eng.tick()
    eng.tick()
    assert len(launch.calls) == 1
    call = launch.calls[0]
    assert call["argv"] == ["/opt/counsel-run", "--x"] and call["profile"] == "counsel"
    rows = store.audit_rows()
    assert [r["decision"] for r in rows] == ["launch", "woke"]
    assert rows[0]["profile"] == "counsel" and rows[0]["thesis_id"] == t["id"] and rows[0]["version"] == 1 and rows[0]["cost_cents"] == 50
    # a woken round is not woken again, even on a new engine (a restart)
    eng2 = engine(store, clock, Launch())
    eng2.tick()
    assert len(store.audit_rows()) == 2


def test_the_counsel_prompt_has_ids_and_hash_only_never_thesis_text_or_confidence(store, clock, valid):
    counsel_politics(store)
    t = submit(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    prompt = launch.calls[0]["prompt"]
    assert f"thesis {t['id']}" in prompt and "version 1" in prompt and t["content_hash"] in prompt
    for leak in (valid["claim"], valid["rationale"], "medium", "NVDA", "SOXX"):
        assert leak not in prompt
    assert "Counsel" in prompt and "counsel record" in prompt and "Analyst (agent profile" not in prompt
    assert re.search(r"never (place|record|suggest)", prompt)


def test_counsel_obeys_the_hourly_limit_and_a_failed_attempt_counts(store, clock, valid):
    counsel_politics(store, hour=1)
    submit(store, valid)
    launch = Launch(code=1)
    eng = engine(store, clock, launch, retry_base=10)
    eng.tick()
    assert len(launch.calls) == 1
    clock.advance(timedelta(seconds=11))
    eng.tick()
    assert len(launch.calls) == 1 and store.audit_rows()[-1]["reason"] == "max_wakes_per_hour"


def test_a_paused_waker_skips_the_round_and_records_it(store, clock, valid):
    counsel_politics(store)
    store.set_config("paused", True)
    submit(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    last = store.audit_rows()[-1]
    assert launch.calls == [] and last["decision"] == "skipped" and last["reason"] == "paused" and last["profile"] == "counsel"


def test_unset_limits_name_themselves_and_nothing_launches(store, clock, valid):
    counsel_politics(store, cap=None)
    submit(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows()[-1]["reason"] == "unset:max_daily_cost_usd"


def test_the_cost_cap_is_shared_and_enforced_for_counsel(store, clock, valid):
    counsel_politics(store, cost=300, cap=5)
    submit(store, valid)
    store.audit("launch", "attempt", profile="analyst", template="user_idea", cost_cents=300)     # the Analyst already spent 3 USD today
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows()[-1]["reason"] == "max_daily_cost_usd"


@pytest.mark.parametrize("missing", ["vendor.analyst", "vendor.counsel", "model.counsel"])
def test_counsel_does_not_wake_without_a_declared_identity(store, clock, valid, missing):
    kwarg = {"vendor.analyst": "analyst", "vendor.counsel": "counsel", "model.counsel": "model"}[missing]
    counsel_politics(store, **{kwarg: None})
    submit(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows()[-1]["reason"] == f"unset:{missing}"


def test_counsel_never_wakes_when_the_vendor_is_the_analysts(store, clock, valid):
    counsel_politics(store, analyst="Acme ", counsel="acme")
    submit(store, valid)
    launch = Launch()
    engine(store, clock, launch).tick()
    last = store.audit_rows()[-1]
    assert launch.calls == [] and last["decision"] == "skipped" and last["reason"] == "counsel_vendor_not_different"


def test_a_failed_counsel_launch_is_retried_then_abandoned_and_survives_a_restart(store, clock, valid):
    counsel_politics(store, hour=50, day=50, cap=100)
    submit(store, valid)
    launch = Launch(code=2)
    eng = engine(store, clock, launch, retry_base=10, max_attempts=3)
    eng.tick()
    clock.advance(timedelta(seconds=11))
    eng.tick()
    eng2 = engine(store, clock, launch, retry_base=10, max_attempts=3)      # restart: attempts come back from the audit
    clock.advance(timedelta(seconds=30))
    eng2.tick()
    clock.advance(timedelta(seconds=60))
    eng2.tick()
    assert len(launch.calls) == 3
    assert store.audit_rows()[-1]["decision"] == "abandoned"


def test_a_verdict_recorded_before_the_wake_closes_the_round_without_a_launch(store, clock, valid):
    counsel_politics(store)
    t = submit(store, valid)
    store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="approve", concerns=[], reasoning="ok", model="m", vendor="v", actor="counsel")
    launch = Launch()
    engine(store, clock, launch).tick()
    assert launch.calls == [] and store.audit_rows() == []


def test_a_round_closed_while_a_retry_waits_is_not_launched_again(store, clock, valid):
    counsel_politics(store, hour=50, day=50, cap=100)
    t = submit(store, valid)
    launch = Launch(code=1)
    eng = engine(store, clock, launch, retry_base=10)
    eng.tick()
    store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="reject", concerns=["no"], reasoning="r", model="m", vendor="v", actor="counsel")
    clock.advance(timedelta(seconds=11))
    eng.tick()
    assert len(launch.calls) == 1 and store.audit_rows()[-1]["reason"] == "round_closed"


def test_a_revised_version_is_a_new_round(store, clock, valid):
    counsel_politics(store)
    t = submit(store, valid)
    launch = Launch()
    eng = engine(store, clock, launch)
    eng.tick()
    store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="require_changes", concerns=["fix"], reasoning="r", model="m", vendor="v", actor="counsel")
    valid["claim"] = "NVDA beats SOXX by at least 3 percent over 10 sessions after the gap-down"
    valid["success"]["threshold_pct"] = 3.0
    store.revise(t["id"], valid, author="analyst")
    store.request_counsel(t["id"], actor="analyst")
    eng.tick()
    assert len(launch.calls) == 2 and "version 2" in launch.calls[1]["prompt"]


def test_a_woken_round_with_no_verdict_is_listed_and_can_be_requeued(store, clock, valid):
    counsel_politics(store)
    t = submit(store, valid)
    launch = Launch()
    eng = engine(store, clock, launch)
    eng.tick()
    rounds = store.open_rounds()
    assert [(r["thesis_id"], r["version"], r["final"]) for r in rounds] == [(t["id"], 1, True)]
    store.requeue_round(t["id"], actor="person")
    eng.tick()
    assert len(launch.calls) == 2


def test_requeue_refuses_a_round_that_is_pending_or_not_open(store, clock, valid):
    counsel_politics(store)
    t = submit(store, valid)
    with pytest.raises(StoreError):
        store.requeue_round(t["id"], actor="person")        # still waiting for its first wake
    with pytest.raises(StoreError):
        store.requeue_round(999, actor="person")


def test_hub_rules_still_refuse_profile_counsel(store):
    with pytest.raises(StoreError):
        store.add_rule({"match": {"topic": "idea"}, "profile": "counsel", "template": "user_idea"})


def test_the_audit_columns_are_added_to_an_older_database(tmp_path, clock):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE wake_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL, profile TEXT, template TEXT, "
               "rule_ids TEXT NOT NULL, event_ids TEXT NOT NULL, scan_id INTEGER, cost_cents INTEGER NOT NULL DEFAULT 0, attempt INTEGER, exit_code INTEGER)")
    db.commit()
    db.close()
    s = AnalystStore(path, clock)
    s.audit("info", "x", thesis_id=3, version=2)
    assert s.audit_rows()[0]["thesis_id"] == 3
    s.close()
