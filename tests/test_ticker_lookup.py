"""Unit tests for `analysts ticker lookup SYMBOL` (`analysts.ticker`)."""
from datetime import timedelta
import io
import json

import pytest

from analysts import cli, ticker, waker
from analysts.config import get_instance
from analysts.store import AnalystStore
from test_cli import Run

pytestmark = pytest.mark.unit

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


@pytest.fixture
def inst(tmp_path):
    return get_instance("paper", tmp_path / "home")


def set_cap(inst, clock, cap):
    s = AnalystStore(inst.db_path, clock)
    try:
        s.set_setting(ticker.CAP_SETTING, cap, actor="person")
    finally:
        s.close()


def run_ticker(inst, clock, symbol, runner):
    out, err = io.StringIO(), io.StringIO()
    args = cli.build_parser().parse_args(["ticker", "lookup", symbol])
    code = ticker.run(
        args, inst, clock, out, err, runner=runner, paths=FAKE_PATHS,
    )
    return code, json.loads(out.getvalue()), err.getvalue()


def df_ok_json(**kw):
    base = {
        "symbol": "AAPL",
        "bars_count": 100,
        "bars_new": 100,
        "first_bar": "2026-06-01",
        "last_bar": "2026-11-09",
        "quote": {"price": 225.5, "ts": "2026-11-09T20:45:00Z",
                  "source": "eodhd"},
        "errors": [],
        "refusals": [],
    }
    base.update(kw)
    return json.dumps(base)


def nf_ok_json(**kw):
    base = {"symbol": "AAPL", "fetched": 12, "new": 12, "duplicate": 0}
    base.update(kw)
    return json.dumps(base)


def test_unset_cap_blocks_without_running_external_commands(inst, clock):
    calls = []
    code, data, err = run_ticker(
        inst, clock, "AAPL", lambda argv: calls.append(argv) or (0, "", ""),
    )
    assert code == 1 and err == "" and calls == []
    assert data["status"] == "blocked"
    assert data["reason"] == "unset:max_ticker_lookups_per_day"
    assert data["person_command"] == (
        "analysts settings set max_ticker_lookups_per_day 15"
    )
    assert data["maintained"] is False


def test_cap_reached_blocks_without_running_external_commands(inst, clock):
    set_cap(inst, clock, 1)
    s = AnalystStore(inst.db_path, clock)
    try:
        s.record_ticker_lookup("MSFT", "ok")
    finally:
        s.close()
    calls = []
    code, data, _ = run_ticker(
        inst, clock, "AAPL", lambda argv: calls.append(argv) or (0, "", ""),
    )
    assert code == 1 and calls == []
    assert data["status"] == "blocked"
    assert data["reason"] == "max_ticker_lookups_per_day"
    assert data["lookups_today"] == 1
    assert data["max_ticker_lookups_per_day"] == 1
    assert data["person_command"] == (
        "analysts settings set max_ticker_lookups_per_day 6"
    )


def test_wake_in_progress_returns_busy_and_never_stops_df(inst, clock):
    set_cap(inst, clock, 15)
    s = AnalystStore(inst.db_path, clock)
    try:
        s.audit("launch", "rule", profile="analyst", template="idea_search")
    finally:
        s.close()
    calls = []
    code, data, _ = run_ticker(
        inst, clock, "AAPL", lambda argv: calls.append(argv) or (0, "", ""),
    )
    assert code == 1 and calls == []
    assert data["status"] == "busy"
    assert data["reason"] == "wake_in_progress"
    assert data["maintained"] is False


def test_closed_or_timed_out_launch_does_not_block_lookup(inst, clock):
    set_cap(inst, clock, 15)
    s = AnalystStore(inst.db_path, clock)
    try:
        s.audit("launch", "rule", profile="analyst", template="idea_search")
        s.audit("woke", "ok", profile="analyst", template="idea_search")
    finally:
        s.close()
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv[:2] == ["/stub/datafeeder", "--home"]:
            return 0, df_ok_json(), ""
        if argv[:2] == ["/stub/newsfeeder", "--home"]:
            return 0, nf_ok_json(), ""
        return 0, "", ""

    code, data, _ = run_ticker(inst, clock, "AAPL", runner)
    assert code == 0 and data["status"] == "ok" and len(calls) == 4


def test_happy_path_stop_df_run_both_restart_and_record(inst, clock):
    set_cap(inst, clock, 15)
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv == ["/stub/findaemon", "stop", "data"]:
            return 0, "stopped", ""
        if argv == ["/stub/findaemon", "start", "data"]:
            return 0, "started", ""
        if argv[0] == "/stub/datafeeder":
            return 0, df_ok_json(), ""
        if argv[0] == "/stub/newsfeeder":
            return 0, nf_ok_json(), ""
        raise AssertionError(argv)

    code, data, err = run_ticker(inst, clock, "aapl", runner)
    assert code == 0 and err == ""
    assert calls == [
        ["/stub/findaemon", "stop", "data"],
        ["/stub/datafeeder", "--home", "/stub/df_home", "--instance",
         "paper", "--port", "8701", "lookup", "AAPL", "--json"],
        ["/stub/findaemon", "start", "data"],
        ["/stub/newsfeeder", "--home", "/stub/nf_home", "--instance",
         "paper", "--port", "8702", "lookup", "AAPL", "--json"],
    ]
    assert data["symbol"] == "AAPL"
    assert data["status"] == "ok"
    assert data["maintained"] is False
    assert data["datafeeder_restarted"] is True
    assert data["lookups_today"] == 1
    assert data["max_ticker_lookups_per_day"] == 15
    assert data["datafeeder"]["bars_count"] == 100
    assert data["datafeeder"]["bars_new"] == 100
    assert data["datafeeder"]["last_bar"] == "2026-11-09"
    assert data["newsfeeder"] == {"items": 12, "new": 12, "errors": []}

    s = AnalystStore(inst.db_path, clock)
    try:
        mid = clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        assert s.ticker_lookups_since(mid) == 1
    finally:
        s.close()


def test_datafeeder_failure_or_exception_still_restarts_df(inst, clock):
    set_cap(inst, clock, 15)
    calls = []

    def fail_runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            return 1, "", "boom"
        if argv[0] == "/stub/newsfeeder":
            return 0, nf_ok_json(), ""
        return 0, "", ""

    code, data, _ = run_ticker(inst, clock, "AAPL", fail_runner)
    assert code == 0 and data["status"] == "partial"
    assert data["datafeeder_restarted"] is True
    assert ["/stub/findaemon", "start", "data"] in calls

    calls.clear()

    def raise_runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            raise RuntimeError("crash")
        return 0, "", ""

    with pytest.raises(RuntimeError, match="crash"):
        run_ticker(inst, clock, "AAPL", raise_runner)
    assert calls == [
        ["/stub/findaemon", "stop", "data"],
        ["/stub/datafeeder", "--home", "/stub/df_home", "--instance",
         "paper", "--port", "8701", "lookup", "AAPL", "--json"],
        ["/stub/findaemon", "start", "data"],
    ]


def test_existing_ticker_relookup_next_day_calls_feeders_again(inst, clock):
    set_cap(inst, clock, 15)
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv[0] == "/stub/datafeeder":
            return 0, df_ok_json(bars_count=101, bars_new=1,
                                  last_bar="2026-11-10"), ""
        if argv[0] == "/stub/newsfeeder":
            return 0, nf_ok_json(fetched=5, new=2, duplicate=3), ""
        return 0, "", ""

    c1, d1, _ = run_ticker(inst, clock, "AAPL", runner)
    assert c1 == 0 and d1["lookups_today"] == 1
    clock.advance(timedelta(days=1))
    c2, d2, _ = run_ticker(inst, clock, "AAPL", runner)
    assert c2 == 0 and d2["lookups_today"] == 1
    assert d2["datafeeder"]["bars_new"] == 1
    assert d2["newsfeeder"]["new"] == 2
    assert len([c for c in calls if c[0] == "/stub/datafeeder"]) == 2
    assert len([c for c in calls if c[0] == "/stub/newsfeeder"]) == 2


def test_secret_scrubbing_redacts_tokens_and_passwords(inst, clock):
    set_cap(inst, clock, 15)
    tok = "eo_SUPERSECRET12345"
    dsn = "postgresql://user:passWORD@127.0.0.1/db"

    def runner(argv):
        if argv[0] == "/stub/datafeeder":
            return 1, "", f"error: api_token={tok} token=nf_ABCDEF123456"
        if argv[0] == "/stub/newsfeeder":
            return 1, "", f"error: apikey=secret99 password=pw {dsn}"
        return 0, "", ""

    code, data, err = run_ticker(inst, clock, "AAPL", runner)
    blob = json.dumps(data) + err
    assert code == 1
    for secret in (tok, "nf_ABCDEF123456", "secret99", "passWORD"):
        assert secret not in blob
    assert "[redacted]" in blob


def test_cli_integration_and_flag_symbol_rejection(tmp_path, clock,
                                                   monkeypatch):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_ticker_lookups_per_day", "5")[0] == 0
    monkeypatch.setattr(ticker, "resolve_paths", lambda _i: FAKE_PATHS)
    monkeypatch.setattr(
        ticker, "default_runner",
        lambda argv: (
            (0, df_ok_json(), "") if argv[0] == "/stub/datafeeder"
            else (0, nf_ok_json(), "") if argv[0] == "/stub/newsfeeder"
            else (0, "", "")
        ),
    )
    code, out, err = r("ticker", "lookup", "AAPL")
    assert code == 0 and err == ""
    assert json.loads(out)["status"] == "ok"

    c_bad, o_bad, e_bad = r("ticker", "lookup", "--", "-bad")
    assert c_bad == 1 and "symbol" in e_bad and "error" in json.loads(o_bad)


def test_stop_data_failure_skips_datafeeder_lookup_and_still_starts_data(
    inst, clock,
):
    set_cap(inst, clock, 15)
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv == ["/stub/findaemon", "stop", "data"]:
            return 1, "", "pid 999 did not stop"
        if argv == ["/stub/findaemon", "start", "data"]:
            return 0, "started", ""
        if argv[0] == "/stub/newsfeeder":
            return 0, nf_ok_json(), ""
        raise AssertionError(f"unexpected command: {argv}")

    code, data, err = run_ticker(inst, clock, "AAPL", runner)
    assert code == 0 and err == ""
    assert data["status"] == "partial"
    assert data["datafeeder_restarted"] is True
    assert data["datafeeder"]["bars_count"] == 0
    assert data["datafeeder"]["errors"] == [
        "stop data: pid 999 did not stop"
    ]
    assert calls == [
        ["/stub/findaemon", "stop", "data"],
        ["/stub/findaemon", "start", "data"],
        ["/stub/newsfeeder", "--home", "/stub/nf_home", "--instance",
         "paper", "--port", "8702", "lookup", "AAPL", "--json"],
    ]


def test_old_open_launch_beyond_timeout_does_not_block(inst, clock):
    set_cap(inst, clock, 15)
    s = AnalystStore(inst.db_path, clock)
    try:
        s.audit("launch", "rule", profile="analyst", template="idea_search")
    finally:
        s.close()
    clock.advance(timedelta(seconds=waker.LAUNCH_TIMEOUT_S + 10))
    code, data, _ = run_ticker(
        inst, clock, "AAPL",
        lambda argv: (
            (0, df_ok_json(), "") if argv[0] == "/stub/datafeeder"
            else (0, nf_ok_json(), "") if argv[0] == "/stub/newsfeeder"
            else (0, "", "")
        ),
    )
    assert code == 0 and data["status"] == "ok"
