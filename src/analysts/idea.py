"""The person's idea intake: `analysts idea submit|show|list`.

submit : one `message` event, topic `idea`, payload {topic, origin: user, text}, to the local EventHub (publish token, loopback only, no proxy, no redirect).
         The ref is generated here (`idea-<UTC YYYYMMDDTHHMMSSZ>-<6 hex>`) and IS the idea ID the person sees. A text longer than the waker's prompt cap
         (512 characters), or one read from a file, is saved unchanged as the person's note `<notes_dir>/<ref>.md` and the event text is `note:<ref>` (the Analyst reads
         it through the note_get tool). The words are never rewritten.
show   : read-only; looks the event up on the hub (read token), the linked theses in the Analyst store and the waker audit, and prints one JSON object.
list   : read-only; the ideas known locally (theses whose trigger kind is idea).

Exit codes of submit: 0 stored or duplicate, 1 refused or bad input, 3 hub unreachable. Analysts never imports EventHub; this is a small client of its REST contract.
A token is never printed. This is the PERSON's group: no wake profile may run it.
"""
import http.client
import json
import os
import re
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from analysts import thesis
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore
from analysts.waker import USER_TEXT_CAP

TOPIC = "idea"
APPROVAL_MEANS = ("Counsel's approval means the thesis is well formed and honestly assessed; it is not a recommendation to trade "
                  "(see the Analyst's own recommendation)")
MAX_FILE_CHARS = 20000          # same limit as the note_get tool
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{8,200}\Z")
SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._=^/:-]{0,63}\Z")
REF_RE = re.compile(r"^idea-(\d{8}T\d{6}Z)-[0-9a-f]{6}\Z")
MAX_PAGES = 20
PAGE = 1000
TIMEOUT = 10
EXIT_OK, EXIT_REFUSED, EXIT_UNREACHABLE = 0, 1, 3


class Unreachable(Exception):
    pass


class Refused(Exception):
    def __init__(self, status, reason=""):
        self.status, self.reason = status, reason
        super().__init__(f"{status} {reason}")


def new_ref(now):
    return f"idea-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def note_name(ref):
    return ref.lower()


def check_text(text, *, from_file=False):
    if not isinstance(text, str) or not text.strip():
        raise AnalystsError("the idea text is empty")
    if thesis.CONTROL_RE.search(text):
        raise AnalystsError("the idea text contains control characters")
    if from_file and len(text) > MAX_FILE_CHARS:
        raise AnalystsError(f"the idea file is longer than {MAX_FILE_CHARS} characters")
    if len(text) > MAX_FILE_CHARS:
        raise AnalystsError(f"the idea text is longer than {MAX_FILE_CHARS} characters")
    return text


def build_fact(ref, event_text, subject, now):
    if subject and not SUBJECT_RE.match(subject):
        raise AnalystsError("bad subject: a ticker or short label")
    return {"kind": "message", "subject": subject or "", "ref": ref,
            "event_time": now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "payload": {"topic": TOPIC, "origin": "user", "text": event_text}}


def read_token(path):
    p = os.fspath(path)
    try:
        st = os.stat(p)
        if not stat.S_ISREG(st.st_mode):
            raise AnalystsError("the token path is not a file")
        if st.st_mode & 0o077:
            raise AnalystsError("the eventhub token file must not be readable by group or others (chmod 600)")
        token = Path(p).read_text().strip()
    except OSError:
        raise AnalystsError("cannot read the eventhub token file") from None
    if not TOKEN_RE.match(token):
        raise AnalystsError("the eventhub token file must hold one token")
    return token


def _conn(url):
    u = urlsplit(url)
    if u.scheme != "http" or u.hostname not in LOOPBACK or not u.port:
        raise AnalystsError("the hub URL must be http://127.0.0.1:PORT (loopback only)")
    return http.client.HTTPConnection(u.hostname, u.port, timeout=TIMEOUT)      # no proxy support, no redirect following


def _call(url, token, method, path, body=None):
    conn = _conn(url)
    try:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        r = conn.getresponse()
        raw = r.read(1 << 20)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if r.status != 200:
            reason = data.get("reason") if isinstance(data, dict) else None
            raise Refused(r.status, reason[:200] if isinstance(reason, str) else "refused")
        return data
    except (OSError, http.client.HTTPException):
        raise Unreachable() from None
    finally:
        conn.close()


def _clean(s):
    return thesis.CONTROL_RE.sub(" ", s) if isinstance(s, str) else s


# ---- submit ------------------------------------------------------------------------------------------------------------
def submit(instance, clock, args, out, err):
    try:
        if (args.text is None) == (args.file is None):
            raise AnalystsError("give exactly one of the idea text or --file")
        from_file = args.file is not None
        if from_file:
            try:
                text = Path(args.file).expanduser().read_text()
            except (OSError, UnicodeDecodeError):
                raise AnalystsError("cannot read the idea file") from None
        else:
            text = args.text
        check_text(text, from_file=from_file)
        now = clock.now()
        ref = new_ref(now)
        as_note = from_file or len(text) > USER_TEXT_CAP
        event_text = f"note:{note_name(ref)}" if as_note else text
        fact = build_fact(ref, event_text, args.subject, now)
        token_path = Path(args.token_file).expanduser() if args.token_file else instance.secrets_dir / "eventhub-manual.token"
        token = read_token(token_path)
        url = instance.service_url("eventhub")
        _conn(url).close()
        if as_note:
            _write_note(instance.notes_dir, note_name(ref), text)
    except AnalystsError as e:
        err.write(f"error: {e}\n")
        return EXIT_REFUSED
    try:
        data = _call(url, token, "POST", "/v1/events", fact)
    except Unreachable:
        err.write(f"error: the hub is not reachable at {url}\n")
        if as_note:
            err.write(f"the note {note_name(ref)}.md was saved but no event was sent\n")
        return EXIT_UNREACHABLE
    except Refused as e:
        err.write(f"error: refused by the hub ({e.status}): {_clean(e.reason)}\n")
        return EXIT_REFUSED
    if not (data.get("stored") or data.get("duplicates")):
        err.write("error: the idea was not stored (the hub's watch list filtered it)\n")
        return EXIT_REFUSED
    how = f"saved as note {note_name(ref)} (event text note:{note_name(ref)})" if as_note else "sent as the event text"
    out.write(f"idea {ref}: {'stored' if data.get('stored') else 'duplicate'}; text {how}\n")
    return EXIT_OK


def _write_note(notes_dir, name, text):
    notes_dir = Path(notes_dir)
    notes_dir.mkdir(parents=True, exist_ok=True)
    path = notes_dir / f"{name}.md"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)       # never overwrite
    except FileExistsError:
        raise AnalystsError(f"note {name} already exists") from None
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


# ---- show and list -----------------------------------------------------------------------------------------------------
def _trigger_refs(ref, event_id):
    refs = {ref}
    if event_id is not None:
        refs |= {str(event_id), f"event:{event_id}"}
    return refs


def _idea_theses(store):
    """(summary, content) of every thesis whose trigger kind is idea."""
    found = []
    for s in store.list():
        content = store.get(s["id"])["content"]
        trig = content.get("trigger")
        if isinstance(trig, dict) and trig.get("kind") == "idea":
            found.append((s, content))
    return found


def _thesis_view(store, s):
    g = store.get(s["id"])
    c = g["content"]
    claim = c.get("claim", "")
    return {"id": s["id"], "state": s["state"], "version": s["version"], "claim": claim[:200], "edge_assessment": c.get("edge_assessment"),
            "confidence": c.get("confidence"), "interpretation": c.get("interpretation"), "assumptions": c.get("assumptions"),
            "verdicts": [{"version": v["version"], "verdict": v["verdict"], "concerns": v["concerns"], "model": v["model"], "vendor": v["vendor"],
                          **({"approval_means": APPROVAL_MEANS} if v["verdict"] == "approve" else {})} for v in g["verdicts"]]}


def _open_store(instance, clock):
    try:
        return AnalystStore.open_readonly(instance.db_path, clock)
    except StoreError:
        return None


# the newest waker decision about the event's own wake (no thesis yet): `ignored` summaries and `counsel_*` rows are not decisions about it
WAKE_STATUS = {"launch": "analysing", "failed": "retrying", "woke": "analysed_no_thesis", "skipped": "skipped", "abandoned": "abandoned"}


def _status_from_state(state):
    if state in ("draft", "revising"):
        return "thesis_filed"
    if state == "submitted_to_counsel":
        return "with_counsel"
    return "done"


def _find_event(url, token, ref):
    after = 0
    for _ in range(MAX_PAGES):
        q = urlencode({"after": after, "limit": PAGE, "kind": "message"})
        data = _call(url, token, "GET", f"/v1/events?{q}")
        events = data.get("events", [])
        for e in events:
            if e.get("ref") == ref:
                return e
        if not data.get("has_more") or not events:
            return None
        after = data.get("next_after", after)
    return None


def show(instance, clock, args, out, err):
    ref = args.ref
    if not REF_RE.match(ref):
        err.write("error: not an idea ID (idea-YYYYMMDDTHHMMSSZ-xxxxxx)\n")
        return EXIT_REFUSED
    result = {"ref": ref, "submitted_at": datetime.strptime(REF_RE.match(ref).group(1), "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ"),
              "event_id": None, "hub": "ok"}
    event = None
    try:
        token = read_token(instance.token_file("eventhub"))
        event = _find_event(instance.service_url("eventhub"), token, ref)
    except Unreachable:
        result["hub"] = "unreachable"
    except Refused as e:
        result["hub"] = f"refused ({e.status})"
    except AnalystsError as e:
        result["hub"] = f"not available: {e}"
    name = note_name(ref)
    if event is not None:
        result["event_id"] = event["id"]
        text = (event.get("payload") or {}).get("text")
        if isinstance(text, str) and text.startswith("note:"):
            result["note"] = text[5:]
        else:
            result["text"] = _clean(text)
    elif (Path(instance.notes_dir) / f"{name}.md").is_file():
        result["note"] = name
    store = _open_store(instance, clock)
    try:
        refs = _trigger_refs(ref, result["event_id"])
        linked = []
        wake = None
        if store is not None:
            linked = [s for s, c in _idea_theses(store) if c["trigger"].get("ref") in refs]
            result["theses"] = [_thesis_view(store, s) for s in linked]
            if result["event_id"] is not None:
                rows = [r for r in store.audit_rows(limit=100000) if result["event_id"] in r["event_ids"] and r["decision"] in WAKE_STATUS]
                wake = rows[-1] if rows else None
        else:
            result["theses"] = []
    finally:
        if store is not None:
            store.close()
    if linked:
        result["status"] = _status_from_state(linked[-1]["state"])
    elif event is None:
        result["status"] = "hub_unreachable" if result["hub"] == "unreachable" else "unknown"
    elif wake is None:
        result["status"] = "queued"
    else:
        result["status"] = WAKE_STATUS[wake["decision"]]
        if wake["decision"] in ("skipped", "failed", "abandoned"):
            result["waker_reason"] = _clean(wake["reason"])
    out.write(json.dumps(result, sort_keys=True) + "\n")
    return EXIT_UNREACHABLE if result["status"] == "hub_unreachable" else EXIT_OK


def list_ideas(instance, clock, args, out, err):
    store = _open_store(instance, clock)
    rows = []
    if store is not None:
        try:
            for s, c in _idea_theses(store):
                g = store.get(s["id"])
                verdicts = g["verdicts"]
                rows.append({"thesis_id": s["id"], "ref": c["trigger"].get("ref"), "state": s["state"], "claim": c.get("claim", "")[:120],
                             "edge_assessment": c.get("edge_assessment"), "verdict": verdicts[-1]["verdict"] if verdicts else None})
        finally:
            store.close()
    limit = max(1, args.limit)
    out.write(json.dumps({"ideas": rows[-limit:]}, sort_keys=True) + "\n")
    return EXIT_OK


def run(args, instance, clock, out, err):
    fn = {"submit": submit, "show": show, "list": list_ideas}[args.sub]
    return fn(instance, clock, args, out, err)
