"""Idea candidates: the radar's queue for the Analyst's review.

Mechanism only. The person's rules (setting `candidate_signals`, no
default) decide which logged radar rows become candidates; the Analyst
reviews them (drop, or link a thesis draft); only CODE vets (Counsel's
approve) or drops (a final dispute, a closed thesis) or expires them.
Money-blind: a candidate holds radar numbers and codes, never capital,
broker or size. `reason` is the Analyst's own text: untrusted.

Tables: `candidates` (current state; rows are never deleted) and
`candidate_history` (append-only: every transition, with who and why).
"""
import json
import re
from datetime import date, timedelta

from analysts import thesis
from analysts.errors import AnalystsError, StoreError

CANDIDATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
  subject TEXT NOT NULL, kind TEXT NOT NULL, as_of TEXT NOT NULL,
  facts_json TEXT NOT NULL, created_at TEXT NOT NULL,
  review_expires_at TEXT, state TEXT NOT NULL, reason TEXT,
  thesis_id INTEGER REFERENCES theses(id), vetted_at TEXT,
  vetted_expires_at TEXT, offer_count INTEGER NOT NULL DEFAULT 0,
  last_offered_at TEXT, UNIQUE (subject, kind, as_of));
CREATE TABLE IF NOT EXISTS candidate_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id INTEGER NOT NULL REFERENCES candidates(id),
  at TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL,
  actor_role TEXT NOT NULL, actor TEXT NOT NULL, thesis_id INTEGER,
  note TEXT);
CREATE TRIGGER IF NOT EXISTS candidates_no_delete BEFORE DELETE ON
  candidates BEGIN SELECT RAISE(ABORT, 'append-only: candidates'); END;
"""
APPEND_ONLY = ("candidate_history",)


def migrate(db):
    """Additive and idempotent: columns a database from before lacks."""
    have = {r[1] for r in db.execute("PRAGMA table_info(candidates)")}
    if "offer_count" not in have:
        db.execute("ALTER TABLE candidates ADD COLUMN offer_count "
                   "INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE candidates SET offer_count = 1 WHERE state = "
                   "'reviewing'")          # they were offered once at least
    if "last_offered_at" not in have:
        db.execute("ALTER TABLE candidates ADD COLUMN last_offered_at TEXT")

STATES = ("queued", "reviewing", "drop", "thesis_drafted", "in_counsel",
          "vetted", "expired")
WAITING = ("queued", "reviewing")        # shown to the Analyst
JUDGED = ("thesis_drafted", "in_counsel")  # the Analyst made its call
OPEN = WAITING + JUDGED + ("vetted",)    # not terminal
DEDUP_KINDS = ("rank_change", "top_rs")  # one open candidate per sector
VERDICTS = ("drop", "thesis")            # the Analyst's two verdicts
KINDS = ("rank_change", "top_rs", "own_names_breadth")
REASON_CAP = 200
LIST_CAP = 50                            # rows in a wake prompt
TEXT_TRUST = {"reason": "llm_authored",
              "facts": "outside_data: numbers from the radar log",
              "history.note": "llm_authored for rows by the analyst "
                              "role (its own words); code rows are fixed "
                              "text"}
SUBJECT_RE = re.compile(r"^[A-Z0-9][A-Z0-9.^=-]{0,14}\Z")
DAY_RE = re.compile(r"^\d{4}-\d\d-\d\d\Z")
FACT_KEYS = ("rank", "rank_then", "n_ranked", "n_ranked_then",
             "rank_change", "rs_short", "rs_long", "ret_short", "ret_long",
             "dist_fast", "dist_slow", "above_fast", "above_slow", "close")
BREADTH_KEYS = ("share", "above", "counted", "names")
SETTING_NAMES = ("candidate_signals", "candidate_review_ttl_hours",
                 "vetted_idea_ttl_days", "max_candidates_per_day",
                 "candidate_max_age_sessions")

EXAMPLE_SIGNALS = ('[{"kind": "rank_change", "min_abs": 3}, '
                   '{"kind": "top_rs", "k": 3}]')


def _whole(v, low=1):
    return isinstance(v, int) and not isinstance(v, bool) and v >= low


def _share(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and 0 <= v <= 1)


def validate_signals(value):
    """The person's rule list, checked. Parameters are theirs: no default."""
    if not isinstance(value, list):
        raise StoreError("candidate_signals must be a JSON list of rules, "
                         f"for example {EXAMPLE_SIGNALS}")
    out = []
    for r in value:
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            raise StoreError(f"each rule is an object with a kind in "
                             f"{list(KINDS)}")
        kind, rest = r["kind"], {k: v for k, v in r.items() if k != "kind"}
        if kind == "rank_change":
            ok = set(rest) == {"min_abs"} and _whole(rest.get("min_abs"))
            need = "min_abs (a whole number of at least 1)"
        elif kind == "top_rs":
            ok = set(rest) == {"k"} and _whole(rest.get("k"))
            need = "k (a whole number of at least 1)"
        else:
            share = {k: v for k, v in rest.items() if k != "min_counted"}
            ok = (set(share) in ({"min_share"}, {"max_share"})
                  and all(_share(v) for v in share.values())
                  and set(rest) - set(share) <= {"min_counted"}
                  and ("min_counted" not in rest
                       or _whole(rest["min_counted"])))
            need = ("exactly one of min_share or max_share (0 to 1), "
                    "and optionally min_counted (a whole number of at "
                    "least 1: names counted)")
        if not ok:
            raise StoreError(f"rule {kind} needs {need} and nothing else")
        out.append(dict(r))
    return out


def _num(v):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    return v if ok or isinstance(v, bool) else None


def facts_from_row(r, meta):
    """Numbers only, from one logged radar row plus the run's identity."""
    f = {k: _num(r.get(k)) for k in FACT_KEYS if k in r}
    b = r.get("breadth")
    if isinstance(b, dict):
        f["breadth"] = {k: _num(b.get(k)) for k in BREADTH_KEYS}
    f.update(meta)
    return f


def matches(rule, r):
    kind = rule["kind"]
    if kind == "rank_change":
        c = r.get("rank_change")
        return isinstance(c, int) and abs(c) >= rule["min_abs"]
    if kind == "top_rs":
        return isinstance(r.get("rank"), int) and r["rank"] <= rule["k"]
    b = r.get("breadth")
    s = b.get("share") if isinstance(b, dict) else None
    if s is None:
        return False
    if rule.get("min_counted") is not None:
        n = b.get("counted")
        if not isinstance(n, (int, float)) or n < rule["min_counted"]:
            return False
    if "min_share" in rule:
        return s >= rule["min_share"]
    return s <= rule["max_share"]


def _plus(stamp, **delta):
    return thesis.iso(thesis.parse_time(stamp) + timedelta(**delta))


def review_due_at(c, ttl, last_at):
    """When review time ends, from the CURRENT setting (None = never).
    Waiting rows keep a stamp written at enqueue, else created_at + ttl;
    judged rows (draft linked, in Counsel) count from their last move."""
    if c["state"] in WAITING:
        if c["review_expires_at"] is not None:
            return c["review_expires_at"]
        return _plus(c["created_at"], hours=ttl) if ttl else None
    if c["state"] in JUDGED and ttl and last_at:
        return _plus(last_at, hours=ttl)
    return None


def vetted_due_at(c, days):
    """The stored stamp, else vetted_at + the CURRENT days (None = never)."""
    if c["vetted_expires_at"] is not None:
        return c["vetted_expires_at"]
    if days and c["vetted_at"]:
        return _plus(c["vetted_at"], days=days)
    return None


def weekdays_between(first, last):
    """Weekdays after `first` up to and including `last` (dates)."""
    n, d = 0, first
    while d < last:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


def labelled_history(rows):
    """History rows for an agent or the person: the Analyst's own notes
    (a drop reason) are labelled as the model's words."""
    out = []
    for r in rows:
        r = dict(r)
        if r.get("note") is not None and r["actor_role"] == "analyst":
            r["note"] = {"llm_authored": True, "text": r["note"]}
        out.append(r)
    return out


def _pick_run(db, version, as_of):
    from analysts import radar
    prof = radar.resolve(db, version) if version else radar.require_active(db)
    q = ("SELECT as_of, complete, retro, staleness FROM radar_meta "
         "WHERE version_hash = ?")
    if as_of:
        m = db.execute(q + " AND as_of = ?", (prof["hash"], as_of))
    else:
        m = db.execute(q + " AND retro = 0 ORDER BY as_of DESC LIMIT 1",
                       (prof["hash"],))
    return prof, m.fetchone()


def enqueue(store, clock, *, as_of=None, version=None, actor="code",
            include_retro=False):
    """Apply the person's rules to ONE logged radar date (the latest
    complete, non-retro one, or --as-of). Reads the log, never recomputes;
    no model, no network. (subject, kind, as_of) is unique, so a rerun adds
    nothing. A retro date (an explicit past --as-of run) needs
    include_retro; `candidate_max_age_sessions` (unset = no check) refuses
    an old run; an open (subject, kind) of top_rs or rank_change is not
    queued again."""
    from analysts import radar
    db = store.db
    if as_of is not None and not DAY_RE.match(str(as_of)):
        raise AnalystsError("--as-of must be YYYY-MM-DD")
    rules = store.get_setting("candidate_signals")
    ttl = store.get_setting("candidate_review_ttl_hours")
    cap = store.get_setting("max_candidates_per_day")
    vet = store.get_setting("vetted_idea_ttl_days")
    max_age = store.get_setting("candidate_max_age_sessions")
    msgs = []
    if rules is None:
        msgs.append("candidate_signals not set: nothing is enqueued "
                    "(the person sets the rules)")
    elif not rules:
        msgs.append("candidate_signals is an empty list: nothing is "
                    "enqueued")
    msgs.append("candidate_review_ttl_hours not set: queued candidates "
                "never expire" if ttl is None else
                f"queued candidates expire after {ttl} h")
    msgs.append("vetted_idea_ttl_days not set: vetted ideas never expire"
                if vet is None else f"vetted ideas expire after {vet} days")
    if cap is None:
        msgs.append("max_candidates_per_day not set: no daily cap")
    if max_age is None:
        msgs.append("candidate_max_age_sessions not set: a radar run of "
                    "any age is used")
    out = {"as_of": None, "created": 0, "existing": 0, "skipped_by_cap": 0,
           "skipped_open": 0, "enqueued": [], "messages": msgs}
    if not rules:
        return out
    prof, m = _pick_run(db, version, as_of)
    if m is None:
        raise AnalystsError(
            "no radar date is logged for the profile"
            + (f" on {as_of}" if as_of else "")
            + "; run `analysts radar run` first")
    out["as_of"] = m["as_of"]
    if m["retro"] and not include_retro:
        raise AnalystsError(
            f"{m['as_of']} is a retro radar run (an explicit past --as-of);"
            " pass --include-retro to enqueue from it")
    if not m["complete"]:
        msgs.append(f"{m['as_of']} is not a complete radar date: "
                    "nothing is enqueued")
        return out
    if json.loads(m["staleness"] or "{}").get("stale"):
        msgs.append(f"{m['as_of']} is stale data: nothing is enqueued")
        return out
    now = clock.now()
    if max_age is not None:
        age = weekdays_between(date.fromisoformat(m["as_of"]),
                               now.date())
        if age > max_age:
            msgs.append(f"{m['as_of']} is older than {max_age} sessions "
                        f"({age} weekdays): nothing is enqueued")
            return out
    day = now.strftime("%Y-%m-%d")
    stamp = thesis.iso(now)
    open_pairs = set()
    for c in store.candidates():
        due = vetted_due_at(c, vet) if c["state"] == "vetted" else None
        if c["state"] in OPEN and (due is None or due > stamp) \
                and c["kind"] in DEDUP_KINDS:
            open_pairs.add((c["subject"], c["kind"]))
    made = db.execute("SELECT COUNT(*) FROM candidates WHERE "
                      "substr(created_at, 1, 10) = ?", (day,)).fetchone()[0]
    meta = {"as_of": m["as_of"], "profile_hash": prof["hash"],
            "profile_name": prof["name"],
            "profile_version": prof["version"]}
    expires = (thesis.iso(now + timedelta(hours=ttl)) if ttl else None)
    rows = radar.logged_rows(db, prof["hash"], m["as_of"])
    for rule in rules:
        for r in rows:
            if not matches(rule, r["row"]):
                continue
            key = (r["symbol"], rule["kind"])
            if key in open_pairs and not store.candidate_exists(
                    r["symbol"], rule["kind"], m["as_of"]):
                out["skipped_open"] += 1
                continue
            if cap is not None and made >= cap:
                out["skipped_by_cap"] += 1
                continue
            cid = store.add_candidate(
                subject=r["symbol"], kind=rule["kind"], as_of=m["as_of"],
                facts=facts_from_row(r["row"], meta),
                review_expires_at=expires, actor=actor)
            if cid is None:
                out["existing"] += 1
            else:
                out["created"] += 1
                out["enqueued"].append(cid)
                made += 1
                open_pairs.add(key)
    if out["skipped_open"]:
        msgs.append(f"{out['skipped_open']} matches skipped: the sector "
                    "already has an open candidate of that kind")
    if out["skipped_by_cap"]:
        msgs.append(f"max_candidates_per_day ({cap}) reached: "
                    f"{out['skipped_by_cap']} matches not enqueued (the "
                    "cap picks by rule and rank order, not by signal "
                    "strength)")
    return out


# ---- views ---------------------------------------------------------------
def labelled(c):
    """The row as an agent or the person reads it: the reason is labelled."""
    c = dict(c)
    if c.get("reason") is not None:
        c["reason"] = {"llm_authored": True, "text": c["reason"]}
    return c


def _clean_subject(v):
    return v if isinstance(v, str) and SUBJECT_RE.match(v) else "(invalid)"


def prompt_lines(rows):
    """Candidates for a wake prompt: ids, codes and radar numbers re-checked
    field by field; the Analyst's earlier text never enters it."""
    out = []
    for c in rows[:LIST_CAP]:
        f = {k: v for k, v in c["facts"].items()
             if k in FACT_KEYS and _num(v) is not None}
        b = c["facts"].get("breadth")
        if isinstance(b, dict):
            f["breadth"] = {k: _num(b.get(k)) for k in BREADTH_KEYS}
        kind = c["kind"] if c["kind"] in KINDS else "(invalid)"
        day = c["as_of"] if DAY_RE.match(str(c["as_of"])) else "(invalid)"
        out.append(f"- candidate {int(c['id'])} | subject "
                   f"{_clean_subject(c['subject'])} | kind {kind} | as_of "
                   f"{day} | state {c['state']} | radar numbers "
                   + json.dumps(f, sort_keys=True))
    if len(rows) > LIST_CAP:
        out.append(f"({len(rows) - LIST_CAP} more, fetch via MCP "
                   "candidate_list)")
    return out


class CandidateStoreMixin:
    # ---- reads ----------------------------------------------------------
    def _cand(self, r):
        d = dict(r)
        d["facts"] = json.loads(d.pop("facts_json"))
        return d

    def candidates(self, state=None, waiting=False):
        q, a = "SELECT * FROM candidates", ()
        if waiting:
            q += " WHERE state IN ('queued', 'reviewing')"
        elif state is not None:
            q, a = q + " WHERE state = ?", (state,)
        order = " ORDER BY id"
        if waiting:                       # never offered first, then oldest
            order = " ORDER BY offer_count, id"
        try:
            try:
                rows = self.db.execute(q + order, a).fetchall()
            except Exception as e:        # read-only copy from before
                if "offer_count" not in str(e):
                    raise
                rows = self.db.execute(q + " ORDER BY id", a).fetchall()
        except Exception as e:                      # a database from before
            if "no such table" in str(e):
                return []
            raise
        return [self._cand(r) for r in rows]

    def candidate(self, cid):
        r = self.db.execute("SELECT * FROM candidates WHERE id = ?",
                            (cid,)).fetchone()
        if r is None:
            raise StoreError(f"candidate {cid} not found")
        return self._cand(r)

    def candidate_exists(self, subject, kind, as_of):
        return self.db.execute(
            "SELECT 1 FROM candidates WHERE subject = ? AND kind = ? AND "
            "as_of = ?", (subject, kind, as_of)).fetchone() is not None

    def candidate_history(self, cid):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM candidate_history WHERE candidate_id = ? "
            "ORDER BY id", (cid,))]

    def candidate_counts(self):
        out = {s: 0 for s in STATES}
        for r in self.candidates():
            out[r["state"]] += 1
        return out

    # ---- writes (each inside its own transaction unless one is open) ----
    def _cand_move(self, cid, to, role, actor, note=None, expected=None,
                   **cols):
        """One audited move. The write only lands if the row is still in
        the state it was read in (and in `expected`, when given)."""
        cur = self.candidate(cid)
        if expected is not None and cur["state"] != expected:
            raise StoreError(f"candidate {cid} is {cur['state']}, not "
                             f"{expected}: nothing was written")
        now = thesis.iso(self.clock.now())
        sets = {"state": to, **cols}
        done = self.db.execute(
            "UPDATE candidates SET " + ", ".join(f"{k} = ?" for k in sets)
            + " WHERE id = ? AND state = ?",
            (*sets.values(), cid, cur["state"]))
        if done.rowcount != 1:
            raise StoreError(f"candidate {cid} changed state meanwhile: "
                             "nothing was written")
        self.db.execute(
            "INSERT INTO candidate_history (candidate_id, at, from_state, "
            "to_state, actor_role, actor, thesis_id, note) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (cid, now, cur["state"], to, role, actor,
             cols.get("thesis_id", cur["thesis_id"]), note))

    def add_candidate(self, *, subject, kind, as_of, facts,
                      review_expires_at, actor):
        """The new id, or None when (subject, kind, as_of) already exists."""
        now = thesis.iso(self.clock.now())
        with self._tx():
            cur = self.db.execute(
                "INSERT OR IGNORE INTO candidates (source, subject, kind, "
                "as_of, facts_json, created_at, review_expires_at, state) "
                "VALUES ('radar',?,?,?,?,?,?, 'queued')",
                (subject, kind, as_of, json.dumps(facts, sort_keys=True),
                 now, review_expires_at))
            if cur.rowcount != 1:
                return None
            self.db.execute(
                "INSERT INTO candidate_history (candidate_id, at, "
                "from_state, to_state, actor_role, actor, note) "
                "VALUES (?,?,NULL,'queued','code',?,?)",
                (cur.lastrowid, now, actor, "radar enqueue"))
            return cur.lastrowid

    def mark_reviewing(self, ids, *, actor="waker"):
        """Candidates handed to a wake: queued becomes reviewing."""
        now = thesis.iso(self.clock.now())
        with self._tx():
            for cid in ids:
                st = self.candidate(cid)["state"]
                if st in WAITING:
                    self.db.execute(
                        "UPDATE candidates SET offer_count = offer_count "
                        "+ 1, last_offered_at = ? WHERE id = ?", (now, cid))
                if st == "queued":
                    self._cand_move(cid, "reviewing", "waker", actor,
                                    "offered to the Analyst",
                                    expected="queued")

    def review_candidate(self, cid, *, verdict, reason=None, thesis_id=None,
                         actor):
        """The Analyst's only write: drop with a reason, or link a thesis
        it just drafted. `vetted` is not a verdict: only code sets it."""
        if verdict not in VERDICTS:
            raise StoreError(f"verdict must be one of {', '.join(VERDICTS)}"
                             " (only code vets a candidate)")
        if reason is not None and (
                not isinstance(reason, str) or len(reason) > REASON_CAP
                or thesis.CONTROL_RE.search(reason)):
            raise StoreError(f"reason must be plain text of at most "
                             f"{REASON_CAP} characters")
        with self._tx():            # the checks and the write: one lock
            c = self.candidate(cid)
            if c["state"] not in WAITING:
                raise StoreError(
                    f"candidate {cid} is {c['state']}: only a queued or "
                    "reviewing candidate is reviewed (drop and thesis "
                    "are final for the Analyst)")
            if verdict == "drop":
                if not reason or not reason.strip():
                    raise StoreError("a drop needs a one-line reason")
                self._cand_move(cid, "drop", "analyst", actor, reason,
                                expected=c["state"], reason=reason)
            else:
                to = self._linkable(c, thesis_id, reason)
                self._cand_move(cid, to, "analyst", actor,
                                f"linked thesis {thesis_id}",
                                expected=c["state"], thesis_id=thesis_id,
                                reason=reason if reason else c["reason"])
        return self.candidate(cid)

    def _linkable(self, c, thesis_id, reason=None):
        if isinstance(thesis_id, bool) or not isinstance(thesis_id, int):
            raise StoreError("--thesis needs the id of the thesis draft")
        head = self.db.execute(
            "SELECT created_at, subject FROM theses WHERE id = ?",
            (thesis_id,)).fetchone()
        if head is None:
            raise StoreError(f"thesis {thesis_id} not found")
        state = self._state(thesis_id)
        if state not in ("draft", "revising", "submitted_to_counsel"):
            raise StoreError(f"thesis {thesis_id} is {state}: only a "
                             "draft not yet judged by Counsel can be "
                             "linked (state)")
        if head["created_at"] < c["created_at"]:
            raise StoreError(f"thesis {thesis_id} was made before the "
                             "candidate was queued; draft a new one")
        first = json.loads(self.db.execute(
            "SELECT content FROM versions WHERE thesis_id = ? AND "
            "version = 1", (thesis_id,)).fetchone()["content"])
        want = {"kind": "candidate", "ref": str(c["id"])}
        if first.get("origin") == "user" or first.get("trigger") != want:
            raise StoreError(
                f"thesis {thesis_id} does not declare candidate "
                f"{c['id']}: its first version needs origin analyst and "
                f"trigger {json.dumps(want)}")
        if head["subject"] != c["subject"] and not (
                reason and reason.strip()):
            raise StoreError(
                f"thesis {thesis_id} is about {head['subject']}, the "
                f"candidate about {c['subject']}: say why in a note "
                "(--reason)")
        taken = self.db.execute(
            "SELECT id FROM candidates WHERE thesis_id = ? AND id != ? AND "
            "state NOT IN ('drop', 'expired')", (thesis_id, c["id"])
        ).fetchone()
        if taken:
            raise StoreError(f"thesis {thesis_id} is already linked to "
                             f"candidate {taken['id']}")
        return "in_counsel" if state == "submitted_to_counsel" \
            else "thesis_drafted"

    def _candidate_sync(self, thesis_id, to_state, note=""):
        """Called inside every thesis transition (same transaction): the
        deterministic, audited moves of a linked candidate."""
        for r in self.db.execute(
                "SELECT id, state FROM candidates WHERE thesis_id = ? AND "
                "state IN ('thesis_drafted', 'in_counsel', 'vetted')",
                (thesis_id,)).fetchall():
            cid, st = r["id"], r["state"]
            if to_state == "submitted_to_counsel" and st == "thesis_drafted":
                self._cand_move(cid, "in_counsel", "code", "thesis",
                                "sent to Counsel")
            elif to_state == "approved_by_counsel" and st != "vetted":
                days = self.get_setting("vetted_idea_ttl_days")
                now = self.clock.now()
                self._cand_move(
                    cid, "vetted", "code", "thesis", "Counsel approved",
                    vetted_at=thesis.iso(now),
                    vetted_expires_at=(thesis.iso(now + timedelta(days=days))
                                       if days else None))
            elif to_state == "disputed" and st == "in_counsel":
                limit = self.get_setting("max_counsel_rounds")
                if limit is None or self._rounds(thesis_id) >= limit:
                    self._cand_move(cid, "drop", "code", "thesis",
                                    "Counsel: no rounds left",
                                    reason="counsel")
            elif to_state in ("withdrawn", "shelved"):
                self._cand_move(cid, "drop", "code", "thesis",
                                f"thesis {to_state}",
                                reason=f"thesis {to_state}")
            elif to_state == "expired" and st == "vetted":
                self._cand_move(cid, "expired", "code", "thesis",
                                "the plan expired")

    def _last_move(self, cid):
        return self.db.execute(
            "SELECT MAX(at) FROM candidate_history WHERE candidate_id = ?",
            (cid,)).fetchone()[0]

    def expire_due(self, *, actor="code"):
        """Candidates past their review time and vetted ideas past their
        vetted time become expired. A clock, not a judgment. Both times
        come from the CURRENT settings when no stamp was stored, so a TTL
        set later applies to rows already there; a candidate whose draft
        is linked or in Counsel counts from its last move."""
        now = thesis.iso(self.clock.now())
        out = {"review_expired": [], "vetted_expired": []}
        with self._tx():
            ttl = self.get_setting("candidate_review_ttl_hours")
            days = self.get_setting("vetted_idea_ttl_days")
            for c in self.candidates():
                st = c["state"]
                if st == "vetted":
                    due = vetted_due_at(c, days)
                    key, why = "vetted_expired", "vetted idea time ran out"
                elif st in WAITING + JUDGED:
                    due = review_due_at(c, ttl, self._last_move(c["id"]))
                    key, why = "review_expired", "review time ran out"
                else:
                    continue
                if due is not None and due <= now:
                    self._cand_move(c["id"], "expired", "code", actor, why,
                                    expected=st)
                    out[key].append(c["id"])
        return out
