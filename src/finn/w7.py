"""STAND-IN for the personal Registrar (W7) until it has an `approvals` table and a consent/submission record (neither exists in the Registrar repo).

Same contract the Registrar will have: append-only tables (triggers refuse UPDATE and DELETE), money never stored here. A later step replaces this
class by one that calls the Registrar; the commands do not change. stdlib sqlite3, file mode 600. If an append fails, the caller does not go on (fail closed).
"""
import os
import sqlite3
from pathlib import Path

SCHEMA = """
create table if not exists approvals(id integer primary key, command text not null, said text not null, at text not null, host text not null, session text not null);
create table if not exists consents(id integer primary key, command text not null, symbol text not null, disclosure_version text not null, at text not null);
create table if not exists submissions(id integer primary key, symbol text not null, submission_id text not null, at text not null);
create table if not exists submission_states(id integer primary key, submission_id text not null, state text not null, result text, at text not null);
create table if not exists requests(id integer primary key, symbol text not null, at text not null);
create table if not exists list_changes(id integer primary key, command text not null, list_name text not null, symbol text not null, at text not null);
"""
TABLES = ("approvals", "consents", "submissions", "submission_states", "requests", "list_changes")


class W7:
    def __init__(self, path):
        self.path = Path(path)

    def _db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists()
        db = sqlite3.connect(self.path, timeout=5)
        if fresh:
            os.chmod(self.path, 0o600)
        db.executescript(SCHEMA)
        for t in TABLES:
            for op in ("update", "delete"):
                db.execute(f"create trigger if not exists {t}_no_{op} before {op} on {t} begin select raise(abort, 'append-only'); end")
        return db

    def _insert(self, sql, args):
        db = self._db()
        try:
            with db:
                return db.execute(sql, args).lastrowid
        finally:
            db.close()

    def append_approval(self, command, said, host, session, at):
        return self._insert("insert into approvals(command,said,host,session,at) values(?,?,?,?,?)", (command, said, host, session, at))

    def append_consent(self, command, symbol, version, at):
        return self._insert("insert into consents(command,symbol,disclosure_version,at) values(?,?,?,?)", (command, symbol, version, at))

    def record_submission(self, symbol, submission_id, at):
        self._insert("insert into submissions(symbol,submission_id,at) values(?,?,?)", (symbol, submission_id, at))
        self._insert("insert into submission_states(submission_id,state,result,at) values(?,?,?,?)", (submission_id, "queued", None, at))

    def record_request(self, symbol, at):
        return self._insert("insert into requests(symbol,at) values(?,?)", (symbol, at))

    def record_list_change(self, command, list_name, symbol, at):
        return self._insert("insert into list_changes(command,list_name,symbol,at) values(?,?,?,?)",
                            (command, list_name, symbol, at))

    def add_state(self, submission_id, state, result, at):
        return self._insert("insert into submission_states(submission_id,state,result,at) values(?,?,?,?)", (submission_id, state, result, at))

    def open_submissions(self):
        """[(submission_id, symbol, last_state)] whose last state is not final."""
        db = self._db()
        try:
            rows = db.execute("select s.submission_id, s.symbol, (select state from submission_states t where t.submission_id=s.submission_id order by t.id desc limit 1) from submissions s order by s.id").fetchall()
        finally:
            db.close()
        return [r for r in rows if r[2] not in FINAL_STATES]


# the Desk's own final states (Desk/src/desk/ddl.py); queued and analyzing are open
FINAL_STATES = frozenset({"approved", "rejected", "discarded", "invalid", "not_covered", "refused_quota"})
