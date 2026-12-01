"""Decisions of 2026-11-27 on the earnings filter: every series is cut at one
common date, SPY's last; after its lookups the run waits for DataFeeder to
bring SPY current; the price floor, the traded amount floor and the jump limit
are the person's settings; the person's 80 price fetches are honoured."""
import json
from datetime import datetime, timezone

import pytest

from analysts import earnings_picks, feeders, thesis
from analysts.clock import FakeClock
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore
from test_cli import Run
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]

NEW_SETTINGS = (
    "earnings_min_price_usd",
    "earnings_min_dollar_volume_usd",
    "earnings_max_jump_atr",
)
REFUSAL = ("bars not written: it is an active member of the list etfs, so "
           "the scheduled collector maintains its bars")


@pytest.fixture
def store(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    yield s
    s.close()


def spy(end=AS_OF):
    return make_bars(70, start_price=500.0, step=0.5, end_date=end)


def before_the_close():
    """10:00 in New York on AS_OF: today's bar is not expected yet."""
    return FakeClock(datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc))


def report_in(sessions=6, start=AS_OF):
    return thesis.add_weekdays(start, sessions).isoformat()


def upto(rows, last):
    return [b for b in rows if b["date"] <= last]


def feeder(bars, calls, refused=()):
    """A fake `datafeeder lookup`: it stores bars to AS_OF, except for a
    list member (`refused`), whose bars only the collector writes."""
    def runner(argv):
        calls.append(argv)
        if argv[0] != "/stub/datafeeder":
            return 0, "", ""
        sym = argv[-2]
        if sym not in refused:
            bars[sym] = make_bars(70)
        return 0, json.dumps({
            "symbol": sym, "bars_count": len(bars.get(sym) or []),
            "errors": [],
            "refusals": [REFUSAL] if sym in refused else []}), ""
    return runner


def daemon(slept, bars=None, at=None, updates=None):
    """A fake `sleep`: after `at` polls the collector has written
    `updates` into `bars`."""
    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == at:
            bars.update(updates)
    return sleep


def never(_seconds):
    pytest.fail("the run waited")


def run(inst, store, clock, items, bars, **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("paths", FAKE_PATHS)
    kw.setdefault("sleep", never)
    return earnings_picks.run_earnings_filter(
        inst, store, clock, get=make_feeder(items, bars), **kw)


def fetched_symbols(calls):
    return [c[-2] for c in calls if c[0] == "/stub/datafeeder"]


# ---- one common date -----------------------------------------------------
def test_every_number_of_a_run_comes_from_one_date(inst, store, clock):
    configure_settings(store)
    items = [cal_row("NEW", report_in())]
    full = make_bars(70)                                   # to 11-10
    mixed = run(inst, store, clock, items,
                {"SPY": spy("2026-11-06"), "NEW": full}, no_lookup=True)
    clean = run(inst, store, clock, items,
                {"SPY": spy("2026-11-06"),
                 "NEW": upto(full, "2026-11-06")}, no_lookup=True)
    assert mixed["data_date"] == "2026-11-06"
    (a,), (b,) = mixed["picks"], clean["picks"]
    for key in ("price", "dollar_volume_20d", "score_a", "score_b",
                "metrics", "reasons"):
        assert a[key] == b[key], key
    assert a["price"] == upto(full, "2026-11-06")[-1]["close"]
    assert ("data_date_behind:2026-11-06:expected:2026-11-10"
            in mixed["warnings"])
    # after the close today's bar is expected, whatever the candidates have
    assert ("data_date_behind:2026-11-06:expected:2026-11-10"
            in clean["warnings"])
    assert ("todays_bar_missing:2026-11-10:using:2026-11-06:lacking:0_of_0"
            in clean["warnings"])
    assert mixed["stage2_benchmark_wait_s"] is None
    assert store.latest_earnings_run()["data_date"] == "2026-11-06"


def test_one_session_behind_with_nothing_newer_is_not_a_warning(inst, store,
                                                                clock):
    configure_settings(store)
    items = [cal_row("AAA", report_in())]
    day = "2026-11-09"
    res = run(inst, store, before_the_close(), items, {
        "SPY": spy(day), "AAA": make_bars(70, end_date=day)}, no_lookup=True)
    assert res["data_date"] == day and res["warnings"] == []


def test_the_floors_see_only_bars_up_to_the_common_date(inst, store, clock):
    configure_settings(store, earnings_min_price_usd=80)
    full = make_bars(70)                       # last close 84.5, 11-06: 83.5
    full[-1] = {**full[-1], "close": 60.0, "low": 59.0}
    items = [cal_row("DROP", report_in())]
    res = run(inst, store, clock, items,
              {"SPY": spy("2026-11-06"), "DROP": full}, no_lookup=True)
    assert [p["symbol"] for p in res["picks"]] == ["DROP"]


def test_a_candidate_ending_before_the_common_date_is_still_stale(
        inst, store, clock):
    configure_settings(store)
    items = [cal_row(s, report_in()) for s in ("NEW", "OLD", "GAP")]
    gap = [b for b in make_bars(70) if b["date"] != "2026-11-06"]
    res = run(inst, store, clock, items, {
        "SPY": spy("2026-11-06"), "NEW": make_bars(70),
        "OLD": make_bars(70, end_date="2026-11-04"), "GAP": gap,
    }, no_lookup=True)
    assert [p["symbol"] for p in res["picks"]] == ["NEW"]
    assert res["not_scored"] == {"stale_bars": ["GAP", "OLD"]}


# ---- the waiting step: DataFeeder brings SPY current ----------------------
def test_the_run_waits_for_spy_and_reads_list_members_again(inst, store,
                                                            clock):
    configure_settings(store)
    old = "2026-11-06"
    items = [cal_row("LIST", report_in()), cal_row("MISS", report_in())]
    bars = {"SPY": spy(old), "LIST": make_bars(70, end_date=old)}
    calls, slept = [], []
    res = run(inst, store, clock, items, bars,
              runner=feeder(bars, calls, refused=("LIST",)),
              sleep=daemon(slept, bars, at=2, updates={
                  "SPY": spy(), "LIST": make_bars(70)}))
    # lookups only for candidates; LIST ends beside the old SPY but behind the
    # previous session, so it is behind like MISS
    assert fetched_symbols(calls) == ["LIST", "MISS"]
    assert slept == [earnings_picks.BENCHMARK_POLL_S] * 2
    assert res["stage2_benchmark_wait_s"] == sum(slept)
    assert res["data_date"] == AS_OF and res["warnings"] == []
    assert sorted(p["symbol"] for p in res["picks"]) == ["LIST", "MISS"]


def test_a_refused_lookup_gets_its_bars_from_the_collector(inst, store,
                                                           clock):
    configure_settings(store)
    old = "2026-11-04"
    items = [cal_row("LIST", report_in())]
    bars = {"SPY": spy("2026-11-05"), "LIST": make_bars(70, end_date=old)}
    calls, slept = [], []
    res = run(inst, store, before_the_close(), items, bars,
              runner=feeder(bars, calls, refused=("LIST",)),
              sleep=daemon(slept, bars, at=1, updates={
                  "SPY": spy("2026-11-09"),
                  "LIST": make_bars(70, end_date="2026-11-09")}))
    # nothing newer was seen: it waited for the last closed session
    assert fetched_symbols(calls) == ["LIST"] and len(slept) == 1
    assert res["data_date"] == "2026-11-09" and res["warnings"] == []
    assert [p["symbol"] for p in res["picks"]] == ["LIST"]


def test_the_wait_is_bounded_and_the_older_date_is_said(inst, store, clock):
    configure_settings(store)
    items = [cal_row("MISS", report_in())]
    bars, slept = {"SPY": spy("2026-11-06")}, []
    res = run(inst, store, clock, items, bars,
              runner=feeder(bars, []), sleep=daemon(slept))
    assert sum(slept) == earnings_picks.BENCHMARK_WAIT_S
    assert res["stage2_benchmark_wait_s"] == sum(slept)
    assert res["data_date"] == "2026-11-06"
    assert res["picks"][0]["price"] == upto(
        make_bars(70), "2026-11-06")[-1]["close"]
    assert res["warnings"] == [
        "benchmark_bars_stale:2026-11-06",
        "data_date_behind:2026-11-06:expected:2026-11-10",
        "todays_bar_missing:2026-11-10:using:2026-11-06:lacking:0_of_1"]


def test_the_wait_goes_on_while_datafeeder_does_not_answer(inst, store,
                                                           clock):
    configure_settings(store)
    bars, slept = {"SPY": spy("2026-11-06")}, []
    base = make_feeder([cal_row("MISS", report_in())], bars)

    def get(path, query=None):
        if len(slept) == 1:
            raise AnalystsError("DataFeeder is unreachable")
        return base(path, query)

    res = earnings_picks.run_earnings_filter(
        inst, store, clock, as_of=AS_OF, get=get, paths=FAKE_PATHS,
        runner=feeder(bars, []),
        sleep=daemon(slept, bars, at=2, updates={"SPY": spy()}))
    assert len(slept) == 2 and res["data_date"] == AS_OF


def test_a_current_spy_is_not_waited_for(inst, store, clock):
    configure_settings(store)
    items = [cal_row("MISS", report_in())]
    bars = {"SPY": spy()}
    res = run(inst, store, clock, items, bars, runner=feeder(bars, []))
    assert res["stage2_benchmark_wait_s"] == 0 and res["warnings"] == []


@pytest.mark.parametrize("case", [
    "nothing_to_fetch", "cap_zero", "no_lookup", "busy"])
def test_without_lookups_there_is_no_stop_and_no_wait(inst, store, clock,
                                                      case):
    configure_settings(
        store, earnings_stage2_max_lookups=0 if case == "cap_zero" else 5)
    items = [cal_row("AAA", report_in())]
    bars = {"SPY": spy("2026-11-06")}
    if case == "nothing_to_fetch":
        bars["AAA"] = make_bars(70)
    kw = {"no_lookup": case == "no_lookup",
          "runner": lambda a: pytest.fail(f"ran {a}")}
    if case == "busy":
        with feeders.lock(inst.db_path):
            res = run(inst, store, clock, items, bars, **kw)
    else:
        res = run(inst, store, clock, items, bars, **kw)
    assert res["data_date"] == "2026-11-06"
    assert res["stage2_benchmark_wait_s"] is None


# ---- 80 price fetches per run --------------------------------------------
def test_80_candidates_are_fetched_whatever_the_operators_cap(inst, store,
                                                             clock):
    configure_settings(store, earnings_stage2_max_lookups=80,
                       max_ticker_lookups_per_day=1)
    store.record_ticker_lookup("USED", "ok")
    syms = [f"S{i:03d}" for i in range(90)]
    items = [cal_row(s, report_in()) for s in syms]
    bars, calls = {"SPY": spy()}, []
    res = run(inst, store, clock, items, bars, runner=feeder(bars, calls))
    assert fetched_symbols(calls) == syms[:80]
    assert res["stage2_lookups_run"] == 80
    assert res["stage2_liquidity_survivors"] == 80
    assert res["not_scored"] == {"no_bars": syms[80:]}
    midnight = clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
    assert store.ticker_lookups_since(midnight) == 1


# ---- the person's floors and jump limit ----------------------------------
def test_the_floors_and_the_jump_limit_have_no_code_default(inst, store,
                                                            clock):
    assert set(NEW_SETTINGS) <= set(earnings_picks.SETTING_NAMES)
    for name in ("MIN_PRICE_USD", "MIN_ADV20_USD", "JUMP_ATR"):
        assert not hasattr(earnings_picks, name)
    configure_settings(store, **{n: None for n in NEW_SETTINGS})
    with pytest.raises(Exception) as exc:
        run(inst, store, clock, [], {"SPY": spy()}, no_lookup=True)
    for name in NEW_SETTINGS:
        assert name in str(exc.value)
    assert store.latest_earnings_run() is None


@pytest.mark.parametrize("overrides,expected", [
    ({}, {"CHEAP": None, "THIN": None}),
    ({"earnings_min_price_usd": 20},
     {"CHEAP": "price_below_floor", "THIN": None}),
    ({"earnings_min_dollar_volume_usd": 50_000_000},
     {"CHEAP": None, "THIN": "dollar_volume_below_floor"}),
    ({"earnings_min_price_usd": 0, "earnings_min_dollar_volume_usd": 0},
     {"CHEAP": None, "THIN": None}),
])
def test_the_floors_come_from_the_settings(inst, store, clock, overrides,
                                           expected):
    configure_settings(store, **overrides)
    items = [cal_row(s, report_in()) for s in expected]
    bars = {
        "SPY": spy(),
        # last close 10.69, about 64M traded a day
        "CHEAP": make_bars(70, start_price=10.0, step=0.01,
                           volume=6_000_000),
        # last close 84.5, about 25M traded a day
        "THIN": make_bars(70, volume=300_000),
    }
    res = run(inst, store, clock, items, bars, no_lookup=True)
    why = {s: r for r, group in res["not_scored"].items() for s in group}
    assert {s: why.get(s) for s in expected} == expected


def test_the_jump_limit_comes_from_the_settings(inst, store, clock):
    jumped = make_bars(70, start_price=50.0, step=0.8)
    for k, add in ((-3, 2.0), (-2, 4.0), (-1, 6.0)):
        for f in ("open", "high", "low", "close"):
            jumped[k][f] += add
    items = [cal_row("JUMP", report_in())]
    bars = {"SPY": spy(), "JUMP": jumped}
    scores = {}
    for limit in (2, 100):
        configure_settings(store, earnings_max_jump_atr=limit)
        (pick,) = run(inst, store, clock, items, bars,
                      no_lookup=True)["picks"]
        scores[limit] = (pick["score_a"], pick["metrics"]["move_3d_atr"])
    move = scores[2][1]
    assert 2 < move < 100
    assert scores[100][0] - scores[2][0] == pytest.approx(
        earnings_picks.JUMP_PENALTY, abs=0.01)
    _, _, _, why = earnings_picks.score_candidate(jumped, spy(), 2.25)
    assert "(above 2.25)" in " ".join(why[earnings_picks.STYLE_A])


def test_each_run_records_the_floors_and_limit_it_used(inst, store, clock):
    configure_settings(store, earnings_max_jump_atr=2.5)
    run(inst, store, clock, [], {"SPY": spy()}, no_lookup=True)
    used = store.latest_earnings_run()["summary"]["settings"]
    assert used["earnings_min_price_usd"] == 5
    assert used["earnings_min_dollar_volume_usd"] == 20_000_000
    assert used["earnings_max_jump_atr"] == 2.5


def test_the_cli_validates_the_new_settings(tmp_path, clock):
    r = Run(tmp_path, clock)
    good = (("earnings_min_price_usd", "5"),
            ("earnings_min_price_usd", "0"),
            ("earnings_min_dollar_volume_usd", "20000000"),
            ("earnings_min_dollar_volume_usd", "0"),
            ("earnings_max_jump_atr", "2"),
            ("earnings_max_jump_atr", "2.5"))
    for name, value in good:
        assert r("settings", "set", name, value)[0] == 0, (name, value)
    bad = (("earnings_min_price_usd", "-1"),
           ("earnings_min_price_usd", "2.5"),
           ("earnings_min_dollar_volume_usd", "-1"),
           ("earnings_min_dollar_volume_usd", "20M"),
           ("earnings_max_jump_atr", "0"),
           ("earnings_max_jump_atr", "-2"),
           ("earnings_max_jump_atr", "nan"),
           ("earnings_max_jump_atr", "inf"))
    for name, value in bad:
        code, _, err = r("settings", "set", name, value)
        assert code != 0 and name in err, (name, value)
    code, out, _ = r("settings", "show")
    shown = json.loads(out)
    assert shown["earnings_max_jump_atr"] == 2.5
    store = AnalystStore(r.instance.db_path, clock)
    try:
        with pytest.raises(StoreError):
            store.set_setting("earnings_max_jump_atr", True, actor="person")
    finally:
        store.close()
