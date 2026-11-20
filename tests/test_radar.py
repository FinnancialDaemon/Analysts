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
    assert res["news_intensity"].startswith("not computed") and any("news" in c for c in res["caveats"])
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
    assert r1 == {"inserted": 3, "existing": 0} and r2 == {"inserted": 0, "existing": 3}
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
def logged(store, clock, idxs, top="AAA", cfg_=None):
    c = cfg_ or CFG
    p = radar.add_profile(store.db, c, clock, actor="person")
    ds = dates(30)
    for i in idxs:
        order = [top] + [s for s in c["sectors"] if s != top]
        res = {"as_of": ds[i], "requested_as_of": ds[i], "profile": {"name": c["name"], "hash": p["hash"], "note": ""}, "staleness": {},
               "table": [{"symbol": s, "rank": k + 1} for k, s in enumerate(order)], "unavailable": []}
        radar.log_run(store.db, p, res, clock, requested=ds[i], actor="person")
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
    assert h2["n"] == 6 and h2["pending"] == 0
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
    assert sb["horizons"]["2"]["n"] == 1 and sb["horizons"]["2"]["pending"] == 2
    assert sb["horizons"]["3"]["n"] == 0 and sb["horizons"]["3"]["top"]["mean"] is None


def test_edge_line_says_no_demonstrated_edge_below_min_sample_n(store, clock):
    c = cfg(min_sample_n=50)
    p = logged(store, clock, range(2, 12), cfg_=c)
    sb = radar.scoreboard(store.db, radar.validate_profile(c), p, long_series())
    assert sb["edge_line"] == "no demonstrated edge yet"
    assert any("n=" in r and "min_sample_n=50" in r for r in sb["edge_reasons"])


def test_edge_line_says_no_demonstrated_edge_when_the_interval_includes_zero(store, clock):
    # top sector is CCC, which falls: top-minus-all is negative
    p = logged(store, clock, range(2, 20), top="CCC")
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["horizons"]["2"]["n"] >= 2 and sb["edge_line"] == "no demonstrated edge yet"


def test_edge_line_is_a_threshold_statement_not_a_forecast_when_met(store, clock):
    p = logged(store, clock, range(2, 20))
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["edge_line"] != "no demonstrated edge yet" and "min_sample_n" in sb["edge_line"] and "not a forecast" in sb["edge_line"]
    assert sb["edge_reasons"] == []


def test_scoreboard_reports_retro_rows_and_caveats(store, clock):
    p = logged(store, clock, range(2, 6))
    store.db.execute("SELECT 1")
    sb = radar.scoreboard(store.db, radar.validate_profile(CFG), p, long_series())
    assert sb["as_of_dates_logged_late"] == 4          # the fixed clock is 2026-11-10, long after January as_ofs
    assert any("overlap" in c for c in sb["caveats"]) and sb["looks"]["runs"] == 4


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
    assert r["as_of"] == "2026-03-20" and r["logged"] == {"inserted": 3, "existing": 0} and TOKEN not in out
    assert [x["symbol"] for x in r["table"]] == ["AAA", "BBB", "CCC"] and r["profile"]["name"] == "t" and len(r["profile"]["hash"]) == 64
    assert all(p.startswith("/v1/bars/") for p in feeder.seen) and all("end=2026-03-20" in p for p in feeder.seen)
    assert feeder.bad_auth == 0
    again = json.loads(rc("run", "--as-of", "2026-03-20")[1])
    assert again["logged"] == {"inserted": 0, "existing": 3} and again["looks"]["runs"] == 2 and again["looks"]["as_of_dates"] == 1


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
    code, out, err = rc("scoreboard")
    assert code == 0, err
    sb = json.loads(out)
    assert sb["profile"]["name"] == "t" and sb["horizons"]["2"]["n"] == 4 and sb["horizons"]["2"]["top"]["hit_rate"] == 1.0
    assert sb["edge_line"] in ("no demonstrated edge yet",) or "not a forecast" in sb["edge_line"]
    h = sb["profile"]["hash"]
    other = json.loads(rc("profile", "set", stdin=json.dumps(cfg(rank_change_n=4)))[1])["hash"]
    sb2 = json.loads(rc("scoreboard", "--version", h[:10])[1])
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
