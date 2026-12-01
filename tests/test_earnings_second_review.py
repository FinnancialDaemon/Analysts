"""Second review of the earnings filter (2026-11-30): late bars of today (a majority rule), lookups chosen before the wait, a wait
without an early stall exit, an unanswered provider read, today-only lookups only once today's bar is published, and a second try to
start DataFeeder. Fakes only."""
import pytest

from analysts import earnings_picks, feeders, ideas
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_earnings_picks import (AS_OF, FAKE_PATHS, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_earnings_refresh import Feeders, add_token, spy, work
from test_earnings_review import at, fetched, listed, runner, stops, warned
from test_earnings_todays_bar import (BOUND, OLDER, POLL, PREV, arriving,
                                      items, refresh, run, store)

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst", "store"]


def named(n):
    return [f"C{i:02d}" for i in range(n)]


def universe(today=(), prev=(), older=(), spy_end=AS_OF):
    held = {"SPY": spy(spy_end)}
    for end, symbols in ((AS_OF, today), (PREV, prev), (OLDER, older)):
        held.update({s: make_bars(70, end_date=end) for s in symbols})
    return held


def filtered(inst, store, clock, held, **kw):
    symbols = [s for s in held if s != "SPY"]
    return run(inst, store, clock, make_feeder(items(*symbols), held), no_lookup=True, **kw)


def avisos(store, clock):
    text = ideas.render(ideas.build(store, clock.now()))
    return [x.strip() for x in text.splitlines() if x.strip().startswith("AVISO:")]


# ---- 1: more than 1 in 10 without today's bar: the previous session ------------------------------------------------------------
@pytest.mark.parametrize("late,total", [(3, 3), (2, 10)])
def test_more_than_one_in_ten_without_todays_bar_uses_the_previous_session(inst, store, clock, late, total):
    syms = named(total)
    res = filtered(inst, store, clock, universe(today=syms[late:], prev=syms[:late]))
    assert res["data_date"] == PREV and res["stage2_liquidity_survivors"] == total and res["not_scored"] == {}
    assert res["warnings"] == [f"todays_bar_missing:{AS_OF}:using:{PREV}:lacking:{late}_of_{total}"]
    (line,) = avisos(store, clock)
    assert AS_OF in line and PREV in line and f"{late} de {total}" in line and "todays_bar" not in line


def test_one_in_ten_without_todays_bar_uses_today_and_says_how_many(inst, store, clock):
    syms = named(10)
    res = filtered(inst, store, clock, universe(today=syms[1:], prev=syms[:1]))
    assert res["data_date"] == AS_OF and res["stage2_liquidity_survivors"] == 9
    assert res["not_scored"] == {"stale_bars": ["C00"]}
    assert res["warnings"] == [f"todays_bar_left_out:{AS_OF}:1_of_10"]
    (line,) = avisos(store, clock)
    assert AS_OF in line and "1 de 10" in line and "hoy" in line and "todays_bar" not in line


def test_candidates_behind_the_previous_session_do_not_count(inst, store, clock):
    syms = named(15)
    res = filtered(inst, store, clock, universe(today=syms[:9], prev=syms[9:10], older=syms[10:]))
    assert res["data_date"] == AS_OF and f"todays_bar_left_out:{AS_OF}:1_of_10" in res["warnings"]


def test_spy_without_todays_bar_uses_the_previous_session(inst, store, clock):
    res = filtered(inst, store, clock, universe(today=named(3), spy_end=PREV))
    assert res["data_date"] == PREV and res["stage2_liquidity_survivors"] == 3
    assert res["warnings"] == [f"todays_bar_missing:{AS_OF}:using:{PREV}:lacking:0_of_3"]


def test_late_bars_never_replace_the_previous_list_with_nothing(inst, store, clock):
    held = universe(prev=("AAA", "BBB"), spy_end=PREV)
    assert len(filtered(inst, store, clock, held)["picks"]) == 2
    held["SPY"] = spy(AS_OF)
    res = filtered(inst, store, clock, held)
    assert len(res["picks"]) == 2 and res["data_date"] == PREV and not warned(res, "previous_list_replaced")


def test_a_refresh_whose_candidates_stay_late_keeps_a_list(inst, store, clock):
    held, slept = universe(prev=("AAA", "BBB", "CCC"), spy_end=PREV), []
    _, d = refresh(inst, clock, held, ["AAA", "BBB", "CCC"], ["AAA", "BBB", "CCC"], arriving(held, {1: ["SPY"]}, slept))
    assert sum(slept) == BOUND and d["data_date"] == PREV and d["scored"] == 3 and d["picks"] == 3
    assert f"todays_bar_missing:{AS_OF}:using:{PREV}:lacking:3_of_3" in d["warnings"]


# ---- 2: the lookups are chosen against the expected date, not only SPY's date before the wait -------------------------------
def test_a_morning_refresh_looks_up_what_is_behind_the_previous_session(inst):
    clock = at("2026-11-10T15:00:00")               # 10:00 New York; everything stored ends OLDER
    s = AnalystStore(inst.db_path, clock)
    configure_settings(s, earnings_stage2_max_lookups=50)
    add_token(inst)
    s.close()
    held, slept = universe(older=("AAA", "BBB"), spy_end=OLDER), []

    class Morning(Feeders):                         # a lookup brings the bars up to the previous session
        def __call__(self, argv):
            answer = super().__call__(argv)
            if "lookup" in argv:
                held[argv[-2]] = make_bars(70, end_date=PREV)
            return answer

    def sleep(seconds):
        slept.append(seconds)
        held["SPY"] = spy(PREV)

    fake = Morning(inst, held, lookup=(0, '{"bars_count": 70, "bars_new": 5, "errors": []}', ""))
    get = listed(make_feeder(items("AAA", "BBB"), held), [])
    code, out = work(inst, clock, fake, items=items("AAA", "BBB"), get=get, sleep=sleep)
    d = out["finish"]["detail"]
    assert code == 0 and d["data_date"] == PREV and d["scored"] == 2 and d["not_scored"] == {}
    assert sorted(c[-2] for c in fake.calls if "lookup" in c) == ["AAA", "BBB"]


def test_radar_looks_up_a_symbol_as_old_as_a_stale_spy(inst, store, clock):
    held, calls = universe(older=("AAA",), spy_end=OLDER), []
    res = run(inst, store, clock, make_feeder(items("AAA"), held), runner=runner(held, calls), sleep=lambda s: None)
    assert fetched(calls) == ["AAA"] and res["stage2_missing_or_stale"] == 1


# ---- 3: no early stall exit ---------------------------------------------------------------------------------------------------
def test_members_that_arrive_long_after_the_others_are_waited_for(inst, store, clock):
    syms, slept = ["AAA", "ZZY", "ZZZ"], []
    held = universe(prev=syms, spy_end=PREV)
    _, d = refresh(inst, clock, held, syms, syms, arriving(held, {1: ["SPY"], 2: ["AAA"], 30: ["ZZY", "ZZZ"]}, slept))
    assert len(slept) == 30 and d["scored"] == 3 and d["data_date"] == AS_OF and d["warnings"] == []


def test_a_member_that_never_arrives_is_waited_for_until_the_bound(inst, store, clock):
    syms, slept = named(10) + ["HALT"], []
    held = universe(prev=syms, spy_end=PREV)
    _, d = refresh(inst, clock, held, syms, syms, arriving(held, {1: ["SPY", *named(10)]}, slept))
    assert sum(slept) == BOUND and d["data_date"] == AS_OF and d["scored"] == 10
    assert sorted(d["warnings"]) == ["collection_left_behind:HALT", f"todays_bar_left_out:{AS_OF}:1_of_11"]


# ---- 5: an unanswered provider read ------------------------------------------------------------------------------------------
def test_an_unanswered_provider_read_does_not_end_the_run(inst, store, clock):
    held, calls = universe(older=("AAA",)), []
    base = listed(make_feeder(items("AAA"), held), [])

    def get(path, query=None):
        if query and "asof" in query:
            raise AnalystsError("DataFeeder is unreachable")
        return base(path, query)

    res = run(inst, store, clock, get, runner=runner(held, calls), sleep=lambda s: None)
    assert fetched(calls) == ["AAA"] and res["stage2_liquidity_survivors"] == 1
    assert store.latest_earnings_run() is not None


# ---- 6: today-only lookups only once today's bar is published ----------------------------------------------------------------
@pytest.mark.parametrize("lock_held", [True, False])
def test_no_lookup_for_todays_bar_before_it_exists_anywhere(inst, store, clock, lock_held):
    held, calls = universe(prev=("FREE",), spy_end=PREV), []
    res = run(inst, store, clock, listed(make_feeder(items("FREE", "MISS"), held), []), lock_held=lock_held,
              runner=runner(held, calls, answer=lambda s: (0, '{"bars_count": 0, "bars_new": 0, "errors": []}', "")),
              sleep=lambda s: None)
    assert fetched(calls) == ["MISS"] and res["stage2_missing_or_stale"] == 1


def test_todays_bar_seen_anywhere_lets_the_others_be_looked_up(inst, store, clock):
    held, calls = universe(today=("SEEN",), prev=("FREE",), spy_end=PREV), []
    run(inst, store, clock, listed(make_feeder(items("FREE", "SEEN"), held), []), lock_held=True,
        runner=runner(held, calls), sleep=lambda s: None)
    assert fetched(calls) == ["FREE"] and stops(calls) == [["stop", "data"], ["start", "data"]]


def test_with_todays_spy_bar_the_others_are_looked_up(inst, store, clock):
    held, calls = universe(prev=("FREE",)), []
    res = run(inst, store, clock, listed(make_feeder(items("FREE"), held), []), runner=runner(held, calls),
              sleep=lambda s: None)
    assert fetched(calls) == ["FREE"] and res["data_date"] == AS_OF


# ---- a start that fails after a pause is tried once more --------------------------------------------------------------------
def pause(monkeypatch, codes):
    calls, slept, state = [], [], {}
    monkeypatch.setattr(feeders.time, "sleep", slept.append)

    def run_cmd(argv):
        calls.append(argv[1])
        return (codes.pop(0), "", "boom") if argv[1] == "start" else (0, "", "")

    with feeders.paused(run_cmd, "/stub/findaemon", state):
        pass
    return calls, slept, state


def test_a_failed_start_is_tried_again_after_a_short_delay(monkeypatch):
    calls, slept, state = pause(monkeypatch, [1, 0])
    assert calls == ["stop", "start", "start"] and slept == [feeders.START_RETRY_S]
    assert state["restarted"] is True and state["start_error"] is None


def test_two_failed_starts_are_reported(monkeypatch):
    calls, slept, state = pause(monkeypatch, [1, 1])
    assert calls == ["stop", "start", "start"] and len(slept) == 1
    assert state["restarted"] is False and state["start_error"] == "boom"


def test_a_start_that_works_is_run_once(monkeypatch):
    calls, slept, _ = pause(monkeypatch, [0])
    assert calls == ["stop", "start"] and slept == []
