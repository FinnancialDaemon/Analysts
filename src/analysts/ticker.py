"""One-time ticker lookup for the Operator: `analysts ticker lookup SYMBOL`.

When the person asks about a ticker that DataFeeder does not have, the
Operator runs this narrow command itself without a prompt. It fetches
daily bars, a delayed quote and news once into the feeders' databases,
without subscribing the symbol to any list, level or schedule
(`maintained: false`).

Guards:
- Symbol validated as a stock/ETF/index ticker (no flags or shell chars).
- Configurable daily cap `max_ticker_lookups_per_day` in `store.SETTINGS`
  (no code default: unset refuses with `unset:max_ticker_lookups_per_day`
  and `person_command`). Only executed lookups count toward the cap.
- Refuses (`status: "busy"`, `reason: "wake_in_progress"`) while an
  Analyst or Counsel wake is in flight, so DataFeeder is never stopped
  under a running model wake, and (`reason: "lookup_in_progress"`) while
  another lookup, the earnings filter or an earnings refresh holds the lock.
- Stops DataFeeder before `datafeeder lookup SYMBOL` (PostgreSQL single-
  writer lock) and ALWAYS restarts it, also when the command is killed
  (`feeders.paused`).
- Never prints or returns secrets, tokens or DSNs.
"""
import json
import os
import re
import subprocess
from datetime import timedelta
from pathlib import Path

from analysts import feeders, study, thesis, waker
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore

CAP_SETTING = "max_ticker_lookups_per_day"
CAP_COMMAND = "analysts settings set max_ticker_lookups_per_day 15"
SUBPROCESS_TIMEOUT_S = 120
SECRET_RE = re.compile(
    r"(?:api_token|apikey|token|password|secret)=[^&\s\"']+"
    r"|\b(?:df|nf|eh|an|eo)_[A-Za-z0-9_.-]{8,}\b"
    r"|postgresql://[^\s\"']+",
    re.I,
)
_BARS_RE = re.compile(
    r"bars:\s*(\d+)\s+stored\s*\((\d+)\s+new\),\s*(\S+)\s*\.\.\s*(\S+)"
)
_QUOTE_RE = re.compile(r"quote:\s*([0-9.+-eE]+)\s+at\s+(\S+)")
_NF_RE = re.compile(
    r"fetched\s+(\d+),\s*new\s+(\d+),\s*duplicate\s+(\d+)"
)


def scrub(text):
    """Remove any token, secret query param or DSN from output text."""
    if not isinstance(text, str):
        return ""
    cleaned = SECRET_RE.sub("[redacted]", text)
    return thesis.CONTROL_RE.sub(" ", cleaned).strip()


def check_symbol(raw):
    """Validate SYMBOL using study._symbol (uppercase ticker, no flags)."""
    if not isinstance(raw, str) or raw.strip().startswith("-"):
        raise AnalystsError("symbol must be a ticker such as AAPL")
    return study._symbol("symbol", raw)


def wake_in_progress(store, now):
    """True when an Analyst or Counsel wake launch has no closing row yet
    and is within LAUNCH_TIMEOUT_S."""
    cutoff = thesis.iso(now - timedelta(seconds=waker.LAUNCH_TIMEOUT_S))
    open_launches = {}
    for r in store.audit_rows(limit=1000):
        key = (r.get("profile"), r.get("template"),
               tuple(r.get("event_ids") or ()), r.get("scan_id"),
               r.get("cwake_id"), r.get("thesis_id"), r.get("version"))
        if r["decision"] == "launch":
            if r["at"] >= cutoff:
                open_launches[key] = r["at"]
        elif r["decision"] in ("failed", *waker.FINAL_DECISIONS):
            open_launches.pop(key, None)
    return bool(open_launches)


def _sibling_root():
    return Path(__file__).resolve().parents[3]


def _findaemon_home():
    raw = os.environ.get("FINDAEMON_HOME")
    return (Path(raw).expanduser() if raw
            else Path.home() / ".findaemon").resolve()


def _is_dir(path):
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def _running_feeder_instance(fd_home, proj):
    inst_dir = fd_home / proj / "instances"
    if not _is_dir(inst_dir):
        return None
    try:
        pfs = sorted(inst_dir.glob(f"*/run/{proj}.pid"))
    except OSError:
        return None
    for pf in pfs:
        try:
            pid = int(pf.read_text().strip())
            os.kill(pid, 0)
            return pf.parent.parent.name
        except (OSError, ValueError):
            continue
    return None


def resolve_paths(instance):
    """Discover binaries, homes, instances and ports for findaemon,
    datafeeder and newsfeeder. Environment variables override defaults."""
    root = _sibling_root()
    fd_home = _findaemon_home()
    findaemon_bin = (os.environ.get("ANALYSTS_FINDAEMON_BIN")
                     or str(root / "InfraSetup" / "bin" / "findaemon"))
    df_bin = (os.environ.get("ANALYSTS_DATAFEEDER_BIN")
              or str(root / "DataFeeder" / ".venv" / "bin" / "datafeeder"))
    nf_bin = (os.environ.get("ANALYSTS_NEWSFEEDER_BIN")
              or str(root / "NewsFeeder" / ".venv" / "bin" / "newsfeeder"))

    df_home_env = (os.environ.get("ANALYSTS_DATAFEEDER_HOME")
                   or os.environ.get("DATAFEEDER_HOME"))
    if df_home_env:
        df_home = Path(df_home_env).expanduser().resolve()
    elif _is_dir(fd_home / "datafeeder"):
        df_home = fd_home / "datafeeder"
    else:
        df_home = (Path.home() / ".datafeeder").resolve()

    nf_home_env = (os.environ.get("ANALYSTS_NEWSFEEDER_HOME")
                   or os.environ.get("NEWSFEEDER_HOME"))
    if nf_home_env:
        nf_home = Path(nf_home_env).expanduser().resolve()
    elif _is_dir(fd_home / "newsfeeder"):
        nf_home = fd_home / "newsfeeder"
    else:
        nf_home = (Path.home() / ".newsfeeder").resolve()

    fallback_inst = ("paper" if _is_dir(df_home / "instances" / "paper")
                     and instance.name == "default" else instance.name)
    df_inst = (os.environ.get("ANALYSTS_DATAFEEDER_INSTANCE")
               or os.environ.get("DATAFEEDER_INSTANCE")
               or _running_feeder_instance(fd_home, "datafeeder")
               or fallback_inst)
    nf_fallback = ("paper" if _is_dir(nf_home / "instances" / "paper")
                   and instance.name == "default" else instance.name)
    nf_inst = (os.environ.get("ANALYSTS_NEWSFEEDER_INSTANCE")
               or os.environ.get("NEWSFEEDER_INSTANCE")
               or _running_feeder_instance(fd_home, "newsfeeder")
               or nf_fallback)

    df_port = int(instance.service_url("datafeeder").rsplit(":", 1)[1])
    nf_port = int(instance.service_url("newsfeeder").rsplit(":", 1)[1])
    return {
        "findaemon_bin": findaemon_bin,
        "datafeeder_bin": df_bin,
        "newsfeeder_bin": nf_bin,
        "datafeeder_home": str(df_home),
        "newsfeeder_home": str(nf_home),
        "datafeeder_instance": df_inst,
        "newsfeeder_instance": nf_inst,
        "datafeeder_port": df_port,
        "newsfeeder_port": nf_port,
    }


def default_runner(argv, timeout=SUBPROCESS_TIMEOUT_S):
    """Run one external command without a shell; return (code, out, err)."""
    try:
        res = subprocess.run(
            [str(a) for a in argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    except subprocess.TimeoutExpired:
        return 1, "", "command timed out"
    except OSError as e:
        return 1, "", f"cannot execute {argv[0]}: {e.strerror or e}"


def _parse_df_output(rc, out, err):
    text = (out + "\n" + err).strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                d = json.loads(line)
                errors = [scrub(e) for e in (d.get("errors") or [])]
                errors += [scrub(f"refused: {r}")
                           for r in (d.get("refusals") or [])]
                q = d.get("quote")
                quote = ({k: q.get(k) for k in ("price", "ts", "source")}
                         if isinstance(q, dict) else None)
                return {
                    "ok": rc == 0 and not d.get("errors"),
                    "bars_count": int(d.get("bars_count") or 0),
                    "bars_new": int(d.get("bars_new") or 0),
                    "first_bar": d.get("first_bar"),
                    "last_bar": d.get("last_bar"),
                    "quote": quote,
                    "errors": errors,
                }
            except ValueError:
                pass
    bars_count = bars_new = 0
    first_bar = last_bar = quote = None
    m = _BARS_RE.search(text)
    if m:
        bars_count, bars_new = int(m.group(1)), int(m.group(2))
        first_bar, last_bar = m.group(3), m.group(4)
    qm = _QUOTE_RE.search(text)
    if qm:
        try:
            quote = {"price": float(qm.group(1)), "ts": qm.group(2)}
        except ValueError:
            quote = None
    errors = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(("error:", "refused:")):
            errors.append(scrub(s[:300]))
    if rc != 0 and not errors:
        errors.append(scrub(text[:300] or f"datafeeder exited {rc}"))
    return {
        "ok": rc == 0 and not errors,
        "bars_count": bars_count,
        "bars_new": bars_new,
        "first_bar": first_bar,
        "last_bar": last_bar,
        "quote": quote,
        "errors": errors,
    }


def _parse_nf_output(rc, out, err):
    text = (out + "\n" + err).strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                d = json.loads(line)
                return {
                    "ok": rc == 0,
                    "items": int(d.get("fetched") or 0),
                    "new": int(d.get("new") or 0),
                    "errors": ([] if rc == 0 else [scrub(text[:300])]),
                }
            except ValueError:
                pass
    m = _NF_RE.search(text)
    if m and rc == 0:
        return {
            "ok": True,
            "items": int(m.group(1)),
            "new": int(m.group(2)),
            "errors": [],
        }
    errors = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("error:"):
            errors.append(scrub(s[:300]))
    if rc != 0 and not errors:
        errors.append(scrub(text[:300] or f"newsfeeder exited {rc}"))
    return {"ok": rc == 0 and not errors, "items": 0, "new": 0,
            "errors": errors}


def _midnight(clock):
    return thesis.iso(
        clock.now().replace(hour=0, minute=0, second=0, microsecond=0))


def _refusal(store, clock, sym):
    """Why no lookup may start now (the result dict), or None."""
    cap = store.get_setting(CAP_SETTING)
    used = store.ticker_lookups_since(_midnight(clock))
    base = {"symbol": sym, "lookups_today": used,
            "max_ticker_lookups_per_day": cap, "maintained": False}
    if cap is None:
        return {**base, "status": "blocked", "reason": f"unset:{CAP_SETTING}",
                "person_command": CAP_COMMAND}
    if used >= cap:
        return {**base, "status": "blocked", "reason": CAP_SETTING,
                "person_command":
                    f"analysts settings set {CAP_SETTING} {cap + 5}"}
    if wake_in_progress(store, clock.now()):
        return {**base, "status": "busy", "reason": "wake_in_progress"}
    return None


def _record(instance, clock, sym, status, detail):
    """Record an executed lookup; (used today, cap)."""
    store = AnalystStore(instance.db_path, clock)
    try:
        store.record_ticker_lookup(sym, status, detail=detail)
        return (store.ticker_lookups_since(_midnight(clock)),
                store.get_setting(CAP_SETTING))
    finally:
        store.close()


def execute_lookup(instance, clock, symbol, *, runner=None, paths=None):
    """Validate, check politics cap & wake state, run feeder lookups,
    record the audit row, and return (exit_code, result_dict)."""
    sym = check_symbol(symbol)
    with feeders.lock(instance.db_path) as held:
        if not held:
            return 1, {"symbol": sym, "status": "busy",
                       "reason": "lookup_in_progress", "maintained": False}
        store = AnalystStore(instance.db_path, clock)
        try:
            refused = _refusal(store, clock, sym)
        finally:
            store.close()
        if refused is not None:
            return 1, refused
        return _fetch(instance, clock, sym, runner or default_runner,
                      paths or resolve_paths(instance))


def _fetch(instance, clock, sym, run_cmd, cfg):
    """The lookup itself; the caller holds the feeder lock."""
    df_argv = [
        cfg["datafeeder_bin"],
        "--home", str(cfg["datafeeder_home"]),
        "--instance", str(cfg["datafeeder_instance"]),
        "--port", str(cfg["datafeeder_port"]),
        "lookup", sym, "--json",
    ]
    nf_argv = [
        cfg["newsfeeder_bin"],
        "--home", str(cfg["newsfeeder_home"]),
        "--instance", str(cfg["newsfeeder_instance"]),
        "--port", str(cfg["newsfeeder_port"]),
        "lookup", sym, "--json",
    ]
    df_res = {"ok": False, "bars_count": 0, "bars_new": 0,
              "first_bar": None, "last_bar": None, "quote": None,
              "errors": []}
    state = {}
    try:
        with feeders.paused(run_cmd, cfg["findaemon_bin"], state):
            if state["stop_error"]:
                df_res["errors"].append(
                    f"stop data: {scrub(state['stop_error'])}")
            else:
                d_rc, d_out, d_err = run_cmd(df_argv)
                df_res = _parse_df_output(d_rc, d_out, d_err)
    except feeders.Interrupted as e:
        # provider requests may have been spent: it counts toward the cap
        _record(instance, clock, sym, "interrupted", detail=str(e))
        restarted = bool(state.get("restarted"))
        return 1, {"symbol": sym, "status": "interrupted",
                   "reason": str(e), "maintained": False,
                   "datafeeder_restarted": restarted,
                   **({} if restarted else {
                       "person_command": "findaemon start data"})}
    restarted = state["restarted"]
    if state["start_error"]:
        df_res["errors"].append(f"start data: {scrub(state['start_error'])}")

    n_rc, n_out, n_err = run_cmd(nf_argv)
    nf_res = _parse_nf_output(n_rc, n_out, n_err)

    df_ok = df_res["ok"] and restarted and (
        df_res["bars_count"] > 0 or df_res["quote"] is not None)
    nf_ok = nf_res["ok"]
    if df_ok and nf_ok:
        status = "ok"
    elif df_ok or nf_ok or df_res["bars_count"] > 0 or df_res["quote"]:
        status = "partial"
    else:
        status = "error"

    detail = f"df:{df_res['bars_count']}bars nf:{nf_res['new']}new"
    used, cap = _record(instance, clock, sym, status, detail)

    code = 0 if status in ("ok", "partial") else 1
    return code, {
        "symbol": sym,
        "status": status,
        "maintained": False,
        "datafeeder_restarted": restarted,
        "datafeeder": {
            "bars_count": df_res["bars_count"],
            "bars_new": df_res["bars_new"],
            "first_bar": df_res["first_bar"],
            "last_bar": df_res["last_bar"],
            "quote": df_res["quote"],
            "errors": df_res["errors"],
        },
        "newsfeeder": {
            "items": nf_res["items"],
            "new": nf_res["new"],
            "errors": nf_res["errors"],
        },
        "lookups_today": used,
        "max_ticker_lookups_per_day": cap,
    }


def run(args, instance, clock, out, err, *, runner=None, paths=None):
    try:
        code, data = execute_lookup(
            instance, clock, args.symbol, runner=runner, paths=paths)
    except (AnalystsError, StoreError) as e:
        out.write(json.dumps({"error": scrub(str(e))}, sort_keys=True) + "\n")
        err.write(f"error: {scrub(str(e))}\n")
        return 1
    out.write(json.dumps(data, sort_keys=True) + "\n")
    return code
