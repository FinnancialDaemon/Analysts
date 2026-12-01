"""The times DataFeeder is down: a lock and a guaranteed restart.

DataFeeder has a single writer, so `analysts ticker lookup`, the earnings
filter and `analysts earnings refresh` stop it, fetch, and start it again.
Two guards live here:

- `lock`: one such job at a time per Analysts instance (a file lock beside
  `analysts.db`). A lookup holds it for its pause; a refresh for its whole run
  (minutes). The waker waits while it is held, so no model wake starts while
  its data service is down; it holds it `shared` from that check until the
  launch is written to its audit, so a job that starts then sees the wake.
- `paused`: stops DataFeeder and ALWAYS starts it again, also when the command
  is killed (SIGTERM, SIGHUP, Ctrl-C): the first signal interrupts the work,
  further ones are ignored until the restart has run. A start that fails is
  tried once more, START_RETRY_S later. SIGKILL cannot be caught.
"""
import fcntl
import signal
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "feeder.lock"
SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
SHARED_WAIT_S = 5.0     # longest `lock` waits for shared holders (they hold it for milliseconds)
SHARED_RETRY_S = 0.05
START_RETRY_S = 3.0     # before the second try of a `findaemon start data` that failed


class Interrupted(BaseException):
    """A signal arrived while DataFeeder was stopped."""


def lock_path(db_path) -> Path:
    return Path(db_path).parent / "run" / LOCK_NAME


def _take(fh) -> bool:
    """The exclusive lock, or False when another job holds it. Shared holders (the waker's launch, a `busy` probe) are waited out."""
    deadline = time.monotonic() + SHARED_WAIT_S
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False                    # another job holds it
        fcntl.flock(fh, fcntl.LOCK_UN)
        if time.monotonic() >= deadline:
            return False
        time.sleep(SHARED_RETRY_S)


@contextmanager
def lock(db_path):
    """Yields True when this process now holds the lock, False when another
    job does (never waits for another job)."""
    path = lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        if not _take(fh):
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def shared(db_path):
    """Yields True while no job holds the lock and none can take it, False when one holds it (never waits)."""
    path = lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def busy(db_path) -> bool:
    """Is the lock held? False when nothing ever took it. Reads only: it never
    creates or writes the file, and its shared probe does not stop another
    probe."""
    try:
        fh = open(lock_path(db_path))
    except FileNotFoundError:
        return False
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def _interrupt(signum, frame):
    for s in SIGNALS:
        signal.signal(s, signal.SIG_IGN)
    raise Interrupted(signal.Signals(signum).name)


def ignore_signals():
    """After an interrupt: nothing may cut off the record of it."""
    if threading.current_thread() is threading.main_thread():
        for s in SIGNALS:
            signal.signal(s, signal.SIG_IGN)


@contextmanager
def trapped():
    """For the whole block, SIGTERM, SIGHUP and Ctrl-C raise `Interrupted`
    instead of killing the process (main thread only)."""
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {s: signal.signal(s, _interrupt) for s in SIGNALS}
    try:
        yield
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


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
            if code != 0:
                time.sleep(START_RETRY_S)
                code, out, err = run_cmd([findaemon, "start", "data"])
            state["restarted"] = code == 0
            if code != 0:
                state["start_error"] = _output(code, out, err,
                                               "findaemon start data")
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
