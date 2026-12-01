"""analysts.db: the Analyst's working area. SQLite, mode 600, append-only history. NOT the permanent record.

What lives here: draft theses with their plans (every version kept), the lifecycle log, Counsel's verdicts bound to the content
hash they judged, Operator rechecks, reports, the person's settings, and the filing OUTBOX. What does NOT: orders, fills,
positions, prices, news, tokens. The permanent record is the Registrar's: every frozen version (with its origin: analyst, user or earnings_filter),
Counsel's verdict (dissent included) and every lifecycle move are queued in the outbox automatically and copied by the audited
Registrar path (`filing` commands); the Registrar shadow-tracks each filed thesis as a simulated order and registers the real
orders the person reports. Nothing here chooses what is tracked, and nothing here records an order.

Writers are separated by role (`analyst`, `counsel`, `operator`), checked against thesis.TRANSITIONS. The role is a label for
the audit and for the host's allow-list (each agent profile is permitted exactly its own CLI group); it is not authentication.
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from analysts import calls, candidates, thesis
from analysts.errors import StoreError, ThesisError
from analysts.picks import ORIGIN as PICK_ORIGIN, PICK_APPEND_ONLY, PICK_SCHEMA, PickStoreMixin, review_command
from analysts.waker import names_event
from analysts.waker_store import WAKER_APPEND_ONLY, WAKER_SCHEMA, WakerStoreMixin, migrate_waker

SCHEMA = """
CREATE TABLE IF NOT EXISTS theses (id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL, created_at TEXT NOT NULL, created_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions (thesis_id INTEGER NOT NULL REFERENCES theses(id), version INTEGER NOT NULL, content TEXT NOT NULL,
    content_hash TEXT NOT NULL, author TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (thesis_id, version));
CREATE TABLE IF NOT EXISTS transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, thesis_id INTEGER NOT NULL REFERENCES theses(id), at TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, actor_role TEXT NOT NULL, actor TEXT NOT NULL, version INTEGER, content_hash TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS verdicts (id INTEGER PRIMARY KEY AUTOINCREMENT, thesis_id INTEGER NOT NULL REFERENCES theses(id), version INTEGER NOT NULL,
    content_hash TEXT NOT NULL, verdict TEXT NOT NULL, concerns TEXT NOT NULL, reasoning TEXT NOT NULL, model TEXT NOT NULL, vendor TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rechecks (id INTEGER PRIMARY KEY AUTOINCREMENT, thesis_id INTEGER NOT NULL REFERENCES theses(id), version INTEGER NOT NULL,
    content_hash TEXT NOT NULL, outcome TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, thesis_id INTEGER NOT NULL REFERENCES theses(id), kind TEXT NOT NULL, payload TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS filing_receipts (id INTEGER PRIMARY KEY AUTOINCREMENT, filing_id INTEGER NOT NULL UNIQUE REFERENCES outbox(id), registrar_ref TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, author TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings_history (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, name TEXT NOT NULL, before TEXT, after TEXT NOT NULL, actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticker_lookups (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, at TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS earnings_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, as_of TEXT NOT NULL, data_date TEXT NOT NULL, created_at TEXT NOT NULL, summary_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS earnings_candidates (run_id INTEGER NOT NULL REFERENCES earnings_runs(id), symbol TEXT NOT NULL, rank INTEGER, style TEXT, score_a REAL NOT NULL, score_b REAL NOT NULL, report_date TEXT NOT NULL, sessions_to_report INTEGER NOT NULL, market_cap REAL, num_estimates INTEGER, price REAL NOT NULL, dollar_volume_20d REAL NOT NULL, details_json TEXT NOT NULL, PRIMARY KEY (run_id, symbol));
CREATE TABLE IF NOT EXISTS earnings_refresh_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, event TEXT NOT NULL CHECK (event IN ('start','finish')), at TEXT NOT NULL, status TEXT NOT NULL, detail_json TEXT NOT NULL, UNIQUE (ref, event));
"""
APPEND_ONLY = WAKER_APPEND_ONLY + candidates.APPEND_ONLY + calls.APPEND_ONLY + PICK_APPEND_ONLY + ("theses", "versions", "transitions", "verdicts", "rechecks", "outbox", "filing_receipts", "meta", "reports", "settings_history", "ticker_lookups", "earnings_runs", "earnings_candidates", "earnings_refresh_log")
# Settings are the person's politics: no default is adopted. name -> (minimum, what an unset value means)
SETTINGS = {
    "max_counsel_rounds": (1, "unset: after a dispute the Analyst cannot revise or ask again; it can only shelve or withdraw (the user chose 2)"),
    "min_sample_n": (1, "unset: no minimum sample size is applied; a thesis with a sample is accepted and marked no_min_sample"),
    "proposal_ttl_hours": (1, "unset: plans never go stale; set: a plan older than this (from its as_of or the last still_valid recheck) is flagged stale"),
    "max_drafts_per_day": (1, "unset: no daily cap on new theses (a runaway loop is not stopped here); set: caps the new theses per UTC day; the one thesis of each idea or filter pick the person submitted (origin user or earnings_filter) is never counted or refused by it"),
    "max_daily_cost_usd": (1, "unset: the waker wakes nothing (it enforces this cap on every launch, person requests included: launches today x wake_cost_cents must stay within it)"),
    # the waker's (docs/analyst.md section 15): unset means the waker wakes nothing
    "debounce_seconds": (0, "unset: the waker wakes nothing; set: events are batched for this many seconds from the first one into one wake (0 = no batching)"),
    "max_wakes_per_hour": (1, "unset: the waker wakes nothing; set: automatic launches in the last hour are capped (a failed attempt and the launch of what the person sent both count toward the total, though a person request, a submitted idea or pick, and their Counsel rounds are not refused by it)"),
    "max_wakes_per_day": (1, "unset: the waker wakes nothing; set: automatic launches since 00:00 UTC are capped (the launch of what the person sent counts toward the total, though a person request, a submitted idea or pick, and their Counsel rounds are not refused by it)"),
    "wake_cost_cents": (1, "unset: the waker wakes nothing; the person's estimate of one wake in US cents, charged to max_daily_cost_usd per launch"),
    # the thesis card's position size (card.py), shown to the person at display time only, never stored in a thesis: both unset = no size is shown
    "capital_for_sizing": (0, "legacy single capital (a number above 0), used only when no broker capital is set with `settings capital`; unset: the card shows no size without broker capital"),
    # idea candidates (candidates.py): the person's rules for what the radar queues for the Analyst; no default
    "candidate_signals": (None, "unset: `radar enqueue` queues NOTHING; set: a JSON list of rules, for example " + candidates.EXAMPLE_SIGNALS + " (example, not a recommendation)"),
    "candidate_review_ttl_hours": (1, "unset: candidates never expire; set: a queued candidate not reviewed, and a linked draft not decided, within this many hours of its last move expires (`candidate expire-due`); it also applies to rows already queued with no stored expiry (existing rows), measured from their creation"),
    "vetted_idea_ttl_days": (1, "unset: a vetted idea never expires; set: it expires this many days after Counsel approved it; it also applies to ideas already vetted with no stored expiry (existing rows)"),
    "max_candidates_per_day": (1, "unset: no daily cap on queued candidates"),
    "candidate_max_age_sessions": (1, "unset: no check, a radar run of any age is enqueued; set: `radar enqueue` refuses a run older than this many sessions (US trading sessions in New York time, weekends and market holidays skipped)"),
    "risk_per_trade_pct": (0, "optional fallback: the percent of capital risked down to the stop when no --risk-pct is given for the idea (above 0, at most 100); unset: the card shows no size unless the idea gives one"),
    "max_ticker_lookups_per_day": (1, "unset: `analysts ticker lookup SYMBOL` is refused (no default); set: maximum one-time ticker lookups per UTC day"),
    "earnings_picks_per_day": (1, "unset: earnings filter refuses (no default); set: total picks N per run (N//2 style A uptrend + N - N//2 style B beaten down)"),
    "earnings_min_sessions": (1, "unset: earnings filter refuses (no default); set: minimum US trading sessions until the earnings report (e.g. 5)"),
    "earnings_max_sessions": (1, "unset: earnings filter refuses (no default); set: maximum US trading sessions until the earnings report (e.g. 15)"),
    "earnings_min_market_cap_usd": (0, "unset: earnings filter refuses (no default); set: minimum market cap in USD when known (e.g. 1000000000 for 1B; 0 disables)"),
    "earnings_stage2_max_lookups": (0, "unset: earnings filter refuses (no default); set: max one-time stage-2 DataFeeder bar lookups per run (0 skips lookups)"),
    "earnings_min_price_usd": (0, "unset: earnings filter refuses (no default); set: lowest closing price in USD a candidate may have, whole dollars (e.g. 5; 0 disables)"),
    "earnings_min_dollar_volume_usd": (0, "unset: earnings filter refuses (no default); set: lowest 20-session average traded amount a day in USD (e.g. 20000000; 0 disables)"),
    "earnings_max_jump_atr": (0, "unset: earnings filter refuses (no default); set: a style A candidate that rose more than this many ATR14 over the last 3 sessions is penalised (a number above 0, e.g. 2)"),
}
# Settings that take any number (not only whole numbers): name -> (exclusive minimum, inclusive maximum or None)
NUMBER_SETTINGS = {"capital_for_sizing": (0, None), "risk_per_trade_pct": (0, 100), "earnings_max_jump_atr": (0, None)}
JSON_SETTINGS = ("candidate_signals",)
BROKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,39}\Z")
CURRENCY_RE = re.compile(r"^[A-Z]{3}\Z")
CAPITAL_PREFIX = "capital:"
KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,39}\Z")
CONTROL_RE = thesis.CONTROL_RE
ENVELOPE_FORMAT = "analysts-outbox/1"
RECEIPT_RE = re.compile(r"^rg1:(.+):([0-9]+):([0-9a-f]{12})$")
VENDOR_CAP = 40
# The files whose bytes define "the Analyst's prompt" (R-99): the agent file and the skills it loads. Paths are relative to the repo root.
PROMPT_FILES = ("agents/analyst.md", "skills/analyst/SKILL.md", "skills/thesis/SKILL.md")
REPO_ROOT = Path(__file__).resolve().parents[2]


def prompt_fingerprint(root=None):
    """(sha256 hex over the prompt files' names and bytes, the file names) or (None, []) when any file is missing (an installed copy
    without the repo files): a measurement, never a guess.

    It hashes the prompt files of the REPO checkout (REPO_ROOT), not the copy a launcher deployed elsewhere: if the deployed copy was edited or is
    stale, the fingerprint does not show it."""
    root = Path(root) if root is not None else REPO_ROOT
    h = hashlib.sha256()
    try:
        for rel in PROMPT_FILES:
            h.update(rel.encode() + b"\0" + (root / rel).read_bytes() + b"\0")
    except OSError:
        return None, []
    return h.hexdigest(), list(PROMPT_FILES)


def _guard_triggers():
    out = []
    for t in APPEND_ONLY:
        for op in ("UPDATE", "DELETE"):
            out.append(f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} BEGIN SELECT RAISE(ABORT, 'append-only: {t}'); END;")
    return "\n".join(out)


REDACTED_NOTE = "[redacted: operator note]"


class AnalystStore(candidates.CandidateStoreMixin, WakerStoreMixin, PickStoreMixin):
    def __init__(self, path, clock, *, readonly=False):
        self.path = Path(path)
        self.clock = clock
        if readonly:
            if not self.path.exists():
                raise StoreError(f"no database at {self.path.name}: nothing has been written yet")
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new = not self.path.exists()
            if new:
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            self.db = sqlite3.connect(self.path, isolation_level=None, timeout=15)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            self.db.executescript(WAKER_SCHEMA)
            self.db.executescript(candidates.CANDIDATE_SCHEMA)
            self.db.executescript(calls.SCHEMA)
            self.db.executescript(PICK_SCHEMA)
            candidates.migrate(self.db)
            migrate_waker(self.db)
            self.db.executescript(_guard_triggers())
            os.chmod(self.path, 0o600)
            # the instance id is made once per database file and never changes; a recreated file gets a new one
            self.db.execute("INSERT OR IGNORE INTO meta (name, value) VALUES ('instance_id', ?)", ("an-" + secrets.token_hex(16),))
        self.db.row_factory = sqlite3.Row

    @classmethod
    def open_readonly(cls, path, clock):
        return cls(path, clock, readonly=True)

    def close(self):
        self.db.close()

    # ---- settings (the person's, at the CLI) -------------------------------------------------------------------
    def get_setting(self, name):
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return json.loads(row["value"]) if row else None

    def settings(self):
        return {name: self.get_setting(name) for name in SETTINGS}

    def set_setting(self, name, value, *, actor) -> bool:
        if name not in SETTINGS:
            raise StoreError(f"unknown setting {name!r}; known: {', '.join(SETTINGS)}")
        if name in JSON_SETTINGS:
            value = candidates.validate_signals(value)
        elif name in NUMBER_SETTINGS:
            low, high = NUMBER_SETTINGS[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf"))
                    or not value > low or (high is not None and value > high)):
                raise StoreError(f"{name} must be a number above {low}" + (f" and at most {high}" if high is not None else ""))
        elif isinstance(value, bool) or not isinstance(value, int) or value < SETTINGS[name][0]:
            raise StoreError(f"{name} must be a whole number of at least {SETTINGS[name][0]}")
        return self._write_setting(name, value, actor)

    def _write_setting(self, name, value, actor) -> bool:
        before = self.get_setting(name)
        if before == value:
            return False
        now = thesis.iso(self.clock.now())
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("INSERT INTO settings (name, value, updated_at) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (name, json.dumps(value), now))
        self.db.execute("INSERT INTO settings_history (at, name, before, after, actor) VALUES (?,?,?,?,?)",
                        (now, name, None if before is None else json.dumps(before), json.dumps(value), actor))
        self.db.execute("COMMIT")
        return True

    # ---- capital per broker (the person's; broker names and currency are theirs, no default) ---------------------
    def capitals(self):
        """{broker: {"amount": number, "currency": "XXX"}} for every configured broker."""
        rows = self.db.execute("SELECT name, value FROM settings WHERE name LIKE ? ORDER BY name", (CAPITAL_PREFIX + "%",)).fetchall()
        return {r["name"][len(CAPITAL_PREFIX):]: json.loads(r["value"]) for r in rows}

    def set_capital(self, broker, amount, currency, *, actor) -> bool:
        if not isinstance(broker, str) or not BROKER_RE.match(broker):
            raise StoreError("the broker name must be 1-40 characters: letters, digits, space, _ . -")
        if (isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount != amount
                or amount in (float("inf"), float("-inf")) or not amount > 0):
            raise StoreError("the capital must be a number above 0")
        if not isinstance(currency, str) or not CURRENCY_RE.match(currency):
            raise StoreError("the currency must be three capital letters (for example MXN)")
        return self._write_setting(CAPITAL_PREFIX + broker, {"amount": amount, "currency": currency}, actor)

    def clear_capital(self, broker, *, actor) -> bool:
        name = CAPITAL_PREFIX + broker
        before = self.get_setting(name)
        if before is None:
            return False
        now = thesis.iso(self.clock.now())
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("DELETE FROM settings WHERE name=?", (name,))
        self.db.execute("INSERT INTO settings_history (at, name, before, after, actor) VALUES (?,?,?,?,?)",
                        (now, name, json.dumps(before), json.dumps(None), actor))
        self.db.execute("COMMIT")
        return True

    # ---- reads -------------------------------------------------------------------------------------------------
    def _state(self, thesis_id):
        row = self.db.execute("SELECT to_state FROM transitions WHERE thesis_id=? ORDER BY id DESC LIMIT 1", (thesis_id,)).fetchone()
        if row is None:
            raise StoreError(f"thesis {thesis_id} not found")
        return row["to_state"]

    def _latest(self, thesis_id):
        row = self.db.execute("SELECT * FROM versions WHERE thesis_id=? ORDER BY version DESC LIMIT 1", (thesis_id,)).fetchone()
        if row is None:
            raise StoreError(f"thesis {thesis_id} not found")
        return row

    def _summary(self, thesis_id):
        head = self.db.execute("SELECT * FROM theses WHERE id=?", (thesis_id,)).fetchone()
        v = self._latest(thesis_id)
        return {"id": thesis_id, "subject": head["subject"], "state": self._state(thesis_id), "version": v["version"],
                "content_hash": v["content_hash"], "created_at": head["created_at"]}

    def get(self, thesis_id, version=None, *, redact_operator=False):
        """A thesis view. `redact_operator` hides the Operator's free-text notes: they may carry the person's money (the duo stage is money-blind), so
        every view an agent reads (Analyst, Counsel, the MCP server) uses it; the stored note, the outbox and the person's own views keep the raw text."""
        out = self._summary(thesis_id)
        if version is None:
            v = self._latest(thesis_id)
        else:
            v = self.db.execute("SELECT * FROM versions WHERE thesis_id=? AND version=?", (thesis_id, version)).fetchone()
            if v is None:
                raise StoreError(f"thesis {thesis_id} has no version {version}")
        out["content"] = json.loads(v["content"])
        out["shown_version"] = v["version"]
        out["transitions"] = [dict(r) for r in self.db.execute("SELECT * FROM transitions WHERE thesis_id=? ORDER BY id", (thesis_id,))]
        if redact_operator:
            for t in out["transitions"]:
                if t["actor_role"] == "operator" and t["note"]:
                    t["note"] = REDACTED_NOTE
        out["verdicts"] = [{**dict(r), "concerns": json.loads(r["concerns"])} for r in self.db.execute("SELECT * FROM verdicts WHERE thesis_id=? ORDER BY id", (thesis_id,))]
        return out

    def list(self, state=None):
        rows = [self._summary(r["id"]) for r in self.db.execute("SELECT id FROM theses ORDER BY id")]
        return [r for r in rows if state is None or r["state"] == state]

    # ---- writes ------------------------------------------------------------------------------------------------
    def _validate(self, content):
        return thesis.validate(content, now=self.clock.now(), min_sample_n=self.get_setting("min_sample_n"))

    @contextmanager
    def _tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _file(self, thesis_id, kind, payload):
        """Queue a record for the Registrar (the permanent record). Called by the store itself, never chosen by an agent."""
        self.db.execute("INSERT INTO outbox (thesis_id, kind, payload, at) VALUES (?,?,?,?)",
                        (thesis_id, kind, json.dumps(payload, sort_keys=True), thesis.iso(self.clock.now())))

    def _log(self, thesis_id, from_state, to_state, role, actor, version, content_hash, note=""):
        expected = thesis.TRANSITIONS.get((from_state, to_state))
        if expected != role:
            raise StoreError(f"role {role!r} may not move a thesis from {from_state} to {to_state}" + (f" (that is {expected}'s move)" if expected else " (not a legal move)"))
        at = thesis.iso(self.clock.now())
        self.db.execute("INSERT INTO transitions (thesis_id, at, from_state, to_state, actor_role, actor, version, content_hash, note) VALUES (?,?,?,?,?,?,?,?,?)",
                        (thesis_id, at, from_state, to_state, role, actor, version, content_hash, note or ""))
        self._candidate_sync(thesis_id, to_state, note)
        if to_state not in ("draft", "revising"):          # drafts are a working copy; everything from the freeze on is filed
            self._file(thesis_id, "lifecycle", {"to_state": to_state, "from_state": from_state, "version": version, "content_hash": content_hash,
                                                "actor_role": role, "note": note or "", "at": at})

    def _note(self, note, name="note"):
        if note is None:
            return ""
        if not isinstance(note, str) or len(note) > 300 or CONTROL_RE.search(note):
            raise StoreError(f"{name} must be text of at most 300 characters without control characters")
        return note

    def _refuse_vetoed(self, content_hash):
        row = self.db.execute("SELECT thesis_id, version FROM verdicts WHERE content_hash=? AND verdict!='approve' LIMIT 1", (content_hash,)).fetchone()
        if row:
            raise StoreError(f"this exact content was already disputed by Counsel (thesis {row['thesis_id']} version {row['version']}): change it, do not resubmit it")

    def _counted_drafts(self, day):
        """Theses first drafted on `day` (UTC) that `max_drafts_per_day` counts: all but the one thesis of each submission of the person's."""
        return self.db.execute("SELECT count(*) FROM theses WHERE substr(created_at,1,10)=? AND id NOT IN (SELECT thesis_id FROM submission_theses)",
                               (day,)).fetchone()[0]

    def draft(self, content, *, author, wake_id=None):
        """`wake_id`: the waker's id of the Analyst wake that writes this draft (picks.py decides what such a wake may claim)."""
        content = self._validate(self.draft_origin(content, wake_id))
        cap = self.get_setting("max_drafts_per_day")
        now = self.clock.now()
        day = now.strftime("%Y-%m-%d")
        h = thesis.content_hash(content)
        self._refuse_vetoed(h)
        stamp = thesis.iso(now)
        with self._tx():                                  # the checks and the insert are one transaction
            key = None
            if content["origin"] != "analyst":
                trig = content.get("trigger")
                ref = trig.get("ref") if isinstance(trig, dict) and trig.get("kind") == "idea" else None
                pick = self.idea_pick(ref) if content["origin"] == PICK_ORIGIN else None
                key = pick["ref"] if pick else self.submission_of(ref, wake_id)
            taken = None if key is None else self.submission_thesis(key)
            if taken is not None:
                if content["origin"] == PICK_ORIGIN:
                    raise StoreError(f"the filter pick {content['subject']} already has thesis {taken} (one thesis per pick): revise it instead")
                key = None
            if cap is not None and key is None and self._counted_drafts(day) >= cap:
                again = "" if taken is None else f"; this submission already has thesis {taken}: revise it instead"
                raise StoreError(f"max_drafts_per_day ({cap}) reached for {day}{again}")
            cur = self.db.execute("INSERT INTO theses (subject, created_at, created_by) VALUES (?,?,?)", (content["subject"], stamp, author))
            tid = cur.lastrowid
            self.db.execute("INSERT INTO versions (thesis_id, version, content, content_hash, author, created_at) VALUES (?,?,?,?,?,?)",
                            (tid, 1, json.dumps(content, sort_keys=True), h, author, stamp))
            if key is not None:
                self.record_submission_thesis(key, tid)
            self._log(tid, None, "draft", "analyst", author, 1, h)
        return self._summary(tid)

    def _rounds(self, thesis_id):
        return self.db.execute("SELECT count(*) FROM verdicts WHERE thesis_id=?", (thesis_id,)).fetchone()[0]

    def revise(self, thesis_id, content, *, author):
        state = self._state(thesis_id)
        if state not in ("draft", "disputed", "revising"):
            raise StoreError(f"thesis {thesis_id} is {state}: only a draft, a disputed or a revising thesis can be revised")
        if state == "disputed":
            limit = self.get_setting("max_counsel_rounds")
            if limit is None or self._rounds(thesis_id) >= limit:
                raise StoreError(f"max_counsel_rounds is {'not set' if limit is None else f'reached ({limit})'}: the thesis can only be shelved or withdrawn")
        first = json.loads(self.db.execute("SELECT content FROM versions WHERE thesis_id=? AND version=1", (thesis_id,)).fetchone()["content"])
        content = self._validate(self.revision_origin(content, first))
        if content["subject"] != self.db.execute("SELECT subject FROM theses WHERE id=?", (thesis_id,)).fetchone()["subject"]:
            raise StoreError("a revision cannot change the subject; draft a new thesis")
        if content["origin"] != first["origin"]:
            raise StoreError("a revision cannot change the origin (analyst, user or earnings_filter)")
        latest = self._latest(thesis_id)
        h = thesis.content_hash(content)
        self._refuse_vetoed(h)
        to = "draft" if state == "draft" else "revising"
        with self._tx():
            self.db.execute("INSERT INTO versions (thesis_id, version, content, content_hash, author, created_at) VALUES (?,?,?,?,?,?)",
                            (thesis_id, latest["version"] + 1, json.dumps(content, sort_keys=True), h, author, thesis.iso(self.clock.now())))
            self._log(thesis_id, state, to, "analyst", author, latest["version"] + 1, h)
        return self._summary(thesis_id)

    def idea_drafts(self, refs, since):
        """Ids of theses still in `draft`, created at or after `since` (an ISO time), whose first version carries trigger {kind: idea, ref in refs}.
        The waker uses it to find what a user_idea wake made; it reads, never writes."""
        out = []
        for r in self.db.execute("SELECT t.id, v.content FROM theses t JOIN versions v ON v.thesis_id=t.id AND v.version=1 "
                                 "WHERE t.created_at>=? ORDER BY t.id", (since,)):
            trig = json.loads(r["content"]).get("trigger")
            if isinstance(trig, dict) and trig.get("kind") == "idea" and names_event(trig.get("ref"), refs) and self._state(r["id"]) == "draft":
                out.append(r["id"])
        return out

    def analyst_identity(self):
        """Who writes the versions frozen now: the person's declaration (`waker identity set --profile analyst`) plus the measured prompt hash.
        Nothing is defaulted: status is declared (vendor and model), partial (some) or undeclared (none). Outside content_hash by design."""
        vendor, model, pv = self.get_config("vendor.analyst"), self.get_config("model.analyst"), self.get_config("prompt_version.analyst")
        status = "declared" if vendor and model else "partial" if (vendor or model or pv) else "undeclared"
        sha, files = prompt_fingerprint()
        return {"status": status, "vendor": vendor, "model": model, "prompt_version": pv, "prompt_sha256": sha, "prompt_files": files,
                "source": "person_declaration"}

    def request_counsel(self, thesis_id, *, actor):
        state = self._state(thesis_id)
        if state not in ("draft", "revising"):
            raise StoreError(f"thesis {thesis_id} is {state}: only a draft or a revising thesis can be sent to Counsel")
        v = self._latest(thesis_id)
        content = json.loads(v["content"])
        with self._tx():
            # Every frozen version is shadow-tracked by the Registrar as a simulated order, whatever Counsel or the user say.
            self._file(thesis_id, "frozen_thesis", {"thesis_id": thesis_id, "version": v["version"], "content_hash": v["content_hash"],
                                                    "origin": content["origin"], "content": content, "shadow_track": True,
                                                    "analyst_identity": self.analyst_identity(), "frozen_at": thesis.iso(self.clock.now())})
            self._log(thesis_id, state, "submitted_to_counsel", "analyst", actor, v["version"], v["content_hash"])
        return self._summary(thesis_id)

    def counsel_verdict(self, thesis_id, *, version, content_hash, verdict, concerns, reasoning, model, vendor, actor):
        state = self._state(thesis_id)
        if state != "submitted_to_counsel":
            raise StoreError(f"thesis {thesis_id} is {state}: no Counsel round is open (the Analyst must send a draft first)")
        if verdict not in thesis.VERDICTS:
            raise StoreError(f"verdict must be one of {', '.join(thesis.VERDICTS)}")
        v = self._latest(thesis_id)
        if version != v["version"]:
            raise StoreError(f"version mismatch: the open round is for version {v['version']}, not {version}")
        if content_hash != v["content_hash"]:
            raise StoreError("hash mismatch: the verdict was not written about the frozen content")
        if not isinstance(concerns, list) or any(not isinstance(c, str) or not c.strip() or len(c) > 300 or CONTROL_RE.search(c) for c in concerns):
            raise StoreError("concerns must be a list of short texts (300 characters each)")
        if verdict != "approve" and not concerns:
            raise StoreError("a verdict other than approve needs concerns: say what must change")
        if not isinstance(reasoning, str) or not reasoning.strip() or len(reasoning) > 1000 or CONTROL_RE.search(reasoning):
            raise StoreError("reasoning must be text of at most 1000 characters")
        if not isinstance(model, str) or not model.strip() or len(model) > 80:
            raise StoreError("model must name the model that wrote the verdict")
        if not isinstance(vendor, str) or not vendor.strip() or len(vendor) > VENDOR_CAP or CONTROL_RE.search(vendor):
            raise StoreError(f"vendor must name the model's vendor (at most {VENDOR_CAP} characters): Counsel should not be the Analyst's vendor")
        to = "approved_by_counsel" if verdict == "approve" else "disputed"
        at = thesis.iso(self.clock.now())
        with self._tx():
            self.db.execute("INSERT INTO verdicts (thesis_id, version, content_hash, verdict, concerns, reasoning, model, vendor, actor, at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (thesis_id, version, content_hash, verdict, json.dumps(concerns), reasoning, model, vendor, actor, at))
            self._file(thesis_id, "counsel_verdict", {"version": version, "content_hash": content_hash, "verdict": verdict, "concerns": concerns,
                                                      "reasoning": reasoning, "model": model, "vendor": vendor, "at": at})
            self._log(thesis_id, "submitted_to_counsel", to, "counsel", actor, version, content_hash, note=verdict)
        return self._summary(thesis_id)

    def apply_transition(self, thesis_id, to_state, *, role, actor, note):
        """The generic, role-checked move (the named methods below are the intended entry points)."""
        state = self._state(thesis_id)
        v = self._latest(thesis_id)
        with self._tx():
            self._log(thesis_id, state, to_state, role, actor, v["version"], v["content_hash"], self._note(note))
        return self._summary(thesis_id)

    def withdraw(self, thesis_id, *, note, actor):
        return self.apply_transition(thesis_id, "withdrawn", role="analyst", actor=actor, note=note)

    def shelve(self, thesis_id, *, note, actor):
        return self.apply_transition(thesis_id, "shelved", role="analyst", actor=actor, note=note)

    # ---- the Operator: present the plan, record the person's answer (the person places any order by hand) -------------
    def plan_status(self, thesis_id):
        v = self._latest(thesis_id)
        as_of = thesis.parse_time(json.loads(v["content"])["as_of"])
        row = self.db.execute("SELECT at FROM rechecks WHERE thesis_id=? AND content_hash=? AND outcome='still_valid' ORDER BY id DESC LIMIT 1",
                              (thesis_id, v["content_hash"])).fetchone()
        return thesis.plan_status(as_of, thesis.parse_time(row["at"]) if row else None, self.clock.now(), self.get_setting("proposal_ttl_hours"))

    def stale_plans(self):
        return [{**t, "plan_status": self.plan_status(t["id"])} for s in ("approved_by_counsel", "presented_to_user") for t in self.list(state=s)
                if self.plan_status(t["id"])["stale"]]

    def present(self, thesis_id, *, actor, note):
        if self._state(thesis_id) != "approved_by_counsel":
            raise StoreError(f"thesis {thesis_id} is not approved by Counsel: only an approved plan can be presented to the person")
        v = self._latest(thesis_id)
        last = self.db.execute("SELECT * FROM verdicts WHERE thesis_id=? ORDER BY id DESC LIMIT 1", (thesis_id,)).fetchone()
        if last is None or last["verdict"] != "approve" or last["version"] != v["version"] or last["content_hash"] != v["content_hash"]:
            raise StoreError("the thesis changed after Counsel approved it (or no approval is on record): it cannot be presented")
        self.apply_transition(thesis_id, "presented_to_user", role="operator", actor=actor, note=note)
        out = self.get(thesis_id)
        status = self.plan_status(thesis_id)
        out["plan"] = out["content"]["plan"]
        out["data_quality"] = out["content"]["data_quality"]
        out["counsel_record"] = out["verdicts"]          # every round, dissent included
        out["plan_status"] = status
        out["recheck_required"] = status["stale"]
        return out

    def decide(self, thesis_id, *, decision, actor, note):
        if decision not in thesis.DECISIONS:
            raise StoreError(f"decision must be one of {', '.join(thesis.DECISIONS)}")
        if self._state(thesis_id) != "presented_to_user":
            raise StoreError(f"thesis {thesis_id} is not presented to the person: nothing to decide")
        if decision == "user_accepted" and self.plan_status(thesis_id)["stale"]:
            raise StoreError("the plan is stale: recheck it against current data (operator recheck) before the person accepts it")
        return self.apply_transition(thesis_id, decision, role="operator", actor=actor, note=note)

    def recheck(self, thesis_id, *, outcome, note, actor):
        if outcome not in thesis.RECHECK_OUTCOMES:
            raise StoreError(f"outcome must be one of {', '.join(thesis.RECHECK_OUTCOMES)}")
        state = self._state(thesis_id)
        if state not in ("approved_by_counsel", "presented_to_user"):
            raise StoreError(f"thesis {thesis_id} is {state}: only an approved or presented plan is rechecked")
        note = self._note(note)
        v = self._latest(thesis_id)
        with self._tx():
            self.db.execute("INSERT INTO rechecks (thesis_id, version, content_hash, outcome, note, actor, at) VALUES (?,?,?,?,?,?,?)",
                            (thesis_id, v["version"], v["content_hash"], outcome, note, actor, thesis.iso(self.clock.now())))
            if outcome == "no_longer_valid":
                self._log(thesis_id, state, "expired", "operator", actor, v["version"], v["content_hash"], f"recheck: {note}")
        return self._summary(thesis_id)

    def expire(self, thesis_id, *, actor, note):
        if not self.plan_status(thesis_id)["stale"]:
            raise StoreError(f"thesis {thesis_id} is not stale: only a stale plan can be expired (or fail a recheck)")
        return self.apply_transition(thesis_id, "expired", role="operator", actor=actor, note=note)

    # ---- filing: the outbox to the Registrar -----------------------------------------------------------------------
    @property
    def instance_id(self):
        row = self.db.execute("SELECT value FROM meta WHERE name='instance_id'").fetchone()
        if row is None:
            raise StoreError("this database has no instance id yet (open it once for writing)")
        return row[0]

    def pending_filings(self):
        rows = self.db.execute("SELECT o.* FROM outbox o LEFT JOIN filing_receipts r ON r.filing_id=o.id WHERE r.id IS NULL ORDER BY o.id")
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def pending_bundle(self):
        """The outbox export with its envelope. bundle_sha256 covers only the rows (canonical JSON), never generated_at."""
        rows = self.pending_filings()
        canon = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        env = {"format": ENVELOPE_FORMAT, "instance_id": self.instance_id, "generated_at": thesis.iso(self.clock.now()), "count": len(rows),
               "first_id": rows[0]["id"] if rows else None, "last_id": rows[-1]["id"] if rows else None,
               "bundle_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest()}
        return {"envelope": env, "pending": rows}

    def _check_receipt(self, filing_id, registrar_ref):
        if not isinstance(registrar_ref, str) or not registrar_ref.strip() or len(registrar_ref) > 100 or CONTROL_RE.search(registrar_ref):
            raise StoreError("registrar_ref must be a short reference (100 characters)")
        m = RECEIPT_RE.match(registrar_ref)
        if not m:
            raise StoreError("registrar_ref must look like rg1:<source>:<filing id>:<12 hex>")
        if m.group(1) != self.instance_id:
            raise StoreError(f"receipt is for instance {m.group(1)!r}, this database is {self.instance_id!r}")
        if int(m.group(2)) != filing_id:
            raise StoreError(f"receipt names filing {m.group(2)}, not {filing_id}")
        if self.db.execute("SELECT 1 FROM outbox WHERE id=?", (filing_id,)).fetchone() is None:
            raise StoreError(f"no filing {filing_id}")
        if self.db.execute("SELECT 1 FROM filing_receipts WHERE filing_id=?", (filing_id,)).fetchone():
            raise StoreError(f"filing {filing_id} already has a receipt")

    def confirm_filing(self, filing_id, *, registrar_ref, actor):
        self.confirm_filings([(filing_id, registrar_ref)], actor=actor)

    def confirm_filings(self, receipts, *, actor):
        """Record receipts all-or-nothing. Each ref must be rg1:<this instance id>:<that filing id>:<12 hex>."""
        receipts = list(receipts)
        seen = set()
        for fid, ref in receipts:
            if fid in seen:
                raise StoreError(f"filing {fid} appears twice")
            seen.add(fid)
            self._check_receipt(fid, ref)
        with self._tx():
            for fid, ref in receipts:
                self.db.execute("INSERT INTO filing_receipts (filing_id, registrar_ref, actor, at) VALUES (?,?,?,?)",
                                (fid, ref, actor, thesis.iso(self.clock.now())))

    # ---- reports -----------------------------------------------------------------------------------------------
    def save_report(self, *, kind, title, body, author):
        if not isinstance(kind, str) or not KIND_RE.match(kind):
            raise StoreError("kind must be a short slug such as premarket_review")
        if not isinstance(title, str) or not title.strip() or len(title) > 200 or CONTROL_RE.search(title):
            raise StoreError("title must be text of at most 200 characters")
        if not isinstance(body, str) or not body.strip() or len(body) > 20000:
            raise StoreError("body must be text of at most 20000 characters")
        cur = self.db.execute("INSERT INTO reports (at, kind, title, body, author) VALUES (?,?,?,?,?)",
                              (thesis.iso(self.clock.now()), kind, title, body, author))
        return {"id": cur.lastrowid}

    def get_report(self, report_id):
        row = self.db.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        if row is None:
            raise StoreError(f"report {report_id} not found")
        return dict(row)

    def list_reports(self, limit=50):
        return [dict(r) for r in self.db.execute("SELECT id, at, kind, title, author FROM reports ORDER BY id DESC LIMIT ?", (limit,))]

    # ---- one-time ticker lookups (ticker.py) -------------------------------------------------------------------
    def record_ticker_lookup(self, symbol, status, *, detail=""):
        cur = self.db.execute(
            "INSERT INTO ticker_lookups (symbol, at, status, detail) VALUES (?,?,?,?)",
            (symbol, thesis.iso(self.clock.now()), status, detail or ""),
        )
        return cur.lastrowid

    def ticker_lookups_since(self, since_iso):
        return self.db.execute(
            "SELECT COUNT(*) FROM ticker_lookups WHERE at >= ?",
            (since_iso if isinstance(since_iso, str) else thesis.iso(since_iso),),
        ).fetchone()[0]

    # ---- earnings refreshes (earnings_refresh.py) --------------------------------------------------------------
    def record_earnings_refresh(self, ref, event, status, detail):
        """Append the `start` or the `finish` of one refresh (one of each per ref)."""
        self.db.execute("INSERT INTO earnings_refresh_log (ref, event, at, status, detail_json) VALUES (?,?,?,?,?)",
                        (ref, event, thesis.iso(self.clock.now()), status, json.dumps(detail, sort_keys=True)))

    def earnings_refresh(self, ref):
        """{event: {at, status, detail}} of one refresh; {} when unknown."""
        rows = self.db.execute("SELECT event, at, status, detail_json FROM earnings_refresh_log WHERE ref=?", (ref,)).fetchall()
        return {r["event"]: {"at": r["at"], "status": r["status"], "detail": json.loads(r["detail_json"])} for r in rows}

    def open_earnings_refreshes(self):
        """(ref, start detail) of the refreshes started and not finished, newest first (a dead worker's stays here)."""
        rows = self.db.execute("SELECT ref, detail_json FROM earnings_refresh_log s WHERE event='start' AND NOT EXISTS "
                               "(SELECT 1 FROM earnings_refresh_log f WHERE f.ref=s.ref AND f.event='finish') ORDER BY id DESC").fetchall()
        return [(r["ref"], json.loads(r["detail_json"])) for r in rows]

    # ---- earnings picks (earnings_picks.py) --------------------------------------------------------------------
    def save_earnings_run(self, as_of, data_date, candidates, picks, summary):
        """Append one filter run: every scored candidate, the picked ones with their rank and style. Nothing is ever replaced."""
        picked = {p["symbol"]: p for p in picks}
        with self._tx():
            run_id = self.db.execute(
                "INSERT INTO earnings_runs (as_of, data_date, created_at, summary_json) VALUES (?,?,?,?)",
                (as_of, data_date, thesis.iso(self.clock.now()), json.dumps(summary, sort_keys=True)),
            ).lastrowid
            for c in candidates:
                p = picked.get(c["symbol"], {})
                details = {k: c.get(k) for k in ("metrics", "reasons_by_style", "timing", "estimate")}
                self.db.execute(
                    "INSERT INTO earnings_candidates (run_id, symbol, rank, style, score_a, score_b, report_date, "
                    "sessions_to_report, market_cap, num_estimates, price, dollar_volume_20d, details_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, c["symbol"], p.get("rank"), p.get("style"), float(c["score_a"]), float(c["score_b"]),
                     c["report_date"], int(c["sessions_to_report"]), c.get("market_cap"), c.get("num_estimates"),
                     float(c["price"]), float(c["dollar_volume_20d"]), json.dumps(details, sort_keys=True)),
                )
        return run_id

    def latest_earnings_run(self, as_of=None):
        """The run of the newest as_of (the last one made for it), or None. A run for a past date never replaces a newer one."""
        where, args = ("WHERE as_of = ?", (as_of,)) if as_of else ("", ())
        row = self.db.execute(f"SELECT * FROM earnings_runs {where} ORDER BY as_of DESC, id DESC LIMIT 1", args).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "as_of": row["as_of"], "data_date": row["data_date"], "run_at": row["created_at"],
                "summary": json.loads(row["summary_json"])}

    def latest_earnings_picks(self, as_of=None):
        """The picks of `latest_earnings_run` (none when that run picked none: older picks are never brought back)."""
        run = self.latest_earnings_run(as_of)
        if run is None:
            return []
        rows = self.db.execute(
            "SELECT * FROM earnings_candidates WHERE run_id = ? AND rank IS NOT NULL ORDER BY rank", (run["id"],)
        ).fetchall()
        out = []
        for r in rows:
            details = json.loads(r["details_json"])
            sym, style, rep = r["symbol"], r["style"], r["report_date"]
            out.append({
                "as_of": run["as_of"],
                "data_date": run["data_date"],
                "rank": r["rank"],
                "symbol": sym,
                "style": style,
                "winning_score": r["score_a"] if style.startswith("A") else r["score_b"],
                "score_a": r["score_a"],
                "score_b": r["score_b"],
                "report_date": rep,
                "timing": details.get("timing"),
                "sessions_to_report": r["sessions_to_report"],
                "market_cap": r["market_cap"],
                "num_estimates": r["num_estimates"],
                "price": r["price"],
                "dollar_volume_20d": r["dollar_volume_20d"],
                "reasons": (details.get("reasons_by_style") or {}).get(style, []),
                "metrics": details.get("metrics") or {},
                "review_command": review_command(sym),
            })
        return out
