"""Shared fixtures: a temp ANALYSTS_HOME, a fixed clock and a no-network guard (loopback stays allowed)."""
import copy
import socket
from datetime import datetime, timezone

import pytest

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def temp_home(tmp_path, monkeypatch):
    """Tests never touch the real ~/.analysts."""
    home = tmp_path / "analysts_home"
    home.mkdir()
    monkeypatch.setenv("ANALYSTS_HOME", str(home))
    for var in ("ANALYSTS_INSTANCE", "DATAFEEDER_PORT", "NEWSFEEDER_PORT", "EVENTHUB_PORT"):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded(self, address, *args, **kwargs):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) else address
            if host not in LOOPBACK:
                raise RuntimeError(f"network access blocked in tests: {host}")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def clock():
    from analysts.clock import FakeClock
    return FakeClock(NOW)


VALID = {
    "subject": "NVDA", "instrument": "stock", "direction": "long",
    "claim": "NVDA beats SOXX by at least 2 percent over 10 sessions after the gap-down",
    "horizon_sessions": 10, "benchmark": "SOXX",
    "success": {"metric": "excess_return", "threshold_pct": 2.0, "window_sessions": 10},
    "invalidation": "Daily close below 180 before session 5",
    "as_of": "2026-11-10T14:00:00Z",
    "evidence": [
        {"source": "datafeeder", "ref": "bars/NVDA/2026-11-09", "known_at": "2026-11-09T21:05:00Z",
         "what": "daily close down 4.1 percent"},
        {"source": "newsfeeder", "ref": "item:123", "known_at": "2026-11-10T13:10:00Z",
         "what": "guidance headline", "quote": "NVDA cuts outlook", "time_estimated": False},
    ],
    "risks": ["a sector-wide selloff may continue"],
    "confidence": "medium",
    "origin": "analyst",
    "plan": {
        "entry": [{"type": "close_above", "level": 190.0}],
        "entry_window_sessions": 3,
        "exit": [{"type": "close_below", "level": 183.0}],
        "stop": {"type": "price_below", "level": 180.0},
        "target": {"type": "price_above", "level": 205.0},
        "max_holding_days": 14,
    },
    "rationale": "Gap-downs on single-name news in a strong sector have partly reverted; this is my reading, not a fact.",
}


@pytest.fixture
def valid():
    return copy.deepcopy(VALID)


@pytest.fixture(autouse=True)
def legacy_v14_operator_group(request, monkeypatch):
    """The live `operator` profile group is empty since W13 (v2.0). The v1.4 operator commands still exist and are still tested: those tests run against the
    legacy group. Tests marked `v2_operator` see the real (empty) group."""
    if request.node.get_closest_marker("v2_operator"):
        return
    from analysts import cli
    monkeypatch.setitem(cli.PROFILE_GROUPS, "operator", cli.LEGACY_V14_OPERATOR_GROUP)
