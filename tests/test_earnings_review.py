"""Review findings of 2026-11-30 on the earnings filter and refresh: the wait lasts until the listed candidates are collected too (F1)
and follows every restart the run made (F2); the price requests are bounded (F3); today's unfinished bar is ignored (F4); a reread
DataFeeder does not answer keeps the bars held (F6); calendar rows the latest collection did not confirm are left out (R2)."""
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from analysts import earnings_picks, ideas, thesis, ticker
from analysts.clock import FakeClock
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_earnings_refresh import (Feeders, add_token, calendar_json, spy,
                                   work)

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]

OLD = "2026-11-06"
PREV = "2026-11-09"        # the last session before AS_OF
POLL = earnings_picks.BENCHMARK_POLL_S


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


def report_in(sessions=6, start=AS_OF):
    return thesis.add_weekdays(start, sessions).isoformat()


def rows(*symbols, **kw):
    return [cal_row(s, report_in(), **kw) for s in symbols]


def listed(base, members):
    """DataFeeder's list routes in front of `base`."""
    def get(path, query=None):
        if path == "/v1/lists":
            return 200, {"lists": [{"name": "all"}]}
        if path == "/v1/lists/all":
            return 200, {"symbols": list(members)}
        return base(path, query)
    return get


class Collector:
    """DataFeeder's collection after a restart: one symbol per poll, in the order given (None: a poll that brings nothing)."""

    def __init__(self, bars, queue, end=AS_OF):
        self.bars, self.queue, self.end, self.slept = bars, list(queue), end, []

    def sleep(self, seconds):
        self.slept.append(seconds)
        sym = self.queue.pop(0) if self.queue else None
        if sym:
            self.bars[sym] = spy(self.end) if sym == "SPY" else make_bars(70, end_date=self.end)


def runner(bars, calls, answer=None):
    """A fake findaemon and datafeeder lookup; `answer(sym)` replaces the reply of a lookup."""
    def run(argv):
        calls.append(list(argv))
        if argv[0] != "/stub/datafeeder":
            return 0, "", ""
        sym = argv[-2]
        if answer:
            return answer(sym)
        bars[sym] = make_bars(70)
        return 0, json.dumps({"symbol": sym, "bars_count": 70, "bars_new": 70, "errors": [], "refusals": []}), ""
    return run


def failed(sym="X", count=0):
    return 1, json.dumps({"symbol": sym, "bars_count": count, "bars_new": 0, "errors": ["provider: HTTP 500"]}), ""


def fetched(calls):
    return [c[-2] for c in calls if c[0] == "/stub/datafeeder"]


def stops(calls):
    return [c[1:] for c in calls if c[0] == "/stub/findaemon"]


def run(inst, store, clock, get, **kw):
    kw.setdefault("paths", FAKE_PATHS)
    kw.setdefault("sleep", lambda s: pytest.fail("the run waited"))
    kw.setdefault("runner", lambda argv: pytest.fail(f"ran {argv}"))
    return earnings_picks.run_earnings_filter(inst, store, clock, get=get, **kw)


def warned(result, prefix):
    return [w for w in result["warnings"] if w.startswith(prefix)]


# ---- F1: the listed candidates are waited for, not only SPY ----------------------------------------------------------------
def staggered():
    return {"SPY": spy(OLD), "AAPL": make_bars(70, end_date="2026-11-05"), "TGT": make_bars(70, end_date=OLD),
            "WMT": make_bars(70, end_date=OLD)}


def test_a_refresh_waits_for_members_collected_after_spy(inst, clock, ready):
    fake = Feeders(inst, staggered())
    collector = Collector(fake.bars, ["AAPL", "SPY", None, "TGT", None, None, "WMT"])
    items = rows("AAPL", "TGT", "WMT")
    get = listed(make_feeder(items, fake.bars), ["AAPL", "SPY", "TGT", "WMT"])
    code, out = work(inst, clock, fake, items=items, get=get, sleep=collector.sleep)
    d = out["finish"]["detail"]
    assert code == 0 and d["scored"] == 3 and d["not_scored"] == {} and d["data_date"] == AS_OF
    assert collector.slept == [POLL] * 7
    assert not warned(d, "collection_left_behind")


def test_radar_earnings_waits_for_staggered_members_after_its_restart(inst, store, clock):
    configure_settings(store)
    bars, calls = staggered(), []
    collector = Collector(bars, ["AAPL", "SPY", "TGT", "WMT"])
    get = listed(make_feeder(rows("AAPL", "TGT", "WMT"), bars), ["AAPL", "SPY", "TGT", "WMT"])
    res = run(inst, store, clock, get, runner=runner(bars, calls), sleep=collector.sleep)
    assert stops(calls) == [["stop", "data"], ["start", "data"]]
    assert res["not_scored"] == {} and res["stage2_liquidity_survivors"] == 3
    assert res["stage2_benchmark_wait_s"] == sum(collector.slept) == 4 * POLL


def test_a_member_that_never_arrives_is_left_behind_and_named(inst, store, clock):
    configure_settings(store)
    bars = {"SPY": spy(OLD), "HALT": make_bars(70, end_date="2026-11-02"), "TGT": make_bars(70, end_date=OLD), "NEW": []}
    collector = Collector(bars, ["SPY", "TGT"])
    get = listed(make_feeder(rows("HALT", "NEW", "TGT"), bars), ["HALT", "NEW", "TGT"])
    res = run(inst, store, clock, get, runner=runner(bars, []), sleep=collector.sleep)
    assert sum(collector.slept) == earnings_picks.BENCHMARK_WAIT_S
    assert res["warnings"].count("collection_left_behind:HALT,NEW") == 1
    assert res["not_scored"] == {"stale_bars": ["HALT"], "no_bars": ["NEW"]}
    assert [p["symbol"] for p in res["picks"]] == ["TGT"]


def test_a_collection_that_keeps_moving_is_waited_for_until_the_bound(inst, store, clock):
    configure_settings(store)
    syms = [f"M{i:02d}" for i in range(20)]
    bars = {"SPY": spy(), **{s: make_bars(70, end_date=OLD) for s in syms}}
    queue = [x for s in syms for x in [None] * 4 + [s]]           # one member every five polls
    collector = Collector(bars, queue)
    get = listed(make_feeder(rows(*syms), bars), syms)
    res = run(inst, store, clock, get, runner=runner(bars, []), sleep=collector.sleep)
    assert sum(collector.slept) == res["stage2_benchmark_wait_s"] == earnings_picks.BENCHMARK_WAIT_S
    done = len(collector.slept) // 5
    assert res["stage2_liquidity_survivors"] == done
    assert warned(res, "collection_left_behind:") == ["collection_left_behind:" + ",".join(syms[done:])]


def test_a_stale_candidate_datafeeder_does_not_maintain_is_not_waited_for(inst, clock, ready):
    fake = Feeders(inst, {"SPY": spy(), "OLDY": make_bars(70, end_date=OLD)}, lookup=failed())
    slept = []
    code, out = work(inst, clock, fake, items=rows("OLDY"), sleep=slept.append)
    assert code == 0 and slept == [] and out["finish"]["detail"]["not_scored"] == {"stale_bars": 1}


def test_unreadable_lists_wait_for_every_candidate_behind(inst, clock, ready):
    fake = Feeders(inst, {"SPY": spy(), "TGT": make_bars(70, end_date=OLD)}, lookup=failed())
    collector = Collector(fake.bars, [None, "TGT"])
    base = make_feeder(rows("TGT"), fake.bars)

    def get(path, query=None):
        return (500, {}) if path.startswith("/v1/lists") else base(path, query)

    code, out = work(inst, clock, fake, items=rows("TGT"), get=get, sleep=collector.sleep)
    d = out["finish"]["detail"]
    assert d["scored"] == 1 and collector.slept == [POLL] * 2
    assert d["warnings"].count("datafeeder_lists_unreadable") == 1


def test_many_members_behind_are_polled_slower_than_the_rate_limit(inst, store, clock):
    configure_settings(store)
    syms = [f"M{i:03d}" for i in range(100)]
    bars = {"SPY": spy(), **{s: make_bars(70, end_date=OLD) for s in syms}}
    slept, reads = [], []
    base = listed(make_feeder(rows(*syms), bars), syms)

    def get(path, query=None):
        reads.append(path)
        return base(path, query)

    def sleep(seconds):
        slept.append(seconds)
        del reads[:]

    res = run(inst, store, clock, get, runner=runner(bars, []), sleep=sleep)
    assert slept and all(s >= 101 * 60 / earnings_picks.WAIT_READS_PER_MIN for s in slept[:-1])
    assert sum(slept) <= earnings_picks.BENCHMARK_WAIT_S and res["stage2_benchmark_wait_s"] == sum(slept)


def test_the_waiting_for_the_rate_limit_counts_toward_the_bound(inst, store, clock):
    configure_settings(store)
    bars = {"SPY": spy(OLD), "AAA": make_bars(70)}
    base = make_feeder(rows("AAA"), bars)
    seen, slept = [], []

    def get(path, query=None):
        if path == "/v1/bars/SPY":
            seen.append(1)
            if len(seen) > 1 and len(seen) % 2 == 0:
                return 429, {"code": "rate_limited"}
        return base(path, query)

    res = run(inst, store, clock, get, runner=runner(bars, []), sleep=slept.append, lock_held=True)
    assert res["stage2_benchmark_wait_s"] == sum(slept)
    assert sum(slept) <= earnings_picks.BENCHMARK_WAIT_S + earnings_picks.RATE_LIMIT_WAIT_S


def test_a_long_list_of_members_left_behind_is_cut_in_the_warning(inst, store, clock):
    configure_settings(store)
    syms = [f"M{i:03d}" for i in range(60)]
    bars = {"SPY": spy(), **{s: make_bars(70, end_date=OLD) for s in syms}}
    res = run(inst, store, clock, listed(make_feeder(rows(*syms), bars), syms), runner=runner(bars, []), sleep=lambda s: None)
    (w,) = warned(res, "collection_left_behind:")
    assert w.endswith(",M049,+10_more") and len(res["not_scored"]["stale_bars"]) == 60


# ---- F2: every restart the run made is followed by the wait ----------------------------------------------------------------
def deliver_spy(fake, slept):
    def sleep(seconds):
        slept.append(seconds)
        fake.bars["SPY"] = spy()
    return sleep


@pytest.mark.parametrize("case", ["nothing_to_look_up", "every_lookup_fails", "everything_equally_old", "cap_zero"])
def test_a_refresh_always_waits_when_data_is_behind(inst, clock, ready, case):
    bars = {"SPY": spy(OLD), "AAA": make_bars(70, end_date=OLD if case == "everything_equally_old" else AS_OF)}
    extra = {}
    items = rows("AAA")
    if case == "every_lookup_fails":
        bars["BBB"] = []
        items = rows("AAA", "BBB")
        extra["lookup"] = failed()
    if case == "cap_zero":
        ready.set_setting("earnings_stage2_max_lookups", 0, actor="person")
        bars["BBB"] = []
        items = rows("AAA", "BBB")
    fake = Feeders(inst, bars, **extra)
    slept = []
    code, out = work(inst, clock, fake, items=items, sleep=deliver_spy(fake, slept))
    d = out["finish"]["detail"]
    assert code == 0 and slept == [POLL] and d["data_date"] == AS_OF
    assert not warned(d, "data_date_behind")


@pytest.mark.parametrize("end", [OLD, "2026-11-02"])
def test_the_expected_date_does_not_depend_on_lookups(inst, clock, ready, end):
    fake = Feeders(inst, {"SPY": spy(end), "AAA": make_bars(70, end_date=end)})
    slept = []
    code, out = work(inst, clock, fake, sleep=slept.append)
    d = out["finish"]["detail"]
    assert sum(slept) == earnings_picks.BENCHMARK_WAIT_S
    # after the close: today's bar is the expected one
    assert f"data_date_behind:{end}:expected:{AS_OF}" in d["warnings"] and d["data_date"] == end
    assert f"todays_bar_missing:{AS_OF}:using:{end}:lacking:0_of_1" in d["warnings"]


def test_radar_earnings_waits_when_every_lookup_failed(inst, store, clock):
    configure_settings(store)
    bars, calls, slept = {"SPY": spy(OLD)}, [], []

    def sleep(seconds):
        slept.append(seconds)
        bars["SPY"] = spy()

    res = run(inst, store, clock, make_feeder(rows("MISS"), bars),
              runner=runner(bars, calls, answer=lambda s: failed(s)), sleep=sleep)
    assert fetched(calls) == ["MISS"] and slept == [POLL] and res["data_date"] == AS_OF


def test_radar_earnings_without_a_restart_never_waits(inst, store, clock):
    configure_settings(store)
    bars = {"SPY": spy(OLD), "AAA": make_bars(70, end_date=OLD)}
    res = run(inst, store, clock, make_feeder(rows("AAA"), bars), no_lookup=True)
    assert res["stage2_benchmark_wait_s"] is None and res["data_date"] == OLD


def test_no_wait_for_a_datafeeder_that_did_not_come_back(inst, store, clock):
    configure_settings(store)
    bars = {"SPY": spy(OLD)}

    def down(argv):
        return (1, "", "boom") if argv[1:2] == ["start"] else (0, '{"bars_count": 0}', "")

    res = run(inst, store, clock, make_feeder(rows("MISS"), bars), runner=down)
    assert res["stage2_benchmark_wait_s"] is None and warned(res, "stage2_start_failed")


def test_a_pause_whose_stop_failed_still_restarts_and_waits(inst, store, clock):
    configure_settings(store)
    bars, slept = {"SPY": spy(OLD)}, []

    def half(argv):
        return (1, "", "timed out") if argv[1:2] == ["stop"] else (0, "", "")

    def sleep(seconds):
        slept.append(seconds)
        bars["SPY"] = spy()

    res = run(inst, store, clock, make_feeder(rows("MISS"), bars), runner=half, sleep=sleep)
    assert slept == [POLL] and warned(res, "stage2_stop_failed") and res["data_date"] == AS_OF


# ---- F3: the price requests are bounded ------------------------------------------------------------------------------------
class Time:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def many(n):
    syms = [f"S{i:03d}" for i in range(n)]
    return syms, [cal_row(s, report_in(), mcap=9e12 - i * 1e9) for i, s in enumerate(syms)]


def test_the_limits_are_the_persons():
    assert earnings_picks.LOOKUP_MAX_FAILURES == 5 and earnings_picks.LOOKUP_PHASE_MAX_S == 900


@pytest.mark.parametrize("how", ["error", "timeout", "stale_bars"])
def test_five_failures_in_a_row_stop_the_price_requests(inst, store, clock, how):
    configure_settings(store, earnings_stage2_max_lookups=80)
    syms, items = many(30)
    calls = []
    answer = {"error": lambda s: failed(s), "timeout": lambda s: (1, "", "command timed out"),
              "stale_bars": lambda s: failed(s, count=60)}[how]
    res = run(inst, store, clock, make_feeder(items, {"SPY": spy()}),
              runner=runner({}, calls, answer=answer), sleep=lambda s: None)
    assert fetched(calls) == syms[:5] and stops(calls) == [["stop", "data"], ["start", "data"]]
    assert "price_requests_incomplete:5_failures_in_a_row:not_asked:25" in res["warnings"]
    assert res["stage2_incomplete"] == {"reason": "5_failures_in_a_row", "asked": 5, "not_asked": syms[5:]}
    saved = store.latest_earnings_run()["summary"]
    assert saved["stage2_incomplete"]["asked"] == 5 and saved["warnings"] == res["warnings"]


def test_a_success_starts_the_count_of_failures_again(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=80)
    syms, items = many(30)
    bars, calls = {"SPY": spy()}, []

    def answer(sym):
        if sym == "S004":
            bars[sym] = make_bars(70)
            return 0, json.dumps({"bars_count": 70, "bars_new": 70, "errors": []}), ""
        if sym == "S007":         # the quote failed, new bars arrived: not a failed request
            return 1, json.dumps({"bars_count": 70, "bars_new": 3, "errors": ["quote: HTTP 500"]}), ""
        return failed(sym)

    res = run(inst, store, clock, make_feeder(items, bars), runner=runner(bars, calls, answer=answer), sleep=lambda s: None)
    assert fetched(calls) == syms[:13] and res["stage2_incomplete"]["not_asked"] == syms[13:]


def test_fewer_than_five_failures_leave_the_run_complete(inst, store, clock):
    configure_settings(store)
    syms, items = many(4)
    res = run(inst, store, clock, make_feeder(items, {"SPY": spy()}),
              runner=runner({}, [], answer=failed), sleep=lambda s: None)
    assert res["stage2_incomplete"] is None and not warned(res, "price_requests_incomplete")


def test_fifteen_minutes_end_the_price_requests(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=80)
    syms, items = many(30)
    bars, calls, now = {"SPY": spy()}, [], Time()
    inner = runner(bars, calls)

    def slow(argv):
        if argv[0] == "/stub/datafeeder":
            now.now += 100
        return inner(argv)

    res = run(inst, store, clock, make_feeder(items, bars), runner=slow, sleep=lambda s: None, monotonic=now)
    assert fetched(calls) == syms[:9] and stops(calls)[-1] == ["start", "data"]
    assert "price_requests_incomplete:time_limit_900s:not_asked:21" in res["warnings"]
    assert res["stage2_liquidity_survivors"] == 9


def test_a_hanging_request_is_given_only_the_time_left(inst, store, clock, monkeypatch):
    configure_settings(store, earnings_stage2_max_lookups=80)
    syms, items = many(30)
    bars, now, limits = {"SPY": spy()}, Time(), []
    start = now.now

    def fake_run(argv, **kw):
        out, code = "", 0
        if argv[0] == "/stub/datafeeder":
            limits.append(kw["timeout"])
            if len(limits) % 4 == 0:        # answers after 119 s
                now.now += min(119, kw["timeout"])
                out = '{"bars_count": 70, "bars_new": 70, "errors": []}'
            else:                           # hangs until the limit kills it
                now.now += kw["timeout"]
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return type("R", (), {"returncode": code, "stdout": out, "stderr": ""})

    monkeypatch.setattr(ticker.subprocess, "run", fake_run)
    res = earnings_picks.run_earnings_filter(inst, store, clock, get=make_feeder(items, bars), paths=FAKE_PATHS,
                                             sleep=lambda s: None, monotonic=now)
    assert now.now - start <= earnings_picks.LOOKUP_PHASE_MAX_S + 1
    assert limits[:7] == [120] * 7 and 0 < limits[-1] < 120
    assert res["stage2_incomplete"]["reason"] == "time_limit_900s"


def test_a_refresh_saves_an_incomplete_run_and_says_so(inst, clock, ready):
    ready.set_setting("earnings_stage2_max_lookups", 80, actor="person")
    syms, items = many(12)
    fake = Feeders(inst, {"SPY": spy()}, lookup=(1, "", "command timed out"))
    code, out = work(inst, clock, fake, items=items)
    d = out["finish"]["detail"]
    assert code == 0 and out["finish"]["status"] == "done" and fake.kinds.count("lookup") == 5
    assert fake.kinds[-1] == "start" and d["datafeeder_restarted"] is True
    assert "price_requests_incomplete:5_failures_in_a_row:not_asked:7" in d["warnings"]


# ---- F4: today's bar before the session is final ---------------------------------------------------------------------------
def at(text):
    return FakeClock(datetime.fromisoformat(text).replace(tzinfo=timezone.utc))


@pytest.mark.parametrize("now,data_date", [
    ("2026-11-10T15:00:00", PREV), ("2026-11-10T21:29:00", PREV), ("2026-11-10T21:30:00", AS_OF),
    ("2026-11-11T02:00:00", AS_OF),          # 21:00 in New York, still the 10th
])
def test_todays_bar_counts_only_from_1630_new_york(inst, now, data_date):
    clock = at(now)
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store)
        bars = {"SPY": spy(), "AAA": make_bars(70)}
        res = run(inst, store, clock, make_feeder(rows("AAA"), bars), no_lookup=True)
        assert res["data_date"] == data_date and res["stage2_liquidity_survivors"] == 1
        assert res["picks"][0]["price"] == [b for b in bars["AAA"] if b["date"] == data_date][0]["close"]
    finally:
        store.close()


def test_a_live_bar_of_spy_alone_does_not_make_every_candidate_stale(inst):
    clock = at("2026-11-10T15:00:00")
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store)
        bars = {"SPY": spy(), "AAA": make_bars(70, end_date=PREV), "BBB": make_bars(70, end_date=PREV)}
        res = run(inst, store, clock, make_feeder(rows("AAA", "BBB"), bars), no_lookup=True)
        assert res["data_date"] == PREV and res["not_scored"] == {} and len(res["picks"]) == 2
    finally:
        store.close()


def test_the_rule_follows_daylight_saving_time(inst):
    clock = at("2026-07-01T20:30:00")        # 16:30 in New York
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store)
        bars = {s: make_bars(70, end_date="2026-07-01") for s in ("SPY", "AAA")}
        items = [cal_row("AAA", report_in(6, "2026-07-01"))]
        res = run(inst, store, clock, make_feeder(items, bars), no_lookup=True)
        assert res["data_date"] == "2026-07-01"
    finally:
        store.close()


@pytest.mark.parametrize("day,last", [("2026-11-14", "2026-11-13"), ("2026-11-26", "2026-11-25")])
def test_a_bar_dated_on_a_day_without_a_session_is_ignored(inst, day, last):
    clock = at(day + "T23:00:00")
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store)
        bars = {s: make_bars(70, end_date=last) for s in ("SPY", "AAA")}
        bars["SPY"] = bars["SPY"] + [{**bars["SPY"][-1], "ts": day, "date": day}]
        res = run(inst, store, clock, make_feeder([cal_row("AAA", report_in(6, day))], bars), no_lookup=True)
        assert res["data_date"] == last and res["stage2_liquidity_survivors"] == 1
    finally:
        store.close()


def test_an_empty_run_of_stale_bars_says_so_and_what_it_replaces(inst, store, clock):
    configure_settings(store)
    items = rows("AAA", "BBB")
    good = {"SPY": spy(), "AAA": make_bars(70), "BBB": make_bars(70)}
    first = run(inst, store, clock, make_feeder(items, good), no_lookup=True)
    assert len(first["picks"]) == 2 and not warned(first, "previous_list_replaced")
    clock.advance(timedelta(hours=1))
    stale = {"SPY": spy(), "AAA": make_bars(70, end_date=OLD), "BBB": []}
    res = run(inst, store, clock, make_feeder(items, stale), no_lookup=True)
    assert res["picks"] == []
    assert "nothing_scored_stale_bars:1_of_2" in res["warnings"]
    assert f"previous_list_replaced:{AS_OF}:2_picks" in res["warnings"]
    shown = ideas.build(store, clock.now())
    assert shown["earnings_picks"] == [] and f"previous_list_replaced:{AS_OF}:2_picks" in shown["earnings_run"]["warnings"]


def test_an_empty_first_run_replaces_nothing(inst, store, clock):
    configure_settings(store)
    stale = {"SPY": spy(), "AAA": make_bars(70, end_date=OLD)}
    res = run(inst, store, clock, make_feeder(rows("AAA"), stale), no_lookup=True)
    assert "nothing_scored_stale_bars:1_of_1" in res["warnings"] and not warned(res, "previous_list_replaced")


def test_a_run_empty_for_another_reason_is_not_called_stale(inst, store, clock):
    configure_settings(store, earnings_min_price_usd=1000)
    bars = {"SPY": spy(), "AAA": make_bars(70), "BBB": make_bars(70, end_date=OLD)}
    res = run(inst, store, clock, make_feeder(rows("AAA", "BBB"), bars), no_lookup=True)
    assert res["picks"] == [] and not warned(res, "nothing_scored")


# ---- F6: a reread DataFeeder does not answer -------------------------------------------------------------------------------
def unreachable(base, symbol, times, after=1):
    """DataFeeder does not answer for the bars of `symbol` after `after` good reads, `times` times."""
    seen = []

    def get(path, query=None):
        if path == f"/v1/bars/{symbol}" and "asof" not in (query or {}):
            seen.append(1)
            if after < len(seen) <= after + times:
                raise AnalystsError("DataFeeder is unreachable")
        return base(path, query)
    return get


def test_a_reread_that_fails_keeps_the_held_bars_and_warns(inst, store, clock):
    configure_settings(store)
    bars, calls = {"SPY": spy(), "MISS": make_bars(30), "AAA": make_bars(70)}, []
    get = unreachable(make_feeder(rows("AAA", "MISS"), bars), "MISS", 10 ** 6)
    res = run(inst, store, clock, get, runner=runner(bars, calls), sleep=lambda s: None)
    assert fetched(calls) == ["MISS"] and "bars_reread_failed:MISS" in res["warnings"]
    assert res["not_scored"] == {"too_few_bars": ["MISS"]}
    assert [p["symbol"] for p in store.latest_earnings_picks()] == ["AAA"]


def test_a_brief_outage_after_the_restart_is_read_again(inst, store, clock):
    configure_settings(store)
    bars, calls, slept = {"SPY": spy()}, [], []
    get = unreachable(make_feeder(rows("MISS"), bars), "MISS", 1)
    res = run(inst, store, clock, get, runner=runner(bars, calls), sleep=slept.append)
    assert slept == [POLL] and res["stage2_liquidity_survivors"] == 1 and not warned(res, "bars_reread_failed")


def test_unreadable_lists_after_the_restart_do_not_fail_the_run(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=1)
    bars = {"SPY": spy(OLD)}
    base = make_feeder(rows("MISS"), bars)

    def get(path, query=None):
        if path.startswith("/v1/lists"):
            raise AnalystsError("DataFeeder is unreachable")
        return base(path, query)

    res = run(inst, store, clock, get, runner=runner(bars, []), sleep=lambda s: None)
    assert "datafeeder_lists_unreadable" in res["warnings"] and res["picks"]


def test_the_first_read_still_fails_the_run(inst, store, clock):
    configure_settings(store)
    get = unreachable(make_feeder(rows("AAA"), {"SPY": spy()}), "AAA", 1, after=0)
    with pytest.raises(AnalystsError, match="unreachable"):
        run(inst, store, clock, get, no_lookup=True)
    assert store.latest_earnings_run() is None


# ---- R2: rows the latest collection did not confirm ------------------------------------------------------------------------
def unconfirmed(row):
    return {**row, "confirmed": False}


def test_unconfirmed_reports_are_left_out_and_counted(inst, store, clock):
    configure_settings(store)
    items = [unconfirmed(cal_row("GONE", report_in(6))),
             unconfirmed(cal_row("MOVED", report_in(4))), {**cal_row("MOVED", report_in(8)), "confirmed": True},
             cal_row("PLAIN", report_in(6)),                                   # an older DataFeeder says nothing
             unconfirmed(cal_row("TINY", report_in(6), mcap=1e6))]
    bars = {s: make_bars(70) for s in ("SPY", "GONE", "MOVED", "PLAIN", "TINY")}
    res = run(inst, store, clock, make_feeder(items, bars), no_lookup=True)
    picks = {p["symbol"]: p["report_date"] for p in res["picks"]}
    assert picks == {"MOVED": report_in(8), "PLAIN": report_in(6)}
    assert res["stage1_unconfirmed_left_out"] == 1 and res["stage1_survivors"] == 2
    assert "calendar_unconfirmed_left_out:1" in res["warnings"]
    assert store.latest_earnings_run()["summary"]["stage1_unconfirmed_left_out"] == 1


def test_an_unconfirmed_report_is_never_looked_up(inst, store, clock):
    configure_settings(store)
    res = run(inst, store, clock, make_feeder([unconfirmed(cal_row("GONE", report_in(6)))], {"SPY": spy()}))
    assert res["picks"] == [] and res["stage2_missing_or_stale"] == 0
    assert "calendar_unconfirmed_left_out:1" in res["warnings"]


def test_nothing_left_out_is_not_warned(inst, store, clock):
    configure_settings(store)
    res = run(inst, store, clock, make_feeder(rows("AAA"), {"SPY": spy(), "AAA": make_bars(70)}), no_lookup=True)
    assert res["stage1_unconfirmed_left_out"] == 0 and not warned(res, "calendar_unconfirmed")


def test_a_refresh_carries_what_the_collection_could_not_confirm(inst, clock, ready):
    short = calendar_json("alphavantage", unconfirmed=2,
                          confirmation_skipped="the answer lists 3 reports where 90 were stored")
    fake = Feeders(inst, {"SPY": spy(), "AAA": make_bars(70)}, alphavantage=(0, short, ""))
    code, out = work(inst, clock, fake)
    d = out["finish"]["detail"]
    assert code == 0 and d["calendar"]["alphavantage"]["unconfirmed"] == 2
    assert "calendar_confirmation_skipped:alphavantage" in d["warnings"]
