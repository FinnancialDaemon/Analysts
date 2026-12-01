"""Decision of 2026-11-30: from 16:30 New York on a trading day the filter expects today's closing bar. It waits for it like for
any other bar DataFeeder is still collecting (after a restart made by the run or by `earnings refresh`, within the same bound);
without it the run uses the previous session and says so."""
import pytest

from analysts import earnings_picks, ideas, thesis
from analysts.store import AnalystStore
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_earnings_refresh import Feeders, add_token, spy, work
from test_earnings_review import (at, failed, fetched, listed, runner, stops,
                                  warned)

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]

PREV = "2026-11-09"        # the last session before AS_OF
OLDER = "2026-11-02"
POLL = earnings_picks.BENCHMARK_POLL_S
BOUND = earnings_picks.BENCHMARK_WAIT_S
MISSING = f"todays_bar_missing:{AS_OF}:using:{PREV}:lacking:1_of_1"


@pytest.fixture
def store(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    configure_settings(s)
    add_token(inst)
    yield s
    s.close()


def items(*symbols, day=AS_OF):
    return [cal_row(s, thesis.add_weekdays(day, 6).isoformat()) for s in symbols]


def bars(day=PREV, *symbols):
    return {"SPY": spy(day), **{s: make_bars(70, end_date=day) for s in symbols}}


def run(inst, store, clock, get, **kw):
    kw.setdefault("paths", FAKE_PATHS)
    kw.setdefault("sleep", lambda s: pytest.fail("the run waited"))
    kw.setdefault("runner", lambda argv: pytest.fail(f"ran {argv}"))
    return earnings_picks.run_earnings_filter(inst, store, clock, get=get, **kw)


def arriving(held, at_poll, slept):
    """A fake sleep: `at_poll` maps a poll number to the symbols whose bar of AS_OF arrives with it."""
    def sleep(seconds):
        slept.append(seconds)
        for sym in at_poll.get(len(slept), ()):
            held[sym] = spy(AS_OF) if sym == "SPY" else make_bars(70, end_date=AS_OF)
    return sleep


def refresh(inst, clock, held, symbols, members, sleep, **on):
    fake = Feeders(inst, held, **on)
    get = listed(make_feeder(items(*symbols), fake.bars), members)
    code, out = work(inst, clock, fake, items=items(*symbols), get=get, sleep=sleep)
    assert code == 0, out
    return fake, out["finish"]["detail"]


# ---- the wait ------------------------------------------------------------------------------------------------------------
def test_a_refresh_after_the_close_waits_for_todays_bar(inst, store, clock):
    held, slept = bars(PREV, "AAA", "BBB"), []
    _, d = refresh(inst, clock, held, ["AAA", "BBB"], ["AAA", "BBB"],
                   arriving(held, {2: ["SPY"], 3: ["AAA"], 4: ["BBB"]}, slept))
    assert slept == [POLL] * 4 and d["data_date"] == AS_OF and d["scored"] == 2
    assert d["warnings"] == []


def test_without_todays_bar_the_previous_session_is_used_and_said(inst, store, clock):
    held, slept = bars(PREV, "AAA"), []
    _, d = refresh(inst, clock, held, ["AAA"], ["AAA"], arriving(held, {}, slept))
    assert sum(slept) == BOUND and d["data_date"] == PREV and d["scored"] == 1 and d["picks"] == 1
    assert d["warnings"] == [MISSING]


def test_older_prices_are_said_behind_today_as_well(inst, store, clock):
    held, slept = bars(OLDER, "AAA"), []
    _, d = refresh(inst, clock, held, ["AAA"], ["AAA"], arriving(held, {}, slept))
    assert f"data_date_behind:{OLDER}:expected:{AS_OF}" in d["warnings"]
    assert f"todays_bar_missing:{AS_OF}:using:{OLDER}:lacking:0_of_0" in d["warnings"]


def test_radar_earnings_waits_after_its_own_restart(inst, store, clock):
    held, calls, slept = bars(PREV), [], []

    def lookup(sym):                    # the provider has no bar of today yet
        held[sym] = make_bars(70, end_date=PREV)
        return 0, '{"bars_count": 70, "bars_new": 70, "errors": []}', ""

    res = run(inst, store, clock, make_feeder(items("MISS"), held), runner=runner(held, calls, answer=lookup),
              sleep=arriving(held, {}, slept))
    assert stops(calls) == [["stop", "data"], ["start", "data"]]
    assert sum(slept) == res["stage2_benchmark_wait_s"] == BOUND
    assert res["data_date"] == PREV and res["warnings"] == [MISSING]


@pytest.mark.parametrize("no_lookup", [True, False])
def test_without_a_restart_there_is_no_wait_but_a_warning(inst, store, clock, no_lookup):
    """`--no-lookup`, or nothing the current rules would fetch: a bar missing only for today does not restart DataFeeder."""
    res = run(inst, store, clock, make_feeder(items("AAA"), bars(PREV, "AAA")), no_lookup=no_lookup)
    assert res["stage2_benchmark_wait_s"] is None and res["stage2_lookups_run"] == 0
    assert res["data_date"] == PREV and res["warnings"] == [MISSING]


def test_todays_bar_already_there_needs_no_wait_and_no_warning(inst, store, clock):
    res = run(inst, store, clock, make_feeder(items("AAA"), bars(AS_OF, "AAA")), no_lookup=True)
    assert res["data_date"] == AS_OF and res["warnings"] == []


# ---- before 16:30, no session, a past as_of: nothing changes ----------------------------------------------------------------
@pytest.mark.parametrize("now,last", [
    ("2026-11-10T15:00:00", PREV),                  # 10:00 New York
    ("2026-11-10T21:29:00", PREV),                  # 16:29
    ("2026-11-14T23:00:00", "2026-11-13"),          # Saturday
    ("2026-11-26T23:00:00", "2026-11-25"),          # Thanksgiving
    ("2026-11-27T20:00:00", "2026-11-25"),          # early close, 15:00: today's bar counts from 16:30 as every day
])
def test_no_bar_of_today_is_due(inst, now, last):
    when = at(now)
    s = AnalystStore(inst.db_path, when)
    try:
        configure_settings(s)
        day = thesis.ny_date(when.now()).isoformat()
        res = run(inst, s, when, make_feeder(items("AAA", day=day), bars(last, "AAA")), no_lookup=True)
        assert res["data_date"] == last and not warned(res, "todays_bar_missing")
        assert not warned(res, "data_date_behind")
    finally:
        s.close()


@pytest.mark.parametrize("now,day,last", [
    ("2026-11-10T21:30:00", AS_OF, PREV),                       # 16:30 exactly
    ("2026-11-27T21:30:00", "2026-11-27", "2026-11-25"),        # early close
])
def test_from_1630_todays_bar_is_due(inst, now, day, last):
    when = at(now)
    s = AnalystStore(inst.db_path, when)
    try:
        configure_settings(s)
        res = run(inst, s, when, make_feeder(items("AAA", day=day), bars(last, "AAA")), no_lookup=True)
        assert f"todays_bar_missing:{day}:using:{last}:lacking:1_of_1" in res["warnings"]
    finally:
        s.close()


def test_a_past_as_of_is_not_due_today(inst, store, clock):
    res = run(inst, store, clock, make_feeder(items("AAA", day=PREV), bars(PREV, "AAA")), as_of=PREV, no_lookup=True)
    assert res["warnings"] == []


# ---- the symbols DataFeeder does not maintain ------------------------------------------------------------------------------
def test_a_refresh_fetches_todays_bar_of_symbols_nothing_else_collects(inst, store, clock):
    held, slept = {**bars(PREV, "FREE"), "SPY": spy(AS_OF)}, []
    fake, d = refresh(inst, clock, held, ["FREE"], [], arriving(held, {}, slept))
    assert fake.kinds.count("lookup") == 1 and d["data_date"] == AS_OF and d["scored"] == 1 and d["not_scored"] == {}


def test_the_symbols_that_are_behind_anyway_are_fetched_first(inst, store, clock):
    store.set_setting("earnings_stage2_max_lookups", 2, actor="person")
    held = {**bars(PREV, "BIG"), "STALE": make_bars(70, end_date=OLDER), "SEEN": make_bars(70)}      # SEEN: today's bar is out
    calendar = [cal_row("BIG", "2026-11-18", mcap=9e12), cal_row("MISS", "2026-11-18", mcap=2e9),
                cal_row("STALE", "2026-11-18", mcap=3e9), cal_row("SEEN", "2026-11-18", mcap=4e9)]
    calls = []
    res = run(inst, store, clock, make_feeder(calendar, held), runner=runner(held, calls), sleep=lambda s: None)
    assert fetched(calls) == ["STALE", "MISS"] and res["stage2_missing_or_stale"] == 3


def test_room_left_in_the_cap_goes_to_todays_bars(inst, store, clock):
    held, calls = {**bars(PREV, "AAA"), "SEEN": make_bars(70)}, []
    res = run(inst, store, clock, make_feeder(items("AAA", "MISS", "SEEN"), held), runner=runner(held, calls),
              sleep=lambda s: None)
    assert fetched(calls) == ["MISS", "AAA"] and res["stage2_looked_up_symbols"] == ["MISS", "AAA"]


# ---- the wait has no early exit ------------------------------------------------------------------------------------------
def test_todays_bars_arriving_late_and_all_at_once_are_waited_for(inst, store, clock):
    held, slept = bars(PREV, "AAA", "BBB"), []
    _, d = refresh(inst, clock, held, ["AAA", "BBB"], ["AAA", "BBB"],
                   arriving(held, {1: ["SPY"], 18: ["AAA", "BBB"]}, slept))
    assert len(slept) == 18 and d["scored"] == 2 and d["warnings"] == []


def test_a_member_that_stays_behind_is_waited_for_until_the_bound(inst, store, clock):
    held, slept = bars(PREV, "AAA", "HALT"), []
    _, d = refresh(inst, clock, held, ["AAA", "HALT"], ["AAA", "HALT"],
                   arriving(held, {1: ["SPY"], 2: ["AAA"]}, slept))
    assert sum(slept) == BOUND and d["data_date"] == PREV and d["scored"] == 2     # 1 of 2 lacks today's bar
    assert d["warnings"] == [f"todays_bar_missing:{AS_OF}:using:{PREV}:lacking:1_of_2"]


def test_a_member_stale_for_days_is_waited_for_until_the_bound(inst, store, clock):
    held, slept = {**bars(PREV), "HALT": make_bars(70, end_date=OLDER)}, []
    _, d = refresh(inst, clock, held, ["HALT"], ["HALT"], arriving(held, {1: ["SPY"]}, slept),
                   lookup=failed())
    assert sum(slept) == BOUND and "collection_left_behind:HALT" in d["warnings"]


# ---- what the person reads ---------------------------------------------------------------------------------------------------
def test_the_ideas_view_says_it_in_plain_words(inst, store, clock):
    run(inst, store, clock, make_feeder(items("AAA"), bars(PREV, "AAA")), no_lookup=True)
    text = ideas.render(ideas.build(store, clock.now()))
    line = next(x for x in text.splitlines() if x.strip().startswith("AVISO:"))
    assert "hoy" in line and AS_OF in line and PREV in line and "todays_bar_missing" not in line


@pytest.mark.parametrize("path", ["skills/operator/SKILL.md", "deploy/operator_workspace/CLAUDE.md", "docs/analyst.md"])
def test_the_warning_is_documented(path):
    from pathlib import Path
    assert "todays_bar_missing" in (Path(__file__).resolve().parents[1] / path).read_text()
