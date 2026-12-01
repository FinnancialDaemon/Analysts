"""`analysts idea submit|show|list`: the person's idea intake, against a fake loopback hub and a real store in tmp_path."""
import io
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from analysts import cli, idea
from analysts.config import get_instance
from test_cli import Run, verdict_json

pytestmark = pytest.mark.unit

TOKEN = "eh_" + "a" * 16 + "_" + "b" * 64
REF_PAT = re.compile(r"^idea-\d{8}T\d{6}Z-[0-9a-f]{6}$")


class FakeHub:
    """Records POSTs; answers per `post_answer`; serves `events` on GET /v1/events with real paging."""

    def __init__(self):
        self.posts, self.gets, self.events = [], [], []
        self.keep = False                      # True: what is posted and stored is then listed, as the real hub does
        self.post_answer = (200, {"stored": 1, "duplicates": 0, "unwatched": 0})
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                hub.posts.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
                if hub.keep and hub.post_answer[0] == 200 and hub.post_answer[1].get("stored"):
                    fact = hub.posts[-1][2]
                    last = max([e["id"] for e in hub.events], default=0)
                    hub.events.append({**fact, "id": last + 1, "source": "manual", "ingest_time": fact["event_time"]})
                self._send(*hub.post_answer)

            def do_GET(self):
                hub.gets.append((self.path, self.headers.get("Authorization")))
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                after, limit = int(q["after"][0]), int(q["limit"][0])
                rows = [e for e in hub.events if e["id"] > after][:limit]
                self._send(200, {"events": rows, "next_after": rows[-1]["id"] if rows else after, "has_more": len(rows) == limit})

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hub(monkeypatch):
    h = FakeHub()
    monkeypatch.setenv("EVENTHUB_PORT", str(h.port))
    yield h
    h.close()


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    sec = r.instance.secrets_dir
    sec.mkdir(parents=True)
    for name in ("eventhub-manual.token", "eventhub.token"):
        (sec / name).write_text(TOKEN + "\n")
        (sec / name).chmod(0o600)
    ready_waker(r)
    return r


def ready_waker(r):
    """A waker the person has set up: `idea submit` sends nothing the waker would skip."""
    for name, value in (("debounce_seconds", 0), ("max_wakes_per_hour", 100), ("max_wakes_per_day", 100), ("wake_cost_cents", 1),
                        ("max_daily_cost_usd", 1000)):
        assert r("settings", "set", name, str(value))[0] == 0
    assert r("waker", "launcher", "set", "--", "/bin/true")[0] == 0
    assert r("waker", "launcher", "set", "--profile", "counsel", "--", "/bin/true")[0] == 0      # `idea submit` sends nothing Counsel cannot judge
    assert r("waker", "identity", "set", "--profile", "analyst", "--vendor", "anthropic", "--model", "a")[0] == 0
    assert r("waker", "identity", "set", "--profile", "counsel", "--vendor", "google", "--model", "m")[0] == 0
    assert r("waker", "rules", "add", "--topic", "idea", "--profile", "analyst", "--template", "user_idea")[0] == 0


def ref_of(out):
    return re.search(r"idea (idea-\S+?):", out).group(1)


# ---- pure pieces ----------------------------------------------------------------------------------------------------------
def test_ref_format_is_hand_computed_and_unique(clock):
    ref = idea.new_ref(clock.now())
    assert ref.startswith("idea-20261110T150000Z-") and REF_PAT.match(ref)
    assert len({idea.new_ref(clock.now()) for _ in range(50)}) == 50


def test_fact_is_the_users_message_on_topic_idea(clock):
    f = idea.build_fact("idea-X", "buy oil", "XLE", clock.now())
    assert f == {"kind": "message", "subject": "XLE", "ref": "idea-X", "event_time": "2026-11-10T15:00:00Z",
                 "payload": {"topic": "idea", "origin": "user", "text": "buy oil"}}


@pytest.mark.parametrize("bad", ["", "   \n\t ", "a\x00b", "bell\x07", "x" * 20001])
def test_check_text_refuses(bad):
    with pytest.raises(Exception):
        idea.check_text(bad)


def test_check_text_allows_newline_and_tab():
    assert idea.check_text("a\n\tb") == "a\n\tb"


def test_file_cap_and_loopback_only_url():
    with pytest.raises(Exception):
        idea.check_text("x" * 20001, from_file=True)
    for url in ("http://example.com:8704", "https://127.0.0.1:8704", "http://127.0.0.1"):
        with pytest.raises(Exception):
            idea._conn(url)
    idea._conn("http://127.0.0.1:8704").close()


# ---- submit ---------------------------------------------------------------------------------------------------------------
def test_short_text_is_sent_as_text(run, hub):
    code, out, err = run("idea", "submit", "oil leads the index", "--subject", "XLE")
    assert code == 0 and err == "" and TOKEN not in out
    ref = ref_of(out)
    path, auth, body = hub.posts[0]
    assert path == "/v1/events" and auth == f"Bearer {TOKEN}"
    assert body["ref"] == ref and body["subject"] == "XLE" and body["kind"] == "message"
    assert body["payload"] == {"topic": "idea", "origin": "user", "text": "oil leads the index"}
    assert "sent as the event text" in out
    assert not run.instance.notes_dir.exists()


def test_512_chars_still_text_513_goes_to_a_note(run, hub):
    assert run("idea", "submit", "x" * 512)[0] == 0
    assert hub.posts[-1][2]["payload"]["text"] == "x" * 512
    text = "y" * 513
    code, out, _ = run("idea", "submit", text)
    ref = ref_of(out)
    name = ref.lower()
    assert code == 0 and f"note:{name}" in out
    assert hub.posts[-1][2]["payload"]["text"] == f"note:{name}"
    note = run.instance.notes_dir / f"{name}.md"
    assert note.read_text() == text and (note.stat().st_mode & 0o777) == 0o600
    assert re.match(r"^[a-z0-9][a-z0-9_-]{0,59}$", name)


def test_file_always_becomes_a_note_with_exact_words(run, hub, tmp_path):
    f = tmp_path / "idea.txt"
    f.write_text("short but from a file\nsecond line\n")
    code, out, _ = run("idea", "submit", "--file", str(f))
    name = ref_of(out).lower()
    assert code == 0 and hub.posts[0][2]["payload"]["text"] == f"note:{name}"
    assert (run.instance.notes_dir / f"{name}.md").read_text() == "short but from a file\nsecond line\n"


def test_oversize_file_and_both_or_neither_refused_without_posting(run, hub, tmp_path):
    f = tmp_path / "big.txt"
    f.write_text("z" * 20001)
    assert run("idea", "submit", "--file", str(f))[0] == 1
    assert run("idea", "submit", "a", "--file", str(f))[0] == 1
    assert run("idea", "submit")[0] == 1
    assert run("idea", "submit", "--file", str(tmp_path / "missing"))[0] == 1
    assert hub.posts == []


@pytest.mark.parametrize("text", ["", "  ", "a\x01b"])
def test_empty_and_control_text_refused(run, hub, text):
    code, _, err = run("idea", "submit", text)
    assert code == 1 and err.startswith("error:") and hub.posts == []


def test_bad_subject_refused(run, hub):
    assert run("idea", "submit", "ok", "--subject", "bad subject!")[0] == 1 and hub.posts == []


def test_note_is_never_overwritten(run, hub, monkeypatch):
    monkeypatch.setattr(idea, "new_ref", lambda now: "idea-20261110T150000Z-aaaaaa")
    run.instance.notes_dir.mkdir(parents=True)
    existing = run.instance.notes_dir / "idea-20261110t150000z-aaaaaa.md"
    existing.write_text("mine")
    code, _, err = run("idea", "submit", "w" * 600)
    assert code == 1 and "already exists" in err and existing.read_text() == "mine" and hub.posts == []


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_token_mode_is_enforced(run, hub, mode):
    (run.instance.secrets_dir / "eventhub-manual.token").chmod(mode)
    code, out, err = run("idea", "submit", "hello")
    assert code == 1 and "chmod 600" in err and TOKEN not in out + err and hub.posts == []


def test_token_file_override_and_garbage_token(run, hub, tmp_path):
    t = tmp_path / "other.token"
    t.write_text("not a token!\n")
    t.chmod(0o600)
    assert run("idea", "submit", "hello", "--token-file", str(t))[0] == 1
    t.write_text("eh_other_token_1234\n")
    assert run("idea", "submit", "hello", "--token-file", str(t))[0] == 0
    assert hub.posts[0][1] == "Bearer eh_other_token_1234"


def test_exit_0_on_duplicate(run, hub):
    hub.post_answer = (200, {"stored": 0, "duplicates": 1, "unwatched": 0})
    code, out, _ = run("idea", "submit", "hello")
    assert code == 0 and "duplicate" in out


def test_exit_1_when_filtered_by_the_watch_list(run, hub):
    hub.post_answer = (200, {"stored": 0, "duplicates": 0, "unwatched": 1})
    assert run("idea", "submit", "hello")[0] == 1


@pytest.mark.parametrize("status", [401, 403, 422, 429])
def test_exit_1_on_refusal_and_token_never_printed(run, hub, status):
    hub.post_answer = (status, {"code": "x", "reason": "nope"})
    code, out, err = run("idea", "submit", "hello")
    assert code == 1 and "nope" in err and TOKEN not in out + err


def test_exit_3_when_hub_is_down(run, monkeypatch):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("EVENTHUB_PORT", str(port))
    code, out, err = run("idea", "submit", "hello")
    assert code == 3 and "not reachable" in err and TOKEN not in out + err


# ---- show and list --------------------------------------------------------------------------------------------------------
def submitted(run, hub, text="oil leads", event_id=7):
    code, out, _ = run("idea", "submit", text)
    assert code == 0
    ref = ref_of(out)
    hub.events.append({"id": event_id, "source": "manual", "kind": "message", "subject": "", "ref": ref,
                       "event_time": "2026-11-10T15:00:00Z", "ingest_time": "2026-11-10T15:00:01Z", "payload": hub.posts[-1][2]["payload"]})
    return ref


def file_thesis(run, valid, trigger_ref, assessment="no_edge"):
    valid["origin"] = "user"
    valid["trigger"] = {"kind": "idea", "ref": trigger_ref}
    valid["edge_assessment"] = assessment
    valid["interpretation"] = "oil beats the index over 10 sessions"
    valid["assumptions"] = ["benchmark SPY"]
    code, out, err = run("thesis", "draft", stdin=json.dumps(valid))
    assert code == 0, err
    return json.loads(out)


def show(run, ref):
    code, out, err = run("idea", "show", ref)
    return code, json.loads(out) if out else None, err


def test_show_queued_then_analysing_then_each_thesis_state(run, hub, valid):
    ref = submitted(run, hub, event_id=7)
    code, d, _ = show(run, ref)
    assert code == 0 and d["status"] == "queued" and d["event_id"] == 7 and d["text"] == "oil leads" and d["theses"] == []
    assert d["submitted_at"] == "2026-11-10T15:00:00Z" and d["hub"] == "ok"
    # the waker audit names the event: analysing
    from analysts.store import AnalystStore
    s = AnalystStore(run.instance.db_path, run.clock)
    s.audit("ignored", "no_rule;count=2", event_ids=[3, 9])       # no rule matched it: it will never be reviewed
    d = show(run, ref)[1]
    assert d["status"] == "skipped" and "no wake rule" in d["waker_reason"]
    s.audit("launch", "ok", profile="analyst", event_ids=[7])
    s.close()
    assert show(run, ref)[1]["status"] == "analysing"
    t = file_thesis(run, valid, "event:7")
    d = show(run, ref)[1]
    assert d["status"] == "thesis_filed" and d["theses"][0]["id"] == t["id"] and d["theses"][0]["state"] == "draft"
    assert d["theses"][0]["interpretation"] == "oil beats the index over 10 sessions" and d["theses"][0]["assumptions"] == ["benchmark SPY"]
    assert d["theses"][0]["edge_assessment"] == "no_edge" and d["theses"][0]["claim"].startswith("NVDA beats SOXX")
    run("thesis", "request-counsel", "1")
    assert show(run, ref)[1]["status"] == "with_counsel"
    run("counsel", "record", "1", "--version", "1", "--hash", t["content_hash"], stdin=verdict_json("require_changes", ["no_min_sample"]))
    d = show(run, ref)[1]
    assert d["status"] == "done"
    v = d["theses"][0]["verdicts"][0]
    assert v == {"version": 1, "verdict": "require_changes", "concerns": ["no_min_sample"], "model": "counsel-model", "vendor": "other-vendor"}


def test_show_reports_what_the_waker_did_with_the_event(run, hub):
    """A wake skipped by a cap or a launcher that failed must not read as `analysing` (pilot: the hourly cap skipped an idea)."""
    from analysts.store import AnalystStore
    ref = submitted(run, hub, event_id=7)
    s = AnalystStore(run.instance.db_path, run.clock)
    try:
        s.audit("skipped", "max_wakes_per_hour", profile="analyst", event_ids=[7])
        d = show(run, ref)[1]
        assert d["status"] == "skipped" and d["waker_reason"] == "max_wakes_per_hour"
        s.audit("launch", "attempt", profile="analyst", event_ids=[7])
        assert show(run, ref)[1]["status"] == "analysing"
        s.audit("failed", "exit_1", profile="analyst", event_ids=[7])
        d = show(run, ref)[1]
        assert d["status"] == "retrying" and d["waker_reason"] == "exit_1"
        s.audit("woke", "launcher_ok", profile="analyst", event_ids=[7])
        assert show(run, ref)[1]["status"] == "analysed_no_thesis"
        s.audit("abandoned", "retries_used_up", profile="analyst", event_ids=[7])
        assert show(run, ref)[1]["status"] == "abandoned"
        s.audit("counsel_requested", "user_idea_auto", profile="analyst", event_ids=[7], thesis_id=1)   # not a decision about the idea's own wake
        assert show(run, ref)[1]["status"] == "abandoned"
    finally:
        s.close()


def test_show_links_by_bare_event_id_and_by_the_idea_ref(run, hub, valid):
    ref = submitted(run, hub, event_id=9)
    file_thesis(run, valid, "9")
    assert show(run, ref)[1]["theses"][0]["id"] == 1
    v2 = dict(valid, claim="second reading of the idea over twenty sessions", trigger={"kind": "idea", "ref": ref})
    assert run("thesis", "draft", stdin=json.dumps(v2))[0] == 0
    assert [t["id"] for t in show(run, ref)[1]["theses"]] == [1, 2]


def test_show_ignores_theses_of_other_ideas(run, hub, valid):
    ref = submitted(run, hub, event_id=7)
    file_thesis(run, valid, "event:8")
    d = show(run, ref)[1]
    assert d["theses"] == [] and d["status"] == "queued"


def test_show_finds_the_event_across_pages(run, hub, monkeypatch):
    monkeypatch.setattr(idea, "PAGE", 2)
    for i in range(1, 6):
        hub.events.append({"id": i, "kind": "message", "ref": f"other-{i}", "payload": {}})
    ref = submitted(run, hub, event_id=6)
    d = show(run, ref)[1]
    assert d["event_id"] == 6 and len(hub.gets) == 3
    assert all(a == f"Bearer {TOKEN}" for _, a in hub.gets) and "kind=message" in hub.gets[0][0]


def test_show_of_a_note_idea_reports_the_note_name(run, hub):
    ref = submitted(run, hub, text="n" * 700)
    d = show(run, ref)[1]
    assert d["note"] == ref.lower() and "text" not in d


def test_show_unknown_when_hub_has_no_such_event(run, hub):
    code, d, _ = show(run, "idea-20261110T150000Z-abcdef")
    assert code == 0 and d["status"] == "unknown" and d["event_id"] is None


def test_show_hub_unreachable_says_so_and_still_prints_local_knowledge(run, hub, valid, monkeypatch):
    ref = submitted(run, hub, event_id=7)
    file_thesis(run, valid, ref)
    hub.close()
    code, d, _ = show(run, ref)
    assert code == 0 and d["hub"] == "unreachable" and d["status"] == "thesis_filed" and d["theses"][0]["id"] == 1
    code, d, _ = show(run, "idea-20261110T150000Z-abcdef")
    assert code == 3 and d["status"] == "hub_unreachable" and d["theses"] == []


def test_show_rejects_a_malformed_ref(run, hub):
    code, out, err = run("idea", "show", "../etc/passwd")
    assert code == 1 and out == "" and "idea ID" in err


def test_show_is_read_only(run, hub):
    ref = submitted(run, hub)
    before = run.instance.db_path.read_bytes()
    show(run, ref)
    assert hub.posts and len(hub.posts) == 1 and run.instance.db_path.read_bytes() == before


def test_list_shows_idea_theses_only(run, hub, valid):
    file_thesis(run, valid, "event:7", "supported")
    other = dict(valid, origin="analyst")
    other.pop("edge_assessment", None)
    other.pop("trigger", None)
    assert run("thesis", "draft", stdin=json.dumps(other))[0] == 0
    code, out, _ = run("idea", "list")
    d = json.loads(out)
    assert code == 0 and len(d["ideas"]) == 1
    row = d["ideas"][0]
    assert row == {"thesis_id": 1, "ref": "event:7", "state": "draft", "claim": valid["claim"][:120], "edge_assessment": "supported", "verdict": None}


def test_list_limit_and_empty_home(run, hub, valid, tmp_path, clock):
    assert json.loads(Run(tmp_path / "fresh", clock)("idea", "list")[1]) == {"ideas": []}
    file_thesis(run, valid, "event:1")
    v2 = dict(valid, trigger={"kind": "idea", "ref": "event:2"}, claim="another claim about the same sector")
    run("thesis", "draft", stdin=json.dumps(v2))
    ids = [r["thesis_id"] for r in json.loads(run("idea", "list", "--limit", "1")[1])["ideas"]]
    assert ids == [2]


# ---- profile gate ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("profile", ["analyst", "counsel"])
@pytest.mark.parametrize("argv", [("idea", "submit", "hi"), ("idea", "show", "idea-20261110T150000Z-abcdef"), ("idea", "list")])
def test_wake_profiles_may_not_run_idea(run, hub, monkeypatch, profile, argv):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
    code, out, err = run(*argv)
    assert code == 1 and "may not run" in err and hub.posts == []
    assert not cli.profile_allows(profile, "idea", argv[1])
