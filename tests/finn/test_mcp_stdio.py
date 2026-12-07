"""`finn mcp` over a REAL stdio pipe: the server runs as a subprocess, the test speaks MCP to it (the installed `mcp` client library, and raw JSON-RPC
lines for the transport rules), and a loopback fake Server answers the GET routes. The in-memory tests of test_mcp.py never cross a process boundary;
these do: stdout cleanliness, startup with a real FINN_HOME, tool list as the host sees it, no write route reachable, clean exit on EOF."""
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from finn import contract

from finn_fixtures import FakeServer, fhome, server  # noqa: F401  (fixtures)

pytestmark = pytest.mark.unit

EXPECTED = set(contract.TOOL_ROUTES) | set(contract.LOCAL_TOOLS) | {"get_levels"}
_script = Path(sys.executable).parent / "finn"
# `finn mcp`: the console script when this venv has it, else the entry point it names (finn.cli:main)
CMD = ([str(_script)] if _script.exists() else [sys.executable, "-c", "import sys; from finn.cli import main; sys.exit(main())"]) + ["mcp"]


def child_env(home):
    return {"FINN_HOME": str(home), "PATH": os.environ.get("PATH", ""), "HOME": str(home), "LANG": "C.UTF-8"}


def session(home, fn):
    """Run `fn(ClientSession)` against a freshly spawned `finn mcp`."""
    params = StdioServerParameters(command=CMD[0], args=CMD[1:], env=child_env(home))

    async def go():
        async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), 20)
                return await asyncio.wait_for(fn(s), 60)
    return asyncio.run(go())


def test_tool_list_over_real_stdio_equals_the_contract(fhome, server):
    async def fn(s):
        return (await s.list_tools()).tools
    tools = session(fhome, fn)
    names = [t.name for t in tools]
    assert len(names) == len(set(names)) and set(names) == EXPECTED
    assert server.requests == []                                     # listing touches no Server
    for t in tools:                                                  # every tool has a description and an object schema
        assert t.description and t.input_schema["type"] == "object"
    # no tool takes a token, a URL, a path, a method or a body (operator-tools.md section 3)
    for t in tools:
        assert not {"token", "url", "base", "path", "route", "method", "body", "header", "headers", "dsn"} & set(t.input_schema.get("properties", {})), t.name


def test_a_get_tool_reaches_the_fake_server_with_the_token_in_the_header_only(fhome, server):
    server.routes[("GET", "/datafeeder/v1/symbols")] = (200, {"symbols": [{"symbol": "NVDA", "bars": 10}], "quality": "delayed", "as_of": "2026-12-05T00:00:00Z"})
    server.routes[("GET", "/datafeeder/v1/bars/NVDA")] = (200, {"symbol": "NVDA", "bars": [{"ts": "2026-12-04", "close": "1"}], "quality": "official"})

    async def fn(s):
        a = await s.call_tool("datafeeder_symbols", {})
        b = await s.call_tool("datafeeder_bars", {"symbol": "NVDA", "start": "2026-11-01", "limit": 5})
        return a, b
    a, b = session(fhome, fn)
    assert not a.is_error and not b.is_error
    body = json.loads(a.content[0].text)
    assert set(body) == {"data", "as_of", "quality", "status"} and body["quality"] == "delayed" and body["status"] == "ok"
    assert body["data"]["symbols"][0]["symbol"] == "NVDA"
    assert "secretvalue" not in a.content[0].text + b.content[0].text
    reqs = server.requests
    assert [(r["method"], r["path"]) for r in reqs] == [("GET", "/datafeeder/v1/symbols"), ("GET", "/datafeeder/v1/bars/NVDA")]
    assert reqs[0]["auth"] == "Bearer tok_datafeeder_secretvalue" and reqs[0]["body"] == b""
    assert dict(p.split("=") for p in reqs[1]["query"].split("&")) == {"start": "2026-11-01", "limit": "5"}


def test_no_write_route_is_reachable_through_the_tool_list_or_a_forged_call(fhome, server):
    samples = {"datafeeder_bars": {"symbol": "NVDA"}, "datafeeder_bars_batch": {"symbols": ["NVDA", "AMD"]}, "datafeeder_quote": {"symbol": "NVDA"},
               "datafeeder_list_members": {"name": "universe"}, "datafeeder_earnings": {"symbol": "NVDA", "from_": "2026-12-01"}, "newsfeeder_ticker_news": {"symbol": "NVDA"},
               "newsfeeder_search": {"q": "chips"}, "newsfeeder_item": {"id": 5}, "newsfeeder_list_members": {"name": "priority"}, "screener_idea": {"idea_id": "i-1"},
               "screener_idea_grades": {"idea_id": "i-1"}, "ticker_request_status": {"symbols": ["NVDA"]}, "thesis_get": {"thesis_id": "T1"}, "thesis_events": {"thesis_id": "T1"},
               "thesis_outcome": {"thesis_id": "T1"}, "submission_get": {"id": "sub-1"}}
    forged = ["finn_submit", "submit", "ticker_request", "submission_create", "post", "datafeeder_post", "screener_ticker_requests_post", "eventhub_cursor_set",
              "registrar_report_fill", "order_report", "run", "shell", "exec", "http_request", "tokens_create"]

    async def fn(s):
        listed = {t.name for t in (await s.list_tools()).tools}
        for t in sorted(listed & set(contract.TOOL_ROUTES)):
            await s.call_tool(t, samples.get(t, {}))
        refused = {}
        for name in forged:
            try:
                r = await s.call_tool(name, {"symbols": ["NVDA"], "method": "POST", "path": "/screener/v1/ticker-requests", "body": "{}"})
                refused[name] = r.is_error
            except Exception:                                        # a protocol error is a refusal too
                refused[name] = True
        # extra arguments on a real tool must not choose method, route or body
        try:
            await s.call_tool("ticker_request_status", {"symbols": ["NVDA"], "method": "POST", "body": "{\"symbols\":[\"EVIL\"]}", "path": "/screener/v1/ticker-requests"})
        except Exception:
            pass
        return listed, refused
    listed, refused = session(fhome, fn)
    assert listed == EXPECTED and all(refused.values()), refused
    assert server.requests and {r["method"] for r in server.requests} == {"GET"} and all(r["body"] == b"" for r in server.requests)
    allowed = {re.sub(r"\{\w+\}", "[^/]+", p) for m, p in contract.ALLOW_LIST if m == "GET"}
    assert all(any(re.fullmatch(a, r["path"]) for a in allowed) for r in server.requests), {r["path"] for r in server.requests}
    assert not [r for r in server.requests if "EVIL" in r["raw"]]


def test_a_refusal_from_the_server_and_an_unreachable_server_are_tool_errors_not_crashes(fhome, server):
    server.routes[("GET", "/registrar/v1/gate")] = (403, {"code": "scope_denied", "reason": "text of the Server"})

    async def fn(s):
        a = await s.call_tool("gate_report", {})
        server.close()
        b = await s.call_tool("datafeeder_symbols", {})
        again = await s.list_tools()                                   # the process is still serving
        return a, b, again
    a, b, again = session(fhome, fn)
    assert a.is_error and "403" in a.content[0].text and "scope_denied" in a.content[0].text and "text of the Server" not in a.content[0].text
    assert b.is_error and "unreachable" in b.content[0].text and "secretvalue" not in b.content[0].text
    assert {t.name for t in again.tools} == EXPECTED


def test_an_unconfigured_home_still_serves_the_tool_list_and_answers_tool_errors(tmp_path):
    home = tmp_path / "empty_home"
    home.mkdir()

    async def fn(s):
        tools = (await s.list_tools()).tools
        r = await s.call_tool("datafeeder_symbols", {})
        return tools, r
    tools, r = session(home, fn)
    assert {t.name for t in tools} == EXPECTED
    assert r.is_error and "not configured" in r.content[0].text


# ------------------------------------------------------------------------------------------------ raw JSON-RPC lines
class Raw:
    """A `finn mcp` process spoken to one JSON-RPC line at a time: send, then read the stdout lines that answer."""

    def __init__(self, home):
        self.p = subprocess.Popen(CMD, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env(home), text=True)
        self.lines = []

    def ask(self, msg):
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if "id" not in msg:
            return None
        line = self.p.stdout.readline()
        assert line, "the server closed stdout"
        self.lines.append(line)
        reply = json.loads(line)                                      # every stdout line must be JSON-RPC: nothing else may print there
        assert reply.get("jsonrpc") == "2.0" and reply.get("id") == msg["id"]
        return reply

    def close(self):
        self.p.stdin.close()
        try:
            code = self.p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.p.kill()
            raise
        rest = self.p.stdout.read()
        return code, rest, self.p.stderr.read()


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
INITED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def test_stdout_carries_only_json_rpc_and_the_process_exits_cleanly_on_eof(fhome, server):
    r = Raw(fhome)
    assert r.ask(INIT)["result"]["serverInfo"]["name"] == "finn"
    r.ask(INITED)
    assert {t["name"] for t in r.ask({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]} == EXPECTED
    server.routes[("GET", "/datafeeder/v1/symbols")] = (200, {"symbols": [], "quality": "n/a"})
    call = r.ask({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "datafeeder_symbols", "arguments": {}}})
    assert not call["result"].get("isError")
    code, rest, err = r.close()
    assert code == 0, (code, err[-500:])
    assert rest.strip() == "" and "secretvalue" not in "".join(r.lines) + err         # nothing printed after the last answer


def test_a_write_looking_tool_name_and_a_resource_read_do_not_reach_the_server(fhome, server):
    r = Raw(fhome)
    r.ask(INIT)
    r.ask(INITED)
    a = r.ask({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ticker_request", "arguments": {"symbols": ["NVDA"]}}})
    b = r.ask({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "file:///etc/passwd"}})
    assert a.get("error") or a["result"].get("isError")
    assert b.get("error") or b["result"].get("isError") or not b["result"].get("contents")
    assert r.close()[0] == 0 and server.requests == []


# ------------------------------------------------------------------------------------------------ local and computed tools
def test_local_tools_and_get_levels_over_stdio_make_no_write_and_no_foreign_request(fhome, server):
    (fhome / "portfolios").mkdir()
    (fhome / "portfolios" / "main.json").write_text(json.dumps({"cash": "1"}))

    async def fn(s):
        out = {}
        for name in ("registrar_positions", "registrar_pending", "registrar_decisions", "registrar_orders", "registrar_portfolios"):
            out[name] = await s.call_tool(name, {})
        out["levels_bad"] = await s.call_tool("get_levels", {"symbol": "nvda!", "as_of": "2026-12-04"})
        out["levels_ok"] = await s.call_tool("get_levels", {"symbol": "NVDA", "as_of": "2026-12-04"})
        out["localhub"] = await s.call_tool("localhub_events", {})
        return out
    out = session(fhome, fn)
    for name in ("registrar_positions", "registrar_pending", "registrar_decisions", "registrar_orders"):
        body = json.loads(out[name].content[0].text)
        assert body["status"] == "planned" and body["data"] == {"available": False}
    assert json.loads(out["registrar_portfolios"].content[0].text)["data"]["portfolios"][0]["name"] == "main"
    assert out["levels_bad"].is_error and out["localhub"].is_error                     # the private hub has no base in config.json
    assert {r["method"] for r in server.requests} == {"GET"} and {r["path"].split("/")[1] for r in server.requests} <= {"datafeeder"}
    assert "secretvalue" not in "".join(c.content[0].text for c in out.values())
