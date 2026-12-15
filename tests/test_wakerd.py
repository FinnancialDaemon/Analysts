"""The waker process against a fake loopback hub: cursor discipline, reconnects, errors, secrets. No LLM, no real hub (see test_waker_e2e)."""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from analysts import cli, wakerd
from analysts.clock import Clock
from analysts.config import get_instance
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from analysts.waker import Engine, run_launcher


def waker_run_launcher(argv, prompt, *, wake_id, profile, stop=None):
    return run_launcher(argv, prompt, wake_id=wake_id, profile=profile, stop=stop)

pytestmark = pytest.mark.unit
TOKEN = "waker-token-SECRET-abc123"


class FakeHub:
    def __init__(self, token=TOKEN):
        self.token, self.events, self.cursor, self.requests = token, [], 0, []
        self.stream_status = []          # statuses to answer the next stream opens with (0 = normal)
        self.ack_status = []
        self.drop_first = 0              # close the first N connections without an answer
        self.drop_stream_after = None    # close a stream after sending this many events (once)
        self.ignore_last_event_id = False
        self.stopping = False
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _auth(self):
                return self.headers.get("Authorization") == f"Bearer {hub.token}"

            def _json(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _gate(self):
                hub.requests.append((time.monotonic(), self.command, self.path.split("?")[0], self.headers.get("Last-Event-ID"), self._auth()))
                if hub.drop_first > 0:
                    hub.drop_first -= 1
                    self.connection.close()
                    return False
                if not self._auth():
                    self._json(401, {"code": "unauthorized", "reason": "bad token"})
                    return False
                return True

            def do_GET(self):
                if not self._gate():
                    return
                path = self.path.split("?")[0]
                if path == "/v1/cursor":
                    return self._json(200, {"consumer": "waker", "last_id": hub.cursor, "max_id": max([e["id"] for e in hub.events], default=0)})
                if path != "/v1/events/stream":
                    return self._json(404, {"code": "not_found"})
                if hub.stream_status:
                    st = hub.stream_status.pop(0)
                    if st:
                        return self._json(st, {"code": "too_many_failures" if st == 429 else "unprocessable"})
                top = max([e["id"] for e in hub.events], default=0)
                raw = self.headers.get("Last-Event-ID")
                after = 0 if (hub.ignore_last_event_id or raw is None) else int(raw)
                if after > top:
                    return self._json(422, {"code": "unprocessable", "reason": "after is beyond the newest event"})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    self.wfile.write(b"retry: 3000\n: connected\n\n")
                    pos, sent = after, 0
                    while not hub.stopping:
                        for e in [e for e in list(hub.events) if e["id"] > pos]:
                            self.wfile.write(f"id: {e['id']}\ndata: {json.dumps(e)}\n\n".encode())
                            self.wfile.flush()
                            pos, sent = e["id"], sent + 1
                            if hub.drop_stream_after is not None and sent >= hub.drop_stream_after:
                                hub.drop_stream_after = None
                                return
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def do_POST(self):
                if not self._gate():
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if hub.ack_status:
                    st = hub.ack_status.pop(0)
                    if st:
                        return self._json(st, {"code": "x"})
                last = body.get("last_id")
                if not isinstance(last, int) or last < hub.cursor or last > max([e["id"] for e in hub.events], default=0):
                    return self._json(422, {"code": "unprocessable", "reason": "cursor cannot move backwards or past the end"})
                hub.cursor = last
                self._json(200, {"consumer": "waker", "last_id": last})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def publish(self, *evs):
        for e in evs:
            self.events.append(e)

    def close(self):
        self.stopping = True
        self.server.shutdown()
        self.server.server_close()


def ev(eid, kind="message", topic="idea", text="look at NVDA"):
    payload = {"topic": topic, "text": text, "origin": "user"} if kind == "message" else {"ts": "2026-11-10", "timeframe": "1d"}
    return {"id": eid, "source": "manual" if kind == "message" else "datafeeder", "kind": kind, "subject": "NVDA", "ref": f"r{eid}",
            "event_time": "2026-11-10T15:00:00Z", "ingest_time": "2026-11-10T15:00:01Z", "payload": payload}


def wait_for(cond, timeout=6.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def hub():
    h = FakeHub()
    yield h
    h.close()


@pytest.fixture
def store(tmp_path):
    s = AnalystStore(tmp_path / "w.db", Clock())
    for k, v in (("debounce_seconds", 0), ("max_wakes_per_hour", 100), ("max_wakes_per_day", 100), ("wake_cost_cents", 1), ("max_daily_cost_usd", 100)):
        s.set_setting(k, v, actor="person")
    s.set_config("launcher.analyst", ["/bin/true"])
    s.add_rule({"match": {"topic": "idea"}, "profile": "analyst", "template": "user_idea"})
    yield s
    s.close()


class Run:
    """A Waker in a thread with its own store connection (as the real process has) and a recording launcher."""

    def __init__(self, store, hub, launch=None, **kw):
        self.prompts, self.gate, self.log, self.w = [], None, [], None
        self.path, self.hub, self.kw, self.launch = store.path, hub, kw, launch
        self.ready = threading.Event()
        self.t = threading.Thread(target=self._main, daemon=True)

    def _launcher(self, argv, prompt, *, wake_id, profile, stop=None):
        self.prompts.append(prompt)
        if self.gate:
            self.gate.wait(10)
        return 0, ""

    def _main(self):
        store = AnalystStore(self.path, Clock())
        self.w = wakerd.Waker(store, Clock(), wakerd.Hub(self.hub.url, TOKEN), out=self.log.append, tick=0.02, backoff_base=0.05,
                              backoff_max=0.2, lockout_backoff=0.4, **self.kw)
        self.w.engine = Engine(store, Clock(), self.launch or self._launcher, stop=self.w.stop)
        self.ready.set()
        self.w.run()
        store.close()

    def __enter__(self):
        self.t.start()
        assert self.ready.wait(5)
        return self

    def __exit__(self, *exc):
        self.w.stop.set()
        self.t.join(5)
        assert not self.t.is_alive()


# ---- cursor discipline -------------------------------------------------------------------------------------------------
def test_ack_is_sent_only_after_the_wake_was_handled(store, hub):
    hub.publish(ev(1))
    with Run(store, hub) as r:
        r.gate = threading.Event()
        assert wait_for(lambda: len(r.prompts) == 1)
        time.sleep(0.4)
        assert hub.cursor == 0                                    # the launcher is still running: not handled, not acked
        r.gate.set()
        assert wait_for(lambda: hub.cursor == 1)


def test_events_no_rule_matches_and_skipped_wakes_are_acked_too(store, hub):
    store.set_setting("max_wakes_per_hour", 1, actor="person")
    hub.publish(ev(1, kind="bar"), ev(2), ev(3))                  # 1 ignored, 2 wakes, 3 skipped (hourly cap)
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 3)
    assert len(r.prompts) == 1
    assert [x["decision"] for x in store.audit_rows() if x["decision"] in ("ignored", "woke", "skipped")] == ["ignored", "woke", "skipped"]


def test_unset_politics_wake_nothing_yet_the_cursor_moves(store, hub):
    store.db.execute("DELETE FROM waker_config WHERE name='launcher.analyst'")
    hub.publish(ev(1))
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 1)
    assert r.prompts == [] and "launcher" in store.audit_rows()[-1]["reason"]


def test_a_pending_batch_blocks_the_ack_until_it_is_woken(store, hub):
    store.set_setting("debounce_seconds", 1, actor="person")
    hub.publish(ev(1))
    with Run(store, hub) as r:
        assert wait_for(lambda: len(r.w.engine.groups) == 1)
        time.sleep(0.5)
        assert hub.cursor == 0 and r.prompts == []
        assert wait_for(lambda: hub.cursor == 1, timeout=4)
    assert len(r.prompts) == 1


def test_the_cursor_is_read_at_start_and_the_stream_resumes_from_it(store, hub):
    hub.publish(ev(1), ev(2))
    hub.cursor = 1
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 2)
    assert len(r.prompts) == 1 and "id 2" in r.prompts[0] and "id 1 " not in r.prompts[0]
    assert [q[3] for q in hub.requests if q[2] == "/v1/events/stream"][0] == "1"


def test_reconnect_sends_last_event_id_and_duplicate_delivery_wakes_once(store, hub):
    hub.publish(ev(1), ev(2))
    hub.drop_stream_after = 2
    hub.ignore_last_event_id = True                               # the hub replays everything again: duplicates
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 2)
        hub.publish(ev(3))
        assert wait_for(lambda: hub.cursor == 3)
    streams = [q for q in hub.requests if q[2] == "/v1/events/stream"]
    assert len(streams) >= 2 and streams[1][3] == "2"
    ids = [int(p.split("- id ")[1].split(" ")[0]) for p in r.prompts]
    assert sorted(ids) == [1, 2, 3] or ids.count(1) == 1                # every event woke exactly once
    assert sum(p.count("- id 1 ") for p in r.prompts) == 1 and sum(p.count("- id 2 ") for p in r.prompts) == 1


def test_a_wiped_hub_422_resets_the_position_audits_it_and_replays_the_new_events(store, hub):
    hub.cursor = 5                                                # the stored cursor is ahead of an empty hub
    with Run(store, hub) as r:
        assert wait_for(lambda: any(x["reason"].startswith("cursor_reset") for x in store.audit_rows()))
        hub.publish(ev(1), ev(2))
        assert wait_for(lambda: len(r.prompts) >= 1 and "id 2" in "".join(r.prompts))
        time.sleep(0.4)
    posts = [q for q in hub.requests if q[1] == "POST"]
    assert len(posts) <= 3                                        # the refused backward ack does not loop hot


def test_429_lockout_backs_off_instead_of_retrying_hot(store, hub):
    hub.stream_status = [429, 429]
    hub.publish(ev(1))
    with Run(store, hub) as r:
        time.sleep(0.3)
        assert len([q for q in hub.requests if q[2] == "/v1/events/stream"]) == 1      # one attempt, then a wait of lockout_backoff (0.4 s)
        assert wait_for(lambda: hub.cursor == 1, timeout=6)
    assert any("429" in line for line in r.log)


def test_a_rejected_token_backs_off_and_wakes_nothing(store, hub):
    hub.token = "another-token"
    hub.publish(ev(1))
    with Run(store, hub) as r:
        time.sleep(0.7)
    assert r.prompts == [] and hub.cursor == 0
    assert len(hub.requests) <= 3
    assert not any(TOKEN in line for line in r.log)


def test_hub_down_is_retried_with_growing_backoff_then_recovers(store, hub):
    hub.drop_first = 3
    hub.publish(ev(1))
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 1)
    times = [q[0] for q in hub.requests[:4]]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert gaps[0] >= 0.04 and gaps[1] >= 0.09 and gaps[2] >= 0.19    # 0.05, 0.1, 0.2 s: doubling up to the cap


def test_a_failed_ack_is_retried_later_and_events_are_not_woken_twice(store, hub):
    hub.ack_status = [500, 500]
    hub.publish(ev(1))
    with Run(store, hub) as r:
        assert wait_for(lambda: hub.cursor == 1)
    assert len(r.prompts) == 1


def test_skip_backlog_moves_the_cursor_to_the_newest_event_and_audits_it(store, hub):
    hub.publish(ev(1), ev(2))
    with Run(store, hub, skip_backlog=True) as r:
        assert wait_for(lambda: hub.cursor == 2)
        hub.publish(ev(3))
        assert wait_for(lambda: hub.cursor == 3)
    assert len(r.prompts) == 1 and "id 3" in r.prompts[0]
    assert any(x["reason"].startswith("skipped_backlog") for x in store.audit_rows())


def test_pause_while_running_skips_new_events(store, hub):
    with Run(store, hub) as r:
        hub.publish(ev(1))
        assert wait_for(lambda: len(r.prompts) == 1)
        store.set_config("paused", True)
        hub.publish(ev(2))
        assert wait_for(lambda: hub.cursor == 2)
    assert len(r.prompts) == 1 and store.audit_rows()[-1]["reason"] == "paused"


def test_a_scan_queued_while_running_is_picked_up(store, hub):
    with Run(store, hub) as r:
        store.enqueue_scan()
        assert wait_for(lambda: len(r.prompts) == 1)
    assert "daily scan" in r.prompts[0]


# ---- the token and secrets --------------------------------------------------------------------------------------------
def test_the_token_never_reaches_the_db_log_prompt_launcher_env_or_argv(store, hub, tmp_path):
    out = tmp_path / "launched.txt"
    script = tmp_path / "launch.py"
    script.write_text("import os, sys\nopen(sys.argv[1], 'w').write(repr(sys.argv) + repr(dict(os.environ)) + sys.stdin.read())\n")
    store.set_config("launcher.analyst", [sys.executable, str(script), str(out)])
    hub.publish(ev(1))
    with Run(store, hub, launch=waker_run_launcher) as r:
        assert wait_for(lambda: hub.cursor == 1 and out.exists())
    log = r.log
    assert TOKEN not in out.read_text()
    db_bytes = b"".join(p.read_bytes() for p in tmp_path.glob("w.db*"))
    assert TOKEN.encode() not in db_bytes
    assert not any(TOKEN in line for line in log)
    assert TOKEN not in json.dumps(store.audit_rows())


def test_token_file_must_be_mode_600_and_errors_do_not_show_the_token(tmp_path):
    f = tmp_path / "t.token"
    f.write_text(TOKEN + "\n")
    f.chmod(0o644)
    with pytest.raises(AnalystsError, match="chmod 600") as e:
        wakerd.read_token(f)
    assert TOKEN not in str(e.value)
    f.chmod(0o600)
    assert wakerd.read_token(f) == TOKEN
    f.write_text("two words")
    with pytest.raises(AnalystsError):
        wakerd.read_token(f)
    with pytest.raises(AnalystsError):
        wakerd.read_token(tmp_path / "missing")


@pytest.mark.parametrize("url", ["http://192.0.2.1:8704", "http://example.com:8704", "https://127.0.0.1:8704", "http://127.0.0.1"])
def test_only_loopback_http_hubs_are_accepted(url):
    with pytest.raises(AnalystsError):
        wakerd.Hub(url, TOKEN)


# ---- the process ------------------------------------------------------------------------------------------------------
def test_run_refuses_a_second_waker_and_removes_its_pidfile(tmp_path, store, hub):
    inst = get_instance("paper", tmp_path / "home")
    inst.run_dir.mkdir(parents=True)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        inst.pidfile.write_text(str(sleeper.pid))
        log = []
        assert wakerd.run_foreground(inst, store, Clock(), wakerd.Hub(hub.url, TOKEN), log.append, handle_signals=False) == 1
        assert "already runs" in log[0]
    finally:
        sleeper.kill()
        sleeper.wait()
    inst.pidfile.write_text("999999")                              # stale: ignored and replaced
    assert wakerd.read_pid(inst) is None and not inst.pidfile.exists()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux /proc/<pid>/stat zombie state"
)
def test_pid_alive_treats_linux_zombie_as_stopped():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
        assert not wakerd.pid_alive(proc.pid)
    finally:
        proc.wait()


def test_start_status_stop_use_a_pidfile_sigterm_and_log_no_secret(tmp_path, hub):
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    tok = home / "secrets" / "eventhub.token"
    tok.write_text(TOKEN)
    tok.chmod(0o600)
    env = {**os.environ, "ANALYSTS_HOME": str(home), "EVENTHUB_PORT": str(hub.port)}
    base = [sys.executable, "-m", "analysts", "--instance", "paper"]
    run = lambda *a: subprocess.run(base + list(a), capture_output=True, text=True, env=env, timeout=60)
    assert json.loads(run("waker", "status").stdout)["running"] is False
    started = run("waker", "start")
    assert started.returncode == 0, started.stderr + started.stdout
    inst = get_instance("paper", home)
    try:
        st = json.loads(run("waker", "status").stdout)
        assert st["running"] is True and st["pid"] == int(inst.pidfile.read_text())
        assert run("waker", "start").returncode == 1                # a second one is refused
    finally:
        stopped = run("waker", "stop")
    assert stopped.returncode == 0 and not inst.pidfile.exists()
    assert json.loads(run("waker", "status").stdout)["running"] is False
    log = inst.logfile.read_text()
    assert "waker up" in log and "waker stopped" in log and TOKEN not in log + started.stdout + started.stderr + stopped.stdout


def test_run_without_a_token_file_fails_cleanly(tmp_path):
    env = {**os.environ, "ANALYSTS_HOME": str(tmp_path / "home")}
    r = subprocess.run([sys.executable, "-m", "analysts", "waker", "run"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 1 and "token file" in r.stderr


def test_waker_modules_are_standard_library_only_and_do_not_import_eventhub():
    code = ("import sys\nclass B:\n    def find_spec(self, n, p=None, t=None):\n        if n.split('.')[0] in ('mcp','httpx','eventhub'): raise ImportError(n)\n"
            "sys.meta_path.insert(0, B())\nimport analysts.cli, analysts.waker, analysts.wakerd, analysts.waker_store\nprint('ok')\n")
    src = str(Path(__file__).resolve().parents[1] / "src")
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env={"PYTHONPATH": src})
    assert r.stdout.strip() == "ok", r.stderr


# ---- `waker run` as a systemd ExecStart: foreground, exit 0 on SIGTERM/SIGINT, pidfile gone, no secret in the output ---------
def _foreground(tmp_path, port, sig):
    import signal as _signal
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    tok = home / "secrets" / "waker.token"
    tok.write_text(TOKEN)
    tok.chmod(0o600)
    env = {**os.environ, "ANALYSTS_HOME": str(home), "EVENTHUB_PORT": str(port)}
    inst = get_instance("paper", home)
    p = subprocess.Popen([sys.executable, "-m", "analysts", "--instance", "paper", "waker", "run", "--token-file", str(tok)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, env=env)
    try:
        assert wait_for(lambda: inst.pidfile.exists(), timeout=15)
        assert p.poll() is None                                  # stays in the foreground
        time.sleep(0.5)
        p.send_signal(getattr(_signal, sig))
        t0 = time.monotonic()
        out, err = p.communicate(timeout=15)
        return p.returncode, time.monotonic() - t0, out, err, inst
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_waker_run_exits_zero_on_a_signal_with_a_live_hub(tmp_path, hub, sig):
    code, took, out, err, inst = _foreground(tmp_path, hub.port, sig)
    assert code == 0 and took < 10, (out, err)
    assert "waker up" in out and "waker stopped" in out and TOKEN not in out + err
    assert not inst.pidfile.exists()


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_waker_run_exits_zero_on_a_signal_while_the_hub_is_down(tmp_path, sig):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                                    # nothing listens: the waker is in its reconnect backoff
    code, took, out, err, inst = _foreground(tmp_path, port, sig)
    assert code == 0 and took < 10, (out, err)
    assert "waker stopped" in out and TOKEN not in out + err and not inst.pidfile.exists()
