"""Focused unit tests for the DataFeeder ratings tools (Task 5 section C):
symbols=[...] filtering and the current-window per-provider dedup."""
import json
import sqlite3
from pathlib import Path

import pytest

from finn import mcp_server

pytestmark = pytest.mark.unit


@pytest.fixture
def ratings_home(tmp_path, monkeypatch):
    """Ratings store fixture; DATAFEEDER_HOME points at it."""
    home = tmp_path / "datafeeder"
    db = home / "instances" / "default" / "market.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE ratings (symbol TEXT, rating TEXT, target TEXT, "
        "provider TEXT, ts TEXT)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATAFEEDER_HOME", str(home))
    monkeypatch.delenv("DATAFEEDER_INSTANCE", raising=False)
    return home


def _seed(home, rows):
    db = home / "instances" / "default" / "market.db"
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO ratings (symbol, rating, target, provider, ts) "
        "VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def _body(home, **kw):
    return json.loads(mcp_server.datafeeder_ratings(**kw))["data"]


def test_datafeeder_ratings_filters_to_the_requested_symbols(ratings_home):
    _seed(ratings_home, [
        ("NVDA", "buy", "100", "provider_a", "2026-12-08T10:00:00Z"),
        ("AMD", "sell", "90", "provider_a", "2026-12-08T10:00:00Z"),
        ("MSFT", "hold", "95", "provider_b", "2026-12-08T10:00:00Z"),
    ])
    body = _body(ratings_home, symbols=["NVDA", "AMD"])
    assert {r["symbol"] for r in body["ratings"]} == {"NVDA", "AMD"}
    assert body["count"] == 2


def test_datafeeder_ratings_symbol_current_one_row_per_provider(ratings_home):
    # Same-day revisions: two providers rate NVDA on the newest date, plus an
    # older row from provider_a that must not be returned.
    _seed(ratings_home, [
        ("NVDA", "buy", "100", "provider_a", "2026-12-08T10:00:00Z"),
        ("NVDA", "strong_buy", "110", "provider_b", "2026-12-08T11:00:00Z"),
        ("NVDA", "hold", "90", "provider_a", "2026-12-05T10:00:00Z"),
    ])
    body = json.loads(mcp_server.datafeeder_ratings_symbol(
        symbol="NVDA", window="current"))["data"]
    assert body["window"] == "current" and body["sample_size"] == 2
    assert {r["rating"] for r in body["ratings"]} == {"buy", "strong_buy"}
    providers = {r["untrusted_text"]["provider"] for r in body["ratings"]}
    assert providers == {"provider_a", "provider_b"}
    # provider_a keeps its newest rating (buy @ 10:00), not the older hold.
    pa = next(r for r in body["ratings"]
              if r["untrusted_text"]["provider"] == "provider_a")
    assert pa["rating"] == "buy" and pa["ts"] == "2026-12-08T10:00:00Z"
