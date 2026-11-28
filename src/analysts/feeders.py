"""The one short time DataFeeder is down: a lock and a guaranteed restart.

DataFeeder has a single writer, so `analysts ticker lookup` and the earnings
filter stop it, fetch, and start it again. Two guards live here:

- `lock`: one such pause at a time per Analysts instance (a file lock beside
  `analysts.db`). The waker waits while it is held, so no model wake starts
  while its data service is down.
- `paused`: stops DataFeeder and ALWAYS starts it again, also when the command
  is killed (SIGTERM, SIGHUP, Ctrl-C): the first signal interrupts the work,
  further ones are ignored until the restart has run. SIGKILL cannot be caught.
"""
import fcntl
import signal
import threading
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "feeder.lock"
SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


class Interrupted(BaseException):
    """A signal arrived while DataFeeder was stopped."""


def lock_path(db_path) -> Path:
    return Path(db_path).parent / "run" / LOCK_NAME


@contextmanager
def lock(db_path):
    """Yields True when this process now holds the lock, False when another
    one does (never waits)."""
    path = lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def busy(db_path) -> bool:
    """Is a pause in progress? False when nothing ever took the lock."""
    if not lock_path(db_path).exists():
        return False
    with lock(db_path) as free:
        return not free


def _interrupt(signum, frame):
    for s in SIGNALS:
        signal.signal(s, signal.SIG_IGN)
    raise Interrupted(signal.Signals(signum).name)


def _output(code, out, err, what):
    return (out + "\n" + err).strip()[:300] or f"{what} exited {code}"


@contextmanager
def paused(run_cmd, findaemon, state):
    """Run the block with DataFeeder stopped. `state` (a dict) receives
    `stop_error`, `start_error` (None when fine) and `restarted`. The block
    must check `state["stop_error"]`: after a failed stop it may not write."""
    state.update(stop_error=None, start_error=None, restarted=False)
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {s: signal.signal(s, _interrupt) for s in SIGNALS}
    try:
        try:
            code, out, err = run_cmd([findaemon, "stop", "data"])
            if code != 0:
                state["stop_error"] = _output(code, out, err,
                                              "findaemon stop data")
            yield state
        finally:
            for s in previous:
                signal.signal(s, signal.SIG_IGN)
            code, out, err = run_cmd([findaemon, "start", "data"])
            state["restarted"] = code == 0
            if code != 0:
                state["start_error"] = _output(code, out, err,
                                               "findaemon start data")
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
