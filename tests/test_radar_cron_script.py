"""daily_after_close.sh with a temp HOME and stub commands (no real Postgres, feeder, notification or radar)."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).parents[1] / "deploy/launchers/daily_after_close.sh"


def _exe(p, body):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/usr/bin/env bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def _env(tmp_path, pg=True, feeder=True, radar_rc=0):
    home, stubs = tmp_path / "home", tmp_path / "stubs"
    _exe(stubs / "pg_isready", f"exit {0 if pg else 2}\n")
    _exe(stubs / "curl", f"exit {0 if feeder else 7}\n")
    _exe(stubs / "osascript", f'echo "$@" >> "{tmp_path}/notified"\n')
    _exe(home / "FinnancialDaemon/Analysts/.venv/bin/analysts",
         f'echo "$@" >> "{tmp_path}/analysts_calls"\n'
         'case "$*" in *"radar run"*) echo \'{"radar": "json-payload"}\'; exit %d;; *"radar digest"*) echo "DIGEST BODY"; exit 0;; esac\n' % radar_rc)
    _exe(home / "FinnancialDaemon/Registrar/scripts/nightly.sh", f'echo ran > "{tmp_path}/nightly_ran"\n')
    cfg = home / ".analysts/config"
    cfg.mkdir(parents=True)
    (cfg / "launchers.env").write_text(
        f"ANALYSTS_BIN={home}/FinnancialDaemon/Analysts/.venv/bin/analysts\n"
        f"REGISTRAR_SRC={home}/FinnancialDaemon/Registrar\n")
    return {"HOME": str(home), "PATH": f"{stubs}:/usr/bin:/bin"}, home


def _run(env):
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)


def test_script_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_healthy_run_writes_json_per_day_keeps_the_log_small_and_the_digest(tmp_path):
    env, home = _env(tmp_path)
    r = _run(env)
    assert r.returncode == 0
    logs = home / ".analysts/logs"
    log = (logs / "daily_after_close.log").read_text()
    assert "radar run ok" in log and "nightly ok" in log and "json-payload" not in log
    days = list(logs.glob("radar_run_????????.json"))
    assert len(days) == 1 and "json-payload" in days[0].read_text()
    assert (logs / "radar_digest_latest.txt").read_text().strip() == "DIGEST BODY"
    assert (logs / "radar_digest_last_good.txt").read_text().strip() == "DIGEST BODY"
    assert (tmp_path / "nightly_ran").exists() and not (tmp_path / "notified").exists()


@pytest.mark.parametrize("pg,feeder,named", [(True, False, "datafeeder"), (False, True, "postgres"), (False, False, "datafeeder, postgres")])
def test_a_dependency_down_is_reported_loudly_and_nothing_is_started(tmp_path, pg, feeder, named):
    env, home = _env(tmp_path, pg=pg, feeder=feeder)
    logs = home / ".analysts/logs"
    logs.mkdir(parents=True)
    (logs / "radar_digest_last_good.txt").write_text("OLD GOOD\n")
    r = _run(env)
    assert r.returncode != 0
    log = (logs / "daily_after_close.log").read_text()
    assert f"radar run FAILED: dependency down ({named})" in log
    assert f"dependency down ({named})" in (tmp_path / "notified").read_text()
    assert "radar not run: dependency down" in (logs / "radar_digest_latest.txt").read_text()
    assert (logs / "radar_digest_last_good.txt").read_text() == "OLD GOOD\n"            # the last good digest is untouched
    calls = tmp_path / "analysts_calls"
    assert "radar" not in (calls.read_text() if calls.exists() else "")      # radar not even started (only the DB-only expire-due clock runs)
    assert not list(logs.glob("radar_run_*.json"))
    assert (tmp_path / "nightly_ran").exists() == pg                                    # nightly needs only Postgres
    if not pg:
        assert "nightly SKIPPED: postgres down" in log


def test_a_failing_radar_run_exits_non_zero_but_the_nightly_still_runs(tmp_path):
    env, home = _env(tmp_path, radar_rc=3)
    r = _run(env)
    assert r.returncode != 0
    assert "radar run FAILED (exit 3" in (home / ".analysts/logs/daily_after_close.log").read_text()
    assert (tmp_path / "nightly_ran").exists()


@pytest.mark.parametrize("configured,base", [
    (None, "http://127.0.0.1:8703"),
    ("http://127.0.0.1:9999", "http://127.0.0.1:9999"),
    ("http://127.0.0.1:9999/", "http://127.0.0.1:9999"),
    ("http://127.0.0.1:9999/v1", "http://127.0.0.1:9999"),
    ("http://127.0.0.1:9999/v1/", "http://127.0.0.1:9999"),
])
def test_nightly_gets_the_versioned_address_and_the_health_check_asks_it_once(tmp_path, configured, base):
    # the Registrar reads DATAFEEDER_URL as the API base (it ends in /v1); launchers.env holds the address without it
    env, home = _env(tmp_path)
    _exe(tmp_path / "stubs" / "curl", f'echo "$@" >> "{tmp_path}/curl_args"\nexit 0\n')
    _exe(home / "FinnancialDaemon/Registrar/scripts/nightly.sh", f'echo "$DATAFEEDER_URL" > "{tmp_path}/nightly_url"\n')
    if configured:
        with open(home / ".analysts/config/launchers.env", "a") as f:
            f.write(f"DATAFEEDER_URL={configured}\n")
    assert _run(env).returncode == 0
    assert (tmp_path / "nightly_url").read_text().strip() == f"{base}/v1"
    assert (tmp_path / "curl_args").read_text().split()[-1] == f"{base}/v1/health"
