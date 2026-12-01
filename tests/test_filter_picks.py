"""Decision 2 of 2026-11-27: a filter pick the person sends for review has its own origin, `earnings_filter`, set by CODE. `analysts idea
submit --pick SYMBOL` takes no words of the person's; the store overwrites a draft's origin from the record of what was submitted."""
import copy
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from analysts import card, earnings_picks, idea, store as store_mod, thesis, waker
from analysts.config import get_instance
from analysts.errors import StoreError, ThesisError
from analysts.store import AnalystStore
from test_idea import hub, ref_of, run  # noqa: F401  (fixtures)
from test_waker_engine import Launch, configure, engine, msg

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
REF = "idea-20261110T150000Z-abc123"
REF2 = "idea-20261110T150000Z-def456"


def candidate(symbol, rank=1, report="2026-11-18", reasons=("vs SMA50 +4.0%, vs SMA200 +9.0%",)):
    c = {"symbol": symbol, "score_a": 78.5, "score_b": 20.0, "report_date": report, "sessions_to_report": 6,
         "market_cap": 5e9, "num_estimates": 12, "price": 84.5, "dollar_volume_20d": 8e7, "metrics": {},
         "reasons_by_style": {"A_uptrend": list(reasons)}, "timing": "after_market", "estimate": 1.5}
    return c, {**c, "rank": rank, "style": "A_uptrend"}


def save_run(store, *symbols, as_of="2026-11-10", **kw):
    made = [candidate(s, i + 1, **kw) for i, s in enumerate(symbols)]
    return store.save_earnings_run(as_of, as_of, [c for c, _ in made], [p for _, p in made], {"warnings": []})


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 3, actor="test")
    yield s
    s.close()


@pytest.fixture
def picked(store):
    run_id = save_run(store, "NVDA", "AMD")
    store.record_pick_idea(REF, "NVDA", run_id)
    return store


def draft_of(valid, ref=REF, origin="user", subject="NVDA"):
    c = copy.deepcopy(valid)
    c.update(subject=subject, trigger={"kind": "idea", "ref": ref}, edge_assessment="weak",
             interpretation="the pick as a testable claim", assumptions=["natural reading"])
    if origin is None:
        del c["origin"]
    else:
        c["origin"] = origin
    return c


def pick_msg(eid, ref=REF, source="manual", symbol="NVDA"):
    e = msg(eid, text=f"Earnings filter pick {symbol}", subject=symbol)
    e.update(ref=ref, source=source)
    return e


# ---- the format --------------------------------------------------------------------------------------------------------
def test_the_three_origins_are_the_registrars():
    assert thesis.ORIGINS == ("analyst", "user", "earnings_filter")


@pytest.mark.parametrize("missing,text", [
    ("trigger", "trigger {kind: idea"), ("edge_assessment", "edge_assessment"),
    ("interpretation", "interpretation"), ("assumptions", "assumptions")])
def test_a_filter_pick_needs_what_a_user_idea_needs(valid, clock, missing, text):
    c = draft_of(valid, origin="earnings_filter")
    del c[missing]
    with pytest.raises(ThesisError) as e:
        thesis.validate(c, now=clock.now())
    assert "a filter pick needs" in str(e.value.problems) and text in str(e.value.problems)


def test_the_card_labels_the_pick_apart():
    assert set(card.ORIGINS) == set(thesis.ORIGINS)
    assert card.ORIGINS["earnings_filter"] != card.ORIGINS["user"]


# ---- the store sets the origin ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("written", ["user", "analyst", None, "earnings_filter", "nonsense"])
@pytest.mark.parametrize("ref", [REF, REF.lower(), f"event:{REF}"])
def test_the_origin_comes_from_the_record_whatever_the_model_wrote(picked, valid, written, ref):
    given = draft_of(valid, ref=ref, origin=written)
    before = copy.deepcopy(given)
    t = picked.draft(given, author="analyst")
    got = picked.get(t["id"])
    assert got["content"]["origin"] == "earnings_filter" and given == before
    assert got["content_hash"] == thesis.content_hash(got["content"])


def test_the_filed_bundle_carries_the_code_set_origin(picked, valid):
    t = picked.draft(draft_of(valid), author="analyst")
    picked.request_counsel(t["id"], actor="analyst")
    frozen = [f for f in picked.pending_filings() if f["kind"] == "frozen_thesis"][0]["payload"]
    assert frozen["origin"] == frozen["content"]["origin"] == "earnings_filter"
    assert frozen["content_hash"] == thesis.content_hash(frozen["content"])


def test_a_pick_draft_must_be_about_the_picked_symbol(picked, valid):
    with pytest.raises(StoreError, match="NVDA"):
        picked.draft(draft_of(valid, subject="AMD"), author="analyst")


@pytest.mark.parametrize("content", ["no_trigger", "own_idea", "number"])
def test_nobody_can_claim_the_label_without_a_record(picked, valid, content):
    c = draft_of(valid, origin="earnings_filter", ref={"no_trigger": REF, "own_idea": REF2, "number": "7"}[content])
    if content == "no_trigger":
        del c["trigger"]
    with pytest.raises(StoreError, match="set by code"):
        picked.draft(c, author="analyst")


def test_an_ordinary_idea_keeps_its_origin(picked, valid):
    t = picked.draft(draft_of(valid, ref=REF2), author="analyst")
    assert picked.get(t["id"])["content"]["origin"] == "user"


def test_an_event_id_resolves_through_the_wakers_record_latest_wins(picked, valid):
    picked.record_idea_event(pick_msg(7))
    t = picked.draft(draft_of(valid, ref="event:7"), author="analyst")
    assert picked.get(t["id"])["content"]["origin"] == "earnings_filter"
    picked.record_idea_event(pick_msg(7, ref=REF2))             # the hub was wiped: event 7 is now an own idea
    t = picked.draft(draft_of(valid, ref="7", subject="AMD"), author="analyst")
    assert picked.get(t["id"])["content"]["origin"] == "user"


def test_a_reused_event_id_that_is_no_idea_ends_the_pick_mapping(picked):
    picked.record_idea_event(pick_msg(7))
    assert picked.idea_pick("7")["symbol"] == "NVDA"
    other = {**msg(7, topic="analysis_request"), "ref": "r7"}
    picked.record_idea_event(other)
    assert picked.idea_pick("7") is None
    picked.record_idea_event({**other, "id": 8})                # never mapped, not an idea: nothing kept
    assert picked.db.execute("SELECT count(*) FROM idea_events WHERE event_id=8").fetchone()[0] == 0


def test_the_new_tables_are_append_only(picked):
    picked.record_idea_event(pick_msg(7))
    picked.mark_pick_unsent(REF, "test")
    for table in ("earnings_pick_ideas", "earnings_pick_unsent", "idea_events"):
        with pytest.raises(Exception, match="append-only"):
            picked.db.execute(f"DELETE FROM {table}")


# ---- revisions ----------------------------------------------------------------------------------------------------------
def test_a_revision_keeps_the_code_set_origin(picked, valid):
    t = picked.draft(draft_of(valid), author="analyst")
    for written in ("user", "analyst", "earnings_filter"):
        changed = draft_of(valid, origin=written)
        changed["rationale"] = f"revised as {written}"
        picked.revise(t["id"], changed, author="analyst")
        got = picked.get(t["id"])
        assert got["content"]["origin"] == "earnings_filter"
        assert got["content_hash"] == thesis.content_hash(got["content"])


def test_no_revision_turns_another_thesis_into_a_pick(picked, valid):
    t = picked.draft(copy.deepcopy(valid), author="analyst")
    with pytest.raises(StoreError, match="set by code"):
        picked.revise(t["id"], {**copy.deepcopy(valid), "origin": "earnings_filter"}, author="analyst")
    with pytest.raises(StoreError, match="cannot change the origin"):
        picked.revise(t["id"], draft_of(valid, origin="analyst"), author="analyst")


# ---- the pick wake ------------------------------------------------------------------------------------------------------
def launch_row(store, eid=7, ref=REF):
    store.record_idea_event(pick_msg(eid, ref=ref))
    return store.audit("launch", "attempt", profile="analyst", template="user_idea", event_ids=[eid])


@pytest.mark.parametrize("trigger", [None, {"kind": "idea", "ref": "event:8"}, {"kind": "event", "ref": "7"},
                                     {"kind": "idea", "ref": REF}])
def test_in_a_pick_wake_a_draft_must_carry_that_ideas_trigger(picked, valid, trigger):
    wake = launch_row(picked)
    c = draft_of(valid, origin="analyst")
    if trigger is None:
        del c["trigger"]
    else:
        c["trigger"] = trigger
    with pytest.raises(StoreError, match="event:7"):
        picked.draft(c, author="analyst", wake_id=str(wake))
    assert picked.list() == []


@pytest.mark.parametrize("ref", ["event:7", "7"])
def test_in_a_pick_wake_the_right_trigger_is_accepted(picked, valid, ref):
    wake = launch_row(picked)
    t = picked.draft(draft_of(valid, ref=ref), author="analyst", wake_id=str(wake))
    assert picked.get(t["id"])["content"]["origin"] == "earnings_filter"


@pytest.mark.parametrize("wake_id", ["own", "999", "garbage", None])
def test_other_wakes_are_not_restricted(picked, valid, wake_id):
    if wake_id == "own":
        wake_id = str(launch_row(picked, 8, REF2))
    t = picked.draft(copy.deepcopy(valid), author="analyst", wake_id=wake_id)
    assert picked.get(t["id"])["content"]["origin"] == "analyst"


def test_the_cli_passes_the_wake_id_of_a_wake_profile(run, valid, monkeypatch):
    s = AnalystStore(run.instance.db_path, run.clock)
    s.record_pick_idea(REF, "NVDA", save_run(s, "NVDA"))
    wake = launch_row(s)
    s.close()
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    monkeypatch.setenv("ANALYSTS_WAKE_ID", str(wake))
    code, out, err = run("thesis", "draft", stdin=json.dumps(copy.deepcopy(valid)))
    assert code == 1 and "event:7" in err
    code, out, err = run("thesis", "draft", stdin=json.dumps(draft_of(valid, ref="event:7")))
    assert code == 0, err


# ---- other readers of the origin -----------------------------------------------------------------------------------------
def test_the_persons_ideas_and_picks_do_not_use_up_the_daily_draft_cap(picked, valid):
    picked.set_setting("max_drafts_per_day", 1, actor="person")
    picked.record_idea_event(pick_msg(8, ref=REF2, symbol="MSFT"))          # an own idea the person sent: a recorded submission
    picked.draft(draft_of(valid), author="analyst")                         # a pick
    picked.draft(draft_of(valid, ref=REF2), author="analyst")               # an own idea
    picked.draft(copy.deepcopy(valid) | {"subject": "MSFT"}, author="analyst")
    with pytest.raises(StoreError, match="max_drafts_per_day"):
        picked.draft(copy.deepcopy(valid) | {"subject": "TSLA"}, author="analyst")
    for ref, subject in ((REF2, "AMD"), ("made-up", "MU")):                 # a second thesis of it, and a ref nobody sent
        with pytest.raises(StoreError, match="max_drafts_per_day"):
            picked.draft(draft_of(valid, ref=ref) | {"subject": subject}, author="analyst")


def test_a_pick_thesis_cannot_be_linked_to_a_radar_candidate(store, clock, valid):
    c = {"kind": "candidate", "ref": "1"}
    for origin in ("earnings_filter", "user"):
        content = draft_of(valid, origin=origin) | {"trigger": c}
        store.db.execute("INSERT INTO theses (subject, created_at, created_by) VALUES ('NVDA', ?, 'x')", (thesis.iso(clock.now()),))
        tid = store.db.execute("SELECT max(id) FROM theses").fetchone()[0]
        store.db.execute("INSERT INTO versions VALUES (?,1,?,?,?,?)", (tid, json.dumps(content), "0" * 64, "x", thesis.iso(clock.now())))
        store.db.execute("INSERT INTO transitions (thesis_id, at, to_state, actor_role, actor) VALUES (?,?,'draft','analyst','x')",
                         (tid, thesis.iso(clock.now())))
        row = {"id": 1, "created_at": thesis.iso(clock.now()), "subject": "NVDA"}
        with pytest.raises(StoreError, match="origin analyst"):
            store._linkable(row, tid)


def test_one_review_command_everywhere(store):
    save_run(store, "NVDA")
    saved = store.latest_earnings_picks()
    assert saved[0]["review_command"] == "analysts idea submit --pick NVDA"
    assert earnings_picks.review_command is store_mod.review_command
    _, _, picks = earnings_picks.select_dual_picks(
        [{**candidate("AMD")[0], "as_of": "2026-11-10", "reasons_by_style": {"A_uptrend": [], "B_beaten_down": []}}], 1)
    assert picks[0]["review_command"] == "analysts idea submit --pick AMD"
    for name in ("earnings_picks.py", "store.py", "ideas.py"):
        assert "--subject" not in (ROOT / "src/analysts" / name).read_text(), name


# ---- `idea submit --pick` ------------------------------------------------------------------------------------------------
def with_run(run, *symbols, **kw):
    s = AnalystStore(run.instance.db_path, run.clock)
    run_id = save_run(s, *symbols, **kw)
    s.close()
    return run_id


def rows(run, table):
    s = AnalystStore(run.instance.db_path, run.clock)
    out = [dict(r) for r in s.db.execute(f"SELECT * FROM {table}")]
    s.close()
    return out


def test_a_pick_is_sent_with_text_built_by_code(run, hub):
    run_id = with_run(run, "NVDA", reasons=("x" * 400, "y" * 400))
    code, out, err = run("idea", "submit", "--pick", "nvda")
    assert code == 0, err
    fact = hub.posts[0][2]
    ref = ref_of(out)
    assert fact["ref"] == ref and idea.REF_RE.match(ref) and fact["subject"] == "NVDA"
    assert fact["payload"]["topic"] == "idea" and fact["payload"]["origin"] == "user"
    text = fact["payload"]["text"]
    assert len(text) <= waker.USER_TEXT_CAP and not text.startswith("note:")
    for part in ("NVDA", "2026-11-18", "2026-11-10", "A_uptrend", "78.5", "chosen by code"):
        assert part in text, part
    assert [(r["ref"], r["symbol"], r["run_id"]) for r in rows(run, "earnings_pick_ideas")] == [(ref, "NVDA", run_id)]
    assert not list(run.instance.notes_dir.glob("*.md"))
    assert waker.person_request({**fact, "source": "manual"})


@pytest.mark.parametrize("extra", [["my words"], ["--file", "f.txt"], ["--subject", "NVDA"], [""]])
def test_a_pick_takes_no_words_of_the_persons(run, hub, extra):
    with_run(run, "NVDA")
    code, out, err = run("idea", "submit", "--pick", "NVDA", *extra)
    assert code == 1 and "a pick carries no" in err and hub.posts == [] and rows(run, "earnings_pick_ideas") == []


def test_there_is_no_comment_flag(run, hub):
    with_run(run, "NVDA")
    with pytest.raises(SystemExit):
        run("idea", "submit", "--pick", "NVDA", "--comment", "x")


@pytest.mark.parametrize("case", ["no_run", "not_listed", "older_run", "reported", "too_near"])
def test_only_a_listed_pick_of_the_latest_run_is_sent(run, hub, case):
    if case == "older_run":
        with_run(run, "NVDA")
        with_run(run, "AMD")
    elif case == "reported":
        with_run(run, "NVDA", report="2026-11-10")
    elif case == "too_near":
        assert run("settings", "set", "earnings_min_sessions", "5")[0] == 0
        with_run(run, "NVDA", report="2026-11-12")
    elif case == "not_listed":
        with_run(run, "AMD")
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    assert code == 1 and hub.posts == [] and ("no earnings run" in err if case == "no_run" else "not a listed pick" in err)


def test_the_same_pick_is_not_sent_twice_until_a_new_report_date(run, hub):
    hub.keep = True
    with_run(run, "NVDA", "AMD")
    first = ref_of(run("idea", "submit", "--pick", "NVDA")[1])
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    assert code == 1 and first in err and len(hub.posts) == 1
    assert run("idea", "submit", "--pick", "AMD")[0] == 0
    with_run(run, "NVDA")                                    # a newer run, same report date: the first review can still happen
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    assert code == 1 and first in err and len(hub.posts) == 2
    with_run(run, "NVDA", report="2026-11-19")
    assert run("idea", "submit", "--pick", "NVDA")[0] == 0 and len(hub.posts) == 3


@pytest.mark.parametrize("answer", [(400, {"reason": "bad"}), (200, {"stored": 0, "duplicates": 0})])
def test_a_pick_the_hub_did_not_take_may_be_sent_again(run, hub, answer):
    with_run(run, "NVDA")
    hub.post_answer = answer
    assert run("idea", "submit", "--pick", "NVDA")[0] == 1
    hub.post_answer = (200, {"stored": 1, "duplicates": 0})
    assert run("idea", "submit", "--pick", "NVDA")[0] == 0
    assert len(rows(run, "earnings_pick_unsent")) == 1


def test_an_unreachable_hub_records_nothing(run, hub, monkeypatch):
    with_run(run, "NVDA")
    monkeypatch.setenv("EVENTHUB_PORT", "1")
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    assert code == 3 and rows(run, "earnings_pick_ideas") == []


def test_a_lost_answer_keeps_the_record_and_says_how_to_check(run, hub, monkeypatch):
    with_run(run, "NVDA")

    def lost(*a, **kw):
        raise idea.Unreachable()
    monkeypatch.setattr(idea, "_call", lost)
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    ref = rows(run, "earnings_pick_ideas")[0]["ref"]
    assert code == 3 and f"analysts idea show {ref}" in err and rows(run, "earnings_pick_unsent") == []
    assert run("idea", "submit", "--pick", "NVDA")[0] == 1


def test_a_paused_system_refuses_a_pick_and_records_nothing(run, hub):
    with_run(run, "NVDA")
    assert run("waker", "pause")[0] == 0
    code, out, err = run("idea", "submit", "--pick", "NVDA")
    assert code == 1 and "paused" in err and hub.posts == [] and rows(run, "earnings_pick_ideas") == []


def test_the_operator_may_send_a_pick(run, hub, monkeypatch):
    with_run(run, "NVDA")
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    assert run("idea", "submit", "--pick", "NVDA")[0] == 0


# ---- the waker ------------------------------------------------------------------------------------------------------------
class Reviewing(Launch):
    def __init__(self, store, valid):
        super().__init__()
        self.store, self.valid, self.made = store, valid, []

    def __call__(self, argv, prompt, *, wake_id, profile, stop=None):
        if profile == "analyst":
            t = self.store.draft(draft_of(self.valid, ref="event:7", origin="user"), author="analyst", wake_id=str(wake_id))
            self.made.append(t["id"])
        return super().__call__(argv, prompt, wake_id=wake_id, profile=profile, stop=stop)


def test_a_pick_wake_from_event_to_counsel(picked, clock, valid):
    configure(picked, hour=1)
    picked.set_config("launcher.counsel", ["/bin/true"])
    for name, value in (("vendor.analyst", "anthropic"), ("vendor.counsel", "google"), ("model.counsel", "m")):
        picked.set_config(name, value)
    picked.audit("launch", "attempt", profile="analyst", template="event_digest", event_ids=[900], cost_cents=50)
    launch = Reviewing(picked, valid)
    e = engine(picked, clock, launch)
    e.offer(pick_msg(7))
    e.tick()
    e.tick()
    assert [c["profile"] for c in launch.calls] == ["analyst", "counsel"]
    got = picked.get(launch.made[0])
    assert got["content"]["origin"] == "earnings_filter" and got["state"] == "submitted_to_counsel"
    prompt = launch.calls[0]["prompt"]
    assert "origin earnings_filter" in prompt and "subject NVDA" in prompt and '{kind: idea, ref: "event:7"}' in prompt
    assert "origin: user |" not in prompt and "built by code" in prompt
    assert "hypothesis" not in prompt


def test_an_own_idea_wake_keeps_its_prompt(store, clock):
    configure(store)
    launch = Launch()
    e = engine(store, clock, launch)
    e.offer({**msg(7), "ref": REF2})
    e.tick()
    prompt = launch.calls[0]["prompt"]
    assert "origin: user | text: 'look at NVDA'" in prompt and "Draft a thesis with origin user" in prompt
    assert "built by code" not in prompt


def test_every_analyst_prompt_says_the_daily_limit_is_for_its_own_proposals(clock):
    for template in waker.TASKS:
        p = waker.build_prompt(template, [msg(1)], None, clock.now())
        assert "limit on new theses per day" in p and "never count theses of origin user or earnings_filter" in p, template


# ---- skills, workspace and docs --------------------------------------------------------------------------------------------
def text(path):
    return (ROOT / path).read_text()


@pytest.mark.parametrize("path", ["skills/operator/SKILL.md", "deploy/operator_workspace/CLAUDE.md"])
def test_the_operator_sends_picks_with_the_pick_command(path):
    t = text(path)
    assert "analysts idea submit --pick SYMBOL" in t
    assert "--subject SYMBOL`, only for the ones" not in t and "idea submit ... --subject" not in t
    assert re.search(r"do(es)? not count", t) and "paused" in t


@pytest.mark.parametrize("path", ["skills/thesis/SKILL.md", "skills/analyst/SKILL.md", "docs/analyst.md",
                                  "skills/evaluar-idea/SKILL.md", "README.md"])
def test_the_third_origin_or_the_pick_command_is_documented(path):
    t = text(path)
    assert "earnings_filter" in t or "--pick" in t


@pytest.mark.parametrize("path", ["skills/analyst/SKILL.md", "agents/analyst.md"])
def test_the_daily_cap_wording_excludes_the_persons_ideas(path):
    assert "never count" in text(path) and "earnings_filter" in text(path)
