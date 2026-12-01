"""Filter picks the person sends for review, and the origin `earnings_filter` (decided 2026-11-27). Mixed into `AnalystStore`.

`analysts idea submit --pick SYMBOL` records (ref, symbol, run_id) before it publishes the `idea` event. Hub event ids restart when the hub is wiped, so
the waker records event id -> ref -> source before each Analyst launch and the latest row of an id wins. A draft or a revision gets its origin from these
records, before its content is hashed: the model's `origin` is never trusted for a pick, and nobody can claim `earnings_filter` without a record.
A submission that can no longer produce a thesis (the hub did not take it, or the person sent it again after it was skipped or, for a pick,
after a review that wrote none) is closed: a row in `earnings_pick_unsent` (a pick) or `idea_submissions_closed` (any other). One pick (symbol and
report date, whatever the run) has at most one open submission without a thesis. `idea_words` keeps a digest of the words and the subject of the
other submissions, so the same ones sent again close the earlier ref.

Every `idea submit` also records its ref (`idea_submissions`) before it publishes: what still waits for the waker is counted against the cost cap.
`submission_theses` holds the one thesis of each submission the person made: only that one is left out of `max_drafts_per_day`, and a pick can
have no other while it is not withdrawn. All tables are append-only.
"""
import hashlib
import json
import re
import shlex

from analysts import thesis, waker
from analysts.errors import StoreError

ORIGIN = "earnings_filter"
SENT_AGAIN = "sent again as "
IDEA_TOPIC = "idea"
EVENT_REF_RE = re.compile(r"^(?:event:)?([0-9]{1,18})\Z")

PICK_SCHEMA = """
CREATE TABLE IF NOT EXISTS earnings_pick_ideas (id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES earnings_runs(id), at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS earnings_pick_unsent (ref TEXT PRIMARY KEY REFERENCES earnings_pick_ideas(ref), at TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idea_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL, ref TEXT NOT NULL, source TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idea_submissions (id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idea_submissions_closed (ref TEXT PRIMARY KEY, at TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS submission_theses (submission TEXT NOT NULL, thesis_id INTEGER PRIMARY KEY REFERENCES theses(id), at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idea_words (ref TEXT PRIMARY KEY, subject TEXT NOT NULL, digest TEXT NOT NULL);
"""
PICK_APPEND_ONLY = ("earnings_pick_ideas", "earnings_pick_unsent", "idea_events", "idea_submissions", "idea_submissions_closed", "submission_theses", "idea_words")
OLD_WAKER = ("the running waker is older than this code: it did not record the event of this wake, so the filter pick {symbol} would be filed "
             "under the wrong origin for good. Nothing was saved; the person stops and starts the waker (`analysts waker stop`, then "
             "`analysts waker start ...`)")

CLAIM_REFUSAL = ("origin earnings_filter is set by code from a pick sent with `analysts idea submit --pick SYMBOL`: a thesis cannot claim it; "
                 "the trigger {kind: idea, ref: ...} must name that pick's event id or idea ID")


def review_command(symbol):
    """The one command that sends a pick for review: it takes no words of the person's."""
    return f"analysts idea submit --pick {shlex.quote(symbol)}"


def _digest(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _idea_ref(content):
    """The ref of the content's trigger when it is an idea trigger, else None."""
    trig = content.get("trigger")
    ref = trig.get("ref") if isinstance(trig, dict) and trig.get("kind") == "idea" else None
    return ref if isinstance(ref, str) else None


def _is_idea_event(event):
    p = event.get("payload")
    return event.get("kind") == "message" and isinstance(p, dict) and p.get("topic") == IDEA_TOPIC


def _is_submission(event):
    """The shape `analysts idea submit` publishes (the waker's person template for an idea)."""
    return waker.person_template(event) == waker.IDEA_TEMPLATE


class PickStoreMixin:
    # ---- what the filter lists now ---------------------------------------------------------------------------------
    def current_earnings_picks(self, today):
        """(the latest run or None, its picks still listed on `today` (a New York date), how many were left out). A pick is left out once its report is
        today or past, or nearer than the person's `earnings_min_sessions`; `sessions_to_report` is counted from `today`."""
        run = self.latest_earnings_run()
        if run is None:
            return None, [], 0
        least = self.get_setting("earnings_min_sessions")
        shown, dropped = [], 0
        for p in self.latest_earnings_picks():
            left = thesis.weekdays_between(today, p["report_date"])
            if p["report_date"] <= today or (least is not None and left < least):
                dropped += 1
                continue
            shown.append({**p, "sessions_to_report": left})
        return run, shown, dropped

    # ---- the submissions -------------------------------------------------------------------------------------------
    def pick_submission(self, run_id, symbol):
        """The ref this pick of this run was last sent as and not closed, or None."""
        row = self.db.execute("SELECT ref FROM earnings_pick_ideas WHERE run_id=? AND symbol=? AND ref NOT IN (SELECT ref FROM earnings_pick_unsent) "
                              "ORDER BY id DESC LIMIT 1", (run_id, symbol)).fetchone()
        return row["ref"] if row else None

    def record_pick_idea(self, ref, symbol, run_id):
        """Written BEFORE the event is published, so the waker finds it. One per run and symbol, and none while a submission of the same symbol and
        report date from another run is open without a thesis (checked in the same transaction)."""
        with self._tx():
            sent = self.pick_submission(run_id, symbol) or next(
                (r for r in self.open_pick_submissions(run_id, symbol) if self.submission_thesis(r) is None), None)
            if sent:
                raise StoreError(f"the pick {symbol} of earnings run {run_id} was already sent as idea {sent}: `analysts idea show {sent}`")
            now = thesis.iso(self.clock.now())
            self.db.execute("INSERT INTO earnings_pick_ideas (ref, symbol, run_id, at) VALUES (?,?,?,?)", (ref, symbol, run_id, now))
            self.db.execute("INSERT OR IGNORE INTO idea_submissions (ref, at) VALUES (?,?)", (ref, now))

    def mark_pick_unsent(self, ref, reason):
        self.db.execute("INSERT INTO earnings_pick_unsent (ref, at, reason) VALUES (?,?,?)", (ref, thesis.iso(self.clock.now()), reason[:200]))

    def pick_by_ref(self, ref):
        row = self.db.execute("SELECT ref, symbol, run_id FROM earnings_pick_ideas WHERE lower(ref)=lower(?)", (ref,)).fetchone()
        return dict(row) if row else None

    # ---- every submission of the person's ---------------------------------------------------------------------------
    def record_submission(self, ref):
        """Written BEFORE the event is published: until the waker decides on it, it counts against the cost cap."""
        self.db.execute("INSERT OR IGNORE INTO idea_submissions (ref, at) VALUES (?,?)", (ref, thesis.iso(self.clock.now())))

    def close_submission(self, ref, reason):
        """No thesis may come from `ref` any more: the hub did not take it, or the person sent it again."""
        if self.submission_closed(ref):
            return
        if self.pick_by_ref(ref):
            self.mark_pick_unsent(ref, reason)
        else:
            self.db.execute("INSERT INTO idea_submissions_closed (ref, at, reason) VALUES (?,?,?)", (ref, thesis.iso(self.clock.now()), reason[:200]))

    def submission_closed(self, ref):
        if not isinstance(ref, str):
            return False
        return any(self.db.execute(f"SELECT 1 FROM {table} WHERE lower(ref)=lower(?)", (ref,)).fetchone()
                   for table in ("earnings_pick_unsent", "idea_submissions_closed"))

    def open_submissions(self):
        """(ref, when) of the submissions not closed, oldest first."""
        rows = self.db.execute("SELECT ref, at FROM idea_submissions WHERE ref NOT IN (SELECT ref FROM idea_submissions_closed) "
                               "AND ref NOT IN (SELECT ref FROM earnings_pick_unsent) ORDER BY id")
        return [(r["ref"], r["at"]) for r in rows]

    def pick_report_date(self, run_id, symbol):
        row = self.db.execute("SELECT report_date FROM earnings_candidates WHERE run_id=? AND symbol=?", (run_id, symbol)).fetchone()
        return row["report_date"] if row else None

    def pick_submissions(self, run_id, symbol, *, any_run=False):
        """Every ref this pick of this run was ever sent as, oldest first; `any_run`: also from every run with the same report date."""
        report = self.pick_report_date(run_id, symbol) if any_run else None
        rows = self.db.execute(
            "SELECT p.ref FROM earnings_pick_ideas p LEFT JOIN earnings_candidates c ON c.run_id=p.run_id AND c.symbol=p.symbol "
            "WHERE p.symbol=? AND (p.run_id=? OR c.report_date=?) ORDER BY p.id", (symbol, run_id, report))
        return [r["ref"] for r in rows]

    def open_pick_submissions(self, run_id, symbol):
        """The refs of this pick (symbol and report date, any run) that are not closed, oldest first."""
        return [r for r in self.pick_submissions(run_id, symbol, any_run=True) if not self.submission_closed(r)]

    def withdrawn(self, thesis_id):
        return self._state(thesis_id) == "withdrawn"

    def submission_thesis(self, key):
        """The thesis that holds the submission `key`, or None. A pick's withdrawn thesis holds nothing: it may be drafted or sent again."""
        ids = [r["thesis_id"] for r in self.db.execute("SELECT thesis_id FROM submission_theses WHERE submission=? ORDER BY thesis_id DESC",
                                                       (key.lower(),))]
        if ids and self.pick_by_ref(key):
            ids = [t for t in ids if not self.withdrawn(t)]
        return ids[0] if ids else None

    def had_thesis(self, key):
        return self.db.execute("SELECT 1 FROM submission_theses WHERE submission=?", (key.lower(),)).fetchone() is not None

    # ---- the words of the other submissions -------------------------------------------------------------------------
    def record_words(self, ref, subject, text):
        self.db.execute("INSERT OR IGNORE INTO idea_words (ref, subject, digest) VALUES (?,?,?)", (ref, subject or "", _digest(text)))

    def same_words(self, subject, text):
        """The open submissions of exactly these words and subject, oldest first."""
        rows = self.db.execute("SELECT ref FROM idea_words WHERE subject=? AND digest=?", (subject or "", _digest(text)))
        same = {r["ref"] for r in rows}
        return [ref for ref, _ in self.open_submissions() if ref in same]

    def words_subject(self, ref):
        row = self.db.execute("SELECT subject FROM idea_words WHERE lower(ref)=lower(?)", (ref,)).fetchone()
        return row["subject"] if row else None

    def sent_again_as(self, ref):
        """The ref that replaced this idea of the person's (not a pick), or None."""
        row = self.db.execute("SELECT reason FROM idea_submissions_closed WHERE lower(ref)=lower(?)", (ref,)).fetchone()
        return row["reason"][len(SENT_AGAIN):] if row and row["reason"].startswith(SENT_AGAIN) else None

    def thesis_submission(self, thesis_id):
        row = self.db.execute("SELECT submission FROM submission_theses WHERE thesis_id=?", (thesis_id,)).fetchone()
        return row["submission"] if row else None

    def record_submission_thesis(self, key, thesis_id):
        """Inside the draft's transaction."""
        self.db.execute("INSERT INTO submission_theses (submission, thesis_id, at) VALUES (?,?,?)", (key.lower(), thesis_id, thesis.iso(self.clock.now())))

    # ---- the waker's record of event ids ---------------------------------------------------------------------------
    def event_pick(self, event):
        """The pick submission this event is, or None: only the person's own idea event carries one."""
        return self.pick_by_ref(event["ref"]) if _is_submission(event) else None

    def record_idea_event(self, event):
        """event id -> ref -> source, kept for idea events and for any later event that reuses a recorded id (the hub was wiped). Source `user` or
        `earnings_filter` only for what `idea submit` publishes; every other event is `other` and vouches for nothing."""
        eid = int(event["id"])
        if not _is_idea_event(event) and self.db.execute("SELECT 1 FROM idea_events WHERE event_id=?", (eid,)).fetchone() is None:
            return
        ref = event.get("ref") if isinstance(event.get("ref"), str) else ""
        source = ORIGIN if self.event_pick(event) else "user" if _is_submission(event) else "other"
        self.db.execute("INSERT INTO idea_events (event_id, ref, source, at) VALUES (?,?,?,?)", (eid, ref[:200], source, thesis.iso(self.clock.now())))

    def _latest_idea_event(self, event_id, until=None):
        q, args = "SELECT ref, source FROM idea_events WHERE event_id=?", [int(event_id)]
        if until is not None:
            q, args = q + " AND at<=?", args + [until]
        return self.db.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()

    def recorded_event(self, ref):
        """(event id, first record, record at which the id was taken by another ref or None) of the person's submission `ref`, or None."""
        row = self.db.execute("SELECT event_id, MIN(at) AS since, MAX(id) AS last FROM idea_events WHERE lower(ref)=lower(?) AND source<>'other' "
                              "GROUP BY event_id ORDER BY MAX(id) DESC LIMIT 1", (ref,)).fetchone()
        if row is None:
            return None
        later = self.db.execute("SELECT at FROM idea_events WHERE event_id=? AND id>? AND lower(ref)<>lower(?) ORDER BY id LIMIT 1",
                                (row["event_id"], row["last"], ref)).fetchone()
        return row["event_id"], row["since"], later["at"] if later else None

    def has_submission_records(self):
        """False for a database no writer has opened since these tables exist (a reader creates nothing)."""
        have = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return set(PICK_APPEND_ONLY) <= have

    def submitted_at(self, ref):
        row = self.db.execute("SELECT at FROM idea_submissions WHERE lower(ref)=lower(?)", (ref,)).fetchone()
        return row["at"] if row else None

    def idea_event_ref(self, event_id, until=None):
        """The ref recorded for this event id (at `until` at the latest) when it is the person's submission, else None."""
        row = self._latest_idea_event(event_id, until)
        return row["ref"] if row and row["source"] != "other" else None

    def idea_pick(self, ref):
        """The pick a trigger ref names (an event id, `event:ID`, or the idea ID), or None. For an event id the latest recorded row wins."""
        if not isinstance(ref, str):
            return None
        ref = ref.strip()
        by_id = EVENT_REF_RE.match(ref)
        if by_id:
            row = self._latest_idea_event(by_id[1])
            if row is None or row["source"] != ORIGIN:
                return None
            ref = row["ref"]
        return self.pick_by_ref(ref.removeprefix("event:"))

    def _analyst_wake(self, wake_id):
        """The launch row of the Analyst wake `wake_id` (template, event ids, time), or None."""
        try:
            wake_id = int(wake_id)
        except (TypeError, ValueError):
            return None
        row = self.db.execute("SELECT template, event_ids, at FROM wake_audit WHERE id=? AND decision='launch' AND profile='analyst'", (wake_id,)).fetchone()
        return None if row is None else {"template": row["template"], "event_ids": json.loads(row["event_ids"]), "at": row["at"]}

    def submission_of(self, ref, wake_id=None):
        """The key of the recorded submission a trigger ref names, or None. Inside a wake only a `user_idea` wake's own event counts; outside one,
        an event id the waker recorded as the person's, or an idea ID that was submitted."""
        if not isinstance(ref, str):
            return None
        wake = self._analyst_wake(wake_id)
        if wake is not None:
            if wake["template"] != waker.IDEA_TEMPLATE:
                return None
            for eid in wake["event_ids"]:
                row = self._latest_idea_event(eid)
                if row is not None and row["source"] == "other":
                    continue
                if waker.names_event(ref, waker.trigger_forms([eid], [row["ref"]] if row else [])):
                    return row["ref"].lower() if row else f"event:{eid}@{wake['at'][:10]}"
            return None
        text = ref.strip()
        by_id = EVENT_REF_RE.match(text)
        if by_id:
            found = self.idea_event_ref(by_id[1])
            return found.lower() if found else None
        text = text.lower().removeprefix("event:")
        known = self.db.execute("SELECT 1 FROM idea_submissions WHERE lower(ref)=? UNION ALL SELECT 1 FROM earnings_pick_ideas WHERE lower(ref)=? "
                                "UNION ALL SELECT 1 FROM idea_events WHERE lower(ref)=? AND source<>'other' LIMIT 1", (text, text, text)).fetchone()
        return text if known else None

    def _refuse_old_waker(self, content, wake):
        """A waker started before this code records no event: its wake of a pick would file the thesis as the person's, permanently."""
        if any(self._latest_idea_event(i) for i in wake["event_ids"]):
            return
        waiting = self.db.execute(
            "SELECT symbol FROM earnings_pick_ideas p WHERE symbol=? AND ref NOT IN (SELECT ref FROM earnings_pick_unsent) "
            "AND ref NOT IN (SELECT ref FROM idea_events) AND lower(ref) NOT IN (SELECT submission FROM submission_theses)",
            (content.get("subject"),)).fetchone()
        if waiting:
            raise StoreError(OLD_WAKER.format(symbol=waiting["symbol"]))

    # ---- the origin of a draft and of a revision -------------------------------------------------------------------
    def draft_origin(self, content, wake_id=None):
        """`content` with the origin the records give it (a copy when it changes). Refused: a draft of a pick's wake without that pick's trigger,
        a pick outside its own wake or replaced, and origin user from a wake that reviews no idea."""
        if not isinstance(content, dict):
            return content
        ref = _idea_ref(content)
        wake = self._analyst_wake(wake_id)
        ids = wake["event_ids"] if wake and wake["template"] == waker.IDEA_TEMPLATE else []
        if ids:
            self._refuse_old_waker(content, wake)
        picks = [p for p in (self.idea_pick(str(i)) for i in ids) if p]
        if picks and ref not in {form for i in ids for form in (str(i), f"event:{i}")}:
            wanted = " or ".join(f'{{kind: idea, ref: "event:{i}"}}' for i in ids)
            raise StoreError(f"this wake reviews the filter pick {', '.join(p['symbol'] for p in picks)}: its draft needs trigger {wanted}")
        pick = self.idea_pick(ref)
        if pick is None:
            if content.get("origin") == ORIGIN:
                raise StoreError(CLAIM_REFUSAL)
        else:
            if wake is not None and pick["ref"] not in {p["ref"] for p in picks}:
                raise StoreError(f"idea {pick['ref']} is the filter pick {pick['symbol']}: it is reviewed only in its own wake")
            if self.submission_closed(pick["ref"]):
                raise StoreError(f"idea {pick['ref']} was closed: the pick {pick['symbol']} was sent again or never reached the hub")
            if content.get("subject") != pick["symbol"]:
                raise StoreError(f"idea {pick['ref']} is the filter pick {pick['symbol']}: the subject of its thesis must be {pick['symbol']}")
            content = {**content, "origin": ORIGIN}
        if wake is not None and wake["template"] != waker.IDEA_TEMPLATE and content.get("origin") == "user":
            raise StoreError(f"origin user is the person's own idea: this wake ({wake['template']}) reviews none, so its theses have origin analyst")
        return content

    def revision_origin(self, content, first):
        """A revision keeps the origin of version 1, which code set. An event id is not looked up again (ids restart); an idea ID is."""
        if not isinstance(content, dict):
            return content
        if first.get("origin") == ORIGIN:
            return {**content, "origin": ORIGIN}
        ref = _idea_ref(content)
        if ref is not None and not EVENT_REF_RE.match(ref.strip()) and self.idea_pick(ref):
            raise StoreError("a revision cannot change the origin: that trigger names a filter pick, so draft a new thesis for it")
        if content.get("origin") == ORIGIN:
            raise StoreError(CLAIM_REFUSAL)
        return content
