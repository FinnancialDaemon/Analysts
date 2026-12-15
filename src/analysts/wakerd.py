"""The waker process: consumes the EventHub stream over loopback HTTP and drives `waker.Engine` (docs/analyst.md section 15).

Standard library only, no import of EventHub. The consumer token (scope read,ack) is read from a mode-600 file, sent only to 127.0.0.1 in the
Authorization header, and never printed, logged, stored or placed in argv or the launcher's environment. Cursor discipline: the position
is the hub's stored cursor at start, then the last id received (Last-Event-ID on every reconnect); `POST /v1/cursor` is sent only for the
engine's watermark, i.e. after every earlier event was woken, deliberately skipped or ignored. 422 on connect (the hub was wiped) resets the
position and is audited; 429 and 401/403 back off for at least a minute (failed attempts count toward the hub's lockout); a hub that is down
is retried with exponential backoff, never hot.
"""
import http.client
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import timezone
from urllib.parse import urlsplit

from analysts import waker
from analysts.config import assert_private_hub
from analysts.errors import AnalystsError

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
BACKOFF_BASE, BACKOFF_MAX, LOCKOUT_BACKOFF = 1.0, 60.0, 60.0
HEARTBEAT_S = 15
START_WAIT_S, STOP_WAIT_S = 10, 30


class HubError(Exception):
    """A hub answer or a network failure. `status` is the HTTP status (0 = unreachable); the text never carries the token."""

    def __init__(self, status, code=""):
        self.status, self.code = status, code
        super().__init__(f"hub status {status} {code}".strip())


def read_token(path):
    p = os.fspath(path)
    try:
        st = os.stat(p)
        if st.st_mode & 0o077:
            raise AnalystsError("the eventhub token file must not be readable by group or others (chmod 600)")
        token = open(p).read().strip()
    except OSError:
        raise AnalystsError("cannot read the eventhub token file") from None
    if not token or any(c.isspace() or ord(c) < 32 for c in token):
        raise AnalystsError("the eventhub token file must hold one token")
    return token


class Hub:
    """HTTP to the hub on loopback only: no proxy, no redirects, a fixed header."""

    def __init__(self, url, token, timeout=5.0):
        u = urlsplit(url)
        if u.scheme != "http" or u.hostname not in LOOPBACK or not u.port:
            raise AnalystsError("the hub URL must be http://127.0.0.1:PORT (loopback only)")
        self.host, self.port, self.token, self.timeout = u.hostname, u.port, token, timeout

    def _conn(self, timeout=None):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)

    def _headers(self, extra=None):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json", **(extra or {})}

    def request(self, method, path, body=None):
        if method != "GET":
            assert_private_hub(f"http://{self.host}:{self.port}")      # the cursor ack and any write: private hub only (design.md WR3)
        conn = self._conn()
        try:
            headers = self._headers({"Content-Type": "application/json"} if body is not None else None)
            conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            r = conn.getresponse()
            raw = r.read(65536)
            try:
                data = json.loads(raw) if raw else {}
            except ValueError:
                data = {}
            if r.status != 200:
                code = data.get("code", "") if isinstance(data, dict) else ""
                raise HubError(r.status, code if isinstance(code, str) and len(code) < 40 else "")
            return data
        except (OSError, http.client.HTTPException):
            raise HubError(0, "unreachable") from None
        finally:
            conn.close()

    def cursor(self):
        return self.request("GET", "/v1/cursor")

    def ack(self, last_id):
        return self.request("POST", "/v1/cursor", {"last_id": last_id})

    def open_stream(self, last_id, read_timeout):
        conn = self._conn(read_timeout)
        try:
            conn.request("GET", "/v1/events/stream", headers=self._headers({"Accept": "text/event-stream", "Last-Event-ID": str(last_id)}))
            r = conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise HubError(0, "unreachable") from None
        if r.status != 200:
            code = ""
            try:
                body = json.loads(r.read(65536))
                code = body.get("code", "") if isinstance(body, dict) else ""
            except (ValueError, OSError):
                pass
            conn.close()
            raise HubError(r.status, code if isinstance(code, str) and len(code) < 40 else "")
        return conn, r


class Waker:
    def __init__(self, store, clock, hub, *, engine=None, out=None, tick=0.5, read_timeout=3 * HEARTBEAT_S,
                 backoff_base=BACKOFF_BASE, backoff_max=BACKOFF_MAX, lockout_backoff=LOCKOUT_BACKOFF, skip_backlog=False):
        self.store, self.clock, self.hub = store, clock, hub
        self.stop = threading.Event()
        self.engine = engine or waker.Engine(store, clock, stop=self.stop)
        self.out = out or (lambda text: None)
        self.tick, self.read_timeout, self.skip_backlog = tick, read_timeout, skip_backlog
        self.backoff_base, self.backoff_max, self.lockout_backoff = backoff_base, backoff_max, lockout_backoff
        self.acked = 0
        self._backoff = 0.0
        self._blocked_until = 0.0
        self._q = queue.Queue()
        self._gen = 0
        self._conn = None
        self._started = False

    # -- backoff
    def _fail(self, e, what):
        if e.status in (401, 403, 429):                  # refused: each failed attempt counts toward the hub's lockout, so wait long
            self._backoff = min(max(self._backoff * 2, self.lockout_backoff), max(900.0, self.lockout_backoff))
        else:
            self._backoff = min(max(self._backoff * 2, self.backoff_base), self.backoff_max)
        self._blocked_until = time.monotonic() + self._backoff
        self.out(f"{what}: hub status {e.status} {e.code}; retry in {self._backoff:.0f}s".replace("  ", " "))

    def _ok(self):
        self._backoff = 0.0
        self._blocked_until = 0.0

    # -- reader thread
    def _read(self, gen, conn, resp):
        try:
            self._q.put((gen, "connected", None))
            eid, data = None, []
            while not self.stop.is_set():
                line = resp.readline()
                if not line:
                    break
                line = line.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if data and eid is not None:
                        try:
                            ev = json.loads("\n".join(data))
                            if isinstance(ev, dict) and ev.get("id") == eid and isinstance(eid, int):
                                self._q.put((gen, "event", ev))
                        except ValueError:
                            pass
                    eid, data = None, []
                elif line.startswith(":"):
                    self._q.put((gen, "heartbeat", None))
                elif line.startswith("id:"):
                    try:
                        eid = int(line[3:].strip())
                    except ValueError:
                        eid = None
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())
            self._q.put((gen, "closed", None))
        except (OSError, http.client.HTTPException, ValueError):
            self._q.put((gen, "closed", None))
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _connect(self):
        self._gen += 1
        try:
            conn, resp = self.hub.open_stream(self.engine.seen, self.read_timeout)
        except HubError as e:
            if e.status == 422:
                self.store.audit("info", "cursor_reset:hub_position_behind_ours")
                self.out("the hub has fewer events than our position (wiped?); replaying from 0")
                self.engine.reset_position()
                self.acked = 0
                return
            self._fail(e, "stream")
            return
        self._conn = conn
        threading.Thread(target=self._read, args=(self._gen, conn, resp), daemon=True, name="waker-stream").start()

    def _drop(self):
        self._gen += 1
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.sock and conn.sock.shutdown(2)
            except OSError:
                pass
            conn.close()

    # -- cursor
    def _start_position(self):
        try:
            c = self.hub.cursor()
        except HubError as e:
            self._fail(e, "cursor")
            return False
        last = c.get("last_id", 0)
        if self.skip_backlog and c.get("max_id", 0) > last:
            self.store.audit("info", f"skipped_backlog:{last}->{c['max_id']}")
            last = c["max_id"]
            try:
                self.hub.ack(last)
            except HubError as e:
                self._fail(e, "ack")
                return False
        self.engine.seen = self.acked = last
        self._started = True
        self._ok()
        return True

    def _maybe_ack(self):
        mark = self.engine.watermark()
        if mark <= self.acked or time.monotonic() < self._blocked_until:
            return
        try:
            self.hub.ack(mark)
            self.acked = mark
            self._ok()
        except HubError as e:
            if e.status == 422:
                try:
                    self.acked = max(self.acked, self.hub.cursor().get("last_id", 0))
                except HubError:
                    pass
                self.store.audit("info", f"ack_refused:{mark}")
            self._fail(e, "ack")

    # -- main loop
    def run(self):
        reader_gen = None
        while not self.stop.is_set():
            if time.monotonic() >= self._blocked_until:
                if not self._started:
                    self._start_position()
                elif self._conn is None:
                    self._connect()
            try:
                gen, kind, ev = self._q.get(timeout=self.tick)
            except queue.Empty:
                gen = kind = ev = None
            if gen is not None and gen == self._gen:
                if kind == "connected":
                    self._ok()
                elif kind == "event":
                    self.engine.offer(ev)
                elif kind == "closed":
                    self._drop()
                    self._fail(HubError(0, "stream closed"), "stream")
            if self._started:
                self.engine.tick()
                self._maybe_ack()
        self._drop()


# ---- the process: pidfile, SIGTERM, start/stop/status (the feeders' conventions) -----------------------------------------
def _linux_zombie(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read()
    except OSError:
        return False
    i = raw.rfind(b")")
    return i >= 0 and raw[i + 2:i + 3] == b"Z"


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _linux_zombie(pid)
    return not _linux_zombie(pid)


def read_pid(instance):
    try:
        pid = int(instance.pidfile.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid_alive(pid):
        return pid
    instance.pidfile.unlink(missing_ok=True)
    return None


def make_out(clock, stream=None):
    def out(text):
        print(f"{clock.now().astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}", file=stream or sys.stdout, flush=True)
    return out


def run_foreground(instance, store, clock, hub, out, *, skip_backlog=False, handle_signals=True, **kw):
    """`waker run`: refuses when another waker of this instance runs; the pidfile is removed on every exit path. Returns the exit code."""
    existing = read_pid(instance)
    if existing is not None and existing != os.getpid():
        out(f"error: the waker already runs for instance {instance.name} (pid {existing})")
        return 1
    instance.run_dir.mkdir(parents=True, exist_ok=True)
    instance.pidfile.write_text(str(os.getpid()))
    w = Waker(store, clock, hub, out=out, skip_backlog=skip_backlog, **kw)
    if handle_signals:
        signal.signal(signal.SIGTERM, lambda *_: w.stop.set())
        signal.signal(signal.SIGINT, lambda *_: w.stop.set())
    try:
        out(f"waker up (instance {instance.name})")
        w.run()
        out("waker stopped")
        return 0
    finally:
        instance.pidfile.unlink(missing_ok=True)


def start(instance, token_file, out, extra=()):
    if read_pid(instance):
        out("the waker already runs")
        return 1
    instance.logs_dir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "analysts", "--home", str(instance.home), "--instance", instance.name, "waker", "run", *extra]
    if token_file:
        argv += ["--token-file", str(token_file)]
    with open(instance.logfile, "ab") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.time() + START_WAIT_S
    while time.time() < deadline:
        if proc.poll() is not None:
            out(f"error: the waker exited at start (code {proc.returncode}); see {instance.logfile}")
            return 1
        if read_pid(instance) == proc.pid:
            out(f"waker up (pid {proc.pid})")
            return 0
        time.sleep(0.1)
    out(f"error: the waker did not report within {START_WAIT_S}s; see {instance.logfile}")
    return 1


def stop(instance, out):
    pid = read_pid(instance)
    if pid is None:
        out("the waker is not running")
        return 0
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + STOP_WAIT_S
    while time.time() < deadline:
        if not pid_alive(pid):
            instance.pidfile.unlink(missing_ok=True)
            out("waker stopped")
            return 0
        time.sleep(0.1)
    out(f"error: pid {pid} did not stop within {STOP_WAIT_S}s")
    return 1
