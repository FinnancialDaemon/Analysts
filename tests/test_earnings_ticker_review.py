"""Review fixes of the earnings filter and the one-time ticker lookup: no
mixed-date scoring, no old picks shown as fresh, every scored candidate kept,
the Operator's daily lookup cap left to the Operator, and a DataFeeder that is
restarted even when the command is killed, never under a model wake."""
import json
import os
import signal
from datetime import timedelta

import pytest

from analysts import cli, earnings_picks, feeders, ideas, thesis, ticker, waker
from analysts.store import AnalystStore
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_ticker_lookup import df_ok_json, nf_ok_json, run_ticker, set_cap
from test_waker_engine import Launch, configure, msg

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]


@pytest.fixture
def store(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    yield s
    s.close()


def spy():
    return make_bars(70, start_price=500.0, step=0.5)


def report_in(sessions):
    return thesis.add_weekdays(AS_OF, sessions).isoformat()


def lookup_runner(bars, calls, fill=lambda: make_bars(70, start_price=100.0)):
    def runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            sym = argv[-2]
            bars[sym] = fill()
            return 0, json.dumps({"symbol": sym, "bars_count": 70,
                                  "errors": [], "refusals": []}), ""
        return 0, "", ""
    return runner


def run(inst, store, clock, items, bars, **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("paths", FAKE_PATHS)
    return earnings_picks.run_earnings_filter(
        inst, store, clock, get=make_feeder(items, bars), **kw)


def looked_up(calls):
    return [c[-2] for c in calls if c[0] == "/stub/datafeeder"]


# ---- stage 2 
def test_stale_bars_are_never_scored_and_are_named(inst, store, clock):
    configure_settings(store)
    items = [cal_row("FRESH", report_in(6)), cal_row("OLD", report_in(6))]
    bars = {"SPY": spy(), "FRESH": make_bars(70),
            "OLD": make_bars(70, end_date="2026-11-06")}
    res = run(inst, store, clock, items, bars, no_lookup=True)
    assert [p["symbol"] for p in res["picks"]] == ["FRESH"]
    assert res["not_scored"] == {"stale_bars": ["OLD"]}
    assert res["data_date"] == AS_OF


def test_every_unscored_survivor_has_a_reason(inst, store, clock):
    configure_settings(store)
    syms = ("NONE", "SHORT", "PENNY", "THIN")
    items = [cal_row(s, report_in(6)) for s in syms]
    bars = {"SPY": spy(), "SHORT": make_bars(30),
            "PENNY": make_bars(70, start_price=2.0, step=0.01,
                               volume=20_000_000),
            "THIN": make_bars(70, volume=10_000)}
    res = run(inst, store, clock, items, bars, no_lookup=True)
    assert res["not_scored"] == {
        "no_bars": ["NONE"], "too_few_bars": ["SHORT"],
        "price_below_floor": ["PENNY"], "dollar_volume_below_floor": ["THIN"]}


def test_lookups_go_to_the_largest_companies_first(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=2)
    items = [cal_row("AAA", report_in(6), mcap=2e9),
             cal_row("MMM", report_in(6), mcap=50e9),
             cal_row("ZZZ", report_in(6), mcap=900e9)]
    bars, calls = {"SPY": spy()}, []
    run(inst, store, clock, items, bars,
        runner=lookup_runner(bars, calls))
    assert looked_up(calls) == ["ZZZ", "MMM"]


def test_the_filter_neither_uses_nor_spends_the_operators_daily_cap(
        inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=3,
                       max_ticker_lookups_per_day=1)
    store.record_ticker_lookup("USED", "ok")
    items = [cal_row(s, report_in(6)) for s in ("AAA", "BBB", "CCC")]
    bars, calls = {"SPY": spy()}, []
    res = run(inst, store, clock, items, bars,
              runner=lookup_runner(bars, calls))
    assert len(looked_up(calls)) == 3 and res["stage2_lookups_run"] == 3
    midnight = clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
    assert store.ticker_lookups_since(midnight) == 1


def test_filter_skips_lookups_while_another_lookup_holds_the_feeder(
        inst, store, clock):
    configure_settings(store)
    items = [cal_row("MISS", report_in(6))]
    calls = []
    with feeders.lock(inst.db_path) as held:
        assert held
        res = run(inst, store, clock, items, {"SPY": spy()},
                  runner=lambda a: calls.append(a) or (0, "", ""))
    assert calls == []
    assert "stage2_lookup_skipped:lookup_in_progress" in res["warnings"]


def test_market_cap_of_one_row_serves_the_symbols_other_row(inst, store,
                                                            clock):
    configure_settings(store)
    items = [cal_row("TWICE", report_in(5), mcap=None, n_est=None),
             cal_row("TWICE", report_in(6), mcap=8e9),
             cal_row("OTHER", report_in(6), mcap=None)]
    bars = {"SPY": spy(), "TWICE": make_bars(70)}
    res = run(inst, store, clock, items, bars, no_lookup=True)
    (pick,) = res["picks"]
    assert pick["symbol"] == "TWICE" and pick["market_cap"] == 8e9
    assert pick["report_date"] == report_in(5)
    assert res["stage1_unknown_market_cap"] == 1
    assert "market_cap_unknown_excluded:1" in res["warnings"]


def test_an_empty_calendar_and_an_old_benchmark_are_said(inst, store, clock):
    configure_settings(store)
    bars = {"SPY": make_bars(70, end_date="2026-11-04")}
    res = run(inst, store, clock, [], bars, no_lookup=True)
    assert "earnings_calendar_empty" in res["warnings"]
    assert "benchmark_bars_stale:2026-11-04" in res["warnings"]
    assert res["data_date"] == "2026-11-04"


# ---- stage 3 
def test_a_three_session_price_jump_in_atr_units_is_penalised():
    calm = make_bars(90, start_price=50.0, step=0.8)   # trend points full
    jumped = [dict(b) for b in calm]
    for k, add in ((-3, 2.0), (-2, 4.0), (-1, 6.0)):
        for f in ("open", "high", "low", "close"):
            jumped[k][f] += add
    a_calm, _, m_calm, _ = earnings_picks.score_candidate(calm, spy(), 2.5)
    a_jump, _, m_jump, why = earnings_picks.score_candidate(jumped, spy(),
                                                            2.5)
    assert m_calm["move_3d_atr"] < 2.5
    assert m_jump["move_3d_atr"] > 2.5
    assert any("jump penalty" in r for r in why[earnings_picks.STYLE_A])
    assert a_jump < a_calm


def test_a_measure_without_enough_history_is_absent_not_guessed():
    _, _, m, why = earnings_picks.score_candidate(make_bars(55), spy(), 2)
    assert m["pct_from_sma_200"] is None and m["excess_60_pp"] is None
    assert "n/a" in " ".join(why[earnings_picks.STYLE_A])


# ---- the record 
def test_every_run_and_every_scored_candidate_is_kept(inst, store, clock):
    configure_settings(store, earnings_picks_per_day=2)
    items = [cal_row(s, report_in(6)) for s in ("AAA", "BBB", "CCC")]
    bars = {"SPY": spy(), **{s: make_bars(70) for s in ("AAA", "BBB", "CCC")}}
    run(inst, store, clock, items, bars, no_lookup=True)
    run(inst, store, clock, items, bars, no_lookup=True)
    rows = store.db.execute(
        "SELECT run_id, symbol, rank, score_a, score_b FROM"
        " earnings_candidates ORDER BY run_id, symbol").fetchall()
    assert len(rows) == 6
    assert sum(r["rank"] is not None for r in rows) == 4
    for table in ("earnings_runs", "earnings_candidates"):
        with pytest.raises(Exception, match="append-only"):
            store.db.execute(f"DELETE FROM {table}")


def test_an_empty_latest_run_does_not_bring_back_older_picks(inst, store,
                                                             clock):
    configure_settings(store)
    items = [cal_row("AAA", report_in(6))]
    bars = {"SPY": spy(), "AAA": make_bars(70)}
    run(inst, store, clock, items, bars, no_lookup=True)
    assert len(store.latest_earnings_picks()) == 1
    clock.advance(timedelta(hours=1))
    run(inst, store, clock, [], bars, no_lookup=True)
    assert store.latest_earnings_picks() == []


def test_a_run_for_a_past_date_does_not_replace_todays(inst, store, clock):
    configure_settings(store)
    items = [cal_row("AAA", report_in(6))]
    bars = {"SPY": spy(), "AAA": make_bars(70)}
    run(inst, store, clock, items, bars, no_lookup=True)
    res = run(inst, store, clock, [], bars, no_lookup=True,
              as_of="2026-11-06")
    assert res["retro"] is True
    assert [p["symbol"] for p in store.latest_earnings_picks()] == ["AAA"]


def test_shown_picks_age_and_leave_when_their_window_is_gone(inst, store,
                                                             clock):
    configure_settings(store, earnings_min_sessions=5)
    items = [cal_row("NEAR", report_in(6)), cal_row("FAR", report_in(10))]
    bars = {"SPY": spy(), "NEAR": make_bars(70), "FAR": make_bars(70)}
    run(inst, store, clock, items, bars, no_lookup=True)
    today = ideas.build(store, clock.now())
    assert today["earnings_run"]["age_sessions"] == 0
    assert today["earnings_run"]["data_date"] == AS_OF
    assert sorted(p["symbol"] for p in today["earnings_picks"]) == [
        "FAR", "NEAR"]
    clock.advance(timedelta(days=3))          # Friday the 13th: 3 sessions on
    later = ideas.build(store, clock.now())
    assert later["earnings_run"]["age_sessions"] == 3   # Veterans Day trades
    assert later["earnings_run"]["dropped_out_of_window"] == 1
    (p,) = later["earnings_picks"]
    assert p["symbol"] == "FAR" and p["sessions_to_report"] == 7
    assert later["counts"]["earnings_picks"] == 1
    assert AS_OF in ideas.render(later)


def test_no_run_yet_is_said(store, clock):
    out = ideas.build(store, clock.now())
    assert out["earnings_run"] is None and out["earnings_picks"] == []


# ---- the lookup and the restart 
def test_a_second_lookup_at_the_same_time_is_busy_and_touches_nothing(inst,
                                                                      clock):
    set_cap(inst, clock, 15)
    calls, inner = [], []

    def runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            inner.append(run_ticker(
                inst, clock, "MSFT",
                lambda a: pytest.fail(f"the second lookup ran {a}")))
            return 0, df_ok_json(), ""
        if "newsfeeder" in argv[0]:
            return 0, nf_ok_json(), ""
        return 0, "", ""

    code, _, _ = run_ticker(inst, clock, "AAPL", runner)
    assert code == 0
    ((icode, data, _),) = inner
    assert icode == 1 and data["status"] == "busy"
    assert data["reason"] == "lookup_in_progress"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP,
                                    signal.SIGINT])
def test_a_killed_lookup_still_restarts_datafeeder(inst, clock, signum):
    set_cap(inst, clock, 15)
    calls = []
    before = signal.getsignal(signum)

    def runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            os.kill(os.getpid(), signum)
            pytest.fail("the signal did not interrupt the lookup")
        if argv[1:] == ["start", "data"]:
            os.kill(os.getpid(), signum)      # a second one, while restarting
        return 0, "", ""

    code, data, _ = run_ticker(inst, clock, "AAPL", runner)
    assert code == 1 and data["status"] == "interrupted"
    assert data["datafeeder_restarted"] is True
    assert calls[-1] == ["/stub/findaemon", "start", "data"]
    assert signal.getsignal(signum) == before
    with feeders.lock(inst.db_path) as free:
        assert free


def _engine(store, clock, launch):
    configure(store)
    e = waker.Engine(store, clock, launch)
    e.offer(msg(1))
    return e


def test_the_waker_waits_while_datafeeder_is_being_restarted(store, clock):
    launch = Launch()
    e = _engine(store, clock, launch)
    with feeders.lock(store.path) as held:
        assert held
        e.tick()
        assert launch.calls == []
        assert not [r for r in store.audit_rows()
                    if r["decision"] in ("launch", "skipped")]
        assert e.watermark() == 0                  # still pending, not acked
    clock.advance(timedelta(seconds=waker.FEEDER_BUSY_RETRY_S))
    e.tick()
    assert len(launch.calls) == 1


def test_skill_tells_the_operator_what_is_fresh_and_when_to_refetch():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for name in ("skills/operator/SKILL.md",
                 "deploy/operator_workspace/CLAUDE.md"):
        text = (root / name).read_text()
        assert "age_sessions" in text and "lookup_in_progress" in text
        assert "stale_sessions" in text
        assert "analysts earnings refresh" in text


def test_ticker_and_cli_use_the_same_lock(inst):
    assert feeders.lock_path(inst.db_path) == inst.run_dir / "feeder.lock"
    assert cli.PROFILE_GROUPS["operator"]["ticker"] == {"lookup"}
    assert ticker.CAP_SETTING == "max_ticker_lookups_per_day"
