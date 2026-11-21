"""`levels` through its two doors: the CLI against a fake local
DataFeeder and the MCP tool `get_levels` over httpx.MockTransport.

Covers the requests made (GET only, end=as_of, earnings window), the
404 earnings path, look-ahead through a feeder that ignores `end`,
token safety, the wake-profile gate and the route manifest.
"""
import asyncio
import io
import json
import re
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from analysts import cli, contract, levels, mcp_server
from analysts.clock import FakeClock
from analysts.config import get_instance

pytestmark = pytest.mark.unit
TOKEN = "fake-token-for-levels-tests"
ROOT = Path(__file__).resolve().parents[1]
AS_OF = "2026-11-06"          # a Friday
CLOCK = FakeClock()            # 2026-11-10 15:00 UTC


def series(n, end=date(2026, 11, 13), base=100.0, step=0.5):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    out.reverse()
    return [{"ts": d, "open": base + i * step + 0.2,
             "high": base + i * step + 1, "low": base + i * step - 1,
             "close": base + i * step, "volume": 1000.0}
            for i, d in enumerate(out)]


EARNINGS = {"symbol": "AAA", "next_report_date": "2026-01-01", "items": [
    {"report_date": "2026-10-29", "period_end": "2026-09-30",
     "timing": "after_market", "estimate": 1.0, "actual": 1.1,
     "currency": "USD",
     "fetched_at": "2026-10-01T00:00:00Z"},
    {"report_date": "2027-01-28", "period_end": "2026-12-31",
     "timing": "before_market", "estimate": 1.2, "actual": None,
     "currency": "USD",
     "fetched_at": "2026-10-01T00:00:00Z"}]}


class Feeder:
    """Fake DataFeeder: bars, adjustments and (optionally) earnings."""

    def __init__(self, bars, earnings=None, ignore_end=False):
        self.bars, self.earnings, self.seen = bars, earnings or {}, []
        self.ignore_end, self.bad_auth, self.methods = ignore_end, 0, set()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.methods.add("GET")
                u = urlsplit(self.path)
                outer.seen.append(self.path)
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    outer.bad_auth += 1
                    return self._send(401, {"code": "unauthenticated"})
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path.startswith("/v1/bars/"):
                    rows = outer.bars.get(u.path.rsplit("/", 1)[1])
                    if rows is None:
                        return self._send(404, {"code": "not_found"})
                    end = "~" if outer.ignore_end else q.get("end", "~")
                    rows = [r for r in rows
                            if q.get("start", "") <= r["ts"] <= end]
                    return self._send(200, {"quality": "delayed",
                                            "bars": rows})
                if u.path == "/v1/adjustments":
                    return self._send(200, {"adjustments": []})
                if u.path == "/v1/earnings" and q["symbol"] in outer.earnings:
                    return self._send(200, outer.earnings[q["symbol"]])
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
def home(tmp_path):
    inst = get_instance("paper", tmp_path / "home")
    inst.secrets_dir.mkdir(parents=True)
    (inst.secrets_dir / "datafeeder.token").write_text(TOKEN + "\n")
    return inst


def start(monkeypatch, **kw):
    f = Feeder(**kw)
    monkeypatch.setenv("DATAFEEDER_PORT", str(f.port))
    return f


def run_cli(inst, *argv):
    out, err = io.StringIO(), io.StringIO()
    args = cli.build_parser().parse_args(list(argv))
    code = cli.run(args, inst, CLOCK, io.StringIO(""), out, err)
    return code, out.getvalue(), err.getvalue()


ARGS = ("levels", "AAA", "--as-of", AS_OF, "--benchmark", "SPY")


# ---- CLI -----------------------------------------------------------------
def test_cli_end_to_end_reads_only_get_routes_up_to_as_of(home, monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(300), "SPY": series(300)},
              earnings={"AAA": EARNINGS})
    try:
        code, out, err = run_cli(home, *ARGS)
    finally:
        f.close()
    assert code == 0 and err == "" and TOKEN not in out
    r = json.loads(out)
    assert r["as_of"] == AS_OF and r["last_bar_date"] == AS_OF
    assert r["stale_sessions"] == 0 and r["benchmark"] == "SPY"
    assert r["atr_14"] == pytest.approx(2.0)
    assert r["relative"]["excess_20_pp"] is not None
    assert r["earnings"]["next_report_date"] == "2027-01-28"
    assert r["earnings"]["last_report_date"] == "2026-10-29"
    paths = [urlsplit(p).path for p in f.seen]
    assert set(paths) == {"/v1/bars/AAA", "/v1/bars/SPY", "/v1/adjustments",
                          "/v1/earnings"}
    assert f.methods == {"GET"} and f.bad_auth == 0
    bars_q = [parse_qs(urlsplit(p).query) for p in f.seen
              if p.startswith("/v1/bars/")]
    assert all(q["end"] == [AS_OF] and q["start"] == ["2025-10-02"]
               for q in bars_q)
    eq = [parse_qs(urlsplit(p).query) for p in f.seen
          if p.startswith("/v1/earnings")][0]
    assert eq == {"symbol": ["AAA"], "from": ["2026-07-09"],
                  "to": ["2027-03-06"]}


def test_cli_earnings_404_is_unknown_and_the_command_succeeds(home,
                                                              monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(30)})
    try:
        code, out, _ = run_cli(home, "levels", "AAA", "--as-of", AS_OF)
    finally:
        f.close()
    r = json.loads(out)
    assert code == 0 and r["earnings"]["status"] == "unknown"
    assert "404" in r["earnings"]["reason"] and r["relative"] is None
    assert any("earnings dates unknown" in c for c in r["caveats"])
    assert any("short history" in c for c in r["caveats"])


def test_cli_a_feeder_that_ignores_end_changes_nothing(home, monkeypatch):
    bars = {"AAA": series(300), "SPY": series(300, base=50.0, step=0.3)}
    f = start(monkeypatch, bars=bars, earnings={"AAA": EARNINGS},
              ignore_end=True)
    try:
        leaky = json.loads(run_cli(home, *ARGS)[1])
    finally:
        f.close()
    cut = {k: [r for r in v if r["ts"] <= AS_OF] for k, v in bars.items()}
    g = start(monkeypatch, bars=cut, earnings={"AAA": EARNINGS})
    try:
        clean = json.loads(run_cli(home, *ARGS)[1])
    finally:
        g.close()
    assert leaky == clean and leaky["last_bar_date"] == AS_OF


def test_cli_missing_benchmark_bars_leave_relative_unavailable(home,
                                                               monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(30)})
    try:
        code, out, _ = run_cli(home, *ARGS)
    finally:
        f.close()
    r = json.loads(out)
    assert code == 0 and r["relative"]["status"] == "unavailable"


def test_cli_stale_as_of_counts_weekdays(home, monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(30, end=date(2026, 11, 4))})
    try:
        r = json.loads(run_cli(home, "levels", "AAA", "--as-of",
                               "2026-11-09")[1])
    finally:
        f.close()
    assert r["last_bar_date"] == "2026-11-04" and r["stale_sessions"] == 3


@pytest.mark.parametrize("argv,msg", [
    (("levels", "AAA", "--as-of", "2026-11-11"), "future"),
    (("levels", "a a", "--as-of", AS_OF), "symbol"),
    (("levels", "AAA", "--as-of", "11/06/2026"), "YYYY-MM-DD"),
])
def test_cli_bad_input_is_a_json_error_and_makes_no_request(home, monkeypatch,
                                                            argv, msg):
    f = start(monkeypatch, bars={"AAA": series(30)})
    try:
        code, out, err = run_cli(home, *argv)
    finally:
        f.close()
    assert code == 1 and msg in json.loads(out)["error"] and f.seen == []


def test_cli_as_of_is_required():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["levels", "AAA"])


def test_cli_unknown_symbol_and_wrong_token(home, monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(30)})
    try:
        code, out, _ = run_cli(home, "levels", "NOPE", "--as-of", AS_OF)
        assert code == 1 and "NOPE" in json.loads(out)["error"]
        (home.secrets_dir / "datafeeder.token").write_text("other-tok\n")
        code, out, err = run_cli(home, "levels", "AAA", "--as-of", AS_OF)
        assert code == 1 and "other-tok" not in out + err
        assert "refused the token" in json.loads(out)["error"]
    finally:
        f.close()


def test_analyst_profile_may_run_levels_and_counsel_may_not(home,
                                                            monkeypatch):
    f = start(monkeypatch, bars={"AAA": series(30)})
    try:
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
        assert run_cli(home, "levels", "AAA", "--as-of", AS_OF)[0] == 0
        f.seen.clear()
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
        code, out, err = run_cli(home, "levels", "AAA", "--as-of", AS_OF)
        assert code == 1 and out == "" and "counsel" in err
        assert f.seen == []
    finally:
        f.close()
    assert cli.profile_allows("analyst", "levels", None)
    assert not cli.profile_allows("counsel", "levels", None)


# ---- MCP -----------------------------------------------------------------
def mock_feeder(bars, earnings=None, seen=None):
    def handler(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if seen is not None:
            seen.append(request.url)
        p, q = request.url.path, dict(request.url.params)
        if p.startswith("/v1/bars/"):
            rows = bars.get(p.rsplit("/", 1)[1])
            if rows is None:
                return httpx.Response(404, json={"code": "not_found"})
            rows = [r for r in rows if q["start"] <= r["ts"] <= q["end"]]
            return httpx.Response(200, json={"quality": "delayed",
                                             "bars": rows})
        if p == "/v1/adjustments":
            return httpx.Response(200, json={"adjustments": []})
        if p == "/v1/earnings" and earnings is not None:
            return httpx.Response(200, json=earnings)
        return httpx.Response(404, json={"code": "not_found"})
    return mcp_server.RestClient("datafeeder", "http://127.0.0.1:1", TOKEN,
                                 transport=httpx.MockTransport(handler))


def call(server, args):
    from mcp import Client

    async def go():
        async with Client(server) as c:
            return await c.call_tool("get_levels", args)
    return asyncio.run(go())


def test_mcp_get_levels_returns_the_same_report_as_the_cli(home,
                                                           monkeypatch):
    bars = {"AAA": series(300), "SPY": series(300)}
    server = mcp_server.build_server(
        {"datafeeder": mock_feeder(bars, EARNINGS)}, clock=CLOCK)
    res = call(server, {"symbol": "AAA", "as_of": AS_OF,
                        "benchmark": "SPY"})
    assert not res.is_error, res.content[0].text
    via_mcp = json.loads(res.content[0].text)
    f = start(monkeypatch, bars=bars, earnings={"AAA": EARNINGS})
    try:
        via_cli = json.loads(run_cli(home, *ARGS)[1])
    finally:
        f.close()
    assert via_mcp == via_cli and TOKEN not in res.content[0].text


def test_mcp_get_levels_earnings_404_is_unknown():
    server = mcp_server.build_server(
        {"datafeeder": mock_feeder({"AAA": series(30)})}, clock=CLOCK)
    res = call(server, {"symbol": "AAA", "as_of": AS_OF})
    r = json.loads(res.content[0].text)
    assert not res.is_error and r["earnings"]["status"] == "unknown"


def test_mcp_get_levels_validates_before_any_request():
    seen = []
    server = mcp_server.build_server(
        {"datafeeder": mock_feeder({"AAA": series(30)}, seen=seen)},
        clock=CLOCK)
    for args in ({"symbol": "AAA", "as_of": "2026-11-11"},
                 {"symbol": "A A", "as_of": AS_OF},
                 {"symbol": "AAA", "as_of": "yesterday"}):
        assert call(server, args).is_error
    assert seen == []


def test_mcp_get_levels_errors_without_datafeeder_or_bars():
    res = call(mcp_server.build_server({}, clock=CLOCK),
               {"symbol": "AAA", "as_of": AS_OF})
    assert res.is_error and "not configured" in res.content[0].text
    server = mcp_server.build_server(
        {"datafeeder": mock_feeder({})}, clock=CLOCK)
    res = call(server, {"symbol": "AAA", "as_of": AS_OF})
    assert res.is_error and "no bars" in res.content[0].text
    assert TOKEN not in res.content[0].text


def test_mcp_get_status_never_leaks_the_token_when_unreachable():
    def boom(request):
        raise httpx.ConnectError("refused " + TOKEN)
    rc = mcp_server.RestClient("datafeeder", "http://127.0.0.1:1", TOKEN,
                               transport=httpx.MockTransport(boom))
    with pytest.raises(Exception) as e:
        rc.get_status("/v1/earnings", {"symbol": "AAA"})
    assert TOKEN not in str(e.value) and "unreachable" in str(e.value)
    e2 = levels.fetch_earnings(rc.get_status, "AAA", AS_OF)
    assert e2["status"] == "unknown" and TOKEN not in json.dumps(e2)


# ---- manifest and permissions --------------------------------------------
def test_computed_tool_routes_are_get_rows_of_the_manifest():
    for tool, routes in mcp_server.COMPUTED_TOOLS.items():
        for service, path in routes:
            assert (service, "GET", path) in contract.ROUTES, (tool, path)
    assert ("datafeeder", "/v1/earnings") in mcp_server.NOT_EXPOSED
    assert ("datafeeder", "GET", levels.EARNINGS_ROUTE) in contract.ROUTES


def test_both_agent_files_allow_every_analysts_mcp_tool_by_prefix():
    """get_levels is reached as analysts_get_levels: both roles allow the
    analysts_* prefix (read-only tools), so Counsel can recompute it."""
    rule = re.compile(r'^\s*- \{action: "analysts_\*", resource: "\*", '
                      r'effect: allow\}\s*$', re.M)
    for role in ("analyst", "counsel"):
        assert rule.search((ROOT / "agents" / f"{role}.md").read_text())


def test_new_test_files_keep_lines_under_79_characters():
    for name in ("test_levels.py", "test_levels_io.py"):
        for i, line in enumerate((ROOT / "tests" / name).read_text()
                                 .splitlines(), 1):
            assert len(line) < 79, (name, i)
