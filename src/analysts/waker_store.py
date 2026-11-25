"""The waker's tables in `analysts.db` and the methods on the store that use them (mixed into `AnalystStore`).

Politics (set only at the CLI, no defaults): the wake rules, the launcher command, the Lens file, the pause switch, and the numeric
limits (`debounce_seconds`, `max_wakes_per_hour`, `max_wakes_per_day`, `wake_cost_cents`, `max_daily_cost_usd`, which live in `settings`).
Append-only: `wake_rules_log` (add and remove events), `wake_audit` (every decision, with its reason), `scan_queue` (one row per UTC day).
`waker_config` holds the current launcher/lens/pause value; every change also goes to `settings_history` (name `waker.<key>`).
"""
import json
import re

from analysts import thesis
from analysts.errors import StoreError

WAKER_SCHEMA = """
CREATE TABLE IF NOT EXISTS wake_rules_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL, rule_id INTEGER NOT NULL, rule TEXT, actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wake_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
    profile TEXT, template TEXT, rule_ids TEXT NOT NULL, event_ids TEXT NOT NULL, scan_id INTEGER, cost_cents INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER, exit_code INTEGER, thesis_id INTEGER, version INTEGER);
CREATE TABLE IF NOT EXISTS scan_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL UNIQUE, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidate_wakes (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL UNIQUE, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS waker_config (name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
"""
WAKER_APPEND_ONLY = ("wake_rules_log", "wake_audit", "scan_queue", "candidate_wakes")

PROFILES = ("analyst",)            # hub rules wake the Analyst only; Counsel is woken by a submitted round (open_rounds), never by a hub event
TEMPLATES = ("event_digest", "user_idea", "analysis_request", "idea_search")      # `daily_scan` is reserved for `waker scan`, `candidate_review` for `waker candidates`, `counsel_review` for a submitted round
MATCH_FIELDS = ("kind", "source", "subject", "topic")
SLUG_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,39}\Z")
SUBJECT_RE = re.compile(r"^[A-Z0-9][A-Z0-9.^=-]{0,14}\Z")
CONFIG_KEYS = ("launcher.analyst", "launcher.counsel", "lens_file", "paused", "vendor.analyst", "vendor.counsel", "model.counsel", "model.analyst", "prompt_version.analyst")
WAKER_COLUMNS = (("thesis_id", "INTEGER"), ("version", "INTEGER"), ("cwake_id", "INTEGER"))      # added to `wake_audit` of databases made before the Counsel runner
# decisions in wake_audit: launch (an attempt started; counts against the limits and the cost), woke (launcher exit 0), failed (launcher failed,
# retried later), counsel_requested / counsel_refused (the waker sent a user idea's draft to Counsel, or was refused), skipped (deliberately not woken, with the reason), abandoned (retries used up), ignored (events no rule matches), info
FINAL = ("woke", "skipped", "abandoned")


def migrate_waker(db):
    have = {r[1] for r in db.execute("PRAGMA table_info(wake_audit)")}
    for name, kind in WAKER_COLUMNS:
        if name not in have:
            db.execute(f"ALTER TABLE wake_audit ADD COLUMN {name} {kind}")


class WakerStoreMixin:
    # ---- config ----------------------------------------------------------------------------------------------------
    def get_config(self, name):
        row = self.db.execute("SELECT value FROM waker_config WHERE name=?", (name,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_config(self, name, value, *, actor="person"):
        if name not in CONFIG_KEYS:
            raise StoreError(f"unknown waker setting {name!r}")
        before = self.get_config(name)
        if before == value:
            return False
        now = thesis.iso(self.clock.now())
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("INSERT INTO waker_config (name, value, updated_at) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (name, json.dumps(value), now))
        self.db.execute("INSERT INTO settings_history (at, name, before, after, actor) VALUES (?,?,?,?,?)",
                        (now, f"waker.{name}", None if before is None else json.dumps(before), json.dumps(value), actor))
        self.db.execute("COMMIT")
        return True

    def _put_config(self, name, value, actor, now):
        before = self.get_config(name)
        if before == value:
            return False
        self.db.execute("INSERT INTO waker_config (name, value, updated_at) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (name, json.dumps(value), now))
        self.db.execute("INSERT INTO settings_history (at, name, before, after, actor) VALUES (?,?,?,?,?)",
                        (now, f"waker.{name}", None if before is None else json.dumps(before), json.dumps(value), actor))
        return True

    def set_configs(self, items, *, actor="person"):
        """Several settings in ONE transaction: all are written or none (a failure rolls back). `items` is a list of (name, value)."""
        for name, _ in items:
            if name not in CONFIG_KEYS:
                raise StoreError(f"unknown waker setting {name!r}")
        now = thesis.iso(self.clock.now())
        self.db.execute("BEGIN IMMEDIATE")
        try:
            changed = [self._put_config(name, value, actor, now) for name, value in items]
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")
        return any(changed)

    # ---- rules -----------------------------------------------------------------------------------------------------
    def add_rule(self, rule, *, actor="person"):
        rule = self._check_rule(rule)
        now = thesis.iso(self.clock.now())
        self.db.execute("BEGIN IMMEDIATE")
        rule_id = (self.db.execute("SELECT COALESCE(MAX(rule_id), 0) FROM wake_rules_log").fetchone()[0]) + 1
        self.db.execute("INSERT INTO wake_rules_log (at, action, rule_id, rule, actor) VALUES (?,?,?,?,?)",
                        (now, "add", rule_id, json.dumps(rule, sort_keys=True), actor))
        self.db.execute("COMMIT")
        return {"id": rule_id, **rule}

    def remove_rule(self, rule_id, *, actor="person"):
        if rule_id not in {r["id"] for r in self.rules()}:
            raise StoreError(f"no active rule {rule_id}")
        self.db.execute("INSERT INTO wake_rules_log (at, action, rule_id, rule, actor) VALUES (?,?,?,?,?)",
                        (thesis.iso(self.clock.now()), "remove", rule_id, None, actor))

    def rules(self):
        """Active rules in id order (the first match wins). No rows means nothing wakes."""
        out = {}
        for r in self.db.execute("SELECT action, rule_id, rule FROM wake_rules_log ORDER BY id"):
            if r["action"] == "add":
                out[r["rule_id"]] = {"id": r["rule_id"], **json.loads(r["rule"])}
            else:
                out.pop(r["rule_id"], None)
        return [out[k] for k in sorted(out)]

    @staticmethod
    def _check_rule(rule):
        if not isinstance(rule, dict):
            raise StoreError("a rule is an object")
        extra = set(rule) - {"match", "profile", "template", "note"}
        if extra:
            raise StoreError(f"unknown rule fields: {sorted(extra)}")
        match = rule.get("match")
        if not isinstance(match, dict) or not match or set(match) - set(MATCH_FIELDS):
            raise StoreError(f"match needs at least one of {list(MATCH_FIELDS)} and nothing else")
        clean = {}
        for k, v in match.items():
            if k == "subject":
                v = v.upper() if isinstance(v, str) else v
                ok = isinstance(v, str) and SUBJECT_RE.match(v)
            else:
                ok = isinstance(v, str) and SLUG_RE.match(v)
            if not ok:
                raise StoreError(f"match.{k} is not a valid {'ticker' if k == 'subject' else 'slug'}")
            clean[k] = v
        if rule.get("profile") not in PROFILES:
            raise StoreError(f"profile must be one of {list(PROFILES)} (counsel is not built)")
        if rule.get("template") not in TEMPLATES:
            raise StoreError(f"template must be one of {list(TEMPLATES)}")
        note = rule.get("note", "")
        if not isinstance(note, str) or len(note) > 200 or thesis.CONTROL_RE.search(note):
            raise StoreError("note must be plain text of at most 200 characters")
        out = {"match": clean, "profile": rule["profile"], "template": rule["template"]}
        if note:
            out["note"] = note
        return out

    # ---- audit -----------------------------------------------------------------------------------------------------
    def audit(self, decision, reason, *, profile=None, template=None, rule_ids=(), event_ids=(), scan_id=None, cost_cents=0, attempt=None, exit_code=None,
              thesis_id=None, version=None, cwake_id=None):
        cur = self.db.execute(
            "INSERT INTO wake_audit (at, decision, reason, profile, template, rule_ids, event_ids, scan_id, cost_cents, attempt, exit_code, thesis_id, version, cwake_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (thesis.iso(self.clock.now()), decision, reason, profile, template, json.dumps(sorted(rule_ids)), json.dumps(list(event_ids)), scan_id, cost_cents, attempt, exit_code,
             thesis_id, version, cwake_id))
        return cur.lastrowid

    def audit_rows(self, limit=50):
        rows = self.db.execute("SELECT * FROM wake_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "rule_ids": json.loads(r["rule_ids"]), "event_ids": json.loads(r["event_ids"])} for r in reversed(rows)]

    def launches_since(self, since):
        return self.db.execute("SELECT COUNT(*) FROM wake_audit WHERE decision='launch' AND at >= ?", (thesis.iso(since),)).fetchone()[0]

    def cost_cents_since(self, since):
        return self.db.execute("SELECT COALESCE(SUM(cost_cents), 0) FROM wake_audit WHERE decision='launch' AND at >= ?", (thesis.iso(since),)).fetchone()[0]

    # ---- the daily scan queue ----------------------------------------------------------------------------------------
    def enqueue_scan(self):
        """One scan per UTC day: a second call the same day is a no-op. Returns (scan_id, newly_queued)."""
        now = self.clock.now()
        day = now.strftime("%Y-%m-%d")
        cur = self.db.execute("INSERT OR IGNORE INTO scan_queue (day, at) VALUES (?,?)", (day, thesis.iso(now)))
        row = self.db.execute("SELECT id FROM scan_queue WHERE day=?", (day,)).fetchone()
        return row["id"], cur.rowcount == 1

    def pending_scans(self, with_day=False):
        """Queued scans with no final decision yet (ids, or (id, day) pairs)."""
        rows = self.db.execute(
            "SELECT id, day FROM scan_queue WHERE id NOT IN (SELECT scan_id FROM wake_audit WHERE scan_id IS NOT NULL AND decision IN ('woke','skipped','abandoned')) ORDER BY id")
        return [(r["id"], r["day"]) if with_day else r["id"] for r in rows]

    def failed_attempts(self, scan_id):
        """Real launcher failures of a scan; an interrupt (shutdown) is not a failure."""
        return self.db.execute("SELECT COUNT(*) FROM wake_audit WHERE scan_id=? AND decision='failed' AND reason<>'interrupted'", (scan_id,)).fetchone()[0]

    # ---- the candidate review wake: one per UTC day, only while candidates wait ------------------------------------------
    def enqueue_candidate_wake(self):
        """(wake_id, newly_queued, waiting): a wake for the Analyst to review the radar's queued candidates. Nothing is queued when no candidate is
        waiting; one per UTC day, a second call the same day is a no-op."""
        waiting = len(self.candidates(waiting=True))
        if not waiting:
            return None, False, 0
        now = self.clock.now()
        day = now.strftime("%Y-%m-%d")
        cur = self.db.execute("INSERT OR IGNORE INTO candidate_wakes (day, at) VALUES (?,?)", (day, thesis.iso(now)))
        row = self.db.execute("SELECT id FROM candidate_wakes WHERE day=?", (day,)).fetchone()
        return row["id"], cur.rowcount == 1, waiting

    def pending_candidate_wakes(self):
        rows = self.db.execute(
            "SELECT id, day FROM candidate_wakes WHERE id NOT IN (SELECT cwake_id FROM wake_audit WHERE cwake_id IS NOT NULL AND decision IN ('woke','skipped','abandoned')) ORDER BY id")
        return [(r["id"], r["day"]) for r in rows]

    def failed_candidate_attempts(self, cwake_id):
        return self.db.execute("SELECT COUNT(*) FROM wake_audit WHERE cwake_id=? AND decision='failed' AND reason<>'interrupted'", (cwake_id,)).fetchone()[0]

    # ---- Counsel rounds: a frozen version submitted to Counsel (no hub event involved) --------------------------------------
    def _round_marks(self, thesis_id, version):
        """(id of the last requeue, last decision since it) for one round, from the append-only audit."""
        q = "SELECT id, decision, reason FROM wake_audit WHERE thesis_id=? AND version=? AND profile='counsel' ORDER BY id"
        rows = self.db.execute(q, (thesis_id, version)).fetchall()
        since = max([r["id"] for r in rows if r["reason"] == "counsel_requeue"], default=0)
        return since, [r for r in rows if r["id"] > since and r["decision"] != "info"]

    def open_rounds(self):
        """Theses whose latest state is `submitted_to_counsel` (no verdict yet), with whether the waker already reached a final decision for the round
        (`final`: woke, skipped or abandoned, so it will not wake again until `requeue_round`) and the last decision."""
        out = []
        ids = self.db.execute("SELECT thesis_id FROM transitions tr WHERE id=(SELECT MAX(id) FROM transitions WHERE thesis_id=tr.thesis_id) "
                              "AND to_state='submitted_to_counsel' ORDER BY thesis_id").fetchall()
        for r in ids:
            v = self.db.execute("SELECT version, content_hash FROM versions WHERE thesis_id=? ORDER BY version DESC LIMIT 1", (r["thesis_id"],)).fetchone()
            _, rows = self._round_marks(r["thesis_id"], v["version"])
            last = rows[-1]["decision"] if rows else None
            out.append({"thesis_id": r["thesis_id"], "version": v["version"], "content_hash": v["content_hash"], "final": last in FINAL, "last_decision": last})
        return out

    def round_failures(self, thesis_id, version):
        _, rows = self._round_marks(thesis_id, version)
        return sum(1 for r in rows if r["decision"] == "failed" and r["reason"] != "interrupted")

    def requeue_round(self, thesis_id, *, actor="person"):
        """The person's way to wake Counsel again for a round whose wake was final (skipped, abandoned, or a launcher that exited 0 without a verdict)."""
        rounds = [r for r in self.open_rounds() if r["thesis_id"] == thesis_id]
        if not rounds:
            raise StoreError(f"thesis {thesis_id} has no open Counsel round")
        if not rounds[0]["final"]:
            raise StoreError(f"the Counsel round of thesis {thesis_id} is still waiting for its wake")
        self.audit("info", "counsel_requeue", profile="counsel", template="counsel_review", thesis_id=thesis_id, version=rounds[0]["version"])

    # ---- revising a disputed thesis: the person's request, picked up by the running waker -------------------------------
    def _revision_marks(self, thesis_id, version):
        """(pending, failures since the last request) for one disputed version, from the append-only audit: a request is pending until a final decision follows it."""
        q = "SELECT id, decision, reason FROM wake_audit WHERE thesis_id=? AND version=? AND template='revise_disputed' ORDER BY id"
        rows = self.db.execute(q, (thesis_id, version)).fetchall()
        since = max([r["id"] for r in rows if r["reason"] == "revise_request"], default=0)
        decided = [r for r in rows if r["id"] >= since and (r["reason"] == "revise_request" or r["decision"] in FINAL)]
        pending = bool(decided) and decided[-1]["reason"] == "revise_request"
        return pending, sum(1 for r in rows if r["id"] > since and r["decision"] == "failed" and r["reason"] != "interrupted")

    def revision_state(self, thesis_id):
        """The thesis state after a revision wake, but only when the latest version has no stored Counsel verdict ('disputed' is returned as is: nothing was revised)."""
        state = self._state(thesis_id)
        if state != "revising":
            return state
        v = self._latest(thesis_id)
        row = self.db.execute("SELECT 1 FROM verdicts WHERE thesis_id=? AND version=? AND content_hash=?", (thesis_id, v["version"], v["content_hash"])).fetchone()
        return None if row else state

    def revision_facts(self, thesis_id):
        """What a revision wake needs, checked: (thesis_id, version, content_hash, verdict word, rounds used, max_counsel_rounds). Raises StoreError unless
        the thesis is `disputed`, the latest version has a stored Counsel verdict, max_counsel_rounds is set and rounds used are below it."""
        state = self._state(thesis_id)
        if state != "disputed":
            raise StoreError(f"thesis {thesis_id} is {state}: only a disputed thesis can be revised after Counsel")
        limit = self.get_setting("max_counsel_rounds")
        if limit is None:
            raise StoreError("max_counsel_rounds is not set (the person sets it): the thesis can only be shelved or withdrawn")
        used = self._rounds(thesis_id)
        if used >= limit:
            raise StoreError(f"max_counsel_rounds is reached ({limit}): the thesis can only be shelved or withdrawn")
        v = self._latest(thesis_id)
        row = self.db.execute("SELECT verdict FROM verdicts WHERE thesis_id=? AND version=? AND content_hash=? ORDER BY id DESC LIMIT 1",
                              (thesis_id, v["version"], v["content_hash"])).fetchone()
        if row is None or row["verdict"] not in ("require_changes", "reject"):
            raise StoreError(f"thesis {thesis_id}: the latest version has no stored Counsel verdict that disputes it")
        return thesis_id, v["version"], v["content_hash"], row["verdict"], used, limit

    def request_revision(self, thesis_id, *, actor="person"):
        """The person's command: queue an Analyst wake (template `revise_disputed`) for a disputed thesis. It only writes an audit row; the running waker
        picks it up and applies the same limits, cost cap, pause and debounce as for any wake."""
        tid, version, h, verdict, used, limit = self.revision_facts(thesis_id)
        if self._revision_marks(tid, version)[0]:
            raise StoreError(f"the revision of thesis {thesis_id} version {version} is still waiting for its wake")
        self.audit("info", "revise_request", profile="analyst", template="revise_disputed", thesis_id=tid, version=version)
        return {"thesis_id": tid, "version": version, "verdict": verdict, "rounds_used": used, "max_counsel_rounds": limit}

    def pending_revisions(self):
        """Requests waiting for a wake, as revision_facts tuples with the failure count; one whose thesis moved meanwhile is returned with None facts."""
        out = []
        for r in self.db.execute("SELECT DISTINCT thesis_id, version FROM wake_audit WHERE template='revise_disputed' AND reason='revise_request' ORDER BY thesis_id, version"):
            pending, failures = self._revision_marks(r["thesis_id"], r["version"])
            if pending:
                out.append((r["thesis_id"], r["version"], failures))
        return out
