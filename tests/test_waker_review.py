"""Review fixes for the waker: launcher stdin cannot hang the deadline, capped event lists, revision wakes request Counsel, env filter,
stale scans, interrupts are not failures. Fake launchers, fixed clock, no network."""
import json
import sys
import threading
import time
from datetime import timedelta

import pytest

from analysts import waker
from analysts.store import AnalystStore
from test_waker_engine import Launch, bar, configure, engine
from test_revise_disputed import dispute

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 3, actor="test")
    s.set_setting("min_sample_n", 30, actor="test")
    yield s
    s.close()


# ---- 1: stdin writer cannot block the deadline ------------------------------------------------------------------------
def test_big_prompt_and_a_launcher_that_ignores_stdin_times_out_and_honours_stop():
    big = "x" * 2_000_000
    t0 = time.monotonic()
    code, why = waker.run_launcher([sys.executable, "-c", "import time; time.sleep(30)"], big, wake_id=1, profile="analyst", timeout=0.6)
    assert (code, why) == (None, "timeout") and time.monotonic() - t0 < 10
    stop = threading.Event()
    threading.Timer(0.4, stop.set).start()
    t0 = time.monotonic()
    code, why = waker.run_launcher([sys.executable, "-c", "import time; time.sleep(30)"], big, wake_id=1, profile="analyst", stop=stop)
    assert (code, why) == (None, "interrupted") and time.monotonic() - t0 < 10


def test_big_prompt_still_reaches_a_launcher_that_reads_it(tmp_path):
    out = tmp_path / "n.txt"
    code, why = waker.run_launcher([sys.executable, "-c", f"import sys; open({str(out)!r},'w').write(str(len(sys.stdin.read())))"], "y" * 1_000_000,
                                   wake_id=1, profile="analyst")
    assert (code, why) == (0, "") and out.read_text() == "1000000"


def test_event_list_in_the_prompt_is_capped_and_says_so(clock):
    events = [bar(i) for i in range(1, 201)]
    p = waker.build_prompt("event_digest", events, None, clock.now())
    assert p.count("\n- id ") == 50 and "- id 50 |" in p and "- id 51 |" not in p
    assert "150 more events" in p and "MCP" in p
    p2 = waker.build_prompt("event_digest", events[:50], None, clock.now())
    assert "more events" not in p2


# ---- 2: revision wake that forgets request-counsel -------------------------------------------------------------------
def test_revision_wake_that_forgot_request_counsel_is_sent_by_the_waker(store, clock, valid):
    configure(store, rule=False)
    tid, v = dispute(store, valid)
    store.request_revision(tid, actor="person")
    rev = dict(valid, claim=valid["claim"] + " revised")

    def launch(argv, prompt, *, wake_id, profile, stop=None):
        store.revise(tid, rev, author="analyst")                       # revises but does not request Counsel
        return 0, ""
    engine(store, clock, launch).tick()
    assert store._state(tid) == "submitted_to_counsel"
    reasons = [(r["decision"], r["reason"]) for r in store.audit_rows()]
    assert ("counsel_requested", "revision_auto") in reasons


def test_revision_wake_that_did_not_revise_is_audited(store, clock, valid):
    configure(store, rule=False)
    tid, _ = dispute(store, valid)
    store.request_revision(tid, actor="person")
    engine(store, clock, Launch()).tick()
    assert store._state(tid) == "disputed"
    assert ("info", "revision_not_submitted") in [(r["decision"], r["reason"]) for r in store.audit_rows()]


def test_revision_wake_that_already_requested_counsel_is_left_alone(store, clock, valid):
    configure(store, rule=False)
    tid, _ = dispute(store, valid)
    store.request_revision(tid, actor="person")

    def launch(argv, prompt, *, wake_id, profile, stop=None):
        store.revise(tid, dict(valid, claim=valid["claim"] + " r2"), author="analyst")
        store.request_counsel(tid, actor="analyst")
        return 0, ""
    engine(store, clock, launch).tick()
    reasons = [r["decision"] for r in store.audit_rows()]
    assert "counsel_requested" not in reasons and "counsel_refused" not in reasons


# ---- 2b: env filter ------------------------------------------------------------------------------------------------
def test_env_filter_drops_secret_looking_names(tmp_path, monkeypatch):
    for k in ("EVENTHUB_TOKEN", "REGISTRAR_DSN", "DB_PASSWORD", "MY_SECRET", "X_PASSWD", "AWS_CREDENTIALS", "SAFE_VAR"):
        monkeypatch.setenv(k, "v")
    out = tmp_path / "e.txt"
    code, _ = waker.run_launcher([sys.executable, "-c", f"import os; open({str(out)!r},'w').write(','.join(sorted(k for k in os.environ if k in "
                                  "('EVENTHUB_TOKEN','REGISTRAR_DSN','DB_PASSWORD','MY_SECRET','X_PASSWD','AWS_CREDENTIALS','SAFE_VAR'))))"], "p", wake_id=1, profile="analyst")
    assert code == 0 and out.read_text() == "SAFE_VAR"


# ---- 3: stale scans ------------------------------------------------------------------------------------------------
def test_old_queued_scans_are_closed_not_replayed_and_the_day_is_in_the_prompt(store, clock):
    configure(store, hour=100, day=100, cost=1, cap=100, rule=False)
    old = []
    for _ in range(3):
        old.append(store.enqueue_scan()[0])
        clock.advance(timedelta(days=1))
    today, _ = store.enqueue_scan()
    launch = Launch()
    engine(store, clock, launch).tick()
    assert len(launch.calls) == 1 and clock.now().strftime("%Y-%m-%d") in launch.calls[0]["prompt"]
    assert store.pending_scans() == []
    stale = [r for r in store.audit_rows() if r["reason"] == "scan_stale"]
    assert sorted(r["scan_id"] for r in stale) == old and all(r["decision"] == "skipped" for r in stale)


# ---- 4: interrupts are not failures --------------------------------------------------------------------------------
def test_interrupts_do_not_count_towards_max_attempts(store, clock):
    configure(store, hour=100, day=100, cost=1, cap=100, rule=False)
    sid, _ = store.enqueue_scan()
    for _ in range(3):
        engine(store, clock, Launch(code=None, why="interrupted"), max_attempts=2).tick()
    engine(store, clock, Launch(code=1), max_attempts=2, retry_base=10).tick()
    assert store.audit_rows()[-1]["decision"] == "failed"          # one real failure of two: not abandoned
    assert store.pending_scans() == [sid]


def test_interrupted_scan_and_round_do_not_inflate_failure_counts(store, clock):
    configure(store, hour=100, day=100, cost=1, cap=100, rule=False)
    sid, _ = store.enqueue_scan()
    for _ in range(3):
        e = engine(store, clock, Launch(code=None, why="interrupted"))
        e.tick()
    assert store.failed_attempts(sid) == 0
