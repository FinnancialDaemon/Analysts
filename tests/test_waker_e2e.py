"""One end-to-end run against the real EventHub daemon (its own venv, a free loopback port, a temp home). The launcher is a harmless script that
writes a file; no LLM runs. Skipped when the EventHub checkout is not next to this repo."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

EVENTHUB = Path(__file__).resolve().parents[2] / "EventHub" / ".venv" / "bin" / "eventhub"
pytestmark = [pytest.mark.skipif(not EVENTHUB.exists(), reason="EventHub checkout with its .venv is not next to this repo")]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_for(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def test_real_hub_message_wakes_the_launcher_acks_and_survives_a_restart(tmp_path, temp_home):
    hub_home, port = tmp_path / "hub", free_port()
    eh = lambda *a: subprocess.run([str(EVENTHUB), "--home", str(hub_home), "--port", str(port), *a], capture_output=True, text=True, timeout=60)
    assert eh("tokens", "create", "waker", "--scopes", "read,ack", "--ttl", "1d", "--file", str(hub_home / "waker.token")).returncode == 0
    assert eh("tokens", "create", "pub", "--scopes", "publish", "--source", "manual", "--ttl", "1d", "--file", str(hub_home / "pub.token")).returncode == 0
    token = (hub_home / "waker.token").read_text().strip()
    assert eh("start").returncode == 0
    send = lambda topic, text, ref: eh("send", topic, "--text", text, "--ref", ref, "--source", "manual", "--token-file", str(hub_home / "pub.token"))
    env = {**os.environ, "ANALYSTS_HOME": str(temp_home), "EVENTHUB_PORT": str(port)}
    an = lambda *a, **kw: subprocess.run([sys.executable, "-m", "analysts", "--instance", "paper", *a], capture_output=True, text=True, env=env, timeout=60, **kw)
    try:
        assert send("idea", "Is NVDA oversold after the gap?", "i1").returncode == 0           # published BEFORE the waker runs: caught up from the cursor
        assert send("other_topic", "no rule matches this one", "o1").returncode == 0
        (temp_home / "secrets").mkdir(exist_ok=True)
        tok = temp_home / "secrets" / "eventhub.token"
        tok.write_text(token)
        tok.chmod(0o600)

        launched = tmp_path / "launched"
        launched.mkdir()
        script = tmp_path / "launch.py"
        script.write_text("import os, sys, time\nopen(os.path.join(sys.argv[1], 'wake-' + os.environ['ANALYSTS_WAKE_ID'] + '.txt'), 'w').write(sys.stdin.read())\n")
        lens = tmp_path / "my-lens.txt"
        lens.write_text("Quality growth, ten session horizon.\n")
        for k, v in (("debounce_seconds", 1), ("max_wakes_per_hour", 10), ("max_wakes_per_day", 20), ("wake_cost_cents", 25), ("max_daily_cost_usd", 5)):
            assert an("settings", "set", k, str(v)).returncode == 0
        assert an("waker", "rules", "add", "--topic", "idea", "--profile", "analyst", "--template", "user_idea").returncode == 0
        assert an("waker", "rules", "add", "--topic", "analysis_request", "--profile", "analyst", "--template", "analysis_request").returncode == 0
        assert an("waker", "launcher", "set", "--", sys.executable, str(script), str(launched)).returncode == 0
        assert an("waker", "lens", "set", str(lens)).returncode == 0

        cursor = lambda: json.loads(urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/cursor", headers={"Authorization": f"Bearer {token}"}), timeout=5).read())
        started = an("waker", "start")
        assert started.returncode == 0, started.stdout + started.stderr
        assert wait_for(lambda: len(list(launched.iterdir())) == 1), an("waker", "audit").stdout
        prompt = next(launched.iterdir()).read_text()
        assert "origin: user | text: 'Is NVDA oversold after the gap?'" in prompt and "topic idea" in prompt
        assert "Quality growth, ten session horizon." in prompt and "my-lens" in prompt
        assert "no rule matches" not in prompt and "other_topic" not in prompt           # not even the ignored event's topic text
        assert wait_for(lambda: cursor()["last_id"] == cursor()["max_id"] == 2)           # the idea woke, the other one was ignored, both acked

        assert send("analysis_request", "Compare AMD and NVDA margins", "a1").returncode == 0     # live push
        assert wait_for(lambda: len(list(launched.iterdir())) == 2)
        assert wait_for(lambda: cursor()["last_id"] == 3)
        assert an("waker", "scan").returncode == 0
        assert wait_for(lambda: len(list(launched.iterdir())) == 3)
        assert "daily scan" in "".join(p.read_text() for p in launched.iterdir())

        assert an("waker", "stop").returncode == 0
        n = len(list(launched.iterdir()))
        assert an("waker", "start").returncode == 0                                       # restart: resumes at the cursor, nothing replays
        time.sleep(2.5)
        assert len(list(launched.iterdir())) == n
        decisions = [r["decision"] for r in json.loads(an("waker", "audit", "--limit", "100").stdout)["audit"]]
        assert decisions.count("woke") == 3 and decisions.count("launch") == 3 and "ignored" in decisions
    finally:
        an("waker", "stop")
        eh("stop")
    inst_dir = temp_home / "instances" / "paper"
    leaked = [p for p in inst_dir.rglob("*") if p.is_file() and token.encode() in p.read_bytes()]
    assert leaked == []
    assert not (inst_dir / "run" / "waker.pid").exists()
    assert token not in (hub_home / "instances" / "default" / "logs" / "eventhub.log").read_text()
