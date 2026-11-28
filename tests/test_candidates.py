"""Idea candidates: radar queue, settings, review, vetting by code, expiry.

The person's rules decide what is enqueued (no defaults); the Analyst
reviews; only code vets (Counsel approve) or drops; a clock is injected.
"""
import copy
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from analysts import candidates, cli, radar
from analysts.errors import StoreError
from analysts.store import AnalystStore
from test_cli import Run
from test_radar import CFG

pytestmark = pytest.mark.unit

AS_OF = "2026-11-09"


def row(sym, rank, **kw):
    r = {"symbol": sym, "rank": rank, "close": 100.0, "rs_short": 0.01,
         "rs_long": 0.02, "ret_short": 0.03, "ret_long": 0.05,
         "dist_fast": 0.01, "dist_slow": -0.02, "above_fast": True,
         "above_slow": False, "rank_then": rank, "n_ranked_then": 3,
         "rank_change": 0, "n_ranked": 3,
         "breadth": {"share": 0.5, "above": 1, "counted": 2, "names": 2,
                     "missing": [{"symbol": "X", "reason": "no bars"}]}}
    r.update(kw)
    return r


ROWS = [row("AAA", 1, rank_change=4, rs_short=0.09),
        row("BBB", 2, rank_change=-3,
            breadth={"share": 0.9, "above": 9, "counted": 10, "names": 10,
                     "missing": []}),
        row("CCC", 3, rank_change=1)]


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    yield s
    s.close()


def seed(store, clock, rows=ROWS, as_of=AS_OF, stale=False, retro=False,
         unavailable=()):
    p = radar.add_profile(store.db, CFG, clock, actor="person")
    radar.adopt(store.db, p["hash"], clock, actor="person")
    res = {"as_of": as_of, "table": copy.deepcopy(rows),
           "unavailable": list(unavailable),
           "staleness": {"stale": stale, "calendar_days": 1}}
    radar.log_run(store.db, p, res, clock, requested=as_of, actor="person",
                  retro=retro)
    return p


def signals(store, *rules):
    store.set_setting("candidate_signals", list(rules), actor="person")


RC3 = {"kind": "rank_change", "min_abs": 3}
TOP1 = {"kind": "top_rs", "k": 1}


# ---- migration and append-only ------------------------------------------
def test_tables_exist_and_an_old_database_gets_them(tmp_path, clock):
    path = tmp_path / "old.db"
    s = AnalystStore(path, clock)
    s.close()
    raw = sqlite3.connect(path)
    raw.executescript("DROP TABLE candidate_history; DROP TABLE candidates;")
    raw.close()
    s = AnalystStore(path, clock)
    assert s.candidates() == []
    s.close()


def test_history_is_append_only_and_candidates_stay(store, clock):
    seed(store, clock)
    signals(store, TOP1)
    candidates.enqueue(store, clock)
    for sql in ("UPDATE candidate_history SET note='x'",
                "DELETE FROM candidate_history",
                "DELETE FROM candidates"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            store.db.execute(sql)


# ---- settings ------------------------------------------------------------
def test_unset_settings_are_none(store):
    s = store.settings()
    for k in ("candidate_signals", "candidate_review_ttl_hours",
              "vetted_idea_ttl_days", "max_candidates_per_day"):
        assert k in s and s[k] is None


@pytest.mark.parametrize("bad", [
    "x", {"kind": "top_rs", "k": 1}, [{"kind": "nope"}], [{}],
    [{"kind": "top_rs"}], [{"kind": "top_rs", "k": 0}],
    [{"kind": "top_rs", "k": True}], [{"kind": "top_rs", "k": 1, "z": 2}],
    [{"kind": "rank_change", "min_abs": 0}],
    [{"kind": "rank_change", "min_abs": 1.5}],
    [{"kind": "own_names_breadth"}],
    [{"kind": "own_names_breadth", "min_share": 2}],
    [{"kind": "own_names_breadth", "min_share": 0.8, "max_share": 0.2}],
    ["top_rs"],
])
def test_candidate_signals_are_validated(store, bad):
    with pytest.raises(StoreError):
        store.set_setting("candidate_signals", bad, actor="person")
    assert store.get_setting("candidate_signals") is None


@pytest.mark.parametrize("name", ["candidate_review_ttl_hours",
                                  "vetted_idea_ttl_days",
                                  "max_candidates_per_day"])
def test_whole_number_settings(store, name):
    for bad in (0, -1, 1.5, True, "3"):
        with pytest.raises(StoreError):
            store.set_setting(name, bad, actor="person")
    assert store.set_setting(name, 3, actor="person") is True


def test_cli_sets_the_rules_from_json_and_records_history(tmp_path, clock):
    run = Run(tmp_path, clock)
    code, out, err = run("settings", "set", "candidate_signals",
                         json.dumps([RC3, TOP1]))
    assert code == 0 and json.loads(out) == {"changed": True}, err
    shown = json.loads(run("settings", "show")[1])
    assert shown["candidate_signals"] == [RC3, TOP1]
    assert run("settings", "set", "candidate_signals", "{bad")[0] == 1
    assert run("settings", "set", "vetted_idea_ttl_days", "7")[0] == 0


# ---- enqueue -------------------------------------------------------------
def test_unset_rules_enqueue_nothing_and_say_so(store, clock):
    seed(store, clock)
    out = candidates.enqueue(store, clock)
    assert out["created"] == 0 and store.candidates() == []
    assert "candidate_signals not set" in " ".join(out["messages"])
    assert "candidate_review_ttl_hours not set" in " ".join(out["messages"])
    assert "vetted_idea_ttl_days not set" in " ".join(out["messages"])


def test_no_radar_log_is_an_error(store, clock):
    signals(store, TOP1)
    with pytest.raises(Exception, match="radar"):
        candidates.enqueue(store, clock)


def test_rank_change_and_top_rs_rules(store, clock):
    seed(store, clock)
    signals(store, RC3, TOP1)
    out = candidates.enqueue(store, clock)
    got = sorted((c["subject"], c["kind"]) for c in store.candidates())
    assert got == [("AAA", "rank_change"), ("AAA", "top_rs"),
                   ("BBB", "rank_change")]
    assert out["created"] == 3 and out["as_of"] == AS_OF


def test_own_names_breadth_rule(store, clock):
    seed(store, clock)
    signals(store, {"kind": "own_names_breadth", "min_share": 0.8})
    candidates.enqueue(store, clock)
    assert [(c["subject"], c["kind"]) for c in store.candidates()] == [
        ("BBB", "own_names_breadth")]
    signals(store, {"kind": "own_names_breadth", "max_share": 0.6})
    out = candidates.enqueue(store, clock)
    assert out["created"] == 2          # AAA and CCC (BBB already queued)


def test_facts_are_numbers_from_the_radar_row_only(store, clock):
    p = seed(store, clock)
    signals(store, TOP1)
    candidates.enqueue(store, clock)
    c = store.candidates()[0]
    f = c["facts"]
    assert f["rank"] == 1 and f["rs_short"] == 0.09 and f["as_of"] == AS_OF
    assert f["profile_hash"] == p["hash"] and f["breadth"]["share"] == 0.5
    assert "missing" not in f["breadth"]
    blob = json.dumps(c).lower()
    for word in ("shares", "capital", "broker", "size"):
        assert word not in blob.replace("rs_short", "")
    assert c["state"] == "queued" and c["source"] == "radar"


def test_same_as_of_twice_creates_nothing_new(store, clock):
    seed(store, clock)
    signals(store, RC3, TOP1)
    first = candidates.enqueue(store, clock)
    second = candidates.enqueue(store, clock)
    assert first["created"] == 3 and second["created"] == 0
    assert second["existing"] == 3 and len(store.candidates()) == 3
    assert len(store.candidate_history(1)) == 1


def test_a_new_as_of_enqueues_again(store, clock):
    seed(store, clock)
    signals(store, TOP1)
    candidates.enqueue(store, clock)
    store.review_candidate(1, verdict="drop", reason="r", actor="a")
    seed(store, clock, as_of="2026-11-10")
    out = candidates.enqueue(store, clock)
    assert out["as_of"] == "2026-11-10" and out["created"] == 1
    assert len(store.candidates()) == 2


def test_incomplete_stale_and_retro_dates_are_not_used(store, clock):
    seed(store, clock, rows=ROWS[:2],
         unavailable=[{"symbol": "CCC", "reason": "no bars"}])
    signals(store, TOP1)
    out = candidates.enqueue(store, clock)
    assert out["created"] == 0 and "complete" in " ".join(out["messages"])


def test_stale_date_is_not_used(store, clock):
    seed(store, clock, stale=True)
    signals(store, TOP1)
    out = candidates.enqueue(store, clock)
    assert out["created"] == 0 and "stale" in " ".join(out["messages"])


def test_daily_cap(store, clock):
    seed(store, clock)
    signals(store, RC3, TOP1)
    store.set_setting("max_candidates_per_day", 2, actor="person")
    out = candidates.enqueue(store, clock)
    assert out["created"] == 2 and out["skipped_by_cap"] == 1
    assert "max_candidates_per_day (2)" in " ".join(out["messages"])


def test_cap_counts_the_utc_day_across_runs(store, clock):
    seed(store, clock)
    signals(store, RC3, TOP1)
    store.set_setting("max_candidates_per_day", 2, actor="person")
    candidates.enqueue(store, clock)
    for c in store.candidates():
        store.review_candidate(c["id"], verdict="drop", reason="r",
                               actor="a")
    clock.advance(timedelta(days=1))
    seed(store, clock, as_of="2026-11-10")
    out = candidates.enqueue(store, clock)
    assert out["created"] == 2


def test_review_ttl_sets_the_expiry_when_set(store, clock):
    seed(store, clock)
    signals(store, TOP1)
    candidates.enqueue(store, clock)
    assert store.candidates()[0]["review_expires_at"] is None
    store.set_setting("candidate_review_ttl_hours", 24, actor="person")
    store.review_candidate(1, verdict="drop", reason="r", actor="a")
    seed(store, clock, as_of="2026-11-10")
    candidates.enqueue(store, clock)
    second = store.candidates()[1]
    assert second["review_expires_at"] == "2026-11-11T15:00:00Z"


def test_enqueue_max_age_uses_ny_date_and_skips_holidays(store, clock):
    store.set_setting("candidate_max_age_sessions", 1, actor="person")
    # 2026-11-25T01:48:03Z is 2026-11-24 20:48 EST (1 session after 11-23)
    clock._now = datetime(2026, 11, 25, 1, 48, 3, tzinfo=timezone.utc)
    seed(store, clock, as_of="2026-11-23")
    signals(store, TOP1)
    assert candidates.enqueue(store, clock)["created"] == 1
    store.review_candidate(1, verdict="drop", reason="r", actor="a")
    # 2026-11-27 is 1 session after 2026-11-25 (Thanksgiving 11-26 skipped)
    clock._now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
    seed(store, clock, as_of="2026-11-25")
    assert candidates.enqueue(store, clock)["created"] == 1
    store.review_candidate(2, verdict="drop", reason="r", actor="a")
    seed(store, clock, as_of="2026-11-24")
    out = candidates.enqueue(store, clock, as_of="2026-11-24")
    assert out["created"] == 0 and "2 sessions" in " ".join(out["messages"])


# ---- expiry --------------------------------------------------------------
def test_expire_due_moves_old_queued_candidates(store, clock):
    seed(store, clock)
    store.set_setting("candidate_review_ttl_hours", 24, actor="person")
    signals(store, RC3, TOP1)
    candidates.enqueue(store, clock)
    assert store.expire_due() == {"review_expired": [], "vetted_expired": []}
    clock.advance(timedelta(hours=25))
    out = store.expire_due()
    assert len(out["review_expired"]) == 3
    assert {c["state"] for c in store.candidates()} == {"expired"}
    assert store.candidate_history(1)[-1]["to_state"] == "expired"
    assert store.expire_due()["review_expired"] == []


def test_no_ttl_means_no_expiry(store, clock):
    seed(store, clock)
    signals(store, TOP1)
    candidates.enqueue(store, clock)
    clock.advance(timedelta(days=400))
    assert store.expire_due()["review_expired"] == []


# ---- review: the Analyst's two verdicts ----------------------------------
def queued(store, clock, n=1):
    seed(store, clock)
    signals(store, RC3, TOP1)
    candidates.enqueue(store, clock)
    return [c["id"] for c in store.candidates()][:n]


def test_drop_needs_a_reason_and_is_final(store, clock):
    (cid,) = queued(store, clock)
    with pytest.raises(StoreError, match="reason"):
        store.review_candidate(cid, verdict="drop", reason="",
                               actor="analyst")
    c = store.review_candidate(cid, verdict="drop", reason="no edge",
                               actor="analyst")
    assert c["state"] == "drop" and c["reason"] == "no edge"
    with pytest.raises(StoreError, match="drop"):
        store.review_candidate(cid, verdict="drop", reason="again",
                               actor="analyst")
    assert store.candidate_history(cid)[-1]["actor_role"] == "analyst"


def test_reason_is_short_plain_text(store, clock):
    (cid,) = queued(store, clock)
    for bad in ("x" * 201, "a\x00b", 5):
        with pytest.raises(StoreError):
            store.review_candidate(cid, verdict="drop", reason=bad,
                                   actor="analyst")


def test_unknown_candidate_and_verdict(store, clock):
    (cid,) = queued(store, clock)
    with pytest.raises(StoreError, match="not found"):
        store.review_candidate(99, verdict="drop", reason="r", actor="a")
    with pytest.raises(StoreError, match="verdict"):
        store.review_candidate(cid, verdict="vetted", reason="r", actor="a")


def mine(valid, cid, subject=None):
    """A thesis body that declares the candidate it was drafted for."""
    out = {**valid, "trigger": {"kind": "candidate", "ref": str(cid)}}
    if subject:
        out["subject"] = subject
    return out


def test_thesis_verdict_links_a_fresh_draft(store, clock, valid):
    (cid,) = queued(store, clock)
    clock.advance(timedelta(minutes=5))
    t = store.draft(mine(valid, cid, "AAA"), author="analyst")
    c = store.review_candidate(cid, verdict="thesis", thesis_id=t["id"],
                               actor="analyst")
    assert c["state"] == "thesis_drafted" and c["thesis_id"] == t["id"]


def test_link_needs_a_thesis_id_that_exists(store, clock):
    (cid,) = queued(store, clock)
    with pytest.raises(StoreError, match="thesis"):
        store.review_candidate(cid, verdict="thesis", actor="analyst")
    with pytest.raises(StoreError, match="not found"):
        store.review_candidate(cid, verdict="thesis", thesis_id=42,
                               actor="analyst")


def test_an_old_or_judged_thesis_cannot_be_linked(store, clock, valid):
    old = store.draft(mine(valid, 1, "AAA"), author="analyst")
    clock.advance(timedelta(minutes=5))
    (cid,) = queued(store, clock)
    with pytest.raises(StoreError, match="before"):
        store.review_candidate(cid, verdict="thesis", thesis_id=old["id"],
                               actor="analyst")
    clock.advance(timedelta(minutes=5))
    t = store.draft(mine(valid, cid, "AAA"), author="analyst")
    store.request_counsel(t["id"], actor="analyst")
    v = store.get(t["id"])
    store.counsel_verdict(t["id"], version=1, content_hash=v["content_hash"],
                          verdict="approve", concerns=[], reasoning="ok",
                          model="m", vendor="v", actor="counsel")
    with pytest.raises(StoreError, match="state"):
        store.review_candidate(cid, verdict="thesis", thesis_id=t["id"],
                               actor="analyst")


def test_one_thesis_serves_one_candidate(store, clock, valid):
    a, b = queued(store, clock, 2)
    clock.advance(timedelta(minutes=5))
    t = store.draft(mine(valid, a, "AAA"), author="analyst")
    store.review_candidate(a, verdict="thesis", thesis_id=t["id"],
                           actor="analyst")
    with pytest.raises(StoreError, match="declare"):
        store.review_candidate(b, verdict="thesis", thesis_id=t["id"],
                               actor="analyst")


def test_linking_a_thesis_already_sent_to_counsel_is_in_counsel(
        store, clock, valid):
    (cid,) = queued(store, clock)
    clock.advance(timedelta(minutes=5))
    t = store.draft(mine(valid, cid, "AAA"), author="analyst")
    store.request_counsel(t["id"], actor="analyst")
    c = store.review_candidate(cid, verdict="thesis", thesis_id=t["id"],
                               actor="analyst")
    assert c["state"] == "in_counsel"


# ---- vetting by code -----------------------------------------------------
def linked(store, clock, valid, subject="AAA"):
    (cid,) = queued(store, clock)
    clock.advance(timedelta(minutes=5))
    t = store.draft(mine(valid, cid, subject), author="analyst")
    store.review_candidate(cid, verdict="thesis", thesis_id=t["id"],
                           actor="analyst")
    return cid, t["id"]


def verdict(store, tid, v, version=None):
    cur = store.get(tid)
    store.counsel_verdict(
        tid, version=version or cur["version"],
        content_hash=cur["content_hash"], verdict=v,
        concerns=[] if v == "approve" else ["c"], reasoning="r", model="m",
        vendor="v", actor="counsel")


def test_sending_to_counsel_moves_the_candidate(store, clock, valid):
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="waker")
    assert store.candidate(cid)["state"] == "in_counsel"


def test_counsel_approve_vets_the_candidate_without_expiry_when_unset(
        store, clock, valid):
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "approve")
    c = store.candidate(cid)
    assert c["state"] == "vetted" and c["vetted_expires_at"] is None
    last = store.candidate_history(cid)[-1]
    assert last["actor_role"] == "code" and last["to_state"] == "vetted"


def test_vetted_expiry_uses_the_setting(store, clock, valid):
    store.set_setting("vetted_idea_ttl_days", 5, actor="person")
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "approve")
    assert store.candidate(cid)["vetted_expires_at"] == "2026-11-15T15:05:00Z"
    clock.advance(timedelta(days=5, minutes=6))
    assert store.expire_due()["vetted_expired"] == [cid]
    assert store.candidate(cid)["state"] == "expired"


def test_approval_in_a_later_round_vets_too(store, clock, valid):
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "require_changes")
    assert store.candidate(cid)["state"] == "in_counsel"      # rounds left
    store.revise(tid, {**mine(valid, cid, "AAA"),
                       "claim": valid["claim"] + " again"},
                 author="analyst")
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "approve")
    assert store.candidate(cid)["state"] == "vetted"


def test_a_final_dispute_drops_the_candidate_with_reason_counsel(
        store, clock, valid):
    store.set_setting("max_counsel_rounds", 1, actor="person")
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "reject")
    c = store.candidate(cid)
    assert c["state"] == "drop" and c["reason"] == "counsel"


def test_a_dispute_with_rounds_unset_is_final(tmp_path, clock, valid):
    s = AnalystStore(tmp_path / "b.db", clock)
    (cid,) = queued(s, clock)
    clock.advance(timedelta(minutes=5))
    t = s.draft(mine(valid, cid, "AAA"), author="analyst")
    s.review_candidate(cid, verdict="thesis", thesis_id=t["id"],
                       actor="analyst")
    s.request_counsel(t["id"], actor="analyst")
    verdict(s, t["id"], "reject")
    assert s.candidate(cid)["state"] == "drop"


def test_withdrawing_the_thesis_drops_the_candidate(store, clock, valid):
    cid, tid = linked(store, clock, valid)
    store.withdraw(tid, note="n", actor="analyst")
    c = store.candidate(cid)
    assert c["state"] == "drop" and "thesis" in c["reason"]


def test_an_expired_plan_expires_the_vetted_idea(store, clock, valid):
    cid, tid = linked(store, clock, valid)
    store.request_counsel(tid, actor="analyst")
    verdict(store, tid, "approve")
    store.present(tid, actor="operator", note="")
    store.apply_transition(tid, "expired", role="operator", actor="o",
                           note="")
    assert store.candidate(cid)["state"] == "expired"


def test_no_agent_path_can_set_vetted(store, clock):
    (cid,) = queued(store, clock)
    with pytest.raises(StoreError):
        store.review_candidate(cid, verdict="vetted", reason="r",
                               actor="analyst")
    assert store.candidate(cid)["state"] == "queued"


# ---- the CLI and the permission matrix -----------------------------------
@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    r("settings", "set", "max_counsel_rounds", "2")
    return r


def cli_queue(run, clock):
    s = AnalystStore(run.instance.db_path, clock)
    seed(s, clock)
    s.set_setting("candidate_signals", [RC3, TOP1], actor="person")
    s.close()
    code, out, err = run("radar", "enqueue")
    assert code == 0, err
    return json.loads(out)


def test_radar_enqueue_cli(run, clock):
    out = cli_queue(run, clock)
    assert out["created"] == 3
    again = json.loads(run("radar", "enqueue")[1])
    assert again["created"] == 0


def test_candidate_list_show_and_labels(run, clock):
    cli_queue(run, clock)
    out = json.loads(run("candidate", "list")[1])
    assert len(out["candidates"]) == 3
    assert out["text_trust"]["reason"] == "llm_authored"
    assert out["text_trust"]["facts"].startswith("outside")
    one = json.loads(run("candidate", "show", "1")[1])
    assert one["subject"] == "AAA"
    assert one["history"][0]["to_state"] == "queued"
    only = json.loads(run("candidate", "list", "--state", "drop")[1])
    assert only["candidates"] == []


def test_review_through_the_cli_labels_the_reason(run, clock):
    cli_queue(run, clock)
    code, out, err = run("candidate", "review", "1", "--verdict", "drop",
                         "--reason", "weak")
    assert code == 0, err
    assert json.loads(out)["reason"] == {"llm_authored": True,
                                         "text": "weak"}


def test_the_cli_refuses_a_vetted_verdict(run, clock):
    cli_queue(run, clock)
    with pytest.raises(SystemExit):
        run("candidate", "review", "1", "--verdict", "vetted")


def test_expire_due_cli(run, clock):
    cli_queue(run, clock)
    out = json.loads(run("candidate", "expire-due")[1])
    assert out == {"review_expired": [], "vetted_expired": []}


@pytest.mark.parametrize("profile,argv,ok", [
    ("analyst", ("candidate", "list"), True),
    ("analyst", ("candidate", "show", "1"), True),
    ("analyst", ("candidate", "review", "1", "--verdict", "drop",
                 "--reason", "r"), True),
    ("analyst", ("candidate", "expire-due"), False),
    ("analyst", ("radar", "enqueue"), False),
    ("analyst", ("operator", "ideas"), False),
    ("operator", ("candidate", "list"), True),
    ("operator", ("candidate", "show", "1"), True),
    ("operator", ("candidate", "review", "1", "--verdict", "drop",
                  "--reason", "r"), False),
    ("operator", ("candidate", "expire-due"), False),
    ("operator", ("operator", "ideas"), True),
    ("operator", ("operator", "ideas", "--json"), True),
    ("operator", ("radar", "enqueue"), False),
    ("counsel", ("candidate", "list"), False),
    ("counsel", ("candidate", "review", "1", "--verdict", "drop",
                 "--reason", "r"), False),
    ("counsel", ("operator", "ideas"), False),
])
def test_permission_matrix_per_profile(run, clock, monkeypatch, profile,
                                       argv, ok):
    cli_queue(run, clock)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
    code, out, err = run(*argv)
    if ok:
        assert "may not run" not in err, err
    else:
        assert code == 1 and "may not run" in err, err


def test_the_person_has_everything(run, clock):
    cli_queue(run, clock)
    assert run("candidate", "review", "1", "--verdict", "drop", "--reason",
               "r")[0] == 0
    assert run("candidate", "expire-due")[0] == 0
    assert run("operator", "ideas")[0] == 0


def test_the_actor_of_a_review_is_not_chosen_by_the_profile(
        run, clock, monkeypatch):
    cli_queue(run, clock)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    run("candidate", "review", "1", "--verdict", "drop", "--reason", "r")
    s = AnalystStore(run.instance.db_path, run.clock)
    assert s.candidate_history(1)[-1]["actor"] == "candidate"


def test_profile_groups_shape():
    g = cli.PROFILE_GROUPS
    assert g["analyst"]["candidate"] == {"list", "show", "review"}
    assert g["operator"]["candidate"] == {"list", "show"}
    assert "ideas" in g["operator"]["operator"]
    assert "candidate" not in g["counsel"]


# ---- the MCP tool --------------------------------------------------------
def test_mcp_has_a_read_only_candidate_list():
    from analysts import mcp_server
    assert "candidate_list" in mcp_server.LOCAL_TOOLS


def test_new_modules_keep_lines_under_79_characters():
    import inspect
    from analysts import ideas
    from pathlib import Path
    for mod in (candidates, ideas):
        for i, line in enumerate(inspect.getsource(mod).splitlines(), 1):
            assert len(line) < 79, (mod.__name__, i)
    here = Path(__file__).parent
    for name in ("test_candidates.py", "test_candidates_waker.py",
                 "test_candidates_operator.py",
                 "test_candidates_review.py"):
        for i, line in enumerate((here / name).read_text().splitlines(), 1):
            assert len(line) < 79, (name, i)
