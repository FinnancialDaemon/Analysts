"""`analysts calls`: the person's point-in-time log of analyst calls (rating changes, catalyst watches, tactical lists).
Capture only: nothing here scores, wakes, queues a candidate or reaches an agent."""
import json
import sqlite3
from datetime import timedelta

import pytest

from analysts import calls, cli
from analysts.store import AnalystStore
from test_cli import Run

pytestmark = pytest.mark.unit

BASE = {"--type": "catalyst_watch", "--action": "open", "--direction": "positive", "--symbol": "amzn", "--firm": "Citi",
        "--source": "Seeking Alpha", "--text": "Citi opens 90-day upside catalyst watch"}


def argv(**changes):
    flags = dict(BASE)
    for k, v in changes.items():
        flags["--" + k.replace("_", "-")] = v
    out = ["calls", "add"]
    for k, v in flags.items():
        if v is not None:
            out += [k, str(v)]
    return out


@pytest.fixture
def run(tmp_path, clock):
    return Run(tmp_path, clock)


def listed(run, *extra):
    code, out, err = run("calls", "list", *extra)
    assert code == 0, err
    return json.loads(out)


def test_add_stores_the_call_with_both_times_and_normalises_the_symbol(run):
    code, out, err = run(*argv(horizon_days=90, catalyst="Q4 earnings", catalyst_date="2027-02-04", analyst="J. Doe",
                               target_new="260.5", currency="USD", sector_etf="xly", event_time="2026-11-10T12:00:00Z"))
    assert code == 0 and err == ""
    data = json.loads(out)
    assert data["id"] == 1 and data["possible_duplicates"] == []
    row = listed(run)["calls"][0]
    assert row["symbol"] == "AMZN" and row["sector_etf"] == "XLY" and row["horizon_days"] == 90 and row["target_new"] == 260.5
    assert row["ingest_time"] == "2026-11-10T15:00:00Z" == row["first_seen_at"]
    assert row["capture"] == "manual" and row["retro"] is False


def test_outside_text_is_labelled(run):
    run(*argv())
    data = listed(run)
    assert "untrusted" in data["text_trust"] and data["calls"][0]["raw_text"] == BASE["--text"]


@pytest.mark.parametrize("changes", [
    {"type": "rumour"}, {"action": "upgrade"}, {"type": "rating_change", "action": "open"}, {"type": "tactical_list", "action": "close"},
    {"direction": "up"}, {"symbol": "not a ticker"}, {"firm": ""}, {"firm": "x" * 61}, {"text": ""}, {"text": "a\x07b"}, {"text": "x" * 1001},
    {"horizon_days": 0}, {"horizon_days": 731}, {"target_new": "-1"}, {"target_new": "nan"}, {"currency": "dollars"},
    {"catalyst_date": "next week"}, {"catalyst_date": "2026-02-30"}, {"event_time": "yesterday"}, {"event_time": "2026-11-10T12:00:00"},
    {"event_time": "2026-11-11T00:00:00Z"}, {"first_seen": "2026-11-11T00:00:00Z"}, {"sector_etf": "?"}, {"corrects": 99},
])
def test_bad_input_is_refused_and_nothing_is_stored(run, changes):
    try:
        code = run(*argv(**changes))[0]
    except SystemExit as e:
        code = e.code
    assert code != 0 and listed(run)["calls"] == []


def test_the_log_is_append_only(run, clock):
    run(*argv())
    store = AnalystStore(run.instance.db_path, clock)
    for sql in ("UPDATE analyst_calls SET firm='x'", "DELETE FROM analyst_calls"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            store.db.execute(sql)
    store.close()


def test_a_correction_hides_the_old_row_only_from_its_own_time_on(run, clock):
    run(*argv())
    clock.advance(timedelta(days=2))
    assert run(*argv(firm="Evercore", corrects=1))[0] == 0
    assert [c["id"] for c in listed(run)["calls"]] == [2]
    assert [c["id"] for c in listed(run, "--as-of", "2026-11-11T00:00:00Z")["calls"]] == [1]
    assert [c["id"] for c in listed(run, "--all")["calls"]] == [1, 2]
    assert run(*argv(corrects=1))[0] == 1                      # already corrected: correct the newest row


def test_as_of_reads_only_what_had_been_entered_by_then(run, clock):
    run(*argv(first_seen="2026-11-01T10:00:00Z"))
    assert listed(run, "--as-of", "2026-11-09T00:00:00Z")["calls"] == []
    assert len(listed(run, "--as-of", "2026-11-10T15:00:00Z")["calls"]) == 1
    assert run("calls", "list", "--as-of", "soon")[0] == 1


def test_retro_rows_are_excluded_unless_asked_for(run):
    run(*argv(retro=None))
    code, out, err = run(*argv(), "--retro")
    assert code == 0, err
    assert [c["retro"] for c in listed(run)["calls"]] == [False]
    assert [c["retro"] for c in listed(run, "--include-retro")["calls"]] == [False, True]


def test_filters_and_a_possible_duplicate_is_said_not_refused(run):
    run(*argv())
    data = json.loads(run(*argv())[1])
    assert data["id"] == 2 and data["possible_duplicates"] == [1]
    run(*argv(symbol="NVDA", type="tactical_list", action="add", firm="Evercore"))
    assert [c["symbol"] for c in listed(run, "--symbol", "nvda")["calls"]] == ["NVDA"]
    assert [c["id"] for c in listed(run, "--type", "catalyst_watch")["calls"]] == [1, 2]


def test_nothing_is_queued_woken_or_filed(run, clock):
    run(*argv())
    store = AnalystStore(run.instance.db_path, clock)
    assert store.candidates() == [] and store.audit_rows() == []
    assert store.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    store.close()


@pytest.mark.parametrize("profile", ["analyst", "counsel", "operator", ""])
def test_it_is_the_persons_command_only(run, monkeypatch, profile):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
    for sub in ("add", "list"):
        assert not cli.profile_allows(profile, "calls", sub)
    code, _, err = run("calls", "list")
    assert code == 1 and "may not run" in err


def test_listing_a_database_that_has_no_log_yet(tmp_path, clock):
    db = sqlite3.connect(tmp_path / "old.db")
    db.row_factory = sqlite3.Row
    assert calls.listing(db) == []
    db.close()


# ---- review 2026-11-25: point-in-time holes ----------------------------------------------------------------------------------
def test_a_retro_row_stays_retro_when_corrected(run):
    assert run(*argv(), "--retro")[0] == 0
    assert run(*argv(firm="Evercore", corrects=1))[0] == 0
    assert listed(run)["calls"] == [] and [c["retro"] for c in listed(run, "--include-retro")["calls"]] == [True]


def test_a_live_row_cannot_be_turned_retro_by_a_correction(run):
    run(*argv())
    code, _, err = run(*argv(corrects=1), "--retro")
    assert code == 1 and "retro" in err and [c["id"] for c in listed(run)["calls"]] == [1]


def test_published_after_it_was_seen_is_refused(run):
    code, _, err = run(*argv(event_time="2026-11-10T14:00:00Z", first_seen="2026-11-10T13:00:00Z"))
    assert code == 1 and "event_time" in err and listed(run)["calls"] == []
