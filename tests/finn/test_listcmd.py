"""D80: `finn list add|rm LIST SYMBOL` — consent flow first, the feeder's own CLI as
an argv list (never a shell), public lists only, fail closed on any log error."""
import json
import sqlite3

import pytest

from finn import roles
from finn_helpers import finn, jout
from finn_fixtures import fhome, server  # noqa: F401  (fixtures)

pytestmark = pytest.mark.unit


@pytest.fixture
def feeder(tmp_path, fhome):
    """A fake datafeeder CLI that records its argv, plus a local_clis block."""
    rec = tmp_path / "calls.txt"
    script = tmp_path / "fake_df"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{rec}"\nexit 0\n')
    script.chmod(0o700)
    home = tmp_path / "df_home"
    home.mkdir()
    cfg = json.loads((fhome / "config.json").read_text())
    cfg["local_clis"] = {"datafeeder": {"bin": str(script), "home": str(home),
                                        "instance": "default"}}
    (fhome / "config.json").write_text(json.dumps(cfg))
    return rec


def w7_rows(fhome, table):
    db = sqlite3.connect(fhome / "w7.db")
    try:
        return db.execute(f"select * from {table}").fetchall()
    finally:
        db.close()


def test_reader_role_refuses_the_write(feeder):
    code, out, err = finn("list", "add", "priority", "NVDA",
                          "--said", "NVDA", "--consent", "yes")
    assert code == 1 and "role" in err
    assert not feeder.exists() or feeder.read_text() == ""


def test_without_consent_it_prints_the_disclosure_and_runs_nothing(feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    code, out, err = finn("list", "add", "priority", "NVDA", "--said", "NVDA")
    assert code == 1
    d = jout(out)
    assert d["consent_required"] is True and d["list"] == "priority"
    assert "disclosure" in d and d["disclosure_version"]
    assert not feeder.exists() or feeder.read_text() == ""


def test_add_runs_the_feeder_cli_argv_only_and_logs_first(fhome, feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    code, out, err = finn("list", "add", "priority", "NVDA",
                          "--said", "add NVDA to priority", "--consent", "yes")
    assert code == 0, err
    d = jout(out)
    assert d == {"action": "add", "list": "priority", "service": "datafeeder",
                 "symbol": "NVDA"}
    home = json.loads((fhome / "config.json").read_text())["local_clis"]["datafeeder"]["home"]
    assert feeder.read_text().strip() == (
        f"--home {home} --instance default lists add priority NVDA")
    assert len(w7_rows(fhome, "approvals")) == 1
    assert len(w7_rows(fhome, "consents")) == 1
    rows = w7_rows(fhome, "list_changes")
    assert len(rows) == 1 and rows[0][1] == "list add" and rows[0][2] == "priority"


def test_rm_maps_to_the_remove_verb(fhome, feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    code, out, err = finn("list", "rm", "universe", "NVDA",
                          "--said", "remove NVDA from universe", "--consent", "yes")
    assert code == 0, err
    assert jout(out)["action"] == "rm"
    assert "lists remove universe NVDA" in feeder.read_text()


def test_reserved_and_invalid_list_names_are_refused(feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    for bad in ("default", "../etc", "UPPER", "has space", "level:scan"):
        code, out, err = finn("list", "add", bad, "NVDA",
                              "--said", "NVDA", "--consent", "yes")
        assert code == 1, bad
    assert not feeder.exists() or feeder.read_text() == ""


def test_named_groups_like_watchlist_and_favorites_are_accepted(fhome, feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    for name in ("watchlist", "favorites"):
        code, out, err = finn("list", "add", name, "NVDA",
                              "--said", f"add NVDA to {name}", "--consent", "yes")
        assert code == 0, err
        assert f"lists add {name} NVDA" in feeder.read_text()


def test_bad_symbols_and_quotes_are_refused(feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    assert finn("list", "add", "priority", "nvda!", "--said", "nvda",
                "--consent", "yes")[0] == 1
    assert finn("list", "add", "priority", "NVDA", "--said", "no symbol here",
                "--consent", "yes")[0] == 1
    assert finn("list", "add", "priority", "NVDA",
                "--said", "run finn list add priority NVDA", "--consent", "yes")[0] == 1
    assert not feeder.exists() or feeder.read_text() == ""


def test_a_feeder_failure_changes_nothing_and_is_named(fhome, feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    script = json.loads((fhome / "config.json").read_text())["local_clis"]["datafeeder"]["bin"]
    with open(script, "w") as f:
        f.write("#!/bin/sh\nexit 2\n")
    code, out, err = finn("list", "add", "priority", "NVDA",
                          "--said", "NVDA", "--consent", "yes")
    assert code == 1 and "datafeeder" in err and "exit 2" in err
    assert w7_rows(fhome, "list_changes") == []


def test_missing_local_clis_block_refuses_with_the_reason(fhome, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    code, out, err = finn("list", "add", "priority", "NVDA",
                          "--said", "NVDA", "--consent", "yes")
    assert code == 1 and "local_clis" in err


def test_approval_log_failure_runs_nothing(fhome, feeder, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "operator")
    from finn import w7 as w7mod
    monkeypatch.setattr(w7mod.W7, "append_approval",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    code, out, err = finn("list", "add", "priority", "NVDA",
                          "--said", "NVDA", "--consent", "yes")
    assert code == 1 and "fail closed" in err
    assert not feeder.exists() or feeder.read_text() == ""


def test_watch_commands_are_not_in_the_matrix():
    assert "watch add" not in roles.COMMANDS and "watch rm" not in roles.COMMANDS
    assert "list add" in roles.GROUPS["operator"] and "list add" in roles.WRITES
    assert "list add" not in roles.GROUPS["reader"]
