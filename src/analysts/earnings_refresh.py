"""`analysts earnings refresh` and `analysts earnings wait REF`: the one narrow
command with which the Operator, after asking the person, refreshes the
pre-earnings picks (decided 2026-11-27). No daily cap, no schedule.

A run takes minutes, longer than the Operator's command limit, so:

- `refresh` checks the settings and that nothing else holds the feeder lock or
  runs a wake, starts a worker in its own session, and returns its ref once the
  worker holds the lock.
- The worker keeps the lock for its whole run: stop DataFeeder, collect both
  earnings calendars (alphavantage, then nasdaq), start DataFeeder (also after
  a failure or a signal; SIGKILL cannot be caught), then run the filter of
  `earnings_picks`. Alpha Vantage failed: no filter run. Only Nasdaq failed:
  the filter runs and the run carries a warning (also when DataFeeder says it
  skipped its confirmation check on a calendar answer).
- It appends a `start` and a `finish` record to `earnings_refresh_log`.
- `wait` only reads: the records, whether the lock is held and whether the
  worker's process is alive.

The worker is `python -m analysts.earnings_refresh HOME INSTANCE REF`, not a
subcommand: no permission rule names it.
"""
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from functools import partial

from analysts import earnings_picks, feeders, study, thesis, ticker, wakerd
from analysts.clock import Clock
from analysts.config import get_instance
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore

COLLECT_DAYS_AHEAD = 28
CALENDAR_TIMEOUT_S = 600   # one calendar command (nasdaq: a request a day)
READY_WAIT_S = 60          # DataFeeder may answer a little after its start
READY_POLL_S = 2
START_WAIT_S = 30          # for the worker to confirm it holds the lock
START_POLL_S = 0.1
LOCK_TRIES = 20            # a probe of the lock lasts an instant
LOCK_RETRY_S = 0.1
DEFAULT_WAIT_S = 100       # under the Operator's 120 s command limit
MAX_WAIT_S = 590
WAIT_POLL_S = 2
ERRORS_KEPT = 5
LOG_NAME = "earnings_refresh.log"
REPAIR_COMMAND = "findaemon start data"
REF_RE = re.compile(r"^refresh-\d{8}T\d{6}Z-[0-9a-f]{6}\Z")
COUNTS = ("requests", "new", "revised", "unchanged", "moved", "skipped",
          "unconfirmed", "symbols_count")


def wait_command(ref):
    return f"analysts earnings wait {ref} --timeout {DEFAULT_WAIT_S}"


def refusal(instance, store):
    """Why no refresh may run at all (the result dict), or None. Checked
    before anything is stopped."""
    unset = earnings_picks.unset_settings(store)
    if unset:
        return {"status": "blocked", "reason": "unset:" + ",".join(unset),
                "person_command": " && ".join(
                    f"analysts settings set {n} VALUE" for n in unset)}
    if (store.get_setting("earnings_min_sessions")
            > store.get_setting("earnings_max_sessions")):
        return {"status": "blocked",
                "reason": "earnings_min_sessions_above_max",
                "person_command":
                    "analysts settings set earnings_max_sessions VALUE"}
    try:
        study.read_token(instance.token_file("datafeeder"))
    except AnalystsError as e:
        return {"status": "blocked", "reason": "datafeeder_token_unreadable",
                "detail": str(e)}
    return None


def _wake_busy(store, clock):
    if ticker.wake_in_progress(store, clock.now()):
        return {"status": "busy", "reason": "wake_in_progress"}
    return None


# ---- refresh: the command ------------------------------------------------
def spawn_worker(instance, ref):
    """The worker, detached: its own session, output to a log file."""
    instance.logs_dir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-P", "-m", "analysts.earnings_refresh",
            str(instance.home), instance.name, ref]
    with open(instance.logs_dir / LOG_NAME, "ab") as log:
        return subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True)


def start_refresh(instance, clock, *, spawn=None):
    """(exit code, result): refuse, or start the worker and confirm it."""
    store = AnalystStore(instance.db_path, clock)
    try:
        refused = refusal(instance, store)
        if refused:
            return 1, refused
        if feeders.busy(instance.db_path):
            for ref, start in store.open_earnings_refreshes():
                if _pid_alive(start.get("pid")):
                    return 1, {"status": "busy", "ref": ref,
                               "reason": "refresh_in_progress",
                               "next": wait_command(ref)}
            return 1, {"status": "busy", "reason": "lookup_in_progress"}
        busy = _wake_busy(store, clock)
        if busy:
            return 1, busy
        stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
        ref = f"refresh-{stamp}-{secrets.token_hex(3)}"
        proc = (spawn or spawn_worker)(instance, ref)
        return _confirm(instance, store, proc, ref)
    finally:
        store.close()


def _confirm(instance, store, proc, ref):
    deadline = time.monotonic() + START_WAIT_S
    while True:
        ended = proc.poll() is not None     # read before the records
        rows = store.earnings_refresh(ref)
        if "start" in rows:
            return 0, {"ref": ref, "status": "started", "finished": False,
                       "next": wait_command(ref)}
        if "finish" in rows:                # the worker refused
            row = rows["finish"]
            return 1, {**row["detail"], "ref": ref, "status": row["status"],
                       "finished": True}
        if ended:
            return 1, {"ref": ref, "status": "error",
                       "reason": "worker_exited_at_start",
                       "log": str(instance.logs_dir / LOG_NAME)}
        if time.monotonic() >= deadline:
            break
        time.sleep(START_POLL_S)
    proc.terminate()        # a worker that did stop DataFeeder restarts it
    return 1, {"ref": ref, "status": "error",
               "reason": "worker_not_confirmed", "next": wait_command(ref),
               "log": str(instance.logs_dir / LOG_NAME)}


# ---- the worker ----------------------------------------------------------
@contextmanager
def _hold(db_path):
    """The feeder lock, retried briefly: someone may be probing it."""
    for attempt in range(LOCK_TRIES):
        with feeders.lock(db_path) as held:
            if held or attempt == LOCK_TRIES - 1:
                yield held
                return
        time.sleep(LOCK_RETRY_S)


def _record(instance, clock, ref, event, status, detail):
    store = AnalystStore(instance.db_path, clock)
    try:
        store.record_earnings_refresh(ref, event, status, detail)
    finally:
        store.close()


def work(instance, clock, ref, *, runner=None, paths=None, get=None,
         sleep=None):
    """Run one refresh while holding the feeder lock; return the exit code."""
    with _hold(instance.db_path) as held:
        store = AnalystStore(instance.db_path, clock)
        try:
            refused = ({"status": "busy", "reason": "lookup_in_progress"}
                       if not held else
                       refusal(instance, store) or _wake_busy(store, clock))
        finally:
            store.close()
        if refused:
            _record(instance, clock, ref, "finish", refused.pop("status"),
                    refused)
            return 1
        detail = {}
        with feeders.trapped():
            try:
                _record(instance, clock, ref, "start", "running",
                        {"pid": os.getpid()})
                # closing the store drops a half-written transaction
                store = AnalystStore(instance.db_path, clock)
                try:
                    status = _refresh(
                        instance, store, clock, detail, runner=runner,
                        paths=paths, get=get, sleep=sleep or time.sleep)
                finally:
                    store.close()
            except feeders.Interrupted as e:
                status, detail["reason"] = "interrupted", str(e)
            except Exception as e:
                status = "error"
                detail["reason"] = ticker.scrub(
                    str(e) or type(e).__name__)[:500]
            feeders.ignore_signals()
            if detail.get("datafeeder_restarted") is False:
                detail["person_command"] = REPAIR_COMMAND
            _record(instance, clock, ref, "finish", status, detail)
        return 0 if status == "done" else 1


def _window_warnings(store, clock):
    today = thesis.ny_date(clock.now())
    last = thesis.add_weekdays(
        today.isoformat(), store.get_setting("earnings_max_sessions"))
    end = today + timedelta(days=COLLECT_DAYS_AHEAD)
    if last <= end:
        return []
    return [f"earnings_window_beyond_calendar:{last.isoformat()}"
            f":collected_to:{end.isoformat()}"]


def _collect(run_cmd, cfg, provider):
    """`datafeeder earnings collect --all` from one provider, summed up."""
    code, out, err = run_cmd([
        cfg["datafeeder_bin"],
        "--home", str(cfg["datafeeder_home"]),
        "--instance", str(cfg["datafeeder_instance"]),
        "--port", str(cfg["datafeeder_port"]),
        "earnings", "collect", "--all", "--days-back", "0",
        "--days-ahead", str(COLLECT_DAYS_AHEAD),
        "--provider", provider, "--json",
    ])
    report = None
    for line in reversed(out.splitlines()):
        if line.strip().startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                pass
            break
    if not isinstance(report, dict):
        report = {}
    errors = [str(e) for e in report.get("errors") or []]
    if not errors and (code != 0 or not report):
        errors = [(out + "\n" + err).strip()
                  or f"datafeeder exited {code}"]
    if not errors and not report.get("symbols_count"):
        errors = ["the provider returned no report in the window"]
    return {
        "ok": not errors,
        **{k: report.get(k) or 0 for k in COUNTS},
        "confirmation_skipped": ticker.scrub(
            report.get("confirmation_skipped"))[:300] or None,
        "error_count": len(errors),
        "errors": [ticker.scrub(e)[:300] for e in errors[:ERRORS_KEPT]],
    }


def _patient(get, sleep):
    """`get`, retried for up to READY_WAIT_S while DataFeeder does not answer
    (just started). After giving up once it asks only once per call, until
    an answer comes."""
    gave_up = []

    def patient(path, query=None):
        tries = 0 if gave_up else READY_WAIT_S // READY_POLL_S
        while True:
            try:
                answer = get(path, query)
            except AnalystsError:
                if tries <= 0:
                    gave_up.append(True)
                    raise
                tries -= 1
                sleep(READY_POLL_S)
            else:
                gave_up.clear()
                return answer
    return patient


def _refresh(instance, store, clock, detail, *, runner, paths, get, sleep):
    """The run itself; fills `detail` as it goes and returns the status."""
    cfg = paths or ticker.resolve_paths(instance)   # while DataFeeder runs
    run_cmd = runner or ticker.default_runner
    collect_cmd = runner or partial(
        ticker.default_runner, timeout=CALENDAR_TIMEOUT_S)
    if get is None:
        get = study.Feeder(
            instance.service_url("datafeeder"),
            study.read_token(instance.token_file("datafeeder")),
        ).get
    warnings = detail["warnings"] = _window_warnings(store, clock)
    calendar = detail["calendar"] = {}
    state = {}
    try:
        with feeders.paused(run_cmd, cfg["findaemon_bin"], state):
            if not state["stop_error"]:
                av = _collect(collect_cmd, cfg, "alphavantage")
                calendar["alphavantage"] = av
                if av["ok"]:
                    calendar["nasdaq"] = _collect(collect_cmd, cfg, "nasdaq")
    finally:
        if state:
            detail["datafeeder_restarted"] = state["restarted"]
    for key in ("start", "stop"):
        if state[f"{key}_error"]:
            msg = ticker.scrub(state[f"{key}_error"])[:200]
            detail["reason"] = f"{key}_data_failed: {msg}"
            return "error"
    if not calendar["alphavantage"]["ok"]:
        detail["reason"] = "alphavantage_failed"
        return "calendar_failed"
    nasdaq = calendar["nasdaq"]
    if not nasdaq["ok"]:    # market caps and estimate counts come from it
        warnings.append(
            f"nasdaq_calendar_partial:{nasdaq['error_count']}_errors"
            if nasdaq["symbols_count"] else "nasdaq_calendar_failed")
    # DataFeeder took an answer as cut short and marked nothing as gone
    warnings.extend(f"calendar_confirmation_skipped:{name}"
                    for name, report in calendar.items()
                    if report["confirmation_skipped"])

    pause = {}
    try:
        result = earnings_picks.run_earnings_filter(
            instance, store, clock, get=_patient(get, sleep),
            runner=run_cmd, paths=cfg, sleep=sleep, lock_held=True,
            pause_state=pause, extra_warnings=warnings)
    finally:
        if pause:
            detail["datafeeder_restarted"] = pause["restarted"]
            for w in ("stop", "start"):
                if pause[f"{w}_error"]:
                    msg = ticker.scrub(pause[f"{w}_error"])[:200]
                    warnings.append(f"stage2_{w}_failed:{msg}")
    detail.update(
        as_of=result["as_of"], data_date=result["data_date"],
        warnings=result["warnings"], picks=len(result["picks"]),
        scored=result["stage2_liquidity_survivors"],
        not_scored={k: len(v) for k, v in result["not_scored"].items()})
    return "done"


# ---- wait: reads only ----------------------------------------------------
def _pid_alive(pid):
    return isinstance(pid, int) and pid > 0 and wakerd.pid_alive(pid)


def _status(store, instance, clock, ref):
    rows = store.earnings_refresh(ref)
    if "finish" not in rows:
        if "start" not in rows:
            raise AnalystsError(f"unknown refresh ref {ref}")
        start = rows["start"]
        if (feeders.busy(instance.db_path)
                and _pid_alive(start["detail"].get("pid"))):
            elapsed = clock.now() - thesis.parse_time(start["at"])
            return {"ref": ref, "status": "running", "finished": False,
                    "started_at": start["at"],
                    "elapsed_seconds": int(elapsed.total_seconds())}
        rows = store.earnings_refresh(ref)   # it may have just finished
        if "finish" not in rows:
            return {"ref": ref, "status": "dead", "finished": True,
                    "started_at": start["at"],
                    "reason": "worker_ended_without_a_result",
                    "person_command": REPAIR_COMMAND}
    row = rows["finish"]
    result = {**row["detail"], "ref": ref, "status": row["status"],
              "finished": True, "finished_at": row["at"]}
    result.pop("pid", None)
    if "start" in rows:
        result["started_at"] = rows["start"]["at"]
    if row["status"] == "done":
        result["next"] = "analysts operator ideas --json"
    return result


def wait_refresh(instance, clock, ref, timeout, *, sleep=time.sleep):
    """(exit code, result) once the refresh is over or `timeout` passed."""
    if not REF_RE.match(ref):
        raise AnalystsError("the ref is the one `earnings refresh` printed "
                            "(refresh-...)")
    if not 0 <= timeout <= MAX_WAIT_S:
        raise AnalystsError(f"--timeout is 0 to {MAX_WAIT_S} seconds")
    store = AnalystStore.open_readonly(instance.db_path, clock)
    try:
        deadline = time.monotonic() + timeout
        while True:
            result = _status(store, instance, clock, ref)
            left = deadline - time.monotonic()
            if result["finished"] or left <= 0:
                break
            sleep(min(WAIT_POLL_S, left))
    except sqlite3.OperationalError as e:
        raise AnalystsError(f"cannot read the refresh record: {e}") from None
    finally:
        store.close()
    return (0 if result["status"] in ("running", "done") else 1), result


def run(args, instance, clock, out, err):
    try:
        if args.sub == "refresh":
            code, data = start_refresh(instance, clock)
        else:
            code, data = wait_refresh(
                instance, clock, args.ref, args.timeout)
    except (AnalystsError, StoreError) as e:
        out.write(json.dumps({"error": ticker.scrub(str(e))}) + "\n")
        err.write(f"error: {ticker.scrub(str(e))}\n")
        return 1
    out.write(json.dumps(data, sort_keys=True) + "\n")
    return code


def main(argv):
    home, name, ref = argv
    return work(get_instance(name, home), Clock(), ref)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
