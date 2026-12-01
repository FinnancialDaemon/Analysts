"""Unit tests for the 3-stage earnings run-up filter (`earnings_picks`)."""
from datetime import date, datetime, timedelta, timezone
import json

import pytest

from analysts import earnings_picks, levels, study, thesis, ticker
from analysts.clock import FakeClock
from analysts.config import get_instance
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_cli import Run

pytestmark = pytest.mark.unit

AS_OF = "2026-11-10"
FAKE_PATHS = {
    "findaemon_bin": "/stub/findaemon",
    "datafeeder_bin": "/stub/datafeeder",
    "newsfeeder_bin": "/stub/newsfeeder",
    "datafeeder_home": "/stub/df_home",
    "newsfeeder_home": "/stub/nf_home",
    "datafeeder_instance": "paper",
    "newsfeeder_instance": "paper",
    "datafeeder_port": 8701,
    "newsfeeder_port": 8702,
}


# 17:00 in New York on AS_OF: its bar is final (a bar dated today counts only
# from 16:30). The other earnings tests import this clock.
AFTER_CLOSE = datetime(2026, 11, 10, 22, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock():
    return FakeClock(AFTER_CLOSE)


@pytest.fixture
def inst(tmp_path):
    return get_instance("paper", tmp_path / "home")


def configure_settings(store, **overrides):
    defaults = {
        "earnings_picks_per_day": 8,
        "earnings_min_sessions": 3,
        "earnings_max_sessions": 15,
        "earnings_min_market_cap_usd": 1_000_000_000,
        "earnings_stage2_max_lookups": 5,
        "earnings_min_price_usd": 5,
        "earnings_min_dollar_volume_usd": 20_000_000,
        "earnings_max_jump_atr": 2,
        "max_ticker_lookups_per_day": 15,
    }
    defaults.update(overrides)
    for k, v in defaults.items():
        if v is not None:
            store.set_setting(k, v, actor="person")


def make_bars(n=70, *, start_price=50.0, step=0.5, volume=1_000_000,
              end_date=AS_OF):
    """Build `n` valid trading-day bars ending at `end_date`."""
    d = date.fromisoformat(end_date)
    dates = []
    while len(dates) < n:
        if thesis.is_trading_day(d):
            dates.append(d.isoformat())
        d -= timedelta(days=1)
    dates.reverse()
    bars = []
    for i, d_str in enumerate(dates):
        c = round(max(1.0, start_price + i * step), 4)
        spread = 0.5
        bars.append({
            "ts": d_str,
            "date": d_str,
            "open": round(c - 0.1, 4),
            "high": round(c + spread, 4),
            "low": round(max(0.5, c - spread), 4),
            "close": c,
            "volume": volume,
        })
    return bars


def cal_row(symbol, report_date, *, mcap=5e9, n_est=12, est=1.5,
            timing="after_market", provider="nasdaq"):
    return {
        "symbol": symbol,
        "report_date": report_date,
        "period_end": "2026-09-30",
        "timing": timing,
        "estimate": est,
        "actual": None,
        "currency": "USD",
        "market_cap": mcap,
        "num_estimates": n_est,
        "provider": provider,
        "fetched_at": "2026-11-10T12:00:00Z",
    }


def make_feeder(calendar_items, bars_by_sym, providers=("nasdaq",)):
    def get(path, query=None):
        if path == "/v1/earnings/calendar":
            return 200, {
                "from": query["from"],
                "to": query["to"],
                "providers": list(providers),
                "count": len(calendar_items),
                "items": list(calendar_items),
                "quality": "unofficial",
            }
        if path == "/v1/lists":
            return 200, {"lists": []}
        if path.startswith("/v1/bars/"):
            sym = path.rsplit("/", 1)[1]
            rows = bars_by_sym.get(sym)
            if not rows:
                return 404, {"code": "not_found"}
            return 200, {"symbol": sym, "timeframe": "1d", "bars": rows}
        raise AssertionError(f"unexpected path: {path}")

    return get


def test_unset_politics_settings_refuses_cleanly_without_defaults(
    inst, clock,
):
    store = AnalystStore(inst.db_path, clock)
    try:
        with pytest.raises(AnalystsError) as exc:
            earnings_picks.run_earnings_filter(
                inst, store, clock,
                get=make_feeder([], {}),
            )
        msg = str(exc.value)
        assert "unset earnings filter settings" in msg
        for name in earnings_picks.SETTING_NAMES:
            assert name in msg

        # Leaving even a single setting unset still refuses
        for missing in earnings_picks.SETTING_NAMES:
            s2 = AnalystStore(
                get_instance("paper", inst.home / missing).db_path, clock,
            )
            try:
                configure_settings(s2, **{missing: None})
                with pytest.raises(AnalystsError, match=missing):
                    earnings_picks.run_earnings_filter(
                        inst, s2, clock, get=make_feeder([], {}),
                    )
            finally:
                s2.close()

        # min_sessions > max_sessions is refused
        configure_settings(
            store, earnings_min_sessions=10, earnings_max_sessions=5,
        )
        with pytest.raises(AnalystsError, match="cannot exceed"):
            earnings_picks.run_earnings_filter(
                inst, store, clock, get=make_feeder([], {}),
            )
    finally:
        store.close()


def test_stage1_calendar_sessions_holidays_and_market_cap_filtering(
    inst,
):
    # NY clock on 2026-11-23 (Monday of Thanksgiving week; Thu 2026-11-26 is
    # a US market holiday).
    ny_clock = FakeClock(datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc))
    store = AnalystStore(inst.db_path, ny_clock)
    try:
        configure_settings(
            store,
            earnings_min_sessions=3,
            earnings_max_sessions=5,
            earnings_min_market_cap_usd=2_000_000_000,
            earnings_picks_per_day=4,
        )
        # From Mon 2026-11-23:
        # Tue 11-24 = 1 session
        # Wed 11-25 = 2 sessions (too soon, < 3)
        # Thu 11-26 = Thanksgiving holiday (still 2 sessions)
        # Fri 11-27 = 3 sessions (in window!)
        # Mon 11-30 = 4 sessions (in window!)
        # Tue 12-01 = 5 sessions (in window!)
        # Wed 12-02 = 6 sessions (too far, > 5)
        items = [
            cal_row("SOON", "2026-11-25", mcap=10e9),
            cal_row("GOODA", "2026-11-27", mcap=5e9),
            cal_row("SMALL", "2026-11-30", mcap=500e6),
            cal_row("NOMCAP", "2026-11-30", mcap=None),
            cal_row("GOODB", "2026-12-01", mcap=3e9),
            cal_row("LATE", "2026-12-02", mcap=10e9),
        ]
        survivors, warnings, unknown, _ = earnings_picks._stage1_filter(
            items, "2026-11-23", 3, 5, 2_000_000_000,
        )
        assert warnings == ["market_cap_unknown_excluded:1"] and unknown == 1
        assert [c["symbol"] for c in survivors] == ["GOODA", "GOODB"]
        assert survivors[0]["sessions_to_report"] == 3
        assert survivors[1]["sessions_to_report"] == 5

        # When NO candidate has market_cap (e.g. Alpha Vantage only), emit
        # "market_cap_unavailable" warning and keep the session survivors.
        no_mcap_items = [
            cal_row("AVA", "2026-11-27", mcap=None, provider="alphavantage"),
            cal_row("AVB", "2026-11-30", mcap=None, provider="alphavantage"),
        ]
        surv2, warn2, *_ = earnings_picks._stage1_filter(
            no_mcap_items, "2026-11-23", 3, 5, 2_000_000_000,
        )
        assert warn2 == ["market_cap_unavailable"]
        assert [c["symbol"] for c in surv2] == ["AVA", "AVB"]
    finally:
        store.close()


def test_stage2_auto_lookup_and_liquidity_floors(inst, clock):
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(
            store,
            earnings_picks_per_day=4,
            earnings_min_sessions=3,
            earnings_max_sessions=10,
            earnings_min_market_cap_usd=1_000_000_000,
            earnings_stage2_max_lookups=2,
            max_ticker_lookups_per_day=2,
        )
        rep_date = thesis.add_weekdays(AS_OF, 5).isoformat()
        items = [
            cal_row("FRESH", rep_date, mcap=10e9),
            cal_row("MISS", rep_date, mcap=10e9),
            cal_row("STALE", rep_date, mcap=10e9),
            cal_row("EXTRA", rep_date, mcap=10e9),
            cal_row("PENNY", rep_date, mcap=10e9),
            cal_row("ILLIQ", rep_date, mcap=10e9),
            cal_row("SHORT", rep_date, mcap=10e9),
        ]
        spy_bars = make_bars(70, start_price=500.0, step=0.5)
        stale_date = "2026-11-06"
        bars_by_sym = {
            "SPY": spy_bars,
            "FRESH": make_bars(70, start_price=80.0, step=0.5),
            "MISS": [],
            "STALE": make_bars(
                70, start_price=60.0, step=0.4, end_date=stale_date,
            ),
            "EXTRA": [],
            "PENNY": make_bars(
                70, start_price=2.0, step=0.01, volume=20_000_000,
            ),
            "ILLIQ": make_bars(
                70, start_price=50.0, step=0.2, volume=10_000,
            ),
            "SHORT": make_bars(30, start_price=50.0, step=0.5),
        }
        cmds = []

        def runner(argv):
            cmds.append(argv)
            if argv == ["/stub/findaemon", "stop", "data"]:
                return 0, "stopped", ""
            if argv == ["/stub/findaemon", "start", "data"]:
                return 0, "started", ""
            if argv[0] == "/stub/datafeeder":
                sym = argv[-2]
                bars_by_sym[sym] = make_bars(
                    70, start_price=100.0, step=0.6,
                )
                payload = {"symbol": sym, "bars_count": 70, "bars_new": 70,
                           "errors": [], "refusals": []}
                return 0, json.dumps(payload), ""
            raise AssertionError(argv)

        res = earnings_picks.run_earnings_filter(
            inst, store, clock,
            as_of=AS_OF,
            get=make_feeder(items, bars_by_sym),
            runner=runner,
            paths=FAKE_PATHS,
        )
        # EXTRA, MISS, SHORT, STALE needed lookup (4 total), bounded to 2:
        # sorted candidate order is EXTRA, FRESH, ILLIQ, MISS, PENNY, SHORT,
        # STALE -> need_lookup is ["EXTRA", "MISS", "SHORT", "STALE"], so
        # batch of 2 looks up ["EXTRA", "MISS"].
        assert res["stage2_missing_or_stale"] == 4
        assert res["stage2_lookups_run"] == 2
        assert res["stage2_looked_up_symbols"] == ["EXTRA", "MISS"]
        # PENNY (< $5), ILLIQ (< $20M ADV20), SHORT (< 50 bars) are dropped;
        # STALE was not looked up because budget=2: its bars end before the
        # benchmark's, so it is not scored; EXTRA, FRESH, MISS survive.
        assert res["stage2_liquidity_survivors"] == 3
        assert res["not_scored"]["stale_bars"] == ["STALE"]
        assert cmds[0] == ["/stub/findaemon", "stop", "data"]
        assert cmds[-1] == ["/stub/findaemon", "start", "data"]
        assert len([c for c in cmds if c[0] == "/stub/datafeeder"]) == 2
    finally:
        store.close()


def test_stage2_lookup_skipped_on_no_lookup_or_wake_or_stop_failure(
    inst, clock,
):
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store, earnings_picks_per_day=2)
        rep_date = thesis.add_weekdays(AS_OF, 5).isoformat()
        items = [cal_row("MISS", rep_date, mcap=10e9)]
        bars_by_sym = {"SPY": make_bars(70, start_price=500.0, step=0.5)}

        # 1) --no-lookup skips runner completely
        calls = []
        res1 = earnings_picks.run_earnings_filter(
            inst, store, clock, as_of=AS_OF, no_lookup=True,
            get=make_feeder(items, bars_by_sym),
            runner=lambda a: calls.append(a) or (0, "", ""),
            paths=FAKE_PATHS,
        )
        assert calls == [] and res1["stage2_lookups_run"] == 0

        # 2) stop data failure skips datafeeder lookup and still restarts data
        def stop_fail_runner(argv):
            calls.append(argv)
            if argv == ["/stub/findaemon", "stop", "data"]:
                return 1, "", "cannot stop"
            if argv == ["/stub/findaemon", "start", "data"]:
                return 0, "started", ""
            raise AssertionError(f"should not call datafeeder: {argv}")

        res2 = earnings_picks.run_earnings_filter(
            inst, store, clock, as_of=AS_OF,
            get=make_feeder(items, bars_by_sym),
            runner=stop_fail_runner,
            paths=FAKE_PATHS,
        )
        assert res2["stage2_lookups_run"] == 0
        assert any("stage2_stop_failed" in w for w in res2["warnings"])
        assert calls == [
            ["/stub/findaemon", "stop", "data"],
            ["/stub/findaemon", "start", "data"],
        ]

        # 3) wake_in_progress skips stage 2 lookup without stopping DataFeeder
        calls.clear()
        store.audit("launch", "rule", profile="analyst", template="user_idea")
        res3 = earnings_picks.run_earnings_filter(
            inst, store, clock, as_of=AS_OF,
            get=make_feeder(items, bars_by_sym),
            runner=lambda a: calls.append(a) or (0, "", ""),
            paths=FAKE_PATHS,
        )
        assert calls == []
        assert "stage2_lookup_skipped:wake_in_progress" in res3["warnings"]
    finally:
        store.close()


def test_stage3_dual_scoring_8_picks_and_store_roundtrip(inst, clock):
    store = AnalystStore(inst.db_path, clock)
    try:
        configure_settings(store, earnings_picks_per_day=8)
        rep_date = thesis.add_weekdays(AS_OF, 6).isoformat()
        spy_bars = make_bars(90, start_price=500.0, step=0.2)

        # Build 6 strong uptrend symbols and 6 beaten-down symbols
        up_syms = [f"UP{i}" for i in range(1, 7)]
        dn_syms = [f"DN{i}" for i in range(1, 7)]
        items = [
            cal_row(s, rep_date, mcap=(10 + i) * 1e9, n_est=10 + i)
            for i, s in enumerate(up_syms + dn_syms, 1)
        ]
        bars_by_sym = {"SPY": spy_bars}
        for i, s in enumerate(up_syms, 1):
            bars_by_sym[s] = make_bars(
                90, start_price=40.0, step=0.8 + i * 0.1, volume=1_500_000,
            )
        for i, s in enumerate(dn_syms, 1):
            # Drops from high then stabilizes over the last 20 sessions
            full_dates = [b["ts"] for b in spy_bars]
            bars = []
            for j, d_str in enumerate(full_dates):
                if j < 70:
                    c = round(max(10.0, 180.0 - j * (1.2 + i * 0.08)), 4)
                else:
                    c = bars[-1]["close"]
                bars.append({
                    "ts": d_str,
                    "date": d_str,
                    "open": round(c - 0.1, 4),
                    "high": round(c + 0.5, 4),
                    "low": round(c - 0.5, 4),
                    "close": c,
                    "volume": 1_500_000,
                })
            bars_by_sym[s] = bars

        res = earnings_picks.run_earnings_filter(
            inst, store, clock, as_of=AS_OF, no_lookup=True,
            get=make_feeder(items, bars_by_sym),
        )
        assert res["picks_per_day"] == 8
        assert res["places_a"] == 4 and res["places_b"] == 4
        picks = res["picks"]
        assert len(picks) == 8
        styles = [p["style"] for p in picks]
        assert styles == (
            [earnings_picks.STYLE_A] * 4 + [earnings_picks.STYLE_B] * 4
        )
        picked_syms = [p["symbol"] for p in picks]
        assert len(set(picked_syms)) == 8  # 8 distinct symbols
        assert all(s.startswith("UP") for s in picked_syms[:4])
        assert all(s.startswith("DN") for s in picked_syms[4:])
        for p in picks:
            assert 0.0 <= p["score_a"] <= 100.0
            assert 0.0 <= p["score_b"] <= 100.0
            if p["style"] == earnings_picks.STYLE_A:
                assert p["winning_score"] == p["score_a"]
            else:
                assert p["winning_score"] == p["score_b"]
            assert p["review_command"] == (
                f"analysts idea submit --pick {p['symbol']}")

        stored = store.latest_earnings_picks()
        assert [p["symbol"] for p in stored] == picked_syms
    finally:
        store.close()


def test_cli_radar_earnings_and_operator_ideas_json(tmp_path, clock,
                                                    monkeypatch):
    r = Run(tmp_path, clock)
    for k, v in (
        ("earnings_picks_per_day", "8"),
        ("earnings_min_sessions", "3"),
        ("earnings_max_sessions", "15"),
        ("earnings_min_market_cap_usd", "1000000000"),
        ("earnings_stage2_max_lookups", "5"),
        ("earnings_min_price_usd", "5"),
        ("earnings_min_dollar_volume_usd", "20000000"),
        ("earnings_max_jump_atr", "2"),
    ):
        assert r("settings", "set", k, v)[0] == 0

    rep_date = thesis.add_weekdays(AS_OF, 5).isoformat()
    spy_bars = make_bars(80, start_price=500.0, step=0.2)
    items = []
    bars_by_sym = {"SPY": spy_bars}
    for i in range(1, 10):
        sym = f"SYM{i}"
        items.append(cal_row(sym, rep_date, mcap=5e9 * i, n_est=8 + i))
        step = 0.7 * i if i <= 5 else -0.1 * i
        start_p = 40.0 if i <= 5 else 250.0
        bars_by_sym[sym] = make_bars(
            80, start_price=start_p, step=step, volume=1_200_000,
        )

    fake_get = make_feeder(items, bars_by_sym)
    monkeypatch.setattr(
        study, "Feeder",
        lambda url, tok: type("F", (), {"get": staticmethod(fake_get)})(),
    )
    monkeypatch.setattr(study, "read_token", lambda path: "tok")

    code, out, err = r(
        "radar", "earnings", "--as-of", AS_OF, "--no-lookup",
    )
    assert code == 0 and err == ""
    report = json.loads(out)
    assert len(report["picks"]) == 8

    # Check `analysts operator ideas --json` and plain text
    c_id, out_id, err_id = r("operator", "ideas", "--json")
    assert c_id == 0 and err_id == ""
    ideas_payload = json.loads(out_id)
    assert ideas_payload["counts"]["earnings_picks"] == 8
    epicks = ideas_payload["earnings_picks"]
    assert len(epicks) == 8
    required_keys = {
        "as_of", "rank", "symbol", "style", "winning_score",
        "score_a", "score_b", "report_date", "sessions_to_report",
        "market_cap", "num_estimates", "price", "dollar_volume_20d",
        "reasons", "metrics", "review_command",
    }
    for p in epicks:
        assert required_keys <= set(p)
        assert p["review_command"] == (
            f"analysts idea submit --pick {p['symbol']}")

    c_txt, out_txt, _ = r("operator", "ideas")
    assert c_txt == 0 and "CANDIDATOS PRE-REPORTE" in out_txt
