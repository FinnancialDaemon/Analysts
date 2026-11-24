"""The sector radar (design_docs/screener_explorer.md sections 7-9): versioned hashed profile, pure signals, append-only daily log, scoreboard,
digest. Hand-computed expectations on synthetic closes; look-ahead; idempotency; a fake local DataFeeder; wake-profile gate."""
import copy
import io
import json
import math

import pytest

from analysts import cli, radar
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_study import TOKEN, Feeder, bars, dates

pytestmark = pytest.mark.unit

CFG = {
    "name": "t", "note": "test profile", "benchmark": "SPY", "sectors": ["AAA", "BBB", "CCC"], "rank_window": 3, "windows": [2, 3],
    "trend_averages": [3, 5], "breadth_average": 3, "rotation_sessions": 2, "rank_change_n": 1, "min_sample_n": 2, "forward_horizons": [2, 3],
    "stale_days": 4, "n_boot": 200, "ci_level": 0.9, "control_seed": 7, "control_draws": 20,
    "context_ratios": [["AAA", "BBB"]], "context_levels": ["_VIX"],
    "sector_map": {"AAA": ["X1", "X2"], "BBB": ["X3"], "CCC": []},
}
N = 12


@pytest.fixture(autouse=True)
def _span_default_one(monkeypatch):
    """The small fixtures here span a few dozen sessions; the code default K=10 is exercised by the span tests at the end (they set it back)."""
    monkeypatch.setattr(radar, "DEFAULT_MIN_SPAN_MULTIPLE", 1)


def series_basic():
    return {"SPY": bars([100.0] * N), "AAA": bars([100.0 + t for t in range(N)]), "BBB": bars([100.0] * N), "CCC": bars([200.0 - t for t in range(N)]),
            "X1": bars([10.0 + t for t in range(N)]), "X2": bars([20.0 - t for t in range(N)]), "_VIX": bars([20.0 + t for t in range(N)])}


def cfg(**kw):
    c = copy.deepcopy(CFG)
    c.update(kw)
    return c


def table(res):
    return {r["symbol"]: r for r in res["table"]}


# ---- profile: validation, hash, versions, adoption -------------------------------------------------------------------------
def test_profile_has_no_defaults_every_key_is_required():
    for key in CFG:
        if key == "note":
            continue
        bad = {k: v for k, v in CFG.items() if k != key}
        with pytest.raises(AnalystsError, match=key):
            radar.validate_profile(bad)


@pytest.mark.parametrize("patch", [
    {"rank_window": 9}, {"windows": [3, 2]}, {"windows": [2]}, {"trend_averages": [5, 3]}, {"sectors": ["AAA", "AAA"]}, {"sectors": []},
    {"benchmark": "bad symbol"}, {"min_sample_n": 0}, {"ci_level": 1.0}, {"forward_horizons": [0]}, {"sector_map": {"ZZZ": ["A"]}},
    {"sector_map": {"AAA": ["bad ticker"]}}, {"n_boot": 5}, {"context_ratios": [["AAA"]]}, {"name": "has space"}, {"rank_change_n": 0},
])
def test_profile_validation_refuses(patch):
    with pytest.raises(AnalystsError):
        radar.validate_profile(cfg(**patch))


def test_hash_is_stable_and_changes_with_any_number():
    h = radar.profile_hash(radar.validate_profile(CFG))
    assert h == radar.profile_hash(radar.validate_profile(copy.deepcopy(CFG)))
    assert len(h) == 64
    assert radar.profile_hash(radar.validate_profile(cfg(rank_change_n=2))) != h
    assert radar.profile_hash(radar.validate_profile(cfg(note="other"))) != h
    # key order does not matter
    assert radar.profile_hash(radar.validate_profile(dict(reversed(list(CFG.items()))))) == h


@pytest.fixture
def store(clock, temp_home):
    s = AnalystStore(temp_home / "a.db", clock)
    yield s
    s.close()


def test_a_fresh_database_has_no_active_profile_and_nothing_is_adopted_by_default(store):
    assert radar.active_profile(store.db) is None
    with pytest.raises(AnalystsError, match="seed-example|profile set"):
        radar.require_active(store.db)


def test_set_creates_versions_per_name_and_same_content_is_not_a_new_version(store, clock):
    a = radar.add_profile(store.db, CFG, clock, actor="person")
    assert a["version"] == 1 and a["created"] is True
    again = radar.add_profile(store.db, CFG, clock, actor="person")
    assert again["created"] is False and again["hash"] == a["hash"] and again["version"] == 1
    b = radar.add_profile(store.db, cfg(rank_change_n=3), clock, actor="person")
    assert b["version"] == 2 and b["hash"] != a["hash"]
    assert [p["version"] for p in radar.list_profiles(store.db)] == [1, 2]
    assert radar.active_profile(store.db) is None            # adding is not adopting


def test_adopt_resolve_by_hash_prefix_name_version(store, clock):
    a = radar.add_profile(store.db, CFG, clock, actor="person")
    b = radar.add_profile(store.db, cfg(rank_change_n=3), clock, actor="person")
    radar.adopt(store.db, a["hash"][:8], clock, actor="person")
    assert radar.active_profile(store.db)["hash"] == a["hash"]
    radar.adopt(store.db, "t:2", clock, actor="person")
    assert radar.active_profile(store.db)["hash"] == b["hash"]
    assert radar.resolve(store.db, "1")["hash"] == a["hash"]
    with pytest.raises(AnalystsError):
        radar.resolve(store.db, "nope")
    with pytest.raises(AnalystsError):
        radar.resolve(store.db, "t:9")


def test_profiles_are_append_only(store, clock):
    radar.add_profile(store.db, CFG, clock, actor="person")
    for sql in ("UPDATE radar_profiles SET name='x'", "DELETE FROM radar_profiles"):
        with pytest.raises(Exception, match="append-only"):
            store.db.execute(sql)


def test_the_shipped_example_is_labelled_validates_and_follows_the_draft_table():
    ex = radar.example_profile()
    v = radar.validate_profile(ex)
    assert "example, not a recommendation" in v["note"]
    assert v["sectors"] == "XLB XLC XLE XLF XLI XLK XLP XLRE XLU XLV XLY".split()
    assert v["sector_map"]["XLE"] == ["XOM", "CVX", "VLO", "SHEL"] and v["sector_map"]["XLF"] == [] and "NVDA" in v["sector_map"]["XLK"]
    assert v["windows"] == [20, 60] and v["trend_averages"] == [50, 200] and v["benchmark"] == "SPY"


# ---- signals, hand computed ------------------------------------------------------------------------------------------------
def test_relative_strength_ranks_and_numbers():
    res = radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-01-20")
    t = table(res)
    last = dates(N)[-1]
    assert res["as_of"] == last
    assert [t[s]["rank"] for s in ("AAA", "BBB", "CCC")] == [1, 2, 3]
    a = t["AAA"]
    assert a["ret_short"] == pytest.approx(111 / 109 - 1) and a["ret_long"] == pytest.approx(111 / 108 - 1)
    assert a["bench_ret_long"] == 0 and a["rs_long"] == pytest.approx(111 / 108 - 1) and a["rs_short"] == pytest.approx(111 / 109 - 1)
    assert t["CCC"]["rs_long"] == pytest.approx(189 / 192 - 1) and t["CCC"]["rs_long"] < 0


def test_trend_against_the_two_averages():
    a = table(radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31"))["AAA"]
    closes = [100.0 + t for t in range(N)]
    assert a["sma_fast"] == pytest.approx(sum(closes[-3:]) / 3) and a["sma_slow"] == pytest.approx(sum(closes[-5:]) / 5)
    assert a["dist_fast"] == pytest.approx(111 / (sum(closes[-3:]) / 3) - 1) and a["above_fast"] is True and a["above_slow"] is True
    c = table(radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31"))["CCC"]
    assert c["above_fast"] is False and c["above_slow"] is False


def test_trend_is_none_when_history_is_too_short():
    c = cfg(trend_averages=[3, 50])
    a = table(radar.compute_radar(radar.validate_profile(c), series_basic(), "2026-12-31"))["AAA"]
    assert a["sma_slow"] is None and a["above_slow"] is None and a["sma_fast"] is not None


def test_breadth_counts_names_above_their_own_average_and_lists_missing():
    s = series_basic()
    res = radar.compute_radar(radar.validate_profile(CFG), s, "2026-12-31")
    t = table(res)
    assert t["AAA"]["breadth"] == {"share": 0.5, "above": 1, "counted": 1 + 1, "names": 2, "missing": []}
    assert t["BBB"]["breadth"]["share"] is None and t["BBB"]["breadth"]["counted"] == 0
    assert t["BBB"]["breadth"]["missing"] == [{"symbol": "X3", "reason": "no bars"}]
    assert t["CCC"]["breadth"]["names"] == 0 and t["CCC"]["breadth"]["share"] is None


def test_rotation_is_the_rank_change_over_n_sessions():
    spy = [100.0] * 10
    a = [100, 102, 104, 106, 108, 106, 104, 102, 100, 98]
    b = [100, 100, 100, 100, 100, 101, 102, 103, 104, 105]
    c = [100.0] * 10
    s = {"SPY": bars(spy), "AAA": bars(a), "BBB": bars(b), "CCC": bars(c)}
    p = radar.validate_profile(cfg(rotation_sessions=5, rank_change_n=2, sector_map={"AAA": [], "BBB": [], "CCC": []}))
    t = table(radar.compute_radar(p, s, "2026-12-31"))
    # now: B 105/102-1 > C 0 > A 98/102-1 ; five sessions ago (idx 4): A 108/102-1 > B 0 = C 0 (tie by symbol B, C)
    assert [t[x]["rank"] for x in "AAA BBB CCC".split()] == [3, 1, 2]
    assert [t[x]["rank_then"] for x in "AAA BBB CCC".split()] == [1, 2, 3]
    assert [t[x]["rank_change"] for x in "AAA BBB CCC".split()] == [-2, 1, 1]       # positive = moved up
    assert [t[x]["rank_change_flag"] for x in "AAA BBB CCC".split()] == [True, False, False]


def test_only_bars_up_to_as_of_are_used():
    s = series_basic()
    asof = dates(N)[8]
    base = radar.compute_radar(radar.validate_profile(CFG), s, asof)
    future = {k: v + [("2027-01-04", 1e9), ("2027-01-05", 1e-3)] for k, v in s.items()}
    again = radar.compute_radar(radar.validate_profile(CFG), future, asof)
    assert json.dumps(base["table"], sort_keys=True) == json.dumps(again["table"], sort_keys=True) and base["as_of"] == asof == again["as_of"]


def test_as_of_on_a_weekend_uses_the_last_session_and_reports_staleness():
    s = series_basic()
    last = dates(N)[-1]                       # a Monday-Friday date
    res = radar.compute_radar(radar.validate_profile(CFG), s, "2026-03-15")
    assert res["as_of"] <= "2026-03-15" and res["requested_as_of"] == "2026-03-15"
    assert res["staleness"]["calendar_days"] == (radar.date.fromisoformat("2026-03-15") - radar.date.fromisoformat(res["as_of"])).days
    far = radar.compute_radar(radar.validate_profile(CFG), s, "2026-12-31")
    assert far["staleness"]["calendar_days"] > 4 and far["staleness"]["stale"] is True and last == far["as_of"]
    assert any("stale" in c for c in far["caveats"])


def test_sector_without_a_bar_on_as_of_or_enough_history_is_unavailable_not_ranked():
    s = series_basic()
    s["BBB"] = s["BBB"][:-1]                 # missing the as_of bar
    s["CCC"] = s["CCC"][-2:]                 # too short
    del s["AAA"]
    res = radar.compute_radar(radar.validate_profile(CFG), s, "2026-12-31")
    assert res["table"] == []
    reasons = {u["symbol"]: u["reason"] for u in res["unavailable"]}
    assert set(reasons) == {"AAA", "BBB", "CCC"} and reasons["AAA"] == "no bars" and "no bar on as_of" in reasons["BBB"] and "history" in reasons["CCC"]


def test_context_metrics_are_reported_but_never_scored():
    res = radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31")
    ctx = {c["name"]: c for c in res["context"]}
    ratio = ctx["AAA/BBB"]
    assert ratio["ret_long"] == pytest.approx((111 / 100) / (108 / 100) - 1) and ratio["scored"] is False
    assert ctx["_VIX"]["last"] == 31.0 and ctx["_VIX"]["scored"] is False
    # changing context data cannot change a rank
    s2 = series_basic()
    s2["_VIX"] = bars([5.0] * N)
    r2 = radar.compute_radar(radar.validate_profile(CFG), s2, "2026-12-31")
    assert [r["rank"] for r in r2["table"]] == [r["rank"] for r in res["table"]]


def test_output_carries_profile_identity_every_number_and_no_verdict():
    p = radar.validate_profile(CFG)
    res = radar.compute_radar(p, series_basic(), "2026-12-31")
    assert res["profile"] == {"name": "t", "hash": radar.profile_hash(p), "note": "test profile"}
    assert res["news_intensity"] == "not configured" and any("news" in c for c in res["caveats"])
    assert any("in-sample" in c or "not a forecast" in c for c in res["caveats"])
    flat = json.dumps(res).lower()
    for word in ("buy", "sell", "recommend", "should", "bullish", "bearish"):
        assert word not in flat.replace("not a recommendation", "")


# ---- the log: append-only, idempotent, looks per version -------------------------------------------------------------------
def test_log_is_idempotent_per_as_of_and_version_and_counts_looks(store, clock):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    res = radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31")
    r1 = radar.log_run(store.db, p, res, clock, requested="2026-12-31", actor="person")
    r2 = radar.log_run(store.db, p, res, clock, requested="2026-12-31", actor="person")
    assert r1 == {"inserted": 3, "existing": 0, "complete": True, "ignored": False} and r2 == {"inserted": 0, "existing": 3, "complete": True, "ignored": True}
    assert store.db.execute("SELECT COUNT(*) FROM radar_log").fetchone()[0] == 3
    assert radar.looks(store.db, p["hash"]) == {"runs": 2, "as_of_dates": 1}
    p2 = radar.add_profile(store.db, cfg(rank_change_n=3), clock, actor="person")
    radar.log_run(store.db, p2, res, clock, requested="2026-12-31", actor="person")
    assert store.db.execute("SELECT COUNT(*) FROM radar_log").fetchone()[0] == 6
    assert radar.looks(store.db, p["hash"])["runs"] == 2 and radar.looks(store.db, p2["hash"])["runs"] == 1


def test_log_rows_hold_all_sectors_ranks_version_and_cannot_be_changed(store, clock):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    res = radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31")
    radar.log_run(store.db, p, res, clock, requested="2026-12-31", actor="person")
    rows = radar.logged_rows(store.db, p["hash"], res["as_of"])
    assert [(r["symbol"], r["rank"]) for r in rows] == [("AAA", 1), ("BBB", 2), ("CCC", 3)]
    assert rows[0]["row"]["rs_long"] == pytest.approx(111 / 108 - 1)
    radar.adopt(store.db, p["hash"][:8], clock, actor="person")
    for t in ("radar_log", "radar_runs", "radar_adopted"):
        with pytest.raises(Exception, match="append-only"):
            store.db.execute(f"DELETE FROM {t}")


# ---- bootstrap -------------------------------------------------------------------------------------------------------------
def test_block_bootstrap_is_seeded_and_collapses_on_constant_data():
    v = [0.01 * ((i * 7) % 5 - 2) for i in range(40)]
    a = radar.block_bootstrap(v, block=5, n_boot=300, level=0.9, seed=3)
    assert a == radar.block_bootstrap(v, block=5, n_boot=300, level=0.9, seed=3)
    mean = sum(v) / len(v)
    assert a[0] <= mean <= a[1]
    assert radar.block_bootstrap([0.02] * 10, block=3, n_boot=100, level=0.9, seed=1) == (0.02, 0.02)
    assert radar.block_bootstrap([], block=3, n_boot=100, level=0.9, seed=1) is None


def test_longer_blocks_widen_the_interval_for_autocorrelated_data():
    import random
    rng, x, v = random.Random(5), 0.0, []
    for _ in range(120):
        x = 0.95 * x + rng.gauss(0, 0.01)          # strongly autocorrelated, like overlapping forward windows
        v.append(x)
    narrow = radar.block_bootstrap(v, block=1, n_boot=500, level=0.9, seed=2)
    wide = radar.block_bootstrap(v, block=20, n_boot=500, level=0.9, seed=2)
    assert wide[1] - wide[0] > narrow[1] - narrow[0]


# ---- scoreboard, hand computed ---------------------------------------------------------------------------------------------
def logged(store, clock, idxs, top="AAA", cfg_=None, retro=False, drop=()):
    c = cfg_ or CFG
    p = radar.add_profile(store.db, c, clock, actor="person")
    ds = dates(30)
    for i in idxs:
        order = [top] + [s for s in c["sectors"] if s != top]
        res = {"as_of": ds[i], "requested_as_of": ds[i], "profile": {"name": c["name"], "hash": p["hash"], "note": ""}, "staleness": {},
               "table": [{"symbol": s, "rank": k + 1} for k, s in enumerate(x for x in order if x not in drop)],
               "unavailable": [{"symbol": s, "reason": "no bars"} for s in drop]}
        radar.log_run(store.db, p, res, clock, requested=ds[i], actor="person", retro=retro)
    return p


def long_series(n=30):
    return {"SPY": bars([100.0] * n), "AAA": bars([100.0 + t for t in range(n)]), "BBB": bars([100.0] * n), "CCC": bars([200.0 - t for t in range(n)])}


def test_scoreboard_numbers_for_top_vs_all_vs_control(store, clock):
    p = logged(store, clock, range(2, 8))
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    h2 = sb["horizons"]["2"]
    tops = [(100 + i + 2) / (100 + i) - 1 for i in range(2, 8)]
    ccc = [(200 - i - 2) / (200 - i) - 1 for i in range(2, 8)]
    alls = [(t + 0 + c) / 3 for t, c in zip(tops, ccc)]
    assert h2["n"] == 6 and h2["pending_future"] == 0 and h2["missing_data"] == 0
    assert h2["top"]["mean"] == pytest.approx(sum(tops) / 6) and h2["top"]["hit_rate"] == 1.0
    assert h2["all_sectors"]["mean"] == pytest.approx(sum(alls) / 6)
    assert h2["difference_top_minus_all"]["mean"] == pytest.approx(sum(t - a for t, a in zip(tops, alls)) / 6)
    lo, hi = h2["difference_top_minus_all"]["interval"]
    assert lo <= h2["difference_top_minus_all"]["mean"] <= hi and h2["interval_block_sessions"] == 2
    ctl = h2["random_control"]
    assert ctl["seed"] == 7 and ctl["draws"] == 20 and min(0, min(ccc)) <= ctl["mean"] <= max(tops)
    assert sb == radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())          # deterministic


def test_scoreboard_marks_rows_without_forward_bars_pending(store, clock):
    p = logged(store, clock, [27, 28, 29])
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["horizons"]["2"]["n"] == 1 and sb["horizons"]["2"]["pending_future"] == 2 and sb["horizons"]["2"]["missing_data"] == 0
    assert sb["horizons"]["3"]["n"] == 0 and sb["horizons"]["3"]["top"]["mean"] is None


def test_edge_line_says_no_demonstrated_edge_below_min_sample_n(store, clock):
    c = cfg(min_sample_n=50)
    p = logged(store, clock, range(2, 12), cfg_=c)
    sb = radar.scoreboard(store.db, radar.validate_profile(c), p, long_series())
    assert sb["edge_line"] == "no demonstrated edge yet"
    assert sb["edge_reasons"] == ["horizon 2: n=10 < min_sample_n=50", "horizon 3: n=10 < min_sample_n=50"]


def test_edge_line_says_no_demonstrated_edge_when_the_interval_includes_zero(store, clock):
    # top sector is CCC, which falls: top-minus-all is negative
    p = logged(store, clock, range(2, 20), top="CCC")
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    h2, h3 = sb["horizons"]["2"], sb["horizons"]["3"]
    assert h2["n"] == 18 and h3["n"] == 18 and sb["edge_line"] == "no demonstrated edge yet"
    assert h2["difference_top_minus_all"]["mean"] < 0
    assert sb["edge_reasons"] == [f"horizon 2: interval for top-minus-all is {list(h2['difference_top_minus_all']['interval'])}, not above zero",
                                  f"horizon 3: interval for top-minus-all is {list(h3['difference_top_minus_all']['interval'])}, not above zero"]
    assert h2["difference_top_minus_all"]["interval"][0] <= 0


def test_edge_line_is_a_threshold_statement_not_a_forecast_when_met(store, clock):
    p = logged(store, clock, range(2, 20))
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["edge_line"] == ("interval for top-minus-all is above zero at every horizon with n >= min_sample_n=2 (in-sample, one profile version, not a forecast)")
    assert sb["edge_reasons"] == []
    assert sb["horizons"]["2"]["difference_top_minus_all"]["interval"][0] > 0 and sb["horizons"]["3"]["difference_top_minus_all"]["interval"][0] > 0


def test_scoreboard_excludes_retro_rows_by_default_and_reports_n_with_and_without(store, clock):
    p = logged(store, clock, range(2, 6), retro=True)
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["as_of_dates_logged_late"] == 4 and sb["dates_used"] == 0 and sb["dates_excluded_retro"] == 4 and sb["include_retro"] is False
    h2 = sb["horizons"]["2"]
    assert h2["n"] == 0 and h2["n_without_retro"] == 0 and h2["n_with_retro"] == 4
    assert sb["edge_line"] == "no demonstrated edge yet" and sb["edge_reasons"][0] == "horizon 2: n=0 < min_sample_n=2"
    inc = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series(), include_retro=True)
    assert inc["horizons"]["2"]["n"] == 4 and inc["dates_used"] == 4 and inc["include_retro"] is True
    assert any("overlap" in c for c in sb["caveats"]) and sb["looks"]["runs"] == 4


def test_edge_line_ignores_retro_rows_unless_asked(store, clock):
    p = logged(store, clock, range(2, 20), retro=True)
    cf = radar.validate_profile(CFG)
    assert radar.scoreboard(store.db, cf, p, long_series())["edge_line"] == "no demonstrated edge yet"
    assert radar.scoreboard(store.db, cf, p, long_series(), include_retro=True)["edge_line"].startswith("interval for top-minus-all is above zero")


# ---- finding 1: (version, as_of) is atomic and carries metadata -------------------------------------------------------------
def test_a_partial_run_then_a_complete_rerun_does_not_mix_universes(store, clock):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    part = {"as_of": "2026-02-02", "requested_as_of": "2026-02-02", "staleness": {"calendar_days": 1, "stale": False},
            "table": [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}], "unavailable": [{"symbol": "CCC", "reason": "no bars"}]}
    full = {**part, "table": [{"symbol": "CCC", "rank": 1}, {"symbol": "AAA", "rank": 2}, {"symbol": "BBB", "rank": 3}], "unavailable": []}
    r1 = radar.log_run(store.db, p, part, clock, requested="2026-02-02", actor="person")
    r2 = radar.log_run(store.db, p, full, clock, requested="2026-02-02", actor="person")
    assert r1 == {"inserted": 2, "existing": 0, "complete": False, "ignored": False}
    assert r2 == {"inserted": 0, "existing": 2, "complete": False, "ignored": True}          # whole run ignored, no CCC added, no ties
    assert [(r["symbol"], r["rank"]) for r in radar.logged_rows(store.db, p["hash"], "2026-02-02")] == [("AAA", 1), ("BBB", 2)]
    m = store.db.execute("SELECT * FROM radar_meta").fetchall()
    assert len(m) == 1
    m = dict(m[0])
    assert (m["universe_size"], m["n_ranked"], m["complete"], m["retro"], m["requested_as_of"]) == (3, 2, 0, 0, "2026-02-02")
    assert json.loads(m["unavailable"]) == [{"symbol": "CCC", "reason": "no bars"}] and json.loads(m["staleness"])["calendar_days"] == 1 and m["logged_at"]
    assert radar.looks(store.db, p["hash"]) == {"runs": 2, "as_of_dates": 1}


def test_a_rerun_with_different_data_leaves_the_first_run_untouched(store, clock):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    a = radar.compute_radar(radar.validate_profile(CFG), series_basic(), "2026-12-31")
    s2 = series_basic()
    s2["AAA"] = bars([100.0 - t for t in range(N)])
    b = radar.compute_radar(radar.validate_profile(CFG), s2, "2026-12-31")
    assert [r["symbol"] for r in a["table"]] != [r["symbol"] for r in b["table"]]
    radar.log_run(store.db, p, a, clock, requested="2026-12-31", actor="person")
    assert radar.log_run(store.db, p, b, clock, requested="2026-12-31", actor="person")["ignored"] is True
    assert [r["symbol"] for r in radar.logged_rows(store.db, p["hash"], a["as_of"])] == [r["symbol"] for r in a["table"]]


def test_meta_is_append_only_and_complete_when_every_sector_is_ranked(store, clock):
    p = logged(store, clock, [2])
    m = dict(store.db.execute("SELECT * FROM radar_meta").fetchone())
    assert (m["universe_size"], m["n_ranked"], m["complete"]) == (3, 3, 1)
    for sql in ("UPDATE radar_meta SET complete=0", "DELETE FROM radar_meta"):
        with pytest.raises(Exception, match="append-only"):
            store.db.execute(sql)


def test_migration_derives_metadata_for_old_log_rows_without_rewriting_them(store, clock):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    radar.ensure_schema(store.db)
    for d, syms in (("2026-02-02", ["AAA"]), ("2026-02-03", ["AAA", "BBB", "CCC"])):
        for k, sy in enumerate(syms):
            store.db.execute("INSERT INTO radar_log (version_hash, as_of, symbol, rank, row, logged_at, retro) VALUES (?,?,?,?,?,?,1)",
                             (p["hash"], d, sy, k + 1, "{}", "2026-11-20T10:00:00+00:00"))
    before = [tuple(r) for r in store.db.execute("SELECT * FROM radar_log ORDER BY id")]
    radar.ensure_schema(store.db)
    radar.ensure_schema(store.db)                                   # idempotent
    rows = {r["as_of"]: dict(r) for r in store.db.execute("SELECT * FROM radar_meta")}
    assert set(rows) == {"2026-02-02", "2026-02-03"}
    assert (rows["2026-02-02"]["complete"], rows["2026-02-02"]["n_ranked"], rows["2026-02-02"]["universe_size"]) == (0, 1, 3)
    assert (rows["2026-02-03"]["complete"], rows["2026-02-03"]["n_ranked"]) == (1, 3)
    assert json.loads(rows["2026-02-02"]["unavailable"]) == ["BBB", "CCC"] and rows["2026-02-03"]["migrated"] == 1
    assert rows["2026-02-03"]["retro"] == 0                          # the old retro flag was wrong and is not trusted
    assert [tuple(r) for r in store.db.execute("SELECT * FROM radar_log ORDER BY id")] == before


def test_scoreboard_excludes_incomplete_dates_and_says_how_many(store, clock):
    p = logged(store, clock, range(2, 8))
    p = logged(store, clock, range(8, 11), drop=("CCC",), cfg_=CFG)
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["as_of_dates_logged"] == 9 and sb["dates_excluded_incomplete"] == 3 and sb["dates_used"] == 6
    assert sb["horizons"]["2"]["n"] == 6
    shown = radar.digest_text({"profile": {"name": "t", "version": 1, "hash": "a" * 64, "note": ""}, "as_of": "x", "logged_at": "y", "table": [],
                               "looks": {"runs": 1, "as_of_dates": 1}}, sb)
    assert "3 incomplete" in shown


# ---- finding 4: bootstrap blocks are sessions, not rows ---------------------------------------------------------------------
def test_blocks_span_h_sessions_not_h_rows_with_gapped_dates():
    pos = [0, 1, 2, 10, 11, 12]
    bl = radar._blocks(pos, 3)
    assert all(pos[idx[-1]] - pos[idx[0]] < 3 for idx in bl.values())
    assert bl[0] == [0, 1, 2] and bl[3] == [3, 4, 5] and all(len(b) <= 3 for b in bl.values())
    assert radar._blocks([0, 5, 10, 15], 3) == {0: [0], 1: [1], 2: [2]}          # no overlap between windows: blocks of one (the last start has no full window)


def test_contiguous_positions_reproduce_the_row_based_interval_and_gaps_are_not_narrower_than_blocks_of_one():
    import random
    rng, x, v = random.Random(5), 0.0, []
    for _ in range(60):
        x = 0.9 * x + rng.gauss(0, 0.01)
        v.append(x)
    plain = radar.block_bootstrap(v, 6, 400, 0.9, 2)
    assert radar.block_bootstrap(v, 6, 400, 0.9, 2, positions=list(range(60))) == plain
    gapped = [i * 2 for i in range(60)]                  # every other session: windows of 6 sessions hold 3 observations
    g = radar.block_bootstrap(v, 6, 400, 0.9, 2, positions=gapped)
    ones = radar.block_bootstrap(v, 1, 400, 0.9, 2)
    assert g[1] - g[0] >= ones[1] - ones[0]
    assert g != plain


def test_scoreboard_interval_uses_the_benchmark_session_calendar(store, clock):
    p = logged(store, clock, [2, 3, 4, 20, 21, 22, 23])          # a gap of sessions in the log
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["horizons"]["2"]["n"] == 7 and "sessions" in sb["bootstrap_block_rule"]
    assert sb["horizons"]["2"]["interval_block_sessions"] == 2


def test_bootstrap_with_fewer_than_two_observations_is_none_and_never_above_zero(store, clock):
    assert radar.block_bootstrap([0.05], 2, 100, 0.9, 1) is None
    p = logged(store, clock, [27], cfg_=cfg(min_sample_n=1))
    sb = radar.scoreboard(store.db, radar.validate_profile(cfg(min_sample_n=1)), p, long_series())
    assert sb["horizons"]["2"]["n"] == 1 and sb["horizons"]["2"]["difference_top_minus_all"]["interval"] is None
    assert sb["edge_line"] == "no demonstrated edge yet"
    assert any(r.startswith("horizon 2: insufficient independent windows") for r in sb["edge_reasons"])


# ---- finding 5 and nits 9, 10, 8 --------------------------------------------------------------------------------------------
def test_missing_sector_data_is_not_pending_and_flags_the_scoreboard(store, clock):
    p = logged(store, clock, [4, 10, 28])
    ser = long_series()
    ser["CCC"] = [r for r in ser["CCC"] if r[0] != dates(30)[4]]         # CCC lacks its own as_of bar on one logged date
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, ser)
    h2 = sb["horizons"]["2"]
    assert h2["n"] == 1 and h2["missing_data"] == 1 and h2["pending_future"] == 1
    assert "horizon 2: missing_data=1 (sector bars missing for a logged date; not the same as forward bars not yet available)" in sb["edge_reasons"]
    assert sb["edge_line"] == "no demonstrated edge yet"


def test_a_gap_in_a_sector_series_does_not_stretch_the_forward_window():
    bench = bars([100.0] * 10)
    d = dates(10)
    sec = [(x, 100.0 + i) for i, x in enumerate(d) if i != 3]            # bar of session 3 absent
    # window from session 1 over h=2 sessions ends at session 3: absent, so None (the old code used session 4 instead)
    assert radar._forward(sec, bench, d[1], 2) == (None, "missing")
    assert radar._forward(sec, bench, d[0], 2)[0] == pytest.approx(102 / 100 - 1)
    assert radar._forward(sec, bench, d[8], 2) == (None, "future")


def test_random_control_is_labelled_informational_and_criterion_is_stated(store, clock):
    p = logged(store, clock, range(2, 8))
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    txt = " ".join(sb["caveats"])
    assert "informational" in txt and "not part of the edge criterion" in txt
    assert "today's stored bars" in txt
    assert "lower bound" in sb["edge_criterion"] and "one-sided" in sb["edge_criterion"] and "no correction" in sb["edge_criterion"]
    assert "0.9" in sb["edge_criterion"]


def test_rank_change_none_when_then_set_has_fewer_sectors():
    # BBB has history only for the last 4 sessions: ranked now, not ranked 2 sessions earlier (needs windows[1]+1 = 4 joined sessions)
    s = series_basic()
    s["BBB"] = s["BBB"][-4:]
    p = radar.validate_profile(cfg(rotation_sessions=2, sector_map={"AAA": [], "BBB": [], "CCC": []}))
    res = radar.compute_radar(p, s, "2026-12-31")
    t = table(res)
    assert set(t) == {"AAA", "BBB", "CCC"} and res["n_ranked_then"] == 2
    assert all(r["rank_change"] is None and r["rank_change_flag"] is None for r in res["table"])
    assert t["AAA"]["n_ranked_then"] == 2


# ---- nit 12 / duplicates ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("smap", [{"AAA": ["X1", "X1"]}, {"AAA": ["X1"], "BBB": ["X1"]}])
def test_duplicate_tickers_in_a_new_profile_are_refused(smap):
    with pytest.raises(AnalystsError, match="X1"):
        radar.validate_profile(cfg(sector_map=smap))


def test_hash_of_existing_profiles_is_unchanged():
    assert radar.profile_hash(radar.validate_profile(CFG)) == radar.profile_hash(radar.validate_profile(copy.deepcopy(CFG)))
    assert radar.profile_hash({"a": 1}) == "015abd7f5cc57a2dd94b7590f04ad8084273905ee33ec5cebeae62276a97f862"


# ---- CLI against a fake DataFeeder -----------------------------------------------------------------------------------------
def fake_series():
    n = 60
    s = {"SPY": bars([100.0] * n), "AAA": bars([100.0 + t for t in range(n)]), "BBB": bars([100.0] * n), "CCC": bars([200.0 - t for t in range(n)]),
         "X1": bars([10.0 + t for t in range(n)]), "X2": bars([20.0 - t * 0.1 for t in range(n)])}
    return s


@pytest.fixture
def feeder(monkeypatch):
    f = Feeder(fake_series())
    monkeypatch.setenv("DATAFEEDER_PORT", str(f.port))
    yield f
    f.close()


@pytest.fixture
def inst(tmp_path):
    from analysts.config import get_instance
    i = get_instance("paper", tmp_path / "home")
    i.secrets_dir.mkdir(parents=True)
    (i.secrets_dir / "datafeeder.token").write_text(TOKEN + "\n")
    return i


@pytest.fixture
def rc(inst, clock):
    def go(*argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        args = cli.build_parser().parse_args(["radar", *argv])
        code = cli.run(args, inst, clock, io.StringIO(stdin), out, err)
        return code, out.getvalue(), err.getvalue()
    return go


def test_run_without_an_adopted_profile_is_refused_with_the_command_to_use(rc, feeder):
    code, out, err = rc("run")
    assert code == 1 and "seed-example" in err and feeder.seen == []


def test_profile_set_show_list_use_via_cli(rc):
    code, out, err = rc("profile", "set", stdin=json.dumps(CFG))
    assert code == 0, err
    h = json.loads(out)["hash"]
    assert json.loads(rc("profile", "show")[1])["hash"] == h
    assert json.loads(rc("profile", "list")[1])["profiles"][0]["active"] is True
    code, out, _ = rc("profile", "set", stdin=json.dumps(cfg(rank_change_n=4)))
    assert json.loads(out)["version"] == 2
    assert json.loads(rc("profile", "show")[1])["version"] == 2
    assert json.loads(rc("profile", "use", "t:1")[1])["hash"] == h and json.loads(rc("profile", "show")[1])["hash"] == h
    assert rc("profile", "set", stdin="{not json")[0] == 1


def test_seed_example_is_explicit_and_adopts_the_labelled_example(rc):
    code, out, err = rc("profile", "seed-example")
    assert code == 0, err
    shown = json.loads(rc("profile", "show")[1])
    assert "example, not a recommendation" in shown["profile"]["note"] and shown["profile"]["windows"] == [20, 60]


def test_run_logs_prints_every_number_and_reads_only_get_bars_up_to_as_of(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    code, out, err = rc("run", "--as-of", "2026-03-20")
    assert code == 0, err
    r = json.loads(out)
    assert r["as_of"] == "2026-03-20" and r["logged"] == {"inserted": 3, "existing": 0, "complete": True, "ignored": False} and TOKEN not in out
    assert [x["symbol"] for x in r["table"]] == ["AAA", "BBB", "CCC"] and r["profile"]["name"] == "t" and len(r["profile"]["hash"]) == 64
    assert all(p.startswith("/v1/bars/") for p in feeder.seen)
    latest = [p for p in feeder.seen if "end=" not in p]           # the one lookup of the latest completed session (decides retro); never used as a signal
    assert len(latest) == 1 and latest[0].startswith("/v1/bars/SPY") and "start=2026-03-20" in latest[0]
    assert feeder.bad_auth == 0
    again = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    assert again["logged"] == {"inserted": 0, "existing": 3, "complete": True, "ignored": True} and again["looks"]["runs"] == 2 and again["looks"]["as_of_dates"] == 1


def test_run_names_missing_user_tickers_and_context_without_failing(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    r = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    t = {x["symbol"]: x for x in r["table"]}
    assert t["BBB"]["breadth"]["missing"] == [{"symbol": "X3", "reason": "no bars"}]
    assert any(c["name"] == "_VIX" and c.get("unavailable") for c in r["context"])


def test_run_fails_clearly_when_the_benchmark_has_no_bars(rc, feeder):
    del feeder.series["SPY"]
    rc("profile", "set", stdin=json.dumps(CFG))
    code, out, err = rc("run", "--as-of", "2026-03-20")
    assert code == 1 and "SPY" in err


def test_show_reads_the_log_without_touching_the_feeder(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    rc("run", "--as-of", "2026-03-20")
    n = len(feeder.seen)
    code, out, err = rc("show")
    assert code == 0, err
    r = json.loads(out)
    assert r["as_of"] == "2026-03-20" and [x["symbol"] for x in r["table"]] == ["AAA", "BBB", "CCC"] and len(feeder.seen) == n
    assert rc("show", "--as-of", "2026-01-01")[0] == 1


def test_scoreboard_cli_and_version_option(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    for d in ("2026-02-02", "2026-02-03", "2026-02-04", "2026-02-05"):
        assert rc("run", "--as-of", d)[0] == 0
    code, out, err = rc("scoreboard", "--include-retro")
    assert code == 0, err
    sb = json.loads(out)
    assert sb["profile"]["name"] == "t" and sb["horizons"]["2"]["n"] == 4 and sb["horizons"]["2"]["top"]["hit_rate"] == 1.0
    assert sb["edge_line"] in ("no demonstrated edge yet",) or "not a forecast" in sb["edge_line"]
    h = sb["profile"]["hash"]
    other = json.loads(rc("profile", "set", stdin=json.dumps(cfg(rank_change_n=4)))[1])["hash"]
    sb2 = json.loads(rc("scoreboard", "--version", h[:10], "--include-retro")[1])
    assert sb2["profile"]["hash"] == h
    sb3 = json.loads(rc("scoreboard")[1])
    assert sb3["profile"]["hash"] == other and sb3["horizons"]["2"]["n"] == 0 and sb3["edge_line"] == "no demonstrated edge yet"


def test_digest_is_plain_text_with_every_number_the_edge_line_and_no_wake(rc, feeder):
    rc("profile", "set", stdin=json.dumps(cfg(min_sample_n=5)))
    for d in ("2026-02-02", "2026-02-03"):
        rc("run", "--as-of", d)
    code, out, err = rc("digest")
    assert code == 0, err
    assert not out.lstrip().startswith("{")
    for needle in ("profile t", "2026-02-03", "AAA", "BBB", "CCC", "rank", "no demonstrated edge yet", "looks", "news"):
        assert needle in out
    assert TOKEN not in out


def test_digest_survives_an_unreachable_feeder_for_the_scoreboard(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    rc("run", "--as-of", "2026-02-03")
    feeder.close()
    code, out, err = rc("digest")
    assert code == 0 and "scoreboard unavailable" in out and "AAA" in out


def test_radar_is_the_persons_group_no_wake_profile_may_run_it(rc, monkeypatch):
    for profile in ("analyst", "counsel", "operator"):
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
        assert rc("profile", "list")[0] == 1
        assert rc("run")[0] == 1


def test_module_is_pure_standard_library_and_has_no_llm_or_notify():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(radar))
    mods = {n.module.split(".")[0] if isinstance(n, ast.ImportFrom) else a.name.split(".")[0]
            for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in (n.names if isinstance(n, ast.Import) else [n])}
    assert not mods & {"httpx", "requests", "anthropic", "openai", "subprocess", "mcp", "waker", "wakerd"}


# ---- findings 2, 3, 11, nit 12 through the CLI ------------------------------------------------------------------------------
def meta_rows(inst):
    import sqlite3
    db = sqlite3.connect(inst.db_path)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute("SELECT * FROM radar_meta ORDER BY as_of")]
    finally:
        db.close()


def test_a_feeder_http_500_aborts_the_run_and_logs_nothing(rc, feeder, inst):
    rc("profile", "set", stdin=json.dumps(CFG))
    feeder.errors["BBB"] = 500
    code, out, err = rc("run", "--as-of", "2026-03-20")
    assert code == 1 and "BBB" in err and "500" in err and "nothing was logged" in err and out == ""
    assert meta_rows(inst) == []
    feeder.errors.clear()
    feeder.errors["X1"] = 429
    assert rc("run", "--as-of", "2026-03-20")[0] == 1


def test_a_benchmark_failure_is_named_as_the_benchmark(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    feeder.errors["SPY"] = 503
    code, out, err = rc("run", "--as-of", "2026-03-20")
    assert code == 1 and "benchmark" in err and "SPY" in err and "503" in err


def test_a_404_is_unavailable_but_duplicate_dates_or_a_500_are_errors(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    assert rc("run", "--as-of", "2026-03-20")[0] == 0                        # 404 for X3, _VIX etc. is tolerated
    feeder.series["CCC"] = feeder.series["CCC"] + [feeder.series["CCC"][40]]
    code, out, err = rc("run", "--as-of", "2026-03-23")
    assert code == 1 and "duplicate" in err and "CCC" in err


def test_scoreboard_aborts_on_a_feeder_error_instead_of_reporting_missing_bars(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    rc("run", "--as-of", "2026-02-03")
    feeder.errors["AAA"] = 500
    code, out, err = rc("scoreboard")
    assert code == 1 and "AAA" in err and "500" in err
    code, out, err = rc("digest")
    assert code == 0 and "scoreboard unavailable" in out and "500" in out


def monday_morning(clock):
    from datetime import datetime, timezone
    clock._now = datetime(2026, 3, 30, 7, 0, tzinfo=timezone.utc)          # the morning after the last bar (Friday 2026-03-27)


def test_a_next_morning_run_without_as_of_is_not_retro_and_an_explicit_past_date_is(rc, feeder, inst, clock):
    monday_morning(clock)
    rc("profile", "set", stdin=json.dumps(CFG))
    last = dates(60)[-1]
    assert last == "2026-03-27"
    assert rc("run")[0] == 0                                   # the cron case: no --as-of, the run date is later than as_of
    assert rc("run", "--as-of", dates(60)[40])[0] == 0         # a person-chosen earlier date
    m = {r["as_of"]: r for r in meta_rows(inst)}
    assert m[last]["retro"] == 0 and m[last]["requested_as_of"] == "2026-03-30" and m[dates(60)[40]]["retro"] == 1


def test_an_explicit_as_of_equal_to_the_latest_completed_session_is_not_retro(rc, feeder, inst, clock):
    monday_morning(clock)
    rc("profile", "set", stdin=json.dumps(CFG))
    assert rc("run", "--as-of", "2026-03-27")[0] == 0
    assert [r["retro"] for r in meta_rows(inst)] == [0]


def test_a_run_without_as_of_is_never_retro(rc, feeder, inst, clock):
    monday_morning(clock)
    rc("profile", "set", stdin=json.dumps(CFG))
    assert rc("run")[0] == 0
    assert [r["retro"] for r in meta_rows(inst)] == [0]


def test_a_past_date_run_says_it_read_todays_stored_bars(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    r = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    assert any("today's stored bars" in c for c in r["caveats"])


def test_scoreboard_cli_excludes_retro_by_default(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    for d in ("2026-02-02", "2026-02-03", "2026-02-04"):
        rc("run", "--as-of", d)
    sb = json.loads(rc("scoreboard")[1])
    assert sb["dates_excluded_retro"] == 3 and sb["horizons"]["2"]["n"] == 0 and sb["horizons"]["2"]["n_with_retro"] == 3
    assert json.loads(rc("scoreboard", "--include-retro")[1])["horizons"]["2"]["n"] == 3


def test_a_run_where_no_sector_is_available_is_not_a_look_and_writes_no_log(rc, feeder, inst):
    for s in ("AAA", "BBB", "CCC"):
        del feeder.series[s]
    rc("profile", "set", stdin=json.dumps(CFG))
    code, out, err = rc("run", "--as-of", "2026-03-20")
    assert code == 0, err
    r = json.loads(out)
    assert r["table"] == [] and r["logged"]["inserted"] == 0 and r["logged"]["logged"] is False and r["looks"] == {"runs": 0, "as_of_dates": 0}
    assert len(r["unavailable"]) == 3 and meta_rows(inst) == []


def test_a_partial_cli_run_is_recorded_as_incomplete_with_its_unavailable_list(rc, feeder, inst):
    del feeder.series["CCC"]
    rc("profile", "set", stdin=json.dumps(CFG))
    r = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    assert r["logged"]["complete"] is False and r["logged"]["inserted"] == 2
    m = meta_rows(inst)[0]
    assert (m["universe_size"], m["n_ranked"], m["complete"]) == (3, 2, 0)
    feeder.series["CCC"] = bars([200.0 - t for t in range(60)])
    again = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    assert again["logged"] == {"inserted": 0, "existing": 2, "complete": False, "ignored": True}
    assert any("already logged" in c for c in again["caveats"])


# ---- audit 2026-11-24: span gate for the overlapping-window bootstrap, labels, caveats -------------------------------------------
ADOPTED_EXAMPLE_HASH = "2183e86e35c99edb82498b3b0714727515b1ff456580ba420fb371ccb182b05d"      # example v1 at HEAD before this change; the real adopted v2
# (76293dee...) was checked by hand against the real config: unchanged


def test_the_adopted_example_profile_hash_is_unchanged_by_the_span_default():
    assert radar.profile_hash(radar.validate_profile(radar.example_profile())) == ADOPTED_EXAMPLE_HASH
    assert "min_span_multiple" not in radar.validate_profile(radar.example_profile())
    with_k = radar.validate_profile({**radar.example_profile(), "min_span_multiple": 5})
    assert with_k["min_span_multiple"] == 5 and radar.profile_hash(with_k) != ADOPTED_EXAMPLE_HASH
    with pytest.raises(AnalystsError):
        radar.validate_profile({**radar.example_profile(), "min_span_multiple": 0})


def _pos_obs(vals, step=1):
    return [{"pos": i * step, "top": v, "all": 0.0, "ctl": 0.0} for i, v in enumerate(vals)]


def test_degenerate_case_h60_n30_contiguous_reports_insufficient_windows_not_an_interval(monkeypatch):
    monkeypatch.setattr(radar, "DEFAULT_MIN_SPAN_MULTIPLE", 10)
    c = radar.validate_profile({**radar.example_profile(), "forward_horizons": [60], "min_sample_n": 30})
    assert "min_span_multiple" not in c
    blk, n, ci = radar._horizon_block(c, 60, _pos_obs([0.01] * 29 + [0.011]))
    assert n == 30 and ci is None and blk["insufficient_span"] and blk["span_sessions"] == 30 and blk["min_span_sessions"] == 600
    assert blk["difference_top_minus_all"]["interval"] is None and blk["top"]["interval"] is None
    why = radar._edge_reason(c, 60, n, ci, blk)
    assert "insufficient independent windows (span 30 sessions < 10 x h = 600; example default 10, not a recommendation)" in why
    # the same sample under the person's own K that it satisfies gets an interval
    c1 = radar.validate_profile({**radar.example_profile(), "forward_horizons": [60], "min_sample_n": 30, "min_span_multiple": 1})
    blk1, _, ci1 = radar._horizon_block(c1, 60, _pos_obs([0.01] * 29 + [0.011], step=3))
    assert ci1 is not None and not blk1["insufficient_span"] and not blk1["min_span_multiple_is_default"]


def test_zero_edge_simulation_ungated_gives_false_edges_and_the_default_withholds_them(monkeypatch):
    import random
    c = radar.validate_profile({**radar.example_profile(), "forward_horizons": [20], "min_sample_n": 30, "n_boot": 200, "ci_level": 0.9})
    h, sims = 20, 40

    def false_edges(n, k):
        cc = {**c, "min_span_multiple": k}
        hits = 0
        for s in range(sims):
            rng = random.Random(s)
            v = [rng.gauss(0, 0.01) for _ in range(n + h)]               # zero-edge daily noise; h-session sums overlap like real forward windows
            fwd = [sum(v[i:i + h]) for i in range(n)]
            blk, nn, ci = radar._horizon_block(cc, h, _pos_obs(fwd))
            hits += radar._edge_reason(cc, h, nn, ci, blk) is None
        return hits / sims
    ungated = false_edges(30, 1)                                          # the old behaviour: measured about 45% with 150 sims
    assert ungated > 0.25
    assert false_edges(30, 10) == 0.0                                     # K=10 (the default): span 30 < 200 sessions, no interval, no edge
    assert false_edges(400, 10) < ungated                                 # a long span computes an interval and the rate falls (still above nominal: see docs/radar_notes.md)


def test_scoreboard_and_digest_say_insufficient_windows_and_carry_the_new_caveats(store, clock, monkeypatch):
    monkeypatch.setattr(radar, "DEFAULT_MIN_SPAN_MULTIPLE", 10)
    c = cfg()
    p = logged(store, clock, range(2, 20), cfg_=c)
    sb = radar.scoreboard(store.db, radar.validate_profile(c), p, long_series())
    assert sb["edge_line"] == "no demonstrated edge yet" and sb["horizons"]["2"]["insufficient_span"]
    assert "example default 10, not a recommendation" in sb["span_rule"]
    assert any("optimistic by about one session" in x for x in sb["caveats"])
    shown = {"profile": {"name": "t", "version": 1, "hash": p["hash"], "note": ""}, "as_of": "2024-01-02", "logged_at": "x", "table": [
        {"rank": 1, "symbol": "AAA", "rs_short": 0.1, "rs_long": 0.1, "dist_fast": 0.1, "dist_slow": 0.1, "breadth": {"share": 0.5, "above": 1, "counted": 2}, "rank_change": None}],
        "looks": {"runs": 7, "as_of_dates": 3}}
    txt = radar.digest_text(shown, sb)
    assert "own-names above 50d (n)" in txt and "NOT constituent breadth" in txt and "not comparable across sectors" in txt
    assert "insufficient independent windows: span" in txt and "optimistic by about one session" in txt
    assert "7 invocations of `radar run` (duplicates of an as_of date are ignored" in txt and "3 distinct as_of dates" in txt
