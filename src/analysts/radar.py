"""The sector radar (design_docs/screener_explorer.md sections 7-9): pure code, no model, no tokens, no wake, no notification.

PERSON's group (`analysts radar ...`, run from cron or by hand): no wake profile may run it, and the Analyst cannot change or rerun it.

Mechanism vs politics: EVERY number lives in a versioned, hashed radar profile stored in `analysts.db` (windows, averages, rank-change N, thresholds,
the reference ETF list, the sector map, bootstrap and control settings). Nothing is adopted by default; the person runs `radar profile set` or the
explicit `radar profile seed-example` (a labelled example, not a recommendation). Changing anything makes a NEW version; the run log counts looks per
version, which limits tuning until it works.

Signals (closes only, from DataFeeder over loopback REST, GET /v1/bars; only bars with ts <= as_of are used):
  relative strength  return over the two profile windows minus the benchmark's over the same joined sessions; ranked on the profile's `rank_window`.
  trend              ETF close against its fast and slow simple averages; breadth = share of the person's names (sector map) above their OWN average.
  rotation           rank change over `rotation_sessions` (positive = moved up). `rank_change_flag` only shows |change| >= rank_change_n; it gates nothing.
  context only       ratios and levels from the profile; reported, never scored.
  news intensity     NOT computed: NewsFeeder tag coverage is not verifiable from here, so it is left out and said so.
Output: a table with every number, profile name and hash, as_of, staleness and caveats. There is no prose verdict.

Log and scoreboard: every run appends the ranked sectors to `radar_log` (atomic per version+as_of: a rerun is ignored whole; `radar_meta` records completeness, unavailable list, staleness, retro; append-only triggers). The scoreboard reads
the log and later bars: forward excess return (against the benchmark) of the top-ranked sector, of all sectors and of a fixed-seed random control, with
n, hit rate and an overlap-aware moving-block bootstrap interval. The line "no demonstrated edge yet" is computed from those numbers against the
profile's `min_sample_n`; it is not written by a model.
"""
import bisect
import hashlib
import json
import math
import random
import re
import statistics
import sys
from datetime import date, timedelta

from analysts import study
from analysts.errors import AnalystsError
from analysts.store import AnalystStore

EXAMPLE_NOTE = "example, not a recommendation: draft numbers from design_docs/screener_explorer.md sections 7-9, to be changed by the person"
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,39}\Z")
ROUND = 10
REQUIRED = ("name", "benchmark", "sectors", "rank_window", "windows", "trend_averages", "breadth_average", "rotation_sessions", "rank_change_n", "min_sample_n",
            "forward_horizons", "stale_days", "n_boot", "ci_level", "control_seed", "control_draws", "context_ratios", "context_levels", "sector_map")
OPTIONAL = ("note",)
RADAR_TABLES = ("radar_profiles", "radar_adopted", "radar_log", "radar_runs", "radar_meta")

SCHEMA = """
CREATE TABLE IF NOT EXISTS radar_profiles (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, version INTEGER NOT NULL, hash TEXT NOT NULL UNIQUE,
  config TEXT NOT NULL, created_at TEXT NOT NULL, created_by TEXT NOT NULL, UNIQUE (name, version));
CREATE TABLE IF NOT EXISTS radar_adopted (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, profile_hash TEXT NOT NULL REFERENCES radar_profiles(hash), actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS radar_log (id INTEGER PRIMARY KEY AUTOINCREMENT, version_hash TEXT NOT NULL REFERENCES radar_profiles(hash), as_of TEXT NOT NULL,
  symbol TEXT NOT NULL, rank INTEGER NOT NULL, row TEXT NOT NULL, logged_at TEXT NOT NULL, retro INTEGER NOT NULL, UNIQUE (version_hash, as_of, symbol));
CREATE TABLE IF NOT EXISTS radar_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, version_hash TEXT NOT NULL REFERENCES radar_profiles(hash),
  as_of TEXT NOT NULL, requested_as_of TEXT NOT NULL, inserted INTEGER NOT NULL, existing INTEGER NOT NULL, actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS radar_meta (id INTEGER PRIMARY KEY AUTOINCREMENT, version_hash TEXT NOT NULL REFERENCES radar_profiles(hash), as_of TEXT NOT NULL,
  requested_as_of TEXT NOT NULL, universe_size INTEGER NOT NULL, n_ranked INTEGER NOT NULL, unavailable TEXT NOT NULL, staleness TEXT NOT NULL,
  logged_at TEXT NOT NULL, complete INTEGER NOT NULL, retro INTEGER NOT NULL, migrated INTEGER NOT NULL DEFAULT 0, UNIQUE (version_hash, as_of));
""" + "\n".join(f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} BEGIN SELECT RAISE(ABORT, 'append-only: {t}'); END;"
                for t in RADAR_TABLES for op in ("UPDATE", "DELETE"))


def ensure_schema(db):
    db.executescript(SCHEMA)
    _migrate_meta(db)


def _migrate_meta(db):
    """Log rows written before radar_meta existed get a derived metadata row: complete = (rows for that date == len(sectors) of the profile). The log rows are
    never rewritten (append-only). The old `retro` flag (run date later than as_of) also flagged ordinary next-morning runs, so it is NOT trusted: migrated
    rows get retro 0 and migrated 1."""
    rows = db.execute("SELECT l.version_hash AS h, l.as_of AS d, COUNT(*) AS n, MIN(l.logged_at) AS at, GROUP_CONCAT(l.symbol) AS syms FROM radar_log l "
                      "LEFT JOIN radar_meta m ON m.version_hash = l.version_hash AND m.as_of = l.as_of WHERE m.id IS NULL GROUP BY l.version_hash, l.as_of").fetchall()
    if not rows:
        return
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        for r in rows:
            sectors = json.loads(db.execute("SELECT config FROM radar_profiles WHERE hash = ?", (r["h"],)).fetchone()[0])["sectors"]
            have = set(r["syms"].split(","))
            db.execute("INSERT OR IGNORE INTO radar_meta (version_hash, as_of, requested_as_of, universe_size, n_ranked, unavailable, staleness, logged_at, complete, "
                       "retro, migrated) VALUES (?,?,?,?,?,?,?,?,?,0,1)",
                       (r["h"], r["d"], r["d"], len(sectors), r["n"], json.dumps([x for x in sectors if x not in have]), "{}", r["at"], int(r["n"] == len(sectors))))
        if own:
            db.execute("COMMIT")
    except Exception:
        if own:
            db.execute("ROLLBACK")
        raise


def _r(x):
    return None if x is None else round(x, ROUND)


# ---- the profile ------------------------------------------------------------------------------------------------------------
def _int(name, v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise AnalystsError(f"profile {name} must be a whole number from {lo} to {hi}")
    return v


def _sym(name, v):
    if not isinstance(v, str) or not study.SYMBOL_RE.match(v):
        raise AnalystsError(f"profile {name} must be an upper-case symbol (letters, digits, '.', '-', or a Cboe index like _VIX)")
    return v


def _pair(name, v, lo, hi):
    if not isinstance(v, list) or len(v) != 2:
        raise AnalystsError(f"profile {name} must be a list of two whole numbers, smaller first")
    a, b = _int(name, v[0], lo, hi), _int(name, v[1], lo, hi)
    if not a < b:
        raise AnalystsError(f"profile {name}: the first number must be smaller than the second")
    return [a, b]


def validate_profile(cfg):
    """Strict: every number is required (no defaults), unknown keys are refused, and the result is normalised for hashing."""
    if not isinstance(cfg, dict):
        raise AnalystsError("a radar profile is a JSON object")
    for k in REQUIRED:
        if k not in cfg:
            raise AnalystsError(f"profile is missing key: {k} (every number is the person's; there are no defaults)")
    extra = sorted(set(cfg) - set(REQUIRED) - set(OPTIONAL))
    if extra:
        raise AnalystsError(f"profile has unknown keys: {', '.join(extra)}")
    if not isinstance(cfg["name"], str) or not NAME_RE.match(cfg["name"]):
        raise AnalystsError("profile name must be a letter then up to 39 letters, digits, '.', '_' or '-'")
    note = cfg.get("note", "")
    if not isinstance(note, str) or len(note) > 300 or any(ord(ch) < 32 for ch in note):
        raise AnalystsError("profile note must be one line of text, up to 300 characters")
    sectors = cfg["sectors"]
    if not isinstance(sectors, list) or not 1 <= len(sectors) <= 50 or len(set(sectors)) != len(sectors):
        raise AnalystsError("profile sectors must be 1 to 50 distinct symbols")
    sectors = [_sym("sectors", s) for s in sectors]
    windows = _pair("windows", cfg["windows"], 1, 504)
    rank_window = _int("rank_window", cfg["rank_window"], 1, 504)
    if rank_window not in windows:
        raise AnalystsError("profile rank_window must be one of the two windows")
    hz = cfg["forward_horizons"]
    if not isinstance(hz, list) or not 1 <= len(hz) <= 5 or len(set(hz)) != len(hz):
        raise AnalystsError("profile forward_horizons must be 1 to 5 distinct whole numbers of sessions")
    ci = cfg["ci_level"]
    if isinstance(ci, bool) or not isinstance(ci, (int, float)) or not 0.5 <= ci < 1:
        raise AnalystsError("profile ci_level must be a number from 0.5 up to (not including) 1")
    ratios = cfg["context_ratios"]
    if not isinstance(ratios, list) or not all(isinstance(p, list) and len(p) == 2 for p in ratios):
        raise AnalystsError("profile context_ratios must be a list of [numerator, denominator] pairs")
    levels = cfg["context_levels"]
    if not isinstance(levels, list):
        raise AnalystsError("profile context_levels must be a list of symbols")
    smap = cfg["sector_map"]
    if not isinstance(smap, dict):
        raise AnalystsError("profile sector_map must map a sector ETF to a list of the person's tickers")
    out_map, seen_names = {}, set()
    for etf, names in smap.items():
        if etf not in sectors:
            raise AnalystsError(f"profile sector_map names {etf!r}, which is not in sectors")
        if not isinstance(names, list):
            raise AnalystsError("profile sector_map values must be lists of tickers")
        out_map[etf] = [_sym("sector_map ticker", n) for n in names]
        for n in out_map[etf]:
            if n in seen_names:
                raise AnalystsError(f"profile sector_map lists {n} more than once (within or across sectors); each ticker belongs to one list")
            seen_names.add(n)
    return {
        "name": cfg["name"], "note": note, "benchmark": _sym("benchmark", cfg["benchmark"]), "sectors": sectors, "rank_window": rank_window, "windows": windows,
        "trend_averages": _pair("trend_averages", cfg["trend_averages"], 1, 504), "breadth_average": _int("breadth_average", cfg["breadth_average"], 1, 504),
        "rotation_sessions": _int("rotation_sessions", cfg["rotation_sessions"], 1, 252), "rank_change_n": _int("rank_change_n", cfg["rank_change_n"], 1, 50),
        "min_sample_n": _int("min_sample_n", cfg["min_sample_n"], 1, 100000),
        "forward_horizons": sorted(_int("forward_horizons", h, 1, 252) for h in hz), "stale_days": _int("stale_days", cfg["stale_days"], 0, 60),
        "n_boot": _int("n_boot", cfg["n_boot"], 50, 20000), "ci_level": float(ci), "control_seed": _int("control_seed", cfg["control_seed"], 0, 2**31),
        "control_draws": _int("control_draws", cfg["control_draws"], 1, 10000),
        "context_ratios": [[_sym("context_ratios", a), _sym("context_ratios", b)] for a, b in ratios],
        "context_levels": [_sym("context_levels", s) for s in levels], "sector_map": out_map,
    }


def profile_hash(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def example_profile():
    smap = {
        "XLK": "AAPL MSFT NVDA AVGO ORCL CSCO IBM AMD QCOM MU AMAT LRCX INTC MRVL ON DELL HPQ CRWD CRDO SNDK ARM TSM NBIS IREN SKHY P".split(),
        "XLC": "GOOGL META DIS".split(), "XLY": "AMZN TSLA ORLY MELI SONY MNSO BJRI".split(), "XLP": "COST WMT PG PEP DLTR".split(),
        "XLE": "XOM CVX VLO SHEL".split(), "XLU": "DUK NEE VST IBDRY".split(), "XLV": "JNJ LLY PFE UNH MRNA HIMS".split(), "XLI": "HON RKLB".split(),
        "XLF": [], "XLB": [], "XLRE": [],
    }
    return {
        "name": "example", "note": EXAMPLE_NOTE, "benchmark": "SPY", "sectors": "XLB XLC XLE XLF XLI XLK XLP XLRE XLU XLV XLY".split(), "rank_window": 60,
        "windows": [20, 60], "trend_averages": [50, 200], "breadth_average": 50, "rotation_sessions": 20, "rank_change_n": 3, "min_sample_n": 30,
        "forward_horizons": [20, 60], "stale_days": 4, "n_boot": 2000, "ci_level": 0.9, "control_seed": 20261120, "control_draws": 200,
        "context_ratios": [["XLY", "XLP"], ["QQQ", "SPY"], ["RSP", "SPY"]], "context_levels": ["_VIX"], "sector_map": smap,
    }


def _prof(row):
    return {"id": row["id"], "name": row["name"], "version": row["version"], "hash": row["hash"], "config": json.loads(row["config"]),
            "created_at": row["created_at"], "created_by": row["created_by"]}


def add_profile(db, cfg, clock, *, actor):
    """Store a profile as a new version of its name; identical content (same hash) is not a new version. Adding does NOT adopt."""
    ensure_schema(db)
    c = validate_profile(cfg)
    h = profile_hash(c)
    row = db.execute("SELECT * FROM radar_profiles WHERE hash = ?", (h,)).fetchone()
    if row:
        return {**_prof(row), "created": False}
    v = (db.execute("SELECT MAX(version) FROM radar_profiles WHERE name = ?", (c["name"],)).fetchone()[0] or 0) + 1
    now = clock.now().isoformat()
    db.execute("INSERT INTO radar_profiles (name, version, hash, config, created_at, created_by) VALUES (?,?,?,?,?,?)",
               (c["name"], v, h, json.dumps(c, sort_keys=True), now, actor))
    return {**_prof(db.execute("SELECT * FROM radar_profiles WHERE hash = ?", (h,)).fetchone()), "created": True}


def active_profile(db):
    ensure_schema(db)
    row = db.execute("SELECT p.* FROM radar_adopted a JOIN radar_profiles p ON p.hash = a.profile_hash ORDER BY a.id DESC LIMIT 1").fetchone()
    return _prof(row) if row else None


def require_active(db):
    p = active_profile(db)
    if p is None:
        raise AnalystsError("no radar profile is adopted: nothing is adopted by default. Run `analysts radar profile set` (your own numbers, JSON on stdin or --file) "
                            "or the explicit `analysts radar profile seed-example` (a labelled example, not a recommendation)")
    return p


def resolve(db, ref):
    """A profile by hash prefix (6+ hex), `name:N`, or a bare version number when only one name has it."""
    ensure_schema(db)
    ref = str(ref).strip()
    if ":" in ref:
        name, _, n = ref.rpartition(":")
        rows = db.execute("SELECT * FROM radar_profiles WHERE name = ? AND version = ?", (name, int(n) if n.isdigit() else -1)).fetchall()
    elif ref.isdigit() and len(ref) < 6:
        rows = db.execute("SELECT * FROM radar_profiles WHERE version = ?", (int(ref),)).fetchall()
    elif re.fullmatch(r"[0-9a-f]{6,64}", ref):
        rows = db.execute("SELECT * FROM radar_profiles WHERE hash LIKE ?", (ref + "%",)).fetchall()
    else:
        rows = []
    if not rows:
        raise AnalystsError(f"no radar profile matches {ref!r} (use a hash prefix of 6 or more characters, name:N, or a version number)")
    if len(rows) > 1:
        raise AnalystsError(f"{ref!r} matches {len(rows)} profiles; use a longer hash prefix or name:N")
    return _prof(rows[0])


def adopt(db, ref, clock, *, actor):
    p = resolve(db, ref)
    db.execute("INSERT INTO radar_adopted (at, profile_hash, actor) VALUES (?,?,?)", (clock.now().isoformat(), p["hash"], actor))
    return p


def list_profiles(db):
    ensure_schema(db)
    act = active_profile(db)
    return [{"name": p["name"], "version": p["version"], "hash": p["hash"], "created_at": p["created_at"], "active": bool(act and act["hash"] == p["hash"])}
            for p in (_prof(r) for r in db.execute("SELECT * FROM radar_profiles ORDER BY id"))]


# ---- the pure signals -------------------------------------------------------------------------------------------------------
def _mean(xs):
    return sum(xs) / len(xs)


def _upto(rows, day):
    return [r for r in rows if r[0] <= day]


def _joined(rows, bench, day):
    return [(d, c, bench[d]) for d, c in rows if d <= day and d in bench]


def _sector_metrics(cfg, bench, rows, day):
    """(metrics, None) or (None, reason) for one ETF at session `day`, using bars up to and including `day` only."""
    if not rows:
        return None, "no bars"
    j = _joined(rows, bench, day)
    if not j:
        return None, "no bars"
    if j[-1][0] != day:
        return None, f"no bar on as_of (last bar {j[-1][0]})"
    ws = cfg["windows"]
    if len(j) < max(ws) + 1:
        return None, f"history too short: {len(j)} joined sessions, need {max(ws) + 1}"
    closes, bcl = [x[1] for x in j], [x[2] for x in j]
    m = {"close": closes[-1]}
    for tag, w in zip(("short", "long"), ws):
        r, br = closes[-1] / closes[-1 - w] - 1, bcl[-1] / bcl[-1 - w] - 1
        m.update({f"ret_{tag}": _r(r), f"bench_ret_{tag}": _r(br), f"rs_{tag}": _r(r - br)})
    for tag, k in zip(("fast", "slow"), cfg["trend_averages"]):
        if len(closes) >= k:
            sma = _mean(closes[-k:])
            m.update({f"sma_{tag}": _r(sma), f"dist_{tag}": _r(closes[-1] / sma - 1), f"above_{tag}": closes[-1] > sma})
        else:
            m.update({f"sma_{tag}": None, f"dist_{tag}": None, f"above_{tag}": None})
    m["_rank_key"] = m["rs_short"] if cfg["rank_window"] == ws[0] else m["rs_long"]
    return m, None


def _ranked(cfg, series, bench, day):
    ok, bad = {}, []
    for s in cfg["sectors"]:
        m, why = _sector_metrics(cfg, bench, series.get(s), day)
        if m is None:
            bad.append({"symbol": s, "reason": why})
        else:
            ok[s] = m
    order = sorted(ok, key=lambda s: (-ok[s]["_rank_key"], s))
    for i, s in enumerate(order):
        ok[s]["rank"] = i + 1
    return ok, bad


def _breadth(cfg, series, etf, day):
    names, above, counted, missing = cfg["sector_map"].get(etf, []), 0, 0, []
    k = cfg["breadth_average"]
    for n in names:
        rows = _upto(series.get(n) or [], day)
        if not rows:
            missing.append({"symbol": n, "reason": "no bars"})
        elif rows[-1][0] != day:
            missing.append({"symbol": n, "reason": f"no bar on as_of (last bar {rows[-1][0]})"})
        elif len(rows) < k:
            missing.append({"symbol": n, "reason": f"history too short: {len(rows)} bars, need {k}"})
        else:
            counted += 1
            above += rows[-1][1] > _mean([c for _, c in rows[-k:]])
    return {"share": _r(above / counted) if counted else None, "above": above, "counted": counted, "names": len(names), "missing": missing}


def _context(cfg, series, bench, day):
    out = []
    ws = cfg["windows"]
    for a, b in cfg["context_ratios"]:
        name = f"{a}/{b}"
        ra, rb = series.get(a), series.get(b)
        bm = dict(_upto(rb, day)) if rb else {}
        j = [(d, c / bm[d]) for d, c in _upto(ra, day) if d in bm] if ra else []
        out.append(_ctx_row(name, j, day, ws, "ratio"))
    for s in cfg["context_levels"]:
        out.append(_ctx_row(s, _upto(series.get(s) or [], day), day, ws, "level"))
    return out


def _ctx_row(name, j, day, ws, kind):
    if not j:
        return {"name": name, "kind": kind, "unavailable": "no bars", "scored": False}
    if j[-1][0] != day:
        return {"name": name, "kind": kind, "unavailable": f"no bar on as_of (last bar {j[-1][0]})", "scored": False}
    v = [x[1] for x in j]
    row = {"name": name, "kind": kind, "last": _r(v[-1]), "scored": False}
    for tag, w in zip(("short", "long"), ws):
        row[f"ret_{tag}"] = _r(v[-1] / v[-1 - w] - 1) if len(v) > w else None
    return row


def compute_radar(cfg, series, requested_as_of, notes=()):
    """cfg: a validated profile. series: symbol -> [(YYYY-MM-DD, close)] oldest first (extra later bars are ignored). Pure; returns the whole output dict."""
    bench_rows = series.get(cfg["benchmark"])
    if not bench_rows:
        raise AnalystsError(f"no bars for {cfg['benchmark']} (the benchmark)")
    sessions = [d for d, _ in bench_rows if d <= requested_as_of]
    if not sessions:
        raise AnalystsError(f"no {cfg['benchmark']} bar on or before {requested_as_of}")
    day = sessions[-1]
    bench = dict(bench_rows)
    now, bad = _ranked(cfg, series, bench, day)
    n_rot = cfg["rotation_sessions"]
    then, n_then = {}, None
    if len(sessions) > n_rot:
        then, _ = _ranked(cfg, series, bench, sessions[-1 - n_rot])
        n_then = len(then)
    same_set = n_then is not None and set(then) == set(now)
    rows = []
    for s in sorted(now, key=lambda s: now[s]["rank"]):
        m = {k: v for k, v in now[s].items() if k != "_rank_key"}
        rt = then.get(s, {}).get("rank")
        change = rt - m["rank"] if (rt is not None and same_set) else None          # only comparable when the same sectors were ranked then and now
        m.update({"symbol": s, "breadth": _breadth(cfg, series, s, day), "rank_then": rt, "n_ranked_then": n_then, "rank_change": change,
                  "rank_change_flag": None if change is None else abs(change) >= cfg["rank_change_n"]})
        rows.append(m)
    gap = (date.fromisoformat(requested_as_of) - date.fromisoformat(day)).days
    stale = gap > cfg["stale_days"]
    caveats = [
        "closes only; in-sample and descriptive: a table of numbers, not a forecast and not an instruction to act",
        "sector momentum and relative strength are crowded signals; the scoreboard exists to measure whether this profile has any edge",
        "news intensity is not computed: NewsFeeder tag coverage is not verified, so it is left out",
        f"ranked on the {cfg['rank_window']}-session relative strength against {cfg['benchmark']}; rank_change is positive when a sector moved up",
        "context metrics are shown but never scored; breadth uses the person's own names only (survivorship: current names)",
        f"profile {cfg['name']} version hash {profile_hash(cfg)[:12]}: any change of a number is a new version with its own log and scoreboard",
        *notes,
    ]
    if stale:
        caveats.append(f"stale data: the last {cfg['benchmark']} bar is {gap} calendar days before the requested as_of (stale_days={cfg['stale_days']})")
    if bad:
        caveats.append(f"{len(bad)} sector(s) unavailable and not ranked: {', '.join(b['symbol'] for b in bad)}; this date is incomplete and the scoreboard excludes it")
    if n_then is not None and not same_set:
        caveats.append(f"rank_change is n/a: {n_then} sector(s) were ranked {n_rot} sessions earlier and {len(now)} now, so the ranks are not comparable")
    return {
        "profile": {"name": cfg["name"], "hash": profile_hash(cfg), "note": cfg["note"]}, "as_of": day, "requested_as_of": requested_as_of,
        "staleness": {"calendar_days": gap, "stale": stale, "stale_days": cfg["stale_days"]},
        "parameters": {k: cfg[k] for k in ("benchmark", "windows", "rank_window", "trend_averages", "breadth_average", "rotation_sessions", "rank_change_n")},
        "universe_size": len(cfg["sectors"]), "n_ranked": len(now), "n_ranked_then": n_then,
        "table": rows, "unavailable": bad, "context": _context(cfg, series, bench, day),
        "news_intensity": "not computed: tag coverage not verifiable", "caveats": caveats,
    }


# ---- the log ----------------------------------------------------------------------------------------------------------------
def log_run(db, prof, res, clock, *, requested, actor, retro=False):
    """Append the ranked sectors of one run. (version, as_of) is ATOMIC: if any log row exists for it, the whole run is ignored (nothing added, no ties, no mixed
    universes) and reported as existing; a first run also writes one radar_meta row (universe size, ranked count, unavailable list, staleness, complete, retro).
    A run that ranked no sector writes nothing and is not a look."""
    ensure_schema(db)
    if not res["table"]:
        return {"inserted": 0, "existing": 0, "complete": False, "ignored": False, "logged": False}
    now = clock.now()
    universe = len(prof["config"]["sectors"])
    db.execute("BEGIN IMMEDIATE")
    try:
        n_old = db.execute("SELECT COUNT(*) FROM radar_log WHERE version_hash = ? AND as_of = ?", (prof["hash"], res["as_of"])).fetchone()[0]
        if n_old:
            m = db.execute("SELECT complete FROM radar_meta WHERE version_hash = ? AND as_of = ?", (prof["hash"], res["as_of"])).fetchone()
            out = {"inserted": 0, "existing": n_old, "complete": bool(m[0]) if m else n_old == universe, "ignored": True}
        else:
            for r in res["table"]:
                db.execute("INSERT INTO radar_log (version_hash, as_of, symbol, rank, row, logged_at, retro) VALUES (?,?,?,?,?,?,?)",
                           (prof["hash"], res["as_of"], r["symbol"], r["rank"], json.dumps(r, sort_keys=True), now.isoformat(), int(bool(retro))))
            n = len(res["table"])
            complete = n == universe and not res.get("unavailable")
            db.execute("INSERT INTO radar_meta (version_hash, as_of, requested_as_of, universe_size, n_ranked, unavailable, staleness, logged_at, complete, retro) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (prof["hash"], res["as_of"], requested, universe, n, json.dumps(res.get("unavailable") or [], sort_keys=True),
                        json.dumps(res.get("staleness") or {}, sort_keys=True), now.isoformat(), int(complete), int(bool(retro))))
            out = {"inserted": n, "existing": 0, "complete": bool(complete), "ignored": False}
        db.execute("INSERT INTO radar_runs (at, version_hash, as_of, requested_as_of, inserted, existing, actor) VALUES (?,?,?,?,?,?,?)",
                   (now.isoformat(), prof["hash"], res["as_of"], requested, out["inserted"], out["existing"], actor))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return out


def looks(db, version_hash):
    ensure_schema(db)
    r = db.execute("SELECT COUNT(*), COUNT(DISTINCT as_of) FROM radar_runs WHERE version_hash = ?", (version_hash,)).fetchone()
    return {"runs": r[0], "as_of_dates": r[1]}


def logged_rows(db, version_hash, as_of):
    ensure_schema(db)
    return [{"symbol": r["symbol"], "rank": r["rank"], "row": json.loads(r["row"]), "logged_at": r["logged_at"]}
            for r in db.execute("SELECT * FROM radar_log WHERE version_hash = ? AND as_of = ? ORDER BY rank, symbol", (version_hash, as_of))]


def latest_as_of(db, version_hash):
    ensure_schema(db)
    r = db.execute("SELECT MAX(as_of) FROM radar_log WHERE version_hash = ?", (version_hash,)).fetchone()[0]
    return r


# ---- the scoreboard ---------------------------------------------------------------------------------------------------------
def _blocks(pos, h):
    """Moving blocks on the session calendar. pos: ascending session index of each observation. The block starting at observation i holds the observations whose
    session index lies within h sessions of pos[i] (pos[j] - pos[i] < h), so a block never spans more than h sessions whatever the gaps. Only starts whose whole
    h-session window lies inside the observed span are used (with contiguous data this is exactly the usual n - h + 1 blocks of h observations); if none does,
    the whole sample is one block."""
    n = len(pos)
    starts = [i for i in range(n) if pos[i] + h - 1 <= pos[-1]] or [0]
    return {i: list(range(i, bisect.bisect_left(pos, pos[i] + h))) for i in starts}


def block_bootstrap(values, block, n_boot, level, seed, positions=None):
    """Moving-block bootstrap interval for the mean. `positions` = session index of each value (ascending); a block is the values within `block` SESSIONS of its
    start (default: contiguous sessions). None for fewer than 2 values: an interval from one observation is not evidence and never counts as above zero."""
    n = len(values)
    if n < 2:
        return None
    pos = list(range(n)) if positions is None else list(positions)
    blocks = _blocks(pos, max(1, block))
    keys = sorted(blocks)
    rng = random.Random(seed)
    means = []
    for _ in range(n_boot):
        s = []
        while len(s) < n:
            s.extend(values[k] for k in blocks[keys[rng.randrange(len(keys))]])
        means.append(math.fsum(s[:n]) / n)
    means.sort()
    a = (1 - level) / 2
    return _r(means[int(a * n_boot)]), _r(means[min(n_boot - 1, int((1 - a) * n_boot))])


class _Cal:
    """The benchmark session calendar: the clock every forward window is counted on."""

    def __init__(self, bench_rows):
        self.dates = [d for d, _ in bench_rows]
        self.idx = {d: i for i, d in enumerate(self.dates)}
        self.map = dict(bench_rows)


def _forward(sector_rows, bench_rows, day, h, cal=None, secmap=None):
    """(excess, status): excess return of the sector over the benchmark from `day` to the h-th BENCHMARK session after it. status: 'ok'; 'future' (the benchmark
    has no such session yet); 'missing' (the sector lacks the bar on `day` or on the target session: a data gap, never stretched over to a later bar)."""
    cal = cal or _Cal(bench_rows)
    sm = dict(sector_rows) if secmap is None else secmap
    pb = cal.idx.get(day)
    if pb is None:
        return None, "missing"
    if pb + h >= len(cal.dates):
        return None, "future"
    tgt = cal.dates[pb + h]
    if day not in sm or tgt not in sm:
        return None, "missing"
    return (sm[tgt] / sm[day] - 1) - (cal.map[tgt] / cal.map[day] - 1), "ok"


def _stat(v):
    n = len(v)
    return {"mean": _r(math.fsum(v) / n) if n else None, "median": _r(statistics.median(v)) if n else None,
            "hit_rate": _r(sum(x > 0 for x in v) / n) if n else None}


def criterion_text(cfg):
    ci = cfg["ci_level"]
    return (f"edge criterion (the person's politics, an example not a recommendation): the lower bound of the {ci} bootstrap interval for top-minus-all must be above zero "
            f"at every horizon, with n >= min_sample_n={cfg['min_sample_n']} and at least 2 observations; the interval is central, so using only its lower bound is "
            f"one-sided at level {(1 + ci) / 2:.3f}; no correction for testing {len(cfg['forward_horizons'])} horizon(s)")


def block_rule_text(cfg):
    return (f"bootstrap blocks are built on the {cfg['benchmark']} session calendar: a block is the observations whose session index lies within h sessions of the block "
            f"start (h = each horizon, {', '.join(str(h) for h in cfg['forward_horizons'])}), so a block never spans more than h sessions whatever the gaps in the log")


def scoreboard(db, cfg, prof, series, include_retro=False):
    """series: symbol -> bars, covering the benchmark and the sectors, INCLUDING bars after the logged dates (forward returns are realised, not signals).
    Dates whose universe was incomplete are always excluded (reported); retro dates (a person-chosen past --as-of) only with include_retro."""
    ensure_schema(db)
    bench = series.get(cfg["benchmark"]) or []
    cal = _Cal(bench)
    secmaps = {s: dict(series.get(s) or []) for s in cfg["sectors"]}
    metas = {r["as_of"]: dict(r) for r in db.execute("SELECT * FROM radar_meta WHERE version_hash = ? ORDER BY as_of", (prof["hash"],))}
    complete = {d: m for d, m in metas.items() if m["complete"]}
    incomplete = sorted(set(metas) - set(complete))
    by_day = {}
    for r in db.execute("SELECT as_of, symbol, rank FROM radar_log WHERE version_hash = ? ORDER BY as_of, rank, symbol", (prof["hash"],)):
        if r["as_of"] in complete:
            by_day.setdefault(r["as_of"], []).append((r["symbol"], r["rank"]))
    days = sorted(by_day)
    selected = [d for d in days if include_retro or not complete[d]["retro"]]
    out, reasons = {}, []
    for h in cfg["forward_horizons"]:
        obs, pending, missing = [], 0, 0
        for d in days:
            res = {s: _forward(series.get(s) or [], bench, d, h, cal, secmaps.get(s, {})) for s, _ in by_day[d]}
            sel = d in selected
            if any(st == "future" for _, st in res.values()):
                pending += sel
                continue
            if any(st == "missing" for _, st in res.values()):
                missing += sel
                continue
            ex = {s: v for s, (v, _) in res.items()}
            top = min(by_day[d], key=lambda x: (x[1], x[0]))[0]
            rng = random.Random(f"{cfg['control_seed']}:{h}:{d}")
            pool = sorted(ex)
            ctl = math.fsum(ex[rng.choice(pool)] for _ in range(cfg["control_draws"])) / cfg["control_draws"]
            obs.append({"day": d, "retro": bool(complete[d]["retro"]), "pos": cal.idx[d], "top": ex[top], "all": math.fsum(ex.values()) / len(ex), "ctl": ctl})
        use = [o for o in obs if include_retro or not o["retro"]]
        tops, alls, ctls = [o["top"] for o in use], [o["all"] for o in use], [o["ctl"] for o in use]
        pos = [o["pos"] for o in use]
        diff = [t - a for t, a in zip(tops, alls)]
        seed = cfg["control_seed"] + h
        top_ci = block_bootstrap(tops, h, cfg["n_boot"], cfg["ci_level"], seed, pos)
        diff_ci = block_bootstrap(diff, h, cfg["n_boot"], cfg["ci_level"], seed, pos)
        n = len(tops)
        out[str(h)] = {
            "n": n, "n_with_retro": len(obs), "n_without_retro": sum(not o["retro"] for o in obs), "pending_future": pending, "missing_data": missing,
            "top": {**_stat(tops), "interval": top_ci}, "all_sectors": {"mean": _stat(alls)["mean"]},
            "random_control": {"mean": _stat(ctls)["mean"], "seed": cfg["control_seed"], "draws": cfg["control_draws"], "informational": True},
            "difference_top_minus_all": {"mean": _stat(diff)["mean"], "interval": diff_ci},
            "difference_top_minus_control": {"mean": _stat([t - c for t, c in zip(tops, ctls)])["mean"]},
            "interval_block_sessions": h, "interval_level": cfg["ci_level"],
        }
        if n < cfg["min_sample_n"]:
            reasons.append(f"horizon {h}: n={n} < min_sample_n={cfg['min_sample_n']}")
        elif diff_ci is None or diff_ci[0] <= 0:
            reasons.append(f"horizon {h}: interval for top-minus-all is {list(diff_ci) if diff_ci else None}, not above zero")
        if missing:
            reasons.append(f"horizon {h}: missing_data={missing} (sector bars missing for a logged date; not the same as forward bars not yet available)")
    line = ("no demonstrated edge yet" if reasons else
            f"interval for top-minus-all is above zero at every horizon with n >= min_sample_n={cfg['min_sample_n']} (in-sample, one profile version, not a forecast)")
    late = sum(1 for m in metas.values() if m["retro"])
    return {
        "profile": {"name": prof["name"], "version": prof["version"], "hash": prof["hash"]}, "as_of_dates_logged": len(metas), "as_of_dates_logged_late": late,
        "dates_used": len(selected), "dates_excluded_incomplete": len(incomplete), "dates_excluded_incomplete_list": incomplete,
        "dates_excluded_retro": 0 if include_retro else sum(1 for d in days if complete[d]["retro"]), "include_retro": bool(include_retro),
        "looks": looks(db, prof["hash"]), "horizons": out, "edge_line": line, "edge_reasons": reasons,
        "edge_criterion": criterion_text(cfg), "bootstrap_block_rule": block_rule_text(cfg),
        "caveats": [
            "forward windows of neighbouring as_of dates overlap, so n overstates the independent evidence; the interval uses moving blocks as long as the horizon in sessions",
            "dates whose universe was incomplete (a sector was unavailable) are excluded, so every date compares the same sectors; retro dates (an explicit past --as-of) are "
            "excluded unless --include-retro, because the person chose them; migrated rows (logged before metadata existed) count as not retro",
            "retro and past-date runs, and every forward window, read today's stored bars, not point-in-time restated bars: later restatements or split adjustments can differ from what was visible then",
            "one profile version, in-sample; each profile change is a new version with its own looks, and looks are counted",
            f"the random control ({cfg['control_draws']} seeded draws per date, seed {cfg['control_seed']}) is informational and not part of the edge criterion; ties in rank are broken by symbol",
        ],
    }


# ---- DataFeeder reads (the same client as `study`) -------------------------------------------------------------------------
def _feeder(instance):
    return study.Feeder(instance.service_url("datafeeder"), study.read_token(instance.token_file("datafeeder")))


def _bars(feeder, symbol, start, end, benchmark, what):
    """One bars read. study.NoBars (404 or empty) passes through; every other feeder error aborts with a message that names the symbol, whether it is the benchmark
    and what error it was (a server error is never reported as 'no bars')."""
    try:
        return feeder.bars(symbol, start, end)
    except study.NoBars:
        raise
    except AnalystsError as e:
        who = f"the benchmark {symbol}" if symbol == benchmark else symbol
        raise AnalystsError(f"{what} aborted: DataFeeder error for {who}: {e}" + ("; nothing was logged" if what == "radar run" else "")) from None


def _fetch(feeder, symbols, start, end, quality, benchmark=None, what="radar run"):
    """Bars per symbol. ONLY 'the feeder has no bars' (404 or empty) makes a symbol absent (reported by the caller); every other error aborts."""
    out = {}
    for s in symbols:
        try:
            rows, q = _bars(feeder, s, start, end, benchmark, what)
        except study.NoBars:
            continue
        out[s] = [r for r in rows if end is None or r[0] <= end]
        quality.add(str(q))
    return out


def _latest_completed(feeder, benchmark, since, today):
    """Latest benchmark session strictly before `today` in the feeder (only used to decide the retro flag, never as a signal); None when there is none."""
    try:
        rows, _ = _bars(feeder, benchmark, since, None, benchmark, "radar run")
    except study.NoBars:
        return None
    done = [d for d, _ in rows if d < today]
    return max(done) if done else None


def _symbols(cfg):
    ctx = [x for p in cfg["context_ratios"] for x in p] + cfg["context_levels"]
    names = [n for etf in cfg["sectors"] for n in cfg["sector_map"].get(etf, [])]
    seen, out = set(), []
    for s in [cfg["benchmark"], *cfg["sectors"], *ctx, *names]:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


_day = study._day


def run_radar(instance, db, clock, *, as_of=None, version=None, actor="person"):
    prof = resolve(db, version) if version else require_active(db)
    cfg = prof["config"]
    explicit = _day("as_of", as_of)
    today = clock.now().date().isoformat()
    requested = explicit or today
    need = max(cfg["trend_averages"][1], cfg["windows"][1], cfg["breadth_average"]) + cfg["rotation_sessions"] + 5
    start = (date.fromisoformat(requested) - timedelta(days=int(need * 1.5) + 40)).isoformat()
    feeder, quality = _feeder(instance), set()
    series = _fetch(feeder, _symbols(cfg), start, requested, quality, cfg["benchmark"])
    if cfg["benchmark"] not in series:
        raise AnalystsError(f"no bars for {cfg['benchmark']} in DataFeeder for {start}..{requested}; the radar needs its benchmark")
    notes = [f"feeder-reported data quality: {', '.join(sorted(quality))}", f"bars read: {len(series)} of {len(_symbols(cfg))} symbols had bars"]
    res = compute_radar(cfg, series, requested, notes)
    retro = False
    if explicit and res["table"]:
        latest = _latest_completed(feeder, cfg["benchmark"], res["as_of"], today)
        retro = latest is not None and res["as_of"] < latest
        if retro:
            res["caveats"].append(f"retro run: as_of {res['as_of']} is earlier than the latest completed session ({latest}) and was chosen with --as-of; it read today's stored "
                                  "bars, not point-in-time restated bars, and the scoreboard excludes it unless --include-retro")
    res["retro"] = retro
    res["logged"] = log_run(db, prof, res, clock, requested=requested, actor=actor, retro=retro)
    if res["logged"].get("logged") is False:
        res["caveats"].append("no sector could be ranked: nothing was logged and this run is not a look")
    elif res["logged"]["ignored"]:
        res["caveats"].append(f"(version, as_of) {res['as_of']} was already logged ({res['logged']['existing']} rows, "
                              f"{'complete' if res['logged']['complete'] else 'INCOMPLETE'}): this whole run was ignored and the first run stays as it was")
    res["looks"] = looks(db, prof["hash"])
    res["profile"]["version"] = prof["version"]
    return res


def run_scoreboard(instance, db, clock, *, version=None, include_retro=False):
    prof = resolve(db, version) if version else require_active(db)
    cfg = prof["config"]
    first = db.execute("SELECT MIN(as_of) FROM radar_log WHERE version_hash = ?", (prof["hash"],)).fetchone()[0]
    if first is None:
        return scoreboard(db, cfg, prof, {}, include_retro)
    start = (date.fromisoformat(first) - timedelta(days=10)).isoformat()
    series = _fetch(_feeder(instance), [cfg["benchmark"], *cfg["sectors"]], start, None, set(), cfg["benchmark"], what="scoreboard")
    if cfg["benchmark"] not in series:
        raise AnalystsError(f"no bars for {cfg['benchmark']} in DataFeeder; the scoreboard needs its benchmark")
    return scoreboard(db, cfg, prof, series, include_retro)


def show_logged(db, *, version=None, as_of=None):
    prof = resolve(db, version) if version else require_active(db)
    day = _day("as_of", as_of) or latest_as_of(db, prof["hash"])
    rows = logged_rows(db, prof["hash"], day) if day else []
    if not rows:
        raise AnalystsError(f"nothing logged for profile {prof['name']} ({prof['hash'][:12]})" + (f" on {day}" if as_of else "") + "; run `analysts radar run`")
    m = db.execute("SELECT universe_size, n_ranked, complete, retro FROM radar_meta WHERE version_hash = ? AND as_of = ?", (prof["hash"], day)).fetchone()
    return {"profile": {"name": prof["name"], "version": prof["version"], "hash": prof["hash"], "note": prof["config"]["note"]}, "as_of": day,
            "logged_at": rows[0]["logged_at"], "table": [r["row"] for r in rows], "looks": looks(db, prof["hash"]), "meta": dict(m) if m else None}


# ---- the digest (plain text; no wake, no notification) ---------------------------------------------------------------------
def _pct(x):
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _share(b):
    return "n/a" if b["share"] is None else f"{b['above']}/{b['counted']}"


def digest_text(shown, sb, sb_error=None):
    p = shown["profile"]
    lines = [f"radar digest | profile {p['name']} (v{p['version']}, hash {p['hash'][:12]}) | as_of {shown['as_of']} | logged {shown['logged_at']}"]
    if p.get("note"):
        lines.append(f"profile note: {p['note']}")
    lk = shown["looks"]
    lines.append(f"looks at this version: {lk['runs']} runs on {lk['as_of_dates']} as_of dates")
    mt = shown.get("meta")
    if mt and not mt["complete"]:
        lines.append(f"INCOMPLETE date: {mt['n_ranked']} of {mt['universe_size']} sectors ranked; the scoreboard excludes it")
    lines.append("rank  etf    rs_short  rs_long   vs_fast  vs_slow  breadth  rank_change")
    for r in shown["table"]:
        flag = "" if r.get("rank_change_flag") is not True else " *"
        ch = "n/a" if r.get("rank_change") is None else f"{r['rank_change']:+d}{flag}"
        lines.append(f"{r['rank']:>4}  {r['symbol']:<5}  {_pct(r['rs_short']):>8}  {_pct(r['rs_long']):>8}  {_pct(r['dist_fast']):>7}  {_pct(r['dist_slow']):>7}  "
                     f"{_share(r['breadth']):>7}  {ch}")
    lines.append("* = rank change at or beyond the profile's rank_change_n. Context-only metrics are in `analysts radar run`; they are never scored.")
    lines.append("news intensity: not computed (tag coverage not verified)")
    if sb is None:
        lines.append(f"scoreboard unavailable: {sb_error}")
        return "\n".join(lines) + "\n"
    lines.append(f"scoreboard (this version): {sb['as_of_dates_logged']} as_of dates logged, {sb['dates_used']} used; excluded: {sb['dates_excluded_incomplete']} incomplete, "
                 f"{sb['dates_excluded_retro']} retro (explicit past --as-of; --include-retro counts them); {sb['as_of_dates_logged_late']} retro in the log")
    for h, v in sb["horizons"].items():
        ci = v["difference_top_minus_all"]["interval"]
        lines.append(f"  {h} sessions: n={v['n']} (without retro {v['n_without_retro']}, with retro {v['n_with_retro']}) pending_future={v['pending_future']} "
                     f"missing_data={v['missing_data']} | top {_pct(v['top']['mean'])} hit {v['top']['hit_rate']} | all sectors {_pct(v['all_sectors']['mean'])} | "
                     f"random control {_pct(v['random_control']['mean'])} | top-minus-all {_pct(v['difference_top_minus_all']['mean'])} "
                     f"interval {'n/a' if ci is None else f'[{_pct(ci[0])}, {_pct(ci[1])}]'} (blocks of {v['interval_block_sessions']} sessions)")
    lines.append(sb["bootstrap_block_rule"])
    lines.append(sb["edge_criterion"])
    lines.append("the random control is informational and not part of the edge criterion")
    lines.append(sb["edge_line"] + (" (" + "; ".join(sb["edge_reasons"]) + ")" if sb["edge_reasons"] else ""))
    return "\n".join(lines) + "\n"


# ---- CLI glue (the person's group) -----------------------------------------------------------------------------------------
def _emit(out, data):
    out.write(json.dumps(data, sort_keys=True) + "\n")


def _read_profile_json(args, stdin):
    from pathlib import Path
    raw = Path(args.file).expanduser().read_text() if getattr(args, "file", None) else stdin.read()
    try:
        return json.loads(raw)
    except ValueError:
        raise AnalystsError("input is not valid JSON") from None


def run(args, instance, clock, stdin, out, err):
    store = AnalystStore(instance.db_path, clock)
    try:
        db, sub = store.db, args.sub
        if sub == "profile":
            return _profile(args, db, clock, stdin, out)
        if sub == "run":
            _emit(out, run_radar(instance, db, clock, as_of=args.as_of, version=args.version))
        elif sub == "show":
            _emit(out, show_logged(db, version=args.version, as_of=args.as_of))
        elif sub == "scoreboard":
            _emit(out, run_scoreboard(instance, db, clock, version=args.version, include_retro=args.include_retro))
        elif sub == "digest":
            shown = show_logged(db, version=args.version, as_of=args.as_of)
            sb, why = None, None
            try:
                sb = run_scoreboard(instance, db, clock, version=shown["profile"]["hash"], include_retro=args.include_retro)
            except AnalystsError as e:
                why = str(e)
            out.write(digest_text(shown, sb, why))
        else:
            raise AnalystsError(f"unknown radar command {sub}")
        return 0
    finally:
        store.close()


def _profile(args, db, clock, stdin, out):
    sub2 = args.sub2
    if sub2 == "seed-example":
        p = add_profile(db, example_profile(), clock, actor="person")
        adopt(db, p["hash"], clock, actor="person")
        _emit(out, {"profile": p["config"], "name": p["name"], "version": p["version"], "hash": p["hash"], "created": p["created"], "adopted": True,
                    "note": EXAMPLE_NOTE})
    elif sub2 == "set":
        p = add_profile(db, _read_profile_json(args, stdin), clock, actor="person")
        adopt(db, p["hash"], clock, actor="person")
        _emit(out, {"name": p["name"], "version": p["version"], "hash": p["hash"], "created": p["created"], "adopted": True})
    elif sub2 == "use":
        p = adopt(db, args.version, clock, actor="person")
        _emit(out, {"name": p["name"], "version": p["version"], "hash": p["hash"], "adopted": True})
    elif sub2 == "show":
        p = resolve(db, args.version) if args.version else require_active(db)
        _emit(out, {"name": p["name"], "version": p["version"], "hash": p["hash"], "created_at": p["created_at"], "profile": p["config"]})
    elif sub2 == "list":
        _emit(out, {"profiles": list_profiles(db)})
    else:
        raise AnalystsError(f"unknown radar profile command {sub2}")
    return 0
