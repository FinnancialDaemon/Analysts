"""Every REST route we use has a tool or a written reason; the manifest has not drifted from the sibling repos' code."""
import re
from pathlib import Path

import pytest

from analysts import contract, mcp_server

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def test_every_route_in_the_manifest_has_a_tool_or_a_reason():
    covered = {(t.service, t.path) for t in mcp_server.TOOLS if t.path}
    for (service, method, template) in contract.ROUTES:
        assert (service, template) in covered or (service, template) in mcp_server.NOT_EXPOSED, (service, template)


def test_every_tool_path_is_in_the_manifest_and_every_reason_is_written():
    known = {(s, t) for (s, m, t) in contract.ROUTES}
    for t in mcp_server.TOOLS:
        if t.path:
            assert (t.service, t.path) in known
    for key, reason in mcp_server.NOT_EXPOSED.items():
        assert key in known and len(reason) > 15


def test_every_tool_path_is_a_get_row():
    for t in mcp_server.TOOLS:
        if t.path:
            assert (t.service, "GET", t.path) in contract.ROUTES


def test_post_rows_are_either_listed_with_a_reason_or_share_a_get_tool_and_the_client_cannot_post():
    for (service, method, template) in contract.ROUTES:
        if method != "GET":
            assert (service, template) in mcp_server.NOT_EXPOSED or (service, "GET", template) in contract.ROUTES
    assert not [m for m in ("post", "put", "patch", "delete", "request", "send", "stream") if hasattr(mcp_server.RestClient, m)]
    import inspect
    src = inspect.getsource(mcp_server)
    for verb in (".post(", ".put(", ".patch(", ".delete(", ".request(", ".stream("):
        assert verb not in src


def test_status_is_marked_for_every_service():
    assert contract.STATUS["datafeeder"] == "live" and contract.STATUS["newsfeeder"] == "live"
    assert contract.STATUS["eventhub"] == "live" and contract.STATUS["registrar"] == "planned"
    assert {t.status for t in mcp_server.TOOLS if t.service == "eventhub"} == {"live"}
    assert {t.status for t in mcp_server.TOOLS if t.service == "registrar"} == {"planned"}


def test_the_four_eventhub_read_tools_and_the_two_unexposed_routes():
    tools = {t.name: t.path for t in mcp_server.TOOLS if t.service == "eventhub"}
    assert tools == {"eventhub_list_events": "/v1/events", "eventhub_get_kinds": "/v1/kinds",
                     "eventhub_get_watch": "/v1/watch", "eventhub_get_health": "/v1/health"}
    assert ("eventhub", "/v1/events/stream") in mcp_server.NOT_EXPOSED and ("eventhub", "/v1/cursor") in mcp_server.NOT_EXPOSED


@pytest.mark.parametrize("service,folder,file", [("datafeeder", "DataFeeder", "datafeeder/api.py"), ("newsfeeder", "NewsFeeder", "newsfeeder/api.py"), ("eventhub", "EventHub", "eventhub/api.py")])
def test_manifest_matches_the_siblings_route_tables(service, folder, file):
    """Reads the sibling's source as text (never imports it). Skipped when the sibling is not checked out."""
    path = ROOT / folder / "src" / file
    if not path.exists():
        pytest.skip(f"{folder} not next to this repo")
    found = set(re.findall(r'_route\("(\w+)", f"\{P\}(/[^"]*)"', path.read_text()))
    found = {(service, m, "/v1" + p.replace("{{", "{").replace("}}", "}")) for m, p in found}
    mine = {r for r in contract.ROUTES if r[0] == service}
    assert found == mine - (contract.BUILDING - found)


def test_routes_being_built_are_listed_gets_of_a_live_service():
    for (service, method, template) in contract.BUILDING:
        assert (service, method, template) in contract.ROUTES and method == "GET" and contract.STATUS[service] == "live"


def test_eventhub_api_source_has_the_routes_the_tools_use_and_the_limits_we_enforce():
    path = ROOT / "EventHub" / "src" / "eventhub" / "api.py"
    if not path.exists():
        pytest.skip("EventHub not next to this repo")
    text = path.read_text()
    for param in ("after", "limit", "subject", "kind", "source", "since", "until"):
        assert f'"{param}"' in text
    store = (ROOT / "EventHub" / "src" / "eventhub" / "store.py").read_text()
    assert f"LIST_LIMIT = {mcp_server.EVENTHUB_LIST_LIMIT}" in store
