"""Section 8 items 7 (scope of writes) and the client rules of docs/proxy.md section 7."""
import json

import pytest

from finn.client import Server, WRITE_ROUTES
from finn.config import Config
from finn.errors import FinnError

from finn_fixtures import FakeServer, fhome, server  # noqa: F401  (fixtures)

pytestmark = pytest.mark.unit


def test_get_goes_to_the_prefix_with_the_services_own_token(fhome, server):
    server.routes[("GET", "/datafeeder/v1/symbols")] = (200, {"symbols": []})
    status, body = Server(Config()).get("datafeeder", "/v1/symbols")
    assert status == 200 and body == {"symbols": []}
    assert server.requests[0]["auth"] == "Bearer tok_datafeeder_secretvalue"


def test_only_ib4_and_ib7_are_write_routes():
    assert WRITE_ROUTES == {("desk", "/v1/submissions"), ("screener", "/v1/ticker-requests")}


@pytest.mark.parametrize("service,path", [("eventhub", "/v1/cursor"), ("eventhub", "/v1/events"), ("datafeeder", "/v1/lists/universe"),
                                          ("registrar", "/v1/theses"), ("desk", "/v1/submissions/abc"), ("screener", "/v1/ideas")])
def test_every_other_write_fails_before_a_socket(fhome, server, service, path):
    with pytest.raises(FinnError):
        Server(Config()).post(service, path, b'{"symbol": "XYZ"}')
    assert server.requests == []


def test_post_body_cap_256_bytes_before_a_socket(fhome, server):
    with pytest.raises(FinnError):
        Server(Config()).post("desk", "/v1/submissions", b"x" * 257)
    assert server.requests == []


def test_get_refuses_a_path_outside_v1_or_with_a_query_in_the_path(fhome, server):
    for bad in ("/admin", "/v1/../x", "v1/symbols", "/v1/bars?x=1"):
        with pytest.raises(FinnError):
            Server(Config()).get("datafeeder", bad)
    assert server.requests == []


def test_redirects_are_not_followed_and_the_token_never_leaves(fhome, server):
    server.routes[("GET", "/datafeeder/v1/symbols")] = lambda r: (302, {"x": 1})
    status, _ = Server(Config()).get("datafeeder", "/v1/symbols")
    assert status == 302 and len(server.requests) == 1


def test_proxy_variables_are_ignored(fhome, server, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    server.routes[("GET", "/datafeeder/v1/symbols")] = (200, {})
    assert Server(Config()).get("datafeeder", "/v1/symbols")[0] == 200


def test_base_url_rules(tmp_path):
    def cfg(url):
        h = tmp_path / "h"
        h.mkdir(exist_ok=True)
        (h / "config.json").write_text(json.dumps({"bases": {"desk": url}}))
        return Config(h)
    assert cfg("https://hub.example/desk").base("desk") == "https://hub.example/desk"
    for bad in ("http://hub.example/desk", "https://u:p@hub.example/desk", "https://hub.example/desk/v1", "ftp://x/desk", "https://hub.example/desk?a=1"):
        with pytest.raises(FinnError):
            cfg(bad).base("desk")
    assert cfg("http://127.0.0.1:8706").base("desk") == "http://127.0.0.1:8706"


def test_token_file_must_be_mode_600(fhome):
    (fhome / "secrets" / "desk.token").chmod(0o644)
    with pytest.raises(FinnError):
        Config().token("desk")


def test_errors_never_contain_the_token(fhome, server):
    server.routes[("GET", "/datafeeder/v1/symbols")] = (401, {"code": "unauthorized", "reason": "bad"})
    status, body = Server(Config()).get("datafeeder", "/v1/symbols")
    assert status == 401 and "secretvalue" not in json.dumps(body)
