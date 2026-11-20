"""`analysts study event-return`: a read-only, parameterised event study over DataFeeder daily bars. Numbers only, no verdict word.
Hand-computed expectations on synthetic closes; look-ahead, overlap, benchmark join, validation, wake-profile gate and a fake local DataFeeder."""
import ast
import inspect
import io
import json
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from analysts import cli, study
from analysts.config import get_instance
from analysts.errors import AnalystsError

pytestmark = pytest.mark.unit
TOKEN = "fake-token-for-tests"


def dates(n, start=date(2026, 1, 5)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def bars(closes, start=date(2026, 1, 5)):
    return list(zip(dates(len(closes), start), closes))


def compute(sym, cond, thr, n, h, bench=None, gap=None, on="symbol"):
    return study.compute(bars(sym), bars(bench if bench is not None else [100.0] * len(sym)), condition=cond, threshold=thr, lookback=n, horizon=h, gap=gap,
                         condition_on=on)


def cell(res, overlap, kind, which="conditional"):
    return res["results"]["overlapping" if overlap else "non_overlapping"][kind][which]


# ---- the five conditions, hand computed --------------------------------------------------------------------------------
NH = [10, 12, 11, 12, 10, 11, 13, 12]          # near_high N=3 X=0.1 H=1


def fwd(c, t, h=1):
    return c[t + h] / c[t] - 1


def test_near_high_events_returns_and_dropped_forward():
    r = compute(NH, "near_high", 0.1, 3, 1)
    # events: t2 (11>=10.8), t3, t5, t6, t7; t4 is 10<10.8; t7 has no forward bar
    assert r["events_all"] == 4 and r["events_dropped_no_forward"] == 1 and r["eligible_days"] == 5
    rets = [fwd(NH, t) for t in (2, 3, 5, 6)]
    c = cell(r, True, "raw")
    assert c["n"] == 4 and c["mean"] == pytest.approx(sum(rets) / 4) and c["hit_rate"] == 0.5
    assert c["median"] == pytest.approx((rets[3] + rets[0]) / 2)      # sorted: t3, t6, t2, t5
    u = cell(r, True, "raw", "unconditional")
    allr = [fwd(NH, t) for t in range(2, 7)]
    assert u["n"] == 5 and u["mean"] == pytest.approx(sum(allr) / 5) and u["hit_rate"] == pytest.approx(3 / 5)
    d = cell(r, True, "raw", "difference")
    assert d["mean"] == pytest.approx(c["mean"] - u["mean"]) and d["hit_rate"] == pytest.approx(0.5 - 0.6)


def test_near_low_mirror():
    c = [10, 8, 9, 8, 10, 12, 9, 10]
    r = compute(c, "near_low", 0.1, 3, 1)
    assert r["events_all"] == 2
    got = cell(r, True, "raw")
    assert got["n"] == 2 and got["mean"] == pytest.approx((fwd(c, 3) + fwd(c, 6)) / 2) and got["hit_rate"] == 1.0


def test_breakout_high_is_strictly_above_prior_closes_excluding_today():
    c = [10, 11, 12, 11, 13, 12, 14]
    r = compute(c, "breakout_high", 0, 2, 1)
    assert r["events_all"] == 2 and r["events_dropped_no_forward"] == 1
    assert cell(r, True, "raw")["mean"] == pytest.approx((fwd(c, 2) + fwd(c, 4)) / 2)
    flat = study.event_flags([5, 5, 5, 5], "breakout_high", 0, 2)
    assert not any(flat)                                              # equal to the prior high is not a breakout


def test_return_above_and_return_below():
    c = [10, 10, 11, 12, 10, 9, 11]
    up = compute(c, "return_above", 0.15, 2, 1)
    assert up["events_all"] == 1 and cell(up, True, "raw")["mean"] == pytest.approx(fwd(c, 3))
    dn = compute(c, "return_below", -0.15, 2, 1)
    assert dn["events_all"] == 1 and cell(dn, True, "raw")["mean"] == pytest.approx(fwd(c, 5))


# ---- look-ahead --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cond,thr,n", [("near_high", 0.1, 3), ("near_low", 0.1, 3), ("breakout_high", 0, 3), ("return_above", 0.05, 3), ("return_below", -0.05, 3)])
def test_an_event_at_t_does_not_depend_on_bars_after_t(cond, thr, n):
    base = [10, 12, 11, 12, 10, 11, 13, 12, 9, 15, 8, 14]
    ref = study.event_flags(base, cond, thr, n)
    for t in range(len(base)):
        changed = base[:t + 1] + [x * 3 + 1 for x in base[t + 1:]]
        assert study.event_flags(changed, cond, thr, n)[:t + 1] == ref[:t + 1], (cond, t)


# ---- overlap, benchmark ------------------------------------------------------------------------------------------------
def test_greedy_non_overlap_keeps_events_at_least_gap_sessions_apart():
    assert study.greedy([2, 3, 5, 6], 2) == [2, 5]
    assert study.greedy([2, 3, 5, 6], 1) == [2, 3, 5, 6]
    assert study.greedy([2, 3, 4, 8], 3) == [2, 8]
    r = compute(NH, "near_high", 0.1, 3, 1, gap=2)
    assert r["events_all"] == 4 and r["events_nonoverlap"] == 2
    assert cell(r, False, "raw")["mean"] == pytest.approx((fwd(NH, 2) + fwd(NH, 5)) / 2)
    assert r["parameters"]["non_overlap_gap"] == 2


def test_gap_defaults_to_the_horizon_when_not_given():
    r = compute(NH, "near_high", 0.1, 3, 2)
    assert r["parameters"]["non_overlap_gap"] == 2


def test_excess_returns_against_the_benchmark_over_the_same_dates():
    b = [100, 100, 100, 110, 110, 110, 110, 110]
    r = compute(NH, "near_high", 0.1, 3, 1, bench=b)
    bf = lambda t: b[t + 1] / b[t] - 1
    ex = [fwd(NH, t) - bf(t) for t in (2, 3, 5, 6)]
    c = cell(r, True, "excess")
    assert c["n"] == 4 and c["mean"] == pytest.approx(sum(ex) / 4)
    assert cell(r, True, "excess", "unconditional")["n"] == 5


def test_benchmark_dates_are_inner_joined_and_the_drops_reported():
    sym = bars(NH)
    bench = [(d, 100.0) for d, _ in sym if d != sym[4][0]] + [("2030-01-01", 100.0)]
    r = study.compute(sym, bench, condition="near_high", threshold=0.1, lookback=3, horizon=1, gap=None, condition_on="symbol")
    assert r["bars_used"]["joined"]["count"] == 7
    assert r["bars_used"]["dropped_symbol_only"] == 1 and r["bars_used"]["dropped_benchmark_only"] == 1


def test_too_few_bars_is_an_error():
    with pytest.raises(AnalystsError, match="too few"):
        compute([10, 11, 12], "near_high", 0.1, 3, 5)


def test_output_has_the_documented_shape_and_no_verdict_word():
    r = compute(NH, "near_high", 0.1, 3, 1)
    assert set(r) >= {"parameters", "bars_used", "eligible_days", "events_all", "events_nonoverlap", "events_dropped_no_forward", "results", "sample_events", "caveats", "look_ahead_safe"}
    assert r["look_ahead_safe"] is True
    assert set(r["results"]) == {"overlapping", "non_overlapping"}
    for ov in r["results"].values():
        for kind in ("raw", "excess"):
            assert set(ov[kind]) == {"conditional", "unconditional", "difference"}
            assert set(ov[kind]["conditional"]) == {"n", "mean", "median", "hit_rate", "stdev"}
    text = json.dumps(r).lower()
    for w in ("edge", "recommend", "buy", "sell", "signal works"):
        assert w not in text
    assert any("overlap" in c for c in r["caveats"]) and any("multiple" in c for c in r["caveats"]) and any("in-sample" in c for c in r["caveats"])
    assert len(r["sample_events"]) <= 20 and set(r["sample_events"][0]) == {"date", "return", "excess_return"}


def test_sample_events_are_capped_at_twenty():
    closes = [100 + i for i in range(200)]                       # rising: every day is near its high
    r = compute(closes, "near_high", 0.5, 5, 1)
    assert r["events_all"] > 100 and len(r["sample_events"]) == 20


# ---- validation --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw", [
    {"symbol": "aapl;rm"}, {"symbol": ""}, {"symbol": "A" * 11}, {"benchmark": "$(x)"},
    {"horizon": 0}, {"horizon": 253}, {"lookback": 0}, {"lookback": 505}, {"threshold": 1.5}, {"threshold": 0.0}, {"threshold": float("nan")},
    {"condition_on": "both"}, {"condition_on": None}, {"condition_on": ""}, {"gap": 0}, {"start": "2026-1-1"}, {"end": "tomorrow"}, {"condition": "weird"},
])
def test_strict_input_validation(kw):
    base = dict(symbol="AAPL", condition="near_high", threshold=0.02, lookback=60, horizon=10, benchmark="SPY", condition_on="symbol", start=None, end=None, gap=None)
    with pytest.raises(AnalystsError):
        study.validate(**{**base, **kw})


def test_valid_inputs_pass_and_are_normalised():
    v = study.validate(symbol="aapl", condition="near_high", threshold=0.02, lookback=60, horizon=10, benchmark="spy", condition_on="symbol", start="2025-01-02", end=None, gap=None)
    assert v["symbol"] == "AAPL" and v["benchmark"] == "SPY" and v["gap"] == 10
    assert study.validate(symbol="_VIX", condition="return_below", threshold=-0.3, lookback=5, horizon=1, benchmark="SPY", condition_on="symbol", start=None, end=None, gap=3)["gap"] == 3


# ---- the fake DataFeeder, the CLI and the wake-profile gate -------------------------------------------------------------
class Feeder:
    """Serves /v1/bars/{sym} and /v1/adjustments from dicts; records requests (path only)."""

    def __init__(self, series, adjustments=None, quality="delayed"):
        self.series, self.adjustments, self.quality, self.seen, self.bad_auth = series, adjustments or {}, quality, [], 0
        self.errors = {}                         # symbol -> HTTP status to answer instead of bars
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                u = urlsplit(self.path)
                outer.seen.append(self.path)
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    outer.bad_auth += 1
                    return self._send(401, {"code": "unauthenticated"})
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path.startswith("/v1/bars/"):
                    sym = u.path.rsplit("/", 1)[1]
                    if sym in outer.errors:
                        return self._send(outer.errors[sym], {"code": "boom"})
                    rows = outer.series.get(sym)
                    if rows is None:
                        return self._send(404, {"code": "not_found"})
                    rows = [r for r in rows if r[0] >= q.get("start", "") and r[0] <= q.get("end", "~")]
                    rows = rows[-int(q["limit"]):] if "limit" in q else rows
                    return self._send(200, {"symbol": sym, "timeframe": "1d", "quality": outer.quality,
                                            "bars": [{"ts": d, "open": c, "high": c, "low": c, "close": c, "volume": 1.0} for d, c in rows]})
                if u.path == "/v1/adjustments":
                    return self._send(200, {"adjustments": outer.adjustments.get(q.get("symbol"), []), "quality": "n/a"})
                return self._send(404, {"code": "not_found"})

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def feeder(monkeypatch):
    closes = [10, 12, 11, 12, 10, 11, 13, 12, 12, 14, 13, 15]
    f = Feeder({"AAA": bars(closes), "BBB": bars([100 + i for i in range(len(closes))]), "SHORT": bars([1, 2, 3])},
               adjustments={"AAA": [{"symbol": "AAA", "anchor_ts": "2026-01-07", "ratio": 2.0, "detected_at": "x", "source": "s", "bars_rewritten": 2}]})
    monkeypatch.setenv("DATAFEEDER_PORT", str(f.port))
    yield f
    f.close()


@pytest.fixture
def home(tmp_path):
    inst = get_instance("paper", tmp_path / "home")
    (inst.secrets_dir).mkdir(parents=True)
    (inst.secrets_dir / "datafeeder.token").write_text(TOKEN + "\n")
    return inst


def run_cli(inst, *argv, clock=None):
    out, err = io.StringIO(), io.StringIO()
    args = cli.build_parser().parse_args(list(argv))
    code = cli.run(args, inst, clock, io.StringIO(""), out, err)
    return code, out.getvalue(), err.getvalue()


ARGS = ("study", "event-return", "--symbol", "AAA", "--condition", "near_high", "--threshold", "0.1", "--lookback", "3", "--horizon", "1", "--benchmark", "BBB", "--condition-on", "symbol")


def test_cli_end_to_end_with_a_fake_feeder(home, feeder):
    code, out, err = run_cli(home, *ARGS)
    assert code == 0 and err == "" and TOKEN not in out
    r = json.loads(out)
    assert r["parameters"]["symbol"] == "AAA" and r["parameters"]["benchmark"] == "BBB" and r["bars_used"]["symbol"]["count"] == 12
    assert r["events_all"] > 0 and r["look_ahead_safe"] is True
    assert any("adjust" in c and "AAA" in c for c in r["caveats"])           # the feeder's own adjustment record is passed through
    assert any("delayed" in c for c in r["caveats"])                        # quality as reported
    assert feeder.bad_auth == 0 and all(p.startswith("/v1/bars/") or p.startswith("/v1/adjustments") for p in feeder.seen)


def test_cli_passes_start_end_and_limit_and_asks_for_no_future(home, feeder):
    run_cli(home, *ARGS, "--start", "2026-01-06", "--end", "2026-01-20")
    bars_calls = [p for p in feeder.seen if p.startswith("/v1/bars/AAA")]
    assert bars_calls and "start=2026-01-06" in bars_calls[0] and "end=2026-01-20" in bars_calls[0] and "limit=5000" in bars_calls[0]


def test_cli_missing_symbol_is_a_json_error_and_exit_1(home, feeder):
    code, out, err = run_cli(home, *[("NOPE" if a == "AAA" else a) for a in ARGS])
    assert code == 1 and "error" in json.loads(out) and "NOPE" in json.loads(out)["error"]


def test_cli_too_few_bars_is_a_json_error(home, feeder):
    code, out, _ = run_cli(home, *[("SHORT" if a == "AAA" else a) for a in ARGS])
    assert code == 1 and "too few" in json.loads(out)["error"]


def test_cli_bad_input_is_a_json_error_and_makes_no_request(home, feeder):
    code, out, _ = run_cli(home, *[("1.5" if a == "0.1" else a) for a in ARGS])
    assert code == 1 and "error" in json.loads(out) and feeder.seen == []


def test_cli_unreadable_token_is_a_clear_error_without_the_path_content(home, feeder):
    (home.secrets_dir / "datafeeder.token").unlink()
    code, out, _ = run_cli(home, *ARGS)
    assert code == 1 and "token" in json.loads(out)["error"]


def test_cli_wrong_token_is_reported_without_echoing_it(home, feeder):
    (home.secrets_dir / "datafeeder.token").write_text("other-token\n")
    code, out, err = run_cli(home, *ARGS)
    assert code == 1 and "other-token" not in out + err and TOKEN not in out + err


def test_no_default_for_any_judgment_parameter():
    for opt in ("--symbol", "--condition", "--threshold", "--lookback", "--horizon", "--benchmark", "--condition-on"):
        argv = [a for a in ARGS]
        i = argv.index(opt)
        del argv[i:i + 2]
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(argv)


def test_the_condition_set_is_the_closed_enum():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([("list" if a == "near_high" else a) for a in ARGS])
    assert set(study.CONDITIONS) == {"near_high", "near_low", "breakout_high", "return_above", "return_below"}


def test_analyst_profile_may_study_and_counsel_may_not(home, feeder, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    assert run_cli(home, *ARGS)[0] == 0
    feeder.seen.clear()
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    code, out, err = run_cli(home, *ARGS)
    assert code == 1 and out == "" and "counsel" in err and feeder.seen == []
    assert cli.profile_allows("analyst", "study", "event-return") and not cli.profile_allows("counsel", "study", "event-return")
    assert not cli.profile_allows("analyst", "study", "other")


def test_study_module_is_read_only_no_shell_no_eval_no_writes():
    src = inspect.getsource(study)
    tree = ast.parse(src)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"eval", "exec", "system", "popen", "subprocess", "write_text", "write_bytes", "unlink", "remove", "rmtree", "socket", "urlopen"}
    imports = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imports |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imports & {"subprocess", "os", "shutil", "requests", "httpx", "socket"}
    assert "open(" not in src.replace("urlopen", "")


def test_non_loopback_feeder_url_is_refused(home, monkeypatch):
    monkeypatch.setattr(type(home), "service_url", lambda self, s: "http://example.com:8703")
    code, out, _ = run_cli(home, *ARGS)
    assert code == 1 and "loopback" in json.loads(out)["error"]


# ---- --condition-on benchmark, hand computed ---------------------------------------------------------------------------
# Eight sessions, lookback 1, return_below -0.03 ("the series fell at least 3 percent in one session"), horizon 1.
#   t:      0    1    2    3    4    5    6    7
BENCH = [100, 100, 96, 96, 96, 100, 100, 100]    # benchmark falls 4% only at t=2 (96/100-1); t=5 is a rise
SYMX = [50, 50, 50, 55, 55, 44, 44, 44]          # symbol falls 20% at t=5 only (44/55-1); the benchmark did not fall then
BTHR = dict(cond="return_below", thr=-0.03, n=1, h=1)


def test_condition_on_benchmark_uses_the_benchmark_flags_and_the_symbol_return():
    r = compute(SYMX, bench=BENCH, on="benchmark", **BTHR)
    assert r["events_all"] == 1 and r["eligible_days"] == 6          # eligible t=1..6; only t=2 is an event (benchmark -4%)
    assert r["sample_events"] == [{"date": dates(8)[2], "return": pytest.approx(55 / 50 - 1), "excess_return": pytest.approx((55 / 50 - 1) - (96 / 96 - 1))}]
    c = cell(r, True, "raw")
    assert c["n"] == 1 and c["mean"] == pytest.approx(0.1)
    assert cell(r, True, "excess")["mean"] == pytest.approx(0.1)      # benchmark 96->96 is flat over t=2..3
    assert r["parameters"]["condition_on"] == "benchmark"
    assert any(cv == "condition evaluated on the benchmark; the measured return is the symbol's" for cv in r["caveats"])


def test_condition_on_symbol_in_the_same_data_triggers_on_the_symbols_own_days_instead():
    r = compute(SYMX, bench=BENCH, on="symbol", **BTHR)
    assert r["events_all"] == 1 and r["sample_events"][0]["date"] == dates(8)[5]          # t=5 is symbol's -20% day
    assert r["sample_events"][0]["return"] == pytest.approx(44 / 44 - 1)                # t=5 -> t=6 flat
    assert r["sample_events"][0]["excess_return"] == pytest.approx(0 - 0)               # benchmark 100->100
    assert r["parameters"]["condition_on"] == "symbol"
    assert not any("condition evaluated on the benchmark" in cv for cv in r["caveats"])


def test_condition_on_benchmark_with_symbol_equal_to_benchmark_equals_condition_on_symbol():
    closes = [10, 9.5, 9, 9.6, 9, 8.5, 9.9, 9.1, 8.8, 9.4]
    a = study.compute(bars(closes), bars(closes), condition="return_below", threshold=-0.03, lookback=1, horizon=2, gap=None, condition_on="symbol")
    b = study.compute(bars(closes), bars(closes), condition="return_below", threshold=-0.03, lookback=1, horizon=2, gap=None, condition_on="benchmark")
    assert a["events_all"] > 0
    for k in ("results", "sample_events", "events_all", "events_nonoverlap", "eligible_days", "events_dropped_no_forward"):
        assert a[k] == b[k], k


def test_condition_on_benchmark_uses_the_joined_sessions():
    sym = bars(SYMX)
    bench = [(d, c) for (d, _), c in zip(sym, BENCH) if d != sym[4][0]]          # benchmark lacks session 4
    r = study.compute(sym, bench, condition="return_below", threshold=-0.03, lookback=1, horizon=1, gap=None, condition_on="benchmark")
    assert r["bars_used"]["joined"]["count"] == 7 and r["bars_used"]["dropped_symbol_only"] == 1
    # joined benchmark: 100,100,96,96,100,100,100: -4% at joined index 2 (t=2), forward return is the symbol's 50 -> 55
    assert r["events_all"] == 1 and r["sample_events"][0]["return"] == pytest.approx(0.1)


def test_benchmark_condition_at_t_does_not_depend_on_benchmark_bars_after_t():
    base_b = [100, 104, 99, 99, 103, 100, 94, 97, 90, 99]
    sym = [50.0 + i for i in range(10)]
    for cond, thr, n in [("near_high", 0.02, 3), ("near_low", 0.02, 3), ("breakout_high", 0, 3), ("return_above", 0.03, 2), ("return_below", -0.03, 2)]:
        ref = study.condition_flags(sym, base_b, cond, thr, n, "benchmark")
        assert ref == study.event_flags(base_b, cond, thr, n)
        for t in range(len(base_b)):
            changed = base_b[:t + 1] + [x * 3 + 1 for x in base_b[t + 1:]]
            assert study.condition_flags(sym, changed, cond, thr, n, "benchmark")[:t + 1] == ref[:t + 1], (cond, t)


def test_cli_condition_on_benchmark_end_to_end_and_choices_are_closed(home, feeder):
    argv = [("benchmark" if a == "symbol" and i == len(ARGS) - 1 else a) for i, a in enumerate(ARGS)]
    code, out, err = run_cli(home, *argv)
    r = json.loads(out)
    assert code == 0 and r["parameters"]["condition_on"] == "benchmark" and any("condition evaluated on the benchmark" in c for c in r["caveats"])
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([("both" if a == "symbol" and i == len(ARGS) - 1 else a) for i, a in enumerate(ARGS)])
