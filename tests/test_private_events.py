"""Private events never go to the Server's hub (design.md WR3, D10).

The toolkit's `eventhub` is the Workstation's PRIVATE hub (port 8714, instance `local`). The Server's public hub listens on 8704 (8804 for
instance `live`). Nothing in this repo may write to it: the address cannot be configured and every write path refuses it before a socket opens.
"""
import http.client
import re
from pathlib import Path

import pytest

from analysts import cli, config, idea, wakerd
from analysts.config import get_instance
from analysts.errors import AnalystsError, ConfigError

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parent.parent / "src" / "analysts"
SERVER_URLS = ("http://127.0.0.1:8704", "http://127.0.0.1:8804", "http://localhost:8704")


@pytest.fixture
def no_socket(monkeypatch):
    """Any attempt to open a connection fails the test: a refusal must come first."""
    def boom(*a, **k):
        raise AssertionError("a connection was opened")
    monkeypatch.setattr(http.client.HTTPConnection, "__init__", boom)


def test_the_private_hub_has_its_own_port(monkeypatch):
    monkeypatch.delenv("EVENTHUB_PORT", raising=False)
    assert get_instance("default").service_url("eventhub") == "http://127.0.0.1:8714"
    assert get_instance("live").service_url("eventhub") == "http://127.0.0.1:8814"


@pytest.mark.parametrize("port", ["8704", "8804"])
def test_the_servers_hub_port_cannot_be_configured_as_the_private_hub(monkeypatch, port):
    monkeypatch.setenv("EVENTHUB_PORT", port)
    with pytest.raises(ConfigError, match="private"):
        get_instance("default").service_url("eventhub")


@pytest.mark.parametrize("url", SERVER_URLS)
def test_a_write_to_the_servers_hub_is_refused_before_a_socket_opens(url, no_socket):
    with pytest.raises(AnalystsError, match="private"):
        idea._call(url, "eh_" + "a" * 16 + "_" + "b" * 64, "POST", "/v1/events", {"kind": "message"})


@pytest.mark.parametrize("url", SERVER_URLS)
def test_the_wakers_cursor_write_to_the_servers_hub_is_refused(url, no_socket):
    hub = wakerd.Hub(url, "waker-token-abc123")
    with pytest.raises(AnalystsError, match="private"):
        hub.ack(5)
    with pytest.raises(AnalystsError, match="private"):
        hub.request("POST", "/v1/anything", {"x": 1})


def test_the_guard_is_a_function_of_the_address_only():
    config.assert_private_hub("http://127.0.0.1:8714")
    config.assert_private_hub("http://127.0.0.1:9999")
    for url in SERVER_URLS:
        with pytest.raises(AnalystsError):
            config.assert_private_hub(url)


@pytest.fixture
def run(tmp_path, clock):
    from test_cli import Run
    from test_idea import TOKEN as TOK, ready_waker
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    sec = r.instance.secrets_dir
    sec.mkdir(parents=True)
    for name in ("eventhub-manual.token", "eventhub.token"):
        (sec / name).write_text(TOK + "\n")
        (sec / name).chmod(0o600)
    ready_waker(r)
    return r


@pytest.mark.parametrize("port", ["8704", "8804"])
def test_a_submit_or_request_aimed_at_the_servers_hub_stops_before_any_connection(monkeypatch, run, no_socket, port):
    monkeypatch.setenv("EVENTHUB_PORT", port)
    for argv in (("idea", "submit", "an idea", "--subject", "NVDA"), ("idea", "request", "any ideas?")):
        code, out, err = run(*argv)
        assert code != 0
        assert "private" in err + out


def test_the_token_command_the_person_is_told_to_run_targets_the_private_instance():
    assert "--instance local" in idea.PUBLISH_TOKEN_COMMAND


def test_every_http_write_in_the_source_is_a_reviewed_one():
    """A new POST/PUT/PATCH/DELETE site must be added here on purpose, after checking it can only reach the private hub."""
    allowed = {"idea.py": 2, "wakerd.py": 1}               # POST /v1/events (submit, request) and POST /v1/cursor (the waker's ack)
    found = {}
    for path in sorted(SRC.glob("*.py")):
        if path.name == "contract.py":                      # a table of routes, not calls
            continue
        text = path.read_text()
        n = len(re.findall(r'"(?:POST|PUT|PATCH)"', text)) + len(re.findall(r'(?:request|_call)\([^)\n]*"DELETE"', text))
        if n:
            found[path.name] = n
    assert found == allowed


def test_the_toolkit_never_names_the_servers_hub_port_outside_the_guard():
    for path in sorted(SRC.glob("*.py")):
        hits = re.findall(r"\b88?04\b", path.read_text())
        if path.name == "config.py":
            continue
        assert not hits, f"{path.name} names a server hub port"
