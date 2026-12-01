"""Two flaws of the earnings filter: (i) DataFeeder's limit of requests per minute (HTTP 429) is waited out within a bound and is never
reported as "no bars"; (ii) a price fetch that cannot succeed (the symbol is on a list or the watchlist, or its bars come from another
provider: `datafeeder lookup` then writes no bars) is not made and uses none of the person's per-run cap."""
import pytest

from analysts import earnings_picks, earnings_refresh, thesis
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_earnings_picks import (AS_OF, FAKE_PATHS, cal_row, clock,
                                 configure_settings, inst, make_bars,
                                 make_feeder)
from test_earnings_refresh import Feeders, add_token, spy, work

pytestmark = pytest.mark.unit

__all__ = ["clock", "inst"]

OLD = "2026-11-06"


@pytest.fixture
def store(inst, clock):
    s = AnalystStore(inst.db_path, clock)
    yield s
    s.close()


def report_in(sessions=6):
    return thesis.add_weekdays(AS_OF, sessions).isoformat()


class Limited:
    """DataFeeder with its sliding minute: `per_minute` requests, then 429; a refused request counts too. Time is the fake `sleep`'s."""

    def __init__(self, base, per_minute):
        self.base, self.per_minute, self.now, self.hits, self.refused = base, per_minute, 0, [], 0
        self.slept = []

    def get(self, path, query=None):
        self.hits = [t for t in self.hits if t > self.now - 60]
        self.hits.append(self.now)
        if len(self.hits) > self.per_minute:
            self.refused += 1
            return 429, {"code": "rate_limited"}
        return self.base(path, query)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def always_429(base, symbols, after=0):
    """429 for these symbols' bars, from the request number `after` of each on."""
    seen = {}

    def get(path, query=None):
        sym = path.rsplit("/", 1)[1]
        if path.startswith("/v1/bars/") and sym in symbols:
            seen[sym] = seen.get(sym, 0) + 1
            if seen[sym] > after:
                return 429, {"code": "rate_limited"}
        return base(path, query)
    return get


def lookups(bars, calls):
    def runner(argv):
        calls.append(argv)
        if argv[0] != "/stub/datafeeder":
            return 0, "", ""
        sym = argv[-2]
        bars[sym] = make_bars(70)
        return 0, '{"symbol": "%s", "bars_count": 70, "errors": [], "refusals": []}' % sym, ""
    return runner


def fetched(calls):
    return [c[-2] for c in calls if c[0] == "/stub/datafeeder"]


def stops(calls):
    return [c[1:] for c in calls if c[0] == "/stub/findaemon"]


def filter_run(inst, store, clock, get, **kw):
    kw.setdefault("paths", FAKE_PATHS)
    kw.setdefault("sleep", lambda s: pytest.fail("the run waited"))
    return earnings_picks.run_earnings_filter(inst, store, clock, as_of=AS_OF, get=get, **kw)


# ---- the rate limit ------------------------------------------------------------------------------------------------------
def test_more_survivors_than_the_limit_are_all_read_after_waiting(inst, store, clock):
    configure_settings(store)
    syms = [f"S{i:03d}" for i in range(300)]
    bars = {"SPY": spy(), **{s: make_bars(70) for s in syms}}
    limited = Limited(make_feeder([cal_row(s, report_in()) for s in syms], bars), 120)
    res = filter_run(inst, store, clock, limited.get, no_lookup=True, sleep=limited.sleep)
    assert limited.refused and res["stage2_liquidity_survivors"] == 300 and res["not_scored"] == {}
    assert res["stage2_rate_limit_wait_s"] == sum(limited.slept) > 60
    assert sum(limited.slept) <= earnings_picks.RATE_LIMIT_MAX_S


def test_a_symbol_that_stays_rate_limited_is_said_so_and_never_fetched(inst, store, clock):
    configure_settings(store)
    items = [cal_row(s, report_in()) for s in ("GOOD", "BUSY", "NONE")]
    bars = {"SPY": spy(), "GOOD": make_bars(70), "BUSY": make_bars(70)}
    slept, calls = [], []

    def runner(argv):
        calls.append(argv)
        return (0, '{"bars_count": 0, "errors": ["no data"]}', "") if argv[0] == "/stub/datafeeder" else (0, "", "")

    res = filter_run(inst, store, clock, always_429(make_feeder(items, bars), {"BUSY"}),
                     runner=runner, sleep=slept.append)
    assert res["not_scored"] == {"rate_limited": ["BUSY"], "no_bars": ["NONE"]}
    assert "rate_limited_symbols:1" in res["warnings"]
    assert fetched(calls) == ["NONE"] and res["stage2_missing_or_stale"] == 1
    assert res["stage2_rate_limit_wait_s"] == earnings_picks.RATE_LIMIT_MAX_S
    assert store.latest_earnings_run()["summary"]["not_scored"]["rate_limited"] == ["BUSY"]


def test_the_waiting_is_bounded_for_the_whole_run(inst, store, clock):
    configure_settings(store)
    syms = [f"S{i}" for i in range(20)]
    bars = {"SPY": spy(), **{s: make_bars(70) for s in syms}}
    slept = []
    res = filter_run(inst, store, clock, always_429(make_feeder([cal_row(s, report_in()) for s in syms], bars), set(syms)),
                     no_lookup=True, sleep=slept.append)
    assert sum(slept) == earnings_picks.RATE_LIMIT_MAX_S
    assert res["not_scored"] == {"rate_limited": sorted(syms)} and res["picks"] == []


def test_a_rate_limited_benchmark_ends_the_run_with_the_reason(inst, store, clock):
    configure_settings(store)
    get = always_429(make_feeder([cal_row("AAA", report_in())], {"SPY": spy()}), {"SPY"})
    with pytest.raises(AnalystsError, match="rate limit"):
        filter_run(inst, store, clock, get, sleep=lambda s: None)
    assert store.latest_earnings_run() is None


def test_a_reread_after_the_lookup_that_stays_limited_is_not_no_bars(inst, store, clock):
    configure_settings(store)
    items = [cal_row("MISS", report_in())]
    bars, calls = {"SPY": spy()}, []
    res = filter_run(inst, store, clock, always_429(make_feeder(items, bars), {"MISS"}, after=1),
                     runner=lookups(bars, calls), sleep=lambda s: None)
    assert fetched(calls) == ["MISS"] and res["not_scored"] == {"rate_limited": ["MISS"]}


def test_a_refresh_waits_out_the_limit_under_its_lock(inst, clock, store):
    configure_settings(store)
    add_token(inst)
    syms = [f"S{i:02d}" for i in range(15)]
    fake = Feeders(inst, {"SPY": spy(), **{s: make_bars(70) for s in syms}})
    limited = Limited(make_feeder([cal_row(s, "2026-11-18") for s in syms], fake.bars), 10)
    code, rows = work(inst, clock, fake, get=limited.get, sleep=limited.sleep)
    assert code == 0 and rows["finish"]["status"] == "done", rows
    assert rows["finish"]["detail"]["scored"] == 15 and limited.refused and limited.slept


# ---- price fetches that cannot succeed -----------------------------------------------------------------------------------
def listed(base, lists, sources=None):
    """DataFeeder's `/v1/lists`, `/v1/lists/{name}` and the point-in-time bars, which name each bar's provider."""
    def get(path, query=None):
        if path == "/v1/lists":
            return 200, {"lists": [{"name": n, "members": len(m)} for n, m in lists.items()]}
        if path.startswith("/v1/lists/"):
            return 200, {"symbols": list(lists[path.rsplit("/", 1)[1]])}
        status, body = base(path, query)
        if query and "asof" in query and status == 200:
            source = (sources or {}).get(path.rsplit("/", 1)[1], "eodhd")
            body = {**body, "bars": [{**b, "source": source} for b in body["bars"]]}
        return status, body
    return get


def test_listed_symbols_use_none_of_the_cap(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=2)
    syms = ["LISTA", "LISTB", "MISSA", "MISSB", "MISSC"]
    items = [cal_row(s, report_in(), mcap=9e9 - i * 1e9) for i, s in enumerate(syms)]
    bars, calls = {"SPY": spy()}, []
    get = listed(make_feeder(items, bars), {"semis": ["LISTA"], "default": ["LISTB"]})
    res = filter_run(inst, store, clock, get, runner=lookups(bars, calls), sleep=lambda s: None)
    assert fetched(calls) == ["MISSA", "MISSB"]
    assert "collection_left_behind:LISTA,LISTB" in res["warnings"]      # waited for, then named
    assert res["stage2_lookups_run"] == 2 and res["stage2_looked_up_symbols"] == ["MISSA", "MISSB"]
    assert res["stage2_not_fetchable"] == {"maintained": ["LISTA", "LISTB"]}
    assert res["stage2_missing_or_stale"] == 5
    assert res["not_scored"] == {"no_bars": ["LISTA", "LISTB", "MISSC"]}


def test_bars_of_another_provider_are_not_fetched(inst, store, clock):
    configure_settings(store, earnings_stage2_max_lookups=1)
    items = [cal_row("CBOE", report_in(), mcap=9e9), cal_row("OURS", report_in(), mcap=8e9)]
    bars = {"SPY": spy(), "CBOE": make_bars(70, end_date=OLD), "OURS": make_bars(70, end_date=OLD)}
    calls = []
    get = listed(make_feeder(items, bars), {}, sources={"CBOE": "cboe"})
    res = filter_run(inst, store, clock, get, runner=lookups(bars, calls))
    assert fetched(calls) == ["OURS"] and res["stage2_not_fetchable"] == {"other_provider": ["CBOE"]}
    assert res["not_scored"] == {"stale_bars": ["CBOE"]}


def test_only_listed_symbols_behind_still_start_the_collection_and_wait(inst, store, clock):
    configure_settings(store)
    items = [cal_row("LIST", report_in())]
    bars = {"SPY": spy(OLD), "LIST": make_bars(70, end_date="2026-11-04")}
    calls, slept = [], []

    def sleep(seconds):
        slept.append(seconds)
        bars.update({"SPY": spy(), "LIST": make_bars(70)})

    get = listed(make_feeder(items, bars), {"semis": ["LIST"]})
    res = filter_run(inst, store, clock, get, runner=lookups(bars, calls), sleep=sleep)
    assert fetched(calls) == [] and stops(calls) == [["stop", "data"], ["start", "data"]]
    assert slept == [earnings_picks.BENCHMARK_POLL_S]
    assert res["stage2_lookups_run"] == 0 and res["stage2_benchmark_wait_s"] == sum(slept)
    assert res["data_date"] == AS_OF and [p["symbol"] for p in res["picks"]] == ["LIST"]


def test_a_refresh_does_not_restart_again_for_listed_symbols_but_waits(inst, clock, store):
    configure_settings(store)
    add_token(inst)
    fake = Feeders(inst, {"SPY": spy(OLD), "AAA": make_bars(70, end_date="2026-11-04")})
    seen = []

    def sleep(_s):
        seen.append(1)
        fake.bars.update({"SPY": spy(), "AAA": make_bars(70)})

    get = listed(make_feeder([cal_row("AAA", "2026-11-18")], fake.bars), {"semis": ["AAA"]})
    code, rows = work(inst, clock, fake, get=get, sleep=sleep)
    assert code == 0 and fake.kinds == ["stop", "alphavantage", "nasdaq", "start"]
    assert seen and rows["finish"]["detail"]["data_date"] == AS_OF and rows["finish"]["detail"]["picks"] == 1


def test_a_listed_symbol_with_a_lookup_running_elsewhere_is_left_alone(inst, store, clock):
    from analysts import feeders
    configure_settings(store)
    items = [cal_row("LIST", report_in())]
    get = listed(make_feeder(items, {"SPY": spy(OLD)}), {"semis": ["LIST"]})
    with feeders.lock(inst.db_path):
        res = filter_run(inst, store, clock, get, runner=lambda a: pytest.fail(f"ran {a}"))
    assert "stage2_lookup_skipped:lookup_in_progress" in res["warnings"]
    assert res["stage2_benchmark_wait_s"] is None


@pytest.mark.parametrize("status", [404, 500])
def test_unreadable_lists_are_said_and_every_symbol_is_tried(inst, store, clock, status):
    configure_settings(store)
    items = [cal_row("MISS", report_in())]
    bars, calls = {"SPY": spy()}, []
    base = make_feeder(items, bars)

    def get(path, query=None):
        return (status, {}) if path.startswith("/v1/lists") else base(path, query)

    res = filter_run(inst, store, clock, get, runner=lookups(bars, calls), sleep=lambda s: None)
    assert fetched(calls) == ["MISS"] and "datafeeder_lists_unreadable" in res["warnings"]


def test_nothing_to_fetch_reads_no_lists(inst, store, clock):
    configure_settings(store)
    base = make_feeder([cal_row("AAA", report_in())], {"SPY": spy(), "AAA": make_bars(70)})

    def get(path, query=None):
        assert not path.startswith("/v1/lists")
        return base(path, query)

    assert filter_run(inst, store, clock, get)["stage2_not_fetchable"] == {}


def test_the_assumed_lookup_provider_matches_the_command_sent(inst):
    assert earnings_picks.LOOKUP_PROVIDER == "eodhd"
    assert earnings_refresh  # the refresh uses the same filter
