"""`analysts earnings refresh|wait` (decided 2026-11-27): the Operator, after
asking the person, collects both earnings calendars and runs the filter in a
detached worker. findaemon and datafeeder are always fakes here."""
import io
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from analysts import (cli, earnings_picks, earnings_refresh, feeders, ideas,
                      ticker, waker)
from analysts.config import get_instance
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_cli import Run
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_waker_engine import Launch, configure, msg

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]

ROOT = Path(__file__).resolve().parents[1]
REF = "refresh-20261110T150000Z-abc123"
DF = ["/stub/datafeeder", "--home", "/stub/df_home", "--instance", "paper",
      "--port", "8701"]
STOP = ["/stub/findaemon", "stop", "data"]
START = ["/stub/findaemon", "start", "data"]
SIGNALS = [signal.SIGTERM, signal.SIGHUP, signal.SIGINT]


@pytest.fixture(autouse=True)
def no_live_programs(tmp_path, monkeypatch):
    """Whatever a test forgets to fake cannot reach a real program."""
    for name in ("FINDAEMON", "DATAFEEDER", "NEWSFEEDER"):
        monkeypatch.setenv(f"ANALYSTS_{name}_BIN",
                           str(tmp_path / f"no-such-{name.lower()}"))
    monkeypatch.setenv("FINDAEMON_HOME", str(tmp_path / "findaemon_home"))


def add_token(instance):
    path = instance.token_file("datafeeder")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test-token\n")


@pytest.fixture
def store(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    yield s
    s.close()


@pytest.fixture
def ready(inst, store):
    configure_settings(store)
    add_token(inst)
    return store


def lock_is_held(instance):
    with feeders.lock(instance.db_path) as free:
        return not free


def calendar_json(provider, **kw):
    data = {"provider": provider, "from": AS_OF, "to": "2026-12-08",
            "requests": 1, "new": 3, "revised": 0, "unchanged": 0,
            "moved": 0, "skipped": 0, "symbols_count": 3, "errors": []}
    data.update(kw)
    return json.dumps(data)


def kind_of(argv):
    if argv[0].endswith("findaemon"):
        return argv[1]
    if "earnings" in argv:
        return argv[argv.index("--provider") + 1]
    return "lookup"


class Feeders:
    """Fake findaemon and datafeeder. `on[kind]` replaces the answer of one
    command: a (code, out, err) tuple or a callable."""

    def __init__(self, instance, bars=None, **on):
        self.instance, self.on, self.calls = instance, on, []
        self.locked = []
        self.bars = {"SPY": spy()} if bars is None else bars

    def __call__(self, argv):
        self.calls.append(list(argv))
        self.locked.append(lock_is_held(self.instance))
        kind = kind_of(argv)
        if kind in self.on:
            answer = self.on[kind]
            return answer() if callable(answer) else answer
        if kind in ("alphavantage", "nasdaq"):
            return 0, calendar_json(kind), ""
        if kind == "lookup":
            sym = argv[-2]
            self.bars[sym] = make_bars(70)
            return 0, json.dumps({"symbol": sym, "bars_count": 70,
                                  "errors": [], "refusals": []}), ""
        return 0, "", ""

    @property
    def kinds(self):
        return [kind_of(c) for c in self.calls]


def spy(end=AS_OF):
    return make_bars(70, start_price=500.0, step=0.5, end_date=end)


def report_date():
    return "2026-11-18"


def work(inst, clock, fake, items=None, **kw):
    items = [cal_row("AAA", report_date())] if items is None else items
    kw.setdefault("get", make_feeder(items, fake.bars))
    kw.setdefault("sleep", lambda s: None)
    code = earnings_refresh.work(inst, clock, REF, runner=fake,
                                 paths=FAKE_PATHS, **kw)
    return code, rows_of(inst, clock)


def rows_of(inst, clock, ref=REF):
    s = AnalystStore(inst.db_path, clock)
    try:
        return s.earnings_refresh(ref)
    finally:
        s.close()


def latest_run(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    try:
        return s.latest_earnings_run()
    finally:
        s.close()


# ---- the permissions -----------------------------------------------------
def test_only_the_operator_may_refresh_and_wait():
    assert cli.PROFILE_GROUPS["operator"]["earnings"] == {"refresh", "wait"}
    for profile in ("analyst", "counsel"):
        for sub in ("refresh", "wait"):
            assert not cli.profile_allows(profile, "earnings", sub)
    assert not cli.profile_allows("operator", "radar", "earnings")


def test_the_operator_is_asked_before_a_refresh_and_never_for_a_wait():
    text = (ROOT / "agents/operator-settings.json").read_text()
    p = json.loads(text)["permissions"]
    for rule in ("Bash(analysts earnings refresh)",
                 "Bash(analysts earnings refresh *)"):
        assert rule in p["ask"]
        assert rule not in p["allow"] + p["deny"]
    wait = "Bash(analysts earnings wait *)"
    assert wait in p["allow"] and wait not in p["ask"] + p["deny"]
    assert "Bash(analysts radar *)" in p["deny"]
    earnings = [r for r in p["allow"] if "earnings" in r]
    assert earnings == [wait]


def test_refresh_takes_no_flags_and_wait_takes_a_ref_and_a_timeout():
    parser = cli.build_parser()
    args = parser.parse_args(["earnings", "wait", REF])
    assert args.ref == REF and args.timeout == 100
    for argv in (["earnings", "refresh", "--no-lookup"],
                 ["earnings", "refresh", "now"], ["earnings", "wait"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


@pytest.mark.parametrize("path", [
    "skills/operator/SKILL.md", "deploy/operator_workspace/CLAUDE.md"])
def test_operator_texts_ask_first_then_refresh_and_wait(path):
    text = (ROOT / path).read_text()
    for part in ("analysts earnings refresh",
                 "analysts earnings wait REF --timeout 100", "data_date",
                 "data_date_behind", "wait for yes", "findaemon start data",
                 "refresh_in_progress", "calendar_failed"):
        assert part in text, part
    flat = " ".join(text.split())
    assert "`analysts radar earnings` (his to run)" not in flat
    assert "`analysts radar earnings` (theirs to run)" not in flat


def test_the_workspace_readme_names_the_refresh():
    text = (ROOT / "deploy/operator_workspace/README.md").read_text()
    assert "earnings refresh" in text and "earnings wait" in text


# ---- the worker: the whole run ------------------------------------------
def test_a_refresh_collects_both_calendars_restarts_and_filters(inst, clock,
                                                                ready):
    fake = Feeders(inst)
    code, rows = work(inst, clock, fake)
    assert code == 0, rows
    tail = ["earnings", "collect", "--all", "--days-back", "0",
            "--days-ahead", "28", "--provider"]
    assert fake.calls[:4] == [
        STOP, DF + tail + ["alphavantage", "--json"],
        DF + tail + ["nasdaq", "--json"], START]
    # the filter's own price fetch, under the same lock
    assert fake.kinds[4:] == ["stop", "lookup", "start"]
    assert all(fake.locked) and not lock_is_held(inst)
    assert rows["start"]["status"] == "running"
    assert rows["start"]["detail"]["pid"] == os.getpid()
    done = rows["finish"]
    assert done["status"] == "done"
    d = done["detail"]
    assert d["data_date"] == AS_OF and d["as_of"] == AS_OF
    assert d["picks"] == 1 and d["scored"] == 1 and d["not_scored"] == {}
    assert d["warnings"] == [] and d["datafeeder_restarted"] is True
    assert "person_command" not in d
    assert d["calendar"]["alphavantage"]["ok"] is True
    assert d["calendar"]["nasdaq"]["new"] == 3
    assert latest_run(inst, clock)["summary"]["stage2_lookups_run"] == 1


def test_the_lock_is_held_while_the_filter_reads_and_waits(inst, clock,
                                                           ready):
    bars = {"SPY": spy("2026-11-06")}
    fake = Feeders(inst, bars)
    seen = []
    base = make_feeder([cal_row("AAA", report_date())], bars)

    def get(path, query=None):
        seen.append(lock_is_held(inst))
        return base(path, query)

    def sleep(_s):
        seen.append(lock_is_held(inst))
        bars["SPY"] = spy()

    code, rows = work(inst, clock, fake, get=get, sleep=sleep)
    assert code == 0 and seen and all(seen)
    assert rows["finish"]["detail"]["data_date"] == AS_OF


def test_a_list_behind_its_expected_date_is_said(inst, clock, ready):
    fake = Feeders(inst, {"SPY": spy("2026-11-06")})
    code, rows = work(inst, clock, fake)
    assert code == 0
    d = rows["finish"]["detail"]
    assert d["data_date"] == "2026-11-06"
    assert ("data_date_behind:2026-11-06:expected:2026-11-10"
            in d["warnings"])


def test_an_alphavantage_failure_does_not_run_the_filter(inst, clock, ready):
    bad = calendar_json("alphavantage", new=0, symbols_count=0,
                        errors=["limit apikey=SECRET123 reached"])
    fake = Feeders(inst, alphavantage=(1, bad, ""))
    code, rows = work(inst, clock, fake, get=lambda *a: pytest.fail("ran"))
    assert code == 1
    assert fake.kinds == ["stop", "alphavantage", "start"]
    done = rows["finish"]
    assert done["status"] == "calendar_failed"
    assert done["detail"]["reason"] == "alphavantage_failed"
    assert done["detail"]["datafeeder_restarted"] is True
    assert "SECRET123" not in json.dumps(done)
    assert done["detail"]["calendar"]["alphavantage"]["errors"]
    assert latest_run(inst, clock) is None


@pytest.mark.parametrize("answer", [
    (0, calendar_json("alphavantage", new=0, symbols_count=0), ""),
    (0, "no json here", ""),
    (1, "error: database is locked", ""),
    (1, "", "command timed out"),
])
def test_an_unusable_alphavantage_answer_is_a_failure(inst, clock, ready,
                                                      answer):
    fake = Feeders(inst, alphavantage=answer)
    code, rows = work(inst, clock, fake, get=lambda *a: pytest.fail("ran"))
    assert code == 1 and rows["finish"]["status"] == "calendar_failed"
    assert rows["finish"]["detail"]["calendar"]["alphavantage"]["errors"]
    assert fake.kinds == ["stop", "alphavantage", "start"]


@pytest.mark.parametrize("answer,warning", [
    ((1, calendar_json("nasdaq", symbols_count=0,
                       errors=["2026-11-10: HTTP 403"]), ""),
     "nasdaq_calendar_failed"),
    ((1, calendar_json("nasdaq", errors=["2026-11-10: x", "d: y"]), ""),
     "nasdaq_calendar_partial:2_errors"),
    ((0, calendar_json("nasdaq", symbols_count=0), ""),
     "nasdaq_calendar_failed"),
    ((1, "", "command timed out"), "nasdaq_calendar_failed"),
])
def test_a_nasdaq_failure_still_runs_the_filter_and_warns(inst, clock, ready,
                                                          answer, warning):
    fake = Feeders(inst, nasdaq=answer)
    code, rows = work(inst, clock, fake)
    assert code == 0 and rows["finish"]["status"] == "done"
    assert warning in rows["finish"]["detail"]["warnings"]
    # kept with the run, so `operator ideas` says it later too
    assert warning in latest_run(inst, clock)["summary"]["warnings"]
    s = AnalystStore(inst.db_path, clock)
    try:
        assert warning in ideas.build(s, clock.now())["earnings_run"][
            "warnings"]
    finally:
        s.close()


@pytest.mark.parametrize("sessions,beyond", [(15, False), (25, True)])
def test_a_window_beyond_the_collected_days_warns(inst, clock, ready,
                                                  sessions, beyond):
    ready.set_setting("earnings_max_sessions", sessions, actor="person")
    code, rows = work(inst, clock, Feeders(inst))
    assert code == 0
    found = [w for w in rows["finish"]["detail"]["warnings"]
             if w.startswith("earnings_window_beyond_calendar:")]
    assert bool(found) is beyond
    if beyond:
        assert found[0].endswith(":collected_to:2026-12-08")


# ---- the worker: DataFeeder always comes back ----------------------------
def test_a_failed_stop_collects_nothing_and_starts_data(inst, clock, ready):
    fake = Feeders(inst, stop=(1, "", "no sudo"))
    code, rows = work(inst, clock, fake)
    assert code == 1 and fake.kinds == ["stop", "start"]
    assert rows["finish"]["status"] == "error"
    assert rows["finish"]["detail"]["reason"].startswith("stop_data_failed")
    assert latest_run(inst, clock) is None


def test_a_failed_restart_stops_there_and_says_what_to_run(inst, clock,
                                                           ready):
    fake = Feeders(inst, start=(1, "", "boom"))
    code, rows = work(inst, clock, fake, get=lambda *a: pytest.fail("ran"))
    assert code == 1
    d = rows["finish"]["detail"]
    assert rows["finish"]["status"] == "error"
    assert d["reason"].startswith("start_data_failed")
    assert d["datafeeder_restarted"] is False
    assert d["person_command"] == "findaemon start data"


def test_a_failed_restart_after_the_price_fetches_is_said(inst, clock,
                                                          ready):
    starts = []

    def start():
        starts.append(1)
        return (0, "", "") if len(starts) == 1 else (1, "", "boom")

    fake = Feeders(inst, start=start)
    code, rows = work(inst, clock, fake)
    d = rows["finish"]["detail"]
    assert d["datafeeder_restarted"] is False
    assert d["person_command"] == "findaemon start data"
    assert any(w.startswith("stage2_start_failed") for w in d["warnings"])


@pytest.mark.parametrize("kind", ["alphavantage", "nasdaq"])
def test_a_crash_in_the_collection_still_starts_data(inst, clock, ready,
                                                     kind):
    def boom():
        raise RuntimeError("token=SECRET123 broke")

    fake = Feeders(inst, **{kind: boom})
    code, rows = work(inst, clock, fake)
    assert code == 1 and fake.kinds[-1] == "start"
    assert rows["finish"]["status"] == "error"
    assert rows["finish"]["detail"]["datafeeder_restarted"] is True
    assert "SECRET123" not in json.dumps(rows["finish"])
    assert not lock_is_held(inst)


@pytest.mark.parametrize("kind", ["stop", "alphavantage", "nasdaq", "lookup"])
@pytest.mark.parametrize("signum", SIGNALS)
def test_a_killed_refresh_starts_data_and_records_it(inst, clock, ready,
                                                     signum, kind):
    before = signal.getsignal(signum)
    seen = []

    def kill():
        seen.append(1)
        os.kill(os.getpid(), signum)
        pytest.fail("the signal did not interrupt the refresh")

    def start():
        if seen:
            os.kill(os.getpid(), signum)    # a second one, while restarting
        return 0, "", ""

    fake = Feeders(inst, start=start, **{kind: kill})
    code, rows = work(inst, clock, fake)
    assert code == 1 and fake.calls[-1] == START
    done = rows["finish"]
    assert done["status"] == "interrupted"
    assert done["detail"]["reason"] == signum.name
    assert done["detail"]["datafeeder_restarted"] is True
    assert signal.getsignal(signum) == before and not lock_is_held(inst)


def test_a_kill_while_waiting_for_spy_is_recorded(inst, clock, ready):
    fake = Feeders(inst, {"SPY": spy("2026-11-06")})

    def sleep(_s):
        os.kill(os.getpid(), signal.SIGTERM)

    code, rows = work(inst, clock, fake, sleep=sleep)
    assert code == 1 and rows["finish"]["status"] == "interrupted"
    assert rows["finish"]["detail"]["datafeeder_restarted"] is True


def test_a_filter_error_is_recorded(inst, clock, ready):
    fake = Feeders(inst, {})
    code, rows = work(inst, clock, fake)
    assert code == 1 and rows["finish"]["status"] == "error"
    assert "no bars for SPY" in rows["finish"]["detail"]["reason"]
    assert rows["finish"]["detail"]["datafeeder_restarted"] is True


def test_datafeeder_not_answering_just_after_a_restart_is_retried(inst,
                                                                  clock,
                                                                  ready):
    fake = Feeders(inst)
    base = make_feeder([cal_row("AAA", report_date())], fake.bars)
    tries, slept = [], []

    def get(path, query=None):
        tries.append(path)
        if len(tries) <= 3:
            raise AnalystsError("DataFeeder is unreachable")
        return base(path, query)

    code, rows = work(inst, clock, fake, get=get, sleep=slept.append)
    assert code == 0 and rows["finish"]["status"] == "done"
    assert slept == [earnings_refresh.READY_POLL_S] * 3


def test_datafeeder_that_never_answers_ends_the_refresh(inst, clock, ready):
    slept = []

    def get(path, query=None):
        raise AnalystsError("DataFeeder is unreachable")

    code, rows = work(inst, clock, Feeders(inst), get=get,
                      sleep=slept.append)
    assert code == 1 and rows["finish"]["status"] == "error"
    assert sum(slept) == earnings_refresh.READY_WAIT_S


def test_the_calendar_gets_a_longer_limit_than_the_other_commands(
        inst, clock, ready, monkeypatch):
    limits = []

    def fake_run(argv, **kw):
        limits.append((kind_of(argv), kw["timeout"]))
        out = (calendar_json(kind_of(argv))
               if "earnings" in argv else "")
        return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})

    monkeypatch.setattr(ticker.subprocess, "run", fake_run)
    bars = {"SPY": spy(), "AAA": make_bars(70)}
    earnings_refresh.work(
        inst, clock, REF, paths=FAKE_PATHS, sleep=lambda s: None,
        get=make_feeder([cal_row("AAA", report_date())], bars))
    long = earnings_refresh.CALENDAR_TIMEOUT_S
    assert long >= 600 > ticker.SUBPROCESS_TIMEOUT_S
    short = ticker.SUBPROCESS_TIMEOUT_S
    assert limits == [("stop", short), ("alphavantage", long),
                      ("nasdaq", long), ("start", short)]


@pytest.mark.parametrize("why", ["lock", "wake", "settings"])
def test_a_worker_that_may_not_run_touches_nothing(inst, clock, ready, why):
    if why == "wake":
        ready.audit("launch", "rule", profile="analyst",
                    template="idea_search")
    if why == "settings":
        inst.token_file("datafeeder").unlink()
    fake = Feeders(inst)
    if why == "lock":
        with feeders.lock(inst.db_path):
            code, rows = work(inst, clock, fake)
    else:
        code, rows = work(inst, clock, fake)
    assert code == 1 and fake.calls == [] and "start" not in rows
    expected = {"lock": "lookup_in_progress", "wake": "wake_in_progress",
                "settings": "datafeeder_token_unreadable"}[why]
    assert rows["finish"]["detail"]["reason"] == expected


def test_the_record_is_append_only(inst, clock, ready):
    work(inst, clock, Feeders(inst))
    for sql in ("UPDATE earnings_refresh_log SET status='x'",
                "DELETE FROM earnings_refresh_log"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            ready.db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        ready.record_earnings_refresh(REF, "finish", "done", {})


# ---- refresh: the command the Operator runs ------------------------------
class Proc:
    def __init__(self, code=None):
        self.code, self.terminated = code, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True


def starting(inst, clock, *events, code=None):
    """A fake spawn: the worker records `events` at once."""
    made = []

    def spawn(instance, ref):
        made.append(ref)
        s = AnalystStore(instance.db_path, clock)
        try:
            for event, status, detail in events:
                s.record_earnings_refresh(ref, event, status, detail)
        finally:
            s.close()
        return Proc(code)

    spawn.made = made
    return spawn


def never_spawn(instance, ref):
    pytest.fail("a worker was started")


def test_refresh_returns_the_ref_once_the_worker_holds_the_lock(inst, clock,
                                                                ready):
    spawn = starting(inst, clock, ("start", "running", {"pid": 1}))
    code, data = earnings_refresh.start_refresh(inst, clock, spawn=spawn)
    assert code == 0 and data["status"] == "started"
    assert data["finished"] is False and data["ref"] == spawn.made[0]
    assert earnings_refresh.REF_RE.match(data["ref"])
    assert data["next"] == (
        f"analysts earnings wait {data['ref']} --timeout 100")


def test_refresh_reports_a_worker_that_refused(inst, clock, ready):
    spawn = starting(inst, clock, ("finish", "busy",
                                   {"reason": "lookup_in_progress"}), code=1)
    code, data = earnings_refresh.start_refresh(inst, clock, spawn=spawn)
    assert code == 1 and data["status"] == "busy"
    assert data["reason"] == "lookup_in_progress"


def test_refresh_reports_a_worker_that_died_at_start(inst, clock, ready):
    code, data = earnings_refresh.start_refresh(
        inst, clock, spawn=starting(inst, clock, code=2))
    assert code == 1 and data["reason"] == "worker_exited_at_start"
    assert data["log"].endswith("earnings_refresh.log")


def test_refresh_stops_a_worker_that_never_confirms(inst, clock, ready,
                                                    monkeypatch):
    monkeypatch.setattr(earnings_refresh, "START_WAIT_S", 0.2)
    proc = Proc()
    code, data = earnings_refresh.start_refresh(
        inst, clock, spawn=lambda i, r: proc)
    assert code == 1 and data["reason"] == "worker_not_confirmed"
    assert proc.terminated and data["ref"] in data["next"]


def test_missing_settings_refuse_before_anything_starts(inst, clock, store):
    add_token(inst)
    configure_settings(store, earnings_min_price_usd=None,
                       earnings_picks_per_day=None)
    code, data = earnings_refresh.start_refresh(inst, clock,
                                                spawn=never_spawn)
    assert code == 1 and data["status"] == "blocked"
    assert data["reason"] == (
        "unset:earnings_picks_per_day,earnings_min_price_usd")
    assert data["person_command"] == (
        "analysts settings set earnings_picks_per_day VALUE && "
        "analysts settings set earnings_min_price_usd VALUE")


def test_crossed_session_settings_refuse(inst, clock, ready):
    ready.set_setting("earnings_min_sessions", 20, actor="person")
    code, data = earnings_refresh.start_refresh(inst, clock,
                                                spawn=never_spawn)
    assert code == 1
    assert data["reason"] == "earnings_min_sessions_above_max"


def test_a_missing_datafeeder_token_refuses(inst, clock, store):
    configure_settings(store)
    code, data = earnings_refresh.start_refresh(inst, clock,
                                                spawn=never_spawn)
    assert code == 1 and data["reason"] == "datafeeder_token_unreadable"


def test_a_second_refresh_is_refused_and_names_the_first(inst, clock, ready):
    ready.record_earnings_refresh(REF, "start", "running",
                                  {"pid": os.getpid()})
    with feeders.lock(inst.db_path):
        code, data = earnings_refresh.start_refresh(inst, clock,
                                                    spawn=never_spawn)
    assert code == 1 and data["status"] == "busy"
    assert data["reason"] == "refresh_in_progress" and data["ref"] == REF


@pytest.mark.parametrize("old", [False, True])
def test_refresh_is_busy_while_a_lookup_runs(inst, clock, ready, old):
    if old:                       # a dead refresh is not the lock's holder
        ready.record_earnings_refresh(REF, "start", "running",
                                      {"pid": 2 ** 22 + 12345})
    with feeders.lock(inst.db_path):
        code, data = earnings_refresh.start_refresh(inst, clock,
                                                    spawn=never_spawn)
    assert code == 1 and data["reason"] == "lookup_in_progress"
    assert "ref" not in data


def test_refresh_is_busy_during_a_wake(inst, clock, ready):
    ready.audit("launch", "rule", profile="counsel",
                template="counsel_review")
    code, data = earnings_refresh.start_refresh(inst, clock,
                                                spawn=never_spawn)
    assert code == 1 and data["status"] == "busy"
    assert data["reason"] == "wake_in_progress"


def test_there_is_no_daily_cap(inst, clock, ready):
    ready.set_setting("max_ticker_lookups_per_day", 1, actor="person")
    ready.record_ticker_lookup("AAA", "ok")
    for n in range(3):
        spawn = starting(inst, clock, ("start", "running", {"pid": 1}))
        assert earnings_refresh.start_refresh(inst, clock,
                                              spawn=spawn)[0] == 0


# ---- wait: read-only -----------------------------------------------------
def running(store, pid=None):
    store.record_earnings_refresh(REF, "start", "running",
                                  {"pid": pid or os.getpid()})


def no_sleep(_s):
    pytest.fail("waited")


def test_wait_says_running_until_the_timeout(inst, clock, ready):
    running(ready)
    clock.advance(timedelta(seconds=90))
    with feeders.lock(inst.db_path):
        code, data = earnings_refresh.wait_refresh(inst, clock, REF, 0,
                                                   sleep=no_sleep)
    assert code == 0 and data["status"] == "running"
    assert data["finished"] is False and data["elapsed_seconds"] == 90


def test_wait_polls_until_the_result_is_there(inst, clock, ready):
    running(ready)
    polls = []

    def sleep(seconds):
        polls.append(seconds)
        if len(polls) == 3:
            ready.record_earnings_refresh(
                REF, "finish", "done",
                {"data_date": AS_OF, "warnings": ["x"], "picks": 8})

    with feeders.lock(inst.db_path):
        code, data = earnings_refresh.wait_refresh(inst, clock, REF, 100,
                                                   sleep=sleep)
    assert code == 0 and len(polls) == 3
    assert data["status"] == "done" and data["finished"] is True
    assert data["data_date"] == AS_OF and data["warnings"] == ["x"]
    assert data["next"] == "analysts operator ideas --json"


@pytest.mark.parametrize("status", ["calendar_failed", "error",
                                    "interrupted"])
def test_wait_exits_1_on_a_failed_refresh(inst, clock, ready, status):
    running(ready)
    ready.record_earnings_refresh(REF, "finish", status, {"reason": "why"})
    code, data = earnings_refresh.wait_refresh(inst, clock, REF, 100,
                                               sleep=no_sleep)
    assert code == 1 and data["status"] == status
    assert data["finished"] is True and data["reason"] == "why"


@pytest.mark.parametrize("case", ["lock_free", "pid_gone"])
def test_wait_reports_a_dead_worker(inst, clock, ready, case):
    running(ready, None if case == "lock_free" else 2 ** 22 + 12345)
    if case == "pid_gone":
        with feeders.lock(inst.db_path):
            code, data = earnings_refresh.wait_refresh(
                inst, clock, REF, 100, sleep=no_sleep)
    else:
        code, data = earnings_refresh.wait_refresh(inst, clock, REF, 100,
                                                   sleep=no_sleep)
    assert code == 1 and data["status"] == "dead"
    assert data["finished"] is True
    assert data["person_command"] == "findaemon start data"


def test_a_worker_that_ends_while_wait_looks_is_not_dead(inst, clock, ready,
                                                         monkeypatch):
    running(ready)

    def busy(path):          # it records its result, then frees the lock
        ready.record_earnings_refresh(REF, "finish", "done", {})
        return False

    monkeypatch.setattr(feeders, "busy", busy)
    code, data = earnings_refresh.wait_refresh(inst, clock, REF, 0,
                                               sleep=no_sleep)
    assert code == 0 and data["status"] == "done"


def snapshot(root):
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*")
            if p.is_file() and not p.name.endswith("-shm")}


def test_wait_writes_nothing(inst, clock, ready):
    running(ready)
    before = snapshot(inst.home)
    assert not feeders.lock_path(inst.db_path).exists()
    earnings_refresh.wait_refresh(inst, clock, REF, 0, sleep=no_sleep)
    assert not feeders.lock_path(inst.db_path).exists()
    assert snapshot(inst.home) == before


def test_wait_creates_no_database(tmp_path, clock):
    bare = get_instance("paper", tmp_path / "bare")
    with pytest.raises(Exception, match="no database"):
        earnings_refresh.wait_refresh(bare, clock, REF, 0)
    assert not bare.home.exists()


@pytest.mark.parametrize("ref,timeout,text", [
    ("idea-20261110T150000Z-abc123", 0, "ref"),
    ("refresh-x", 0, "ref"),
    (REF, -1, "timeout"),
    (REF, 591, "timeout"),
    (REF, 0, "unknown"),
])
def test_wait_refuses_bad_input(inst, clock, ready, ref, timeout, text):
    with pytest.raises(AnalystsError, match=text):
        earnings_refresh.wait_refresh(inst, clock, ref, timeout)


def test_the_cli_prints_json_and_an_error_line(tmp_path, clock):
    r = Run(tmp_path, clock)
    code, out, err = r("earnings", "refresh")
    data = json.loads(out)
    assert code == 1 and data["status"] == "blocked"
    code, out, err = r("earnings", "wait", "nope", "--timeout", "0")
    assert code == 1 and "ref" in json.loads(out)["error"]
    assert err.startswith("error: ")


@pytest.mark.parametrize("profile", ["analyst", "counsel", ""])
def test_a_wake_profile_cannot_refresh(tmp_path, clock, monkeypatch,
                                       profile):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
    monkeypatch.setattr(earnings_refresh, "spawn_worker", never_spawn)
    code, out, err = Run(tmp_path, clock)("earnings", "refresh")
    assert code == 1 and "may not run" in err


# ---- the real detached process, with fake programs -----------------------
def fake_program(path, log, body):
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"with open({str(log)!r}, 'a') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n" + body)
    path.chmod(0o755)


def fake_datafeeder_api(report, bars):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlsplit(self.path)
            query = dict(parse_qsl(u.query))
            status, body = make_feeder([report], bars)(u.path, query)
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_detached_worker_end_to_end(tmp_path, monkeypatch):
    from analysts import thesis
    from analysts.clock import Clock
    clock = Clock()
    day = thesis.ny_date(clock.now())
    # the newest bar the filter expects at this hour (today's from 16:30)
    last = earnings_picks._final_through(clock.now())
    while not thesis.is_trading_day(last):
        last -= timedelta(days=1)
    bars = {s: make_bars(70, end_date=last.isoformat())
            for s in ("SPY", "AAA")}
    report = cal_row("AAA", thesis.add_weekdays(day.isoformat(), 6)
                     .isoformat())
    server = fake_datafeeder_api(report, bars)
    log = tmp_path / "programs.log"
    release = tmp_path / "release"
    fake_program(tmp_path / "findaemon", log, "")
    fake_program(
        tmp_path / "datafeeder", log,
        f"while not os.path.exists({str(release)!r}):\n"
        "    time.sleep(0.05)\n"
        "print(json.dumps({'symbols_count': 1, 'errors': []}))\n")
    monkeypatch.setenv("ANALYSTS_FINDAEMON_BIN", str(tmp_path / "findaemon"))
    monkeypatch.setenv("ANALYSTS_DATAFEEDER_BIN",
                       str(tmp_path / "datafeeder"))
    monkeypatch.setenv("ANALYSTS_DATAFEEDER_HOME", str(tmp_path / "df"))
    monkeypatch.setenv("ANALYSTS_NEWSFEEDER_HOME", str(tmp_path / "nf"))
    monkeypatch.setenv("DATAFEEDER_PORT", str(server.server_address[1]))
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    instance = get_instance("paper", tmp_path / "home")
    s = AnalystStore(instance.db_path, clock)
    configure_settings(s)
    s.close()
    add_token(instance)
    try:
        out = io.StringIO()
        args = cli.build_parser().parse_args(["earnings", "refresh"])
        code = cli.run(args, instance, clock, io.StringIO(), out,
                       io.StringIO())
        data = json.loads(out.getvalue())
        assert code == 0, data
        ref = data["ref"]
        pid = rows_of(instance, clock, ref)["start"]["detail"]["pid"]
        assert pid != os.getpid()
        assert os.getsid(pid) == pid                # its own session
        assert lock_is_held(instance)
        code, again = earnings_refresh.start_refresh(instance, clock)
        assert code == 1 and again["reason"] == "refresh_in_progress"
        assert again["ref"] == ref
        release.write_text("")
        deadline = time.monotonic() + 60
        while True:
            code, done = earnings_refresh.wait_refresh(instance, clock, ref,
                                                       5)
            if done["finished"] or time.monotonic() > deadline:
                break
        assert code == 0 and done["status"] == "done", done
        assert done["data_date"] == last.isoformat() and done["picks"] == 1
        ran = [json.loads(x) for x in log.read_text().splitlines()]
        assert ran[0] == ["stop", "data"] and ran[3] == ["start", "data"]
        assert [a[-2] for a in ran[1:3]] == ["alphavantage", "nasdaq"]
    finally:
        release.write_text("")
        server.shutdown()
        server.server_close()


# ---- the waker while the lock is held for minutes ------------------------
@pytest.fixture
def wstore(tmp_path, clock):
    s = AnalystStore(tmp_path / "w" / "analysts.db", clock)
    yield s
    s.close()


def test_wakes_wait_out_a_long_refresh_and_are_not_lost(wstore, clock):
    configure(wstore)
    launch = Launch()
    e = waker.Engine(wstore, clock, launch)
    with feeders.lock(wstore.path):
        e.offer(msg(1))
        for n in range(80):                       # twenty minutes
            e.tick()
            if n == 10:
                e.offer(msg(2))
            clock.advance(timedelta(seconds=waker.FEEDER_BUSY_RETRY_S))
        assert launch.calls == [] and e.watermark() == 0
        assert [r for r in wstore.audit_rows()
                if r["decision"] != "info"] == []
    clock.advance(timedelta(seconds=waker.FEEDER_BUSY_RETRY_S))
    e.tick()
    assert len(launch.calls) == 1 and e.watermark() == 2
    assert [r["event_ids"] for r in wstore.audit_rows()
            if r["decision"] == "woke"] == [[1, 2]]


@pytest.mark.parametrize("queue", ["scan", "candidates"])
def test_a_daily_wake_held_past_utc_midnight_still_runs(wstore, clock,
                                                        queue):
    configure(wstore, rule=False)
    if queue == "scan":
        wstore.enqueue_scan()
    else:
        from test_candidates_waker import add
        add(wstore)
        wstore.enqueue_candidate_wake()
    launch = Launch()
    e = waker.Engine(wstore, clock, launch)
    with feeders.lock(wstore.path):
        e.tick()
        clock.advance(timedelta(hours=10))        # 01:00 UTC the next day
        e.tick()
        assert not [r for r in wstore.audit_rows()
                    if r["decision"] == "skipped"]
    clock.advance(timedelta(seconds=waker.FEEDER_BUSY_RETRY_S))
    e.tick()
    assert len(launch.calls) == 1
    assert [r["decision"] for r in wstore.audit_rows()
            if r["decision"] in ("woke", "skipped")] == ["woke"]
