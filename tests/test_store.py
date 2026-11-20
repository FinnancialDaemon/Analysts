"""The thesis store: append-only working copy, role-checked lifecycle, Counsel verdict (a veto) bound to a content hash, automatic filing outbox."""
import hashlib
import json
import sqlite3
import stat
from datetime import timedelta

import pytest

from analysts import thesis
from analysts.errors import StoreError
from analysts.store import AnalystStore

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "analysts.db", clock)
    s.set_setting("max_counsel_rounds", 2, actor="test")
    s.set_setting("min_sample_n", 30, actor="test")
    yield s
    s.close()


def ref(store, fid, source=None):
    return f"rg1:{source or store.instance_id}:{fid}:0123456789ab"


def approved(store, valid, who="analyst"):
    t = store.draft(valid, author=who)
    store.request_counsel(t["id"], actor="a")
    store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="approve", concerns=[],
                          reasoning="holds up", model="m", vendor="v", actor="counsel")
    return t


def test_draft_creates_state_version_and_hash(store, valid):
    t = store.draft(valid, author="analyst")
    assert t["id"] == 1 and t["version"] == 1 and t["state"] == "draft"
    assert t["content_hash"] == thesis.content_hash(thesis.validate(valid, now=store.clock.now(), min_sample_n=30))
    assert store.get(1)["state"] == "draft"


def test_invalid_thesis_stores_nothing(store, valid):
    valid["quantity"] = 5
    with pytest.raises(Exception):
        store.draft(valid, author="a")
    assert store.list() == []


def test_database_file_is_private(store):
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode & 0o077 == 0


@pytest.mark.parametrize("sql", [
    "UPDATE versions SET content='{}'", "DELETE FROM versions",
    "UPDATE transitions SET to_state='approved_by_counsel'", "DELETE FROM transitions",
    "UPDATE verdicts SET verdict='approve'", "DELETE FROM verdicts",
    "UPDATE reports SET body='x'", "DELETE FROM reports", "DELETE FROM theses",
    "DELETE FROM outbox", "UPDATE outbox SET payload='{}'", "DELETE FROM rechecks", "DELETE FROM filing_receipts"])
def test_history_is_append_only(store, valid, sql):
    approved(store, valid)
    store.confirm_filing(store.pending_filings()[0]["id"], registrar_ref=ref(store, store.pending_filings()[0]["id"]), actor="registrar-path")
    store.recheck(1, outcome="still_valid", note="n", actor="op")
    store.save_report(kind="premarket", title="t", body="b", author="analyst")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.db.execute(sql)


def test_revise_adds_a_version_only_in_draft_or_disputed(store, valid):
    t = store.draft(valid, author="a")
    valid["claim"] = "revised claim"
    r = store.revise(t["id"], valid, author="a")
    assert r["version"] == 2 and r["content_hash"] != t["content_hash"]
    store.request_counsel(t["id"], actor="a")
    with pytest.raises(StoreError, match="submitted_to_counsel"):
        store.revise(t["id"], valid, author="a")


def test_request_counsel_freezes_the_current_version(store, valid):
    t = store.draft(valid, author="a")
    s = store.request_counsel(t["id"], actor="a")
    assert s["state"] == "submitted_to_counsel" and s["content_hash"] == t["content_hash"]


def test_counsel_agreement_is_recorded_with_the_hash_and_moves_to_approved(store, valid):
    t = approved(store, valid)
    got = store.get(t["id"])
    assert got["state"] == "approved_by_counsel"
    v = got["verdicts"][-1]
    assert v["verdict"] == "approve" and v["content_hash"] == t["content_hash"] and v["version"] == 1 and v["model"] == "m"


def test_verdict_for_another_version_or_hash_is_refused(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    with pytest.raises(StoreError, match="hash"):
        store.counsel_verdict(t["id"], version=1, content_hash="0" * 64, verdict="approve", concerns=[], reasoning="r", model="m", vendor="v", actor="c")
    with pytest.raises(StoreError, match="version"):
        store.counsel_verdict(t["id"], version=2, content_hash=t["content_hash"], verdict="approve", concerns=[], reasoning="r", model="m", vendor="v", actor="c")
    assert store.get(t["id"])["state"] == "submitted_to_counsel"


def test_verdict_only_while_a_round_is_open(store, valid):
    t = store.draft(valid, author="a")
    with pytest.raises(StoreError, match="draft"):
        store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="approve", concerns=[], reasoning="r", model="m", vendor="v", actor="c")


@pytest.mark.parametrize("verdict", ["reject", "require_changes"])
def test_anything_but_plain_approve_is_a_dispute_and_needs_concerns(store, valid, verdict):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    with pytest.raises(StoreError, match="concerns"):
        store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict=verdict, concerns=[], reasoning="r", model="m", vendor="v", actor="c")
    store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict=verdict, concerns=["thin evidence"], reasoning="r", model="m", vendor="v", actor="c")
    assert store.get(t["id"])["state"] == "disputed"


def test_unknown_verdict_word_is_refused(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    with pytest.raises(StoreError, match="verdict"):
        store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="maybe", concerns=["x"], reasoning="r", model="m", vendor="v", actor="c")


def dispute(store, tid, version, h):
    store.counsel_verdict(tid, version=version, content_hash=h, verdict="reject", concerns=["no"], reasoning="r", model="m", vendor="v", actor="c")


def test_after_a_dispute_the_analyst_may_revise_and_ask_again_up_to_the_limit(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    valid["claim"] = "second try"
    r = store.revise(t["id"], valid, author="a")
    assert store.get(t["id"])["state"] == "revising" and r["version"] == 2
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 2, r["content_hash"])
    valid["claim"] = "third try"
    with pytest.raises(StoreError, match="max_counsel_rounds"):      # two rounds were allowed, both disputed
        store.revise(t["id"], valid, author="a")


def test_at_the_limit_the_thesis_can_only_be_shelved_or_withdrawn(store, valid):
    t = store.draft(valid, author="a")
    for v in (1, 2):
        store.request_counsel(t["id"], actor="a")
        dispute(store, t["id"], v, store.get(t["id"])["content_hash"])
        if v == 1:
            valid["claim"] = "again"
            store.revise(t["id"], valid, author="a")
    store.shelve(t["id"], note="no agreement", actor="a")
    assert store.get(t["id"])["state"] == "shelved"
    with pytest.raises(StoreError):
        store.request_counsel(t["id"], actor="a")


def test_unset_round_limit_refuses_a_second_round(tmp_path, clock, valid):
    s = AnalystStore(tmp_path / "x.db", clock)
    t = s.draft(valid, author="a")
    s.request_counsel(t["id"], actor="a")
    dispute(s, t["id"], 1, t["content_hash"])
    with pytest.raises(StoreError, match="max_counsel_rounds"):
        s.revise(t["id"], valid, author="a")
    s.close()


def test_the_analyst_cannot_make_operator_or_counsel_moves(store, valid):
    t = store.draft(valid, author="a")
    for to in ("approved_by_counsel", "presented_to_user", "user_accepted", "user_declined", "expired"):
        with pytest.raises(StoreError, match="role"):
            store.apply_transition(t["id"], to, role="analyst", actor="a", note="")


def test_present_only_from_approved_and_only_if_the_approval_matches_the_latest_version(store, valid):
    t = store.draft(valid, author="a")
    with pytest.raises(StoreError, match="approved"):
        store.present(t["id"], actor="op", note="")
    approved(store, valid)       # a second thesis
    p = store.present(2, actor="op", note="shown in chat")
    assert p["state"] == "presented_to_user"


def test_an_excess_return_plan_without_stop_and_target_is_presented_cleanly(store, valid):
    del valid["plan"]["stop"], valid["plan"]["target"]
    approved(store, valid)
    p = store.present(1, actor="op", note="")
    assert p["plan"] == {"entry": [{"type": "close_above", "level": 190.0}], "exit": [{"type": "close_below", "level": 183.0}],
                         "entry_window_sessions": 3, "max_holding_days": 14}
    assert "stop" not in p["plan"] and p["recheck_required"] is False
    store.recheck(1, outcome="still_valid", actor="op", note="")
    assert store.plan_status(1)["stale"] is False


def test_present_refuses_when_a_newer_version_exists_than_the_approved_one(store, valid):
    t = approved(store, valid)
    store.db.execute("INSERT INTO versions (thesis_id, version, content, content_hash, author, created_at) VALUES (?,?,?,?,?,?)",
                     (t["id"], 2, "{}", "f" * 64, "tamper", "2026-11-10T15:00:00Z"))
    with pytest.raises(StoreError, match="changed after"):
        store.present(t["id"], actor="op", note="")


def test_presenting_hands_the_user_the_plan_all_counsel_verdicts_including_dissent_and_the_flags(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    valid["claim"] = "second try"
    r = store.revise(t["id"], valid, author="a")
    store.request_counsel(t["id"], actor="a")
    store.counsel_verdict(t["id"], version=2, content_hash=r["content_hash"], verdict="approve", concerns=["entry level is tight"],
                          reasoning="better", model="m", vendor="v", actor="c")
    p = store.present(t["id"], actor="op", note="")
    assert [v["verdict"] for v in p["counsel_record"]] == ["reject", "approve"]
    assert p["counsel_record"][0]["concerns"] == ["no"]                    # the dissent is still there
    assert p["plan"]["stop"]["level"] == 180.0 and p["plan_status"]["stale"] is False
    assert p["recheck_required"] is False and "data_quality" in p


def test_the_user_decision_is_recorded_once_and_there_is_no_real_or_simulated_choice(store, valid):
    t = approved(store, valid)
    store.present(t["id"], actor="op", note="")
    d = store.decide(t["id"], decision="user_accepted", actor="op", note="user will place it by hand")
    assert d["state"] == "user_accepted"
    with pytest.raises(StoreError):
        store.decide(t["id"], decision="user_declined", actor="op", note="")
    t2 = approved(store, valid)
    store.present(t2["id"], actor="op", note="")
    assert store.decide(t2["id"], decision="user_declined", actor="op", note="no")["state"] == "user_declined"


def test_decide_rejects_unknown_decisions_and_unpresented_theses(store, valid):
    t = approved(store, valid)
    with pytest.raises(StoreError, match="presented"):
        store.decide(t["id"], decision="user_accepted", actor="op", note="")
    store.present(t["id"], actor="op", note="")
    for bad in ("accepted_real", "accepted_simulated", "approved_by_counsel", "declined"):
        with pytest.raises(StoreError, match="decision"):
            store.decide(t["id"], decision=bad, actor="op", note="")


def test_there_is_no_ttl_default_so_a_plan_never_goes_stale_without_the_setting(store, valid, clock):
    t = approved(store, valid)
    clock.advance(timedelta(hours=1000))
    assert store.plan_status(t["id"])["stale"] is False and store.stale_plans() == []


def test_a_stale_plan_is_flagged_at_presentation_and_cannot_be_accepted_until_the_operator_rechecks(store, valid, clock):
    store.set_setting("proposal_ttl_hours", 24, actor="user")
    t = approved(store, valid)
    clock.advance(timedelta(hours=30))
    assert [x["id"] for x in store.stale_plans()] == [t["id"]]
    p = store.present(t["id"], actor="op", note="")
    assert p["plan_status"]["stale"] is True and p["recheck_required"] is True
    with pytest.raises(StoreError, match="recheck"):
        store.decide(t["id"], decision="user_accepted", actor="op", note="")
    store.recheck(t["id"], outcome="still_valid", note="levels still hold against today's bars", actor="op")
    assert store.plan_status(t["id"])["stale"] is False
    assert store.decide(t["id"], decision="user_accepted", actor="op", note="by hand")["state"] == "user_accepted"


def test_a_failed_recheck_expires_the_plan_and_a_stale_one_can_be_expired_but_a_fresh_one_cannot(store, valid, clock):
    store.set_setting("proposal_ttl_hours", 24, actor="user")
    a, b = approved(store, valid), approved(store, valid)
    with pytest.raises(StoreError, match="not stale"):
        store.expire(a["id"], actor="op", note="")
    clock.advance(timedelta(hours=30))
    store.recheck(a["id"], outcome="no_longer_valid", note="gapped through the entry level", actor="op")
    assert store.get(a["id"])["state"] == "expired"
    store.expire(b["id"], actor="op", note="user did not answer")
    assert store.get(b["id"])["state"] == "expired"
    with pytest.raises(StoreError, match="outcome"):
        store.recheck(b["id"], outcome="maybe", note="", actor="op")


def test_a_stale_plan_can_always_be_declined(store, valid, clock):
    store.set_setting("proposal_ttl_hours", 24, actor="user")
    t = approved(store, valid)
    store.present(t["id"], actor="op", note="")
    clock.advance(timedelta(hours=48))
    assert store.decide(t["id"], decision="user_declined", actor="op", note="")["state"] == "user_declined"


def test_daily_draft_cap_when_set(store, valid):
    store.set_setting("max_drafts_per_day", 2, actor="user")
    store.draft(valid, author="a")
    store.draft(valid, author="a")
    with pytest.raises(StoreError, match="max_drafts_per_day"):
        store.draft(valid, author="a")
    store.clock.advance(timedelta(days=1))
    store.draft(valid, author="a")


def test_settings_are_validated_and_recorded_with_history(store):
    with pytest.raises(StoreError):
        store.set_setting("nonsense", 1, actor="u")
    with pytest.raises(StoreError):
        store.set_setting("max_counsel_rounds", 0, actor="u")
    with pytest.raises(StoreError):
        store.set_setting("max_counsel_rounds", "3", actor="u")
    assert store.set_setting("max_counsel_rounds", 2, actor="u") is False       # no change
    assert store.set_setting("max_counsel_rounds", 3, actor="u") is True
    assert store.db.execute("SELECT count(*) FROM settings_history WHERE name='max_counsel_rounds'").fetchone()[0] >= 2


def test_withdraw_works_from_draft_disputed_and_approved_but_not_after_presentation(store, valid):
    t = approved(store, valid)
    store.withdraw(t["id"], note="changed my mind", actor="a")
    assert store.get(t["id"])["state"] == "withdrawn"
    t2 = approved(store, valid)
    store.present(t2["id"], actor="op", note="")
    with pytest.raises(StoreError):
        store.withdraw(t2["id"], note="", actor="a")


def test_list_filters_by_state_and_reports_are_saved(store, valid):
    store.draft(valid, author="a")
    approved(store, valid)
    assert [t["id"] for t in store.list(state="approved_by_counsel")] == [2]
    assert len(store.list()) == 2
    r = store.save_report(kind="premarket", title="Pre-market", body="text", author="analyst")
    assert store.get_report(r["id"])["body"] == "text"
    assert store.list_reports()[0]["id"] == r["id"]
    with pytest.raises(StoreError):
        store.save_report(kind="bad kind!", title="t", body="b", author="a")
    with pytest.raises(StoreError):
        store.save_report(kind="premarket", title="t", body="x" * 20001, author="a")


def test_readonly_open_can_read_and_cannot_write(store, valid):
    store.draft(valid, author="a")
    ro = AnalystStore.open_readonly(store.path, store.clock)
    assert ro.get(1)["state"] == "draft"
    with pytest.raises(sqlite3.DatabaseError):
        ro.db.execute("INSERT INTO reports (at, kind, title, body, author) VALUES ('x','k','t','b','a')")
    ro.close()


def test_readonly_open_of_a_missing_database_is_a_clear_error(tmp_path, clock):
    with pytest.raises(StoreError, match="no database"):
        AnalystStore.open_readonly(tmp_path / "missing.db", clock)


def test_every_thesis_state_is_derived_from_the_transition_log(store, valid):
    t = approved(store, valid)
    log = [(x["from_state"], x["to_state"], x["actor_role"]) for x in store.get(t["id"])["transitions"]]
    assert log == [(None, "draft", "analyst"), ("draft", "submitted_to_counsel", "analyst"), ("submitted_to_counsel", "approved_by_counsel", "counsel")]


# ---- the veto: Counsel's word cannot be overridden and its dissent is never lost ----------------------------------
def test_a_rejected_text_cannot_be_resubmitted_as_a_new_thesis_or_a_revision(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    with pytest.raises(StoreError, match="already"):
        store.draft(valid, author="a")                              # the same content under a new id
    with pytest.raises(StoreError, match="already"):
        store.revise(t["id"], valid, author="a")                    # or as a "revision" that changes nothing


def test_the_verdict_names_a_vendor_and_a_model(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    for bad in ("", None, "x" * 41):
        with pytest.raises(StoreError, match="vendor"):
            store.counsel_verdict(t["id"], version=1, content_hash=t["content_hash"], verdict="approve", concerns=[], reasoning="r", model="m", vendor=bad, actor="c")


def test_a_dispute_then_an_approval_keeps_both_verdicts_and_the_dissent_text(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    valid["claim"] = "fixed"
    r = store.revise(t["id"], valid, author="a")
    store.request_counsel(t["id"], actor="a")
    store.counsel_verdict(t["id"], version=2, content_hash=r["content_hash"], verdict="approve", concerns=[], reasoning="ok", model="m", vendor="v", actor="c")
    got = store.get(t["id"])
    assert [(v["version"], v["verdict"]) for v in got["verdicts"]] == [(1, "reject"), (2, "approve")]
    assert got["verdicts"][0]["concerns"] == ["no"]


# ---- filing: every frozen thesis is copied automatically to the Registrar's outbox ---------------------------------
def test_freezing_a_version_files_it_automatically_whatever_happens_next(store, valid):
    t = store.draft(valid, author="a")
    assert store.pending_filings() == []                              # a draft is a working copy, not filed
    store.request_counsel(t["id"], actor="a")
    kinds = [f["kind"] for f in store.pending_filings()]
    assert kinds == ["frozen_thesis", "lifecycle"]
    frozen = store.pending_filings()[0]["payload"]
    assert frozen["content_hash"] == t["content_hash"] and frozen["version"] == 1
    assert frozen["content"]["plan"]["stop"] == {"type": "price_below", "level": 180.0}
    assert frozen["shadow_track"] is True                              # simulated order: not a choice anyone makes


def test_a_rejected_thesis_is_filed_too_with_counsels_verdict(store, valid):
    t = store.draft(valid, author="a")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    store.shelve(t["id"], note="no agreement", actor="a")
    kinds = [f["kind"] for f in store.pending_filings()]
    assert kinds.count("frozen_thesis") == 1 and "counsel_verdict" in kinds
    verdict = next(f for f in store.pending_filings() if f["kind"] == "counsel_verdict")["payload"]
    assert verdict["verdict"] == "reject" and verdict["content_hash"] == t["content_hash"] and verdict["vendor"] == "v"
    assert verdict["at"] == thesis.iso(store.clock.now())
    assert [f["payload"]["to_state"] for f in store.pending_filings() if f["kind"] == "lifecycle"][-1] == "shelved"


def test_user_decisions_are_filed_as_lifecycle_rows_and_receipts_clear_the_outbox(store, valid):
    t = approved(store, valid)
    store.present(t["id"], actor="op", note="")
    store.decide(t["id"], decision="user_accepted", actor="op", note="by hand")
    pending = store.pending_filings()
    assert [f["payload"]["to_state"] for f in pending if f["kind"] == "lifecycle"][-1] == "user_accepted"
    for f in pending:
        store.confirm_filing(f["id"], registrar_ref=ref(store, f["id"]), actor="registrar-path")
    assert store.pending_filings() == []
    with pytest.raises(StoreError, match="already"):
        store.confirm_filing(pending[0]["id"], registrar_ref=ref(store, pending[0]["id"]), actor="registrar-path")
    with pytest.raises(StoreError, match="no filing"):
        store.confirm_filing(999, registrar_ref=ref(store, 999), actor="registrar-path")


def test_the_analyst_store_api_has_no_way_to_record_an_order_or_choose_what_is_tracked(store):
    forbidden = [n for n in dir(store) if any(w in n for w in ("order", "simulate", "shadow", "track", "execute", "fill"))]
    assert forbidden == []


# ---- origin, neutrality, cost cap ------------------------------------------------------------------------------------
def user_idea(valid, assessment="weak"):
    valid["origin"] = "user"
    valid["trigger"] = {"kind": "idea", "ref": "event:812"}
    valid["edge_assessment"] = assessment
    valid["interpretation"] = "the idea restated as a testable claim"
    valid["assumptions"] = ["horizon as in the claim"]
    return valid


def test_the_origin_travels_in_the_filing_bundle_so_the_registrar_can_compare_hit_rates(store, valid):
    t = store.draft(user_idea(valid), author="analyst")
    store.request_counsel(t["id"], actor="a")
    frozen = next(f for f in store.pending_filings() if f["kind"] == "frozen_thesis")["payload"]
    assert frozen["origin"] == "user" and frozen["content"]["origin"] == "user" and frozen["content"]["edge_assessment"] == "weak"


def test_a_weak_user_idea_gets_counsels_veto_like_any_other_and_is_still_filed(store, valid):
    t = store.draft(user_idea(valid), author="analyst")
    store.request_counsel(t["id"], actor="a")
    dispute(store, t["id"], 1, t["content_hash"])
    assert store.get(t["id"])["state"] == "disputed"
    assert [f["kind"] for f in store.pending_filings()].count("frozen_thesis") == 1


def test_a_revision_cannot_launder_the_origin(store, valid):
    t = store.draft(user_idea(valid), author="a")
    valid["origin"] = "analyst"
    valid["claim"] = "now it is mine"
    del valid["edge_assessment"]
    with pytest.raises(StoreError, match="origin"):
        store.revise(t["id"], valid, author="a")


def test_the_cost_cap_is_a_persons_setting_with_no_default(store):
    assert store.settings()["max_daily_cost_usd"] is None
    assert store.set_setting("max_daily_cost_usd", 5, actor="user") is True
    assert store.settings()["max_counsel_rounds"] == 2 and store.settings()["max_drafts_per_day"] is None


def test_recreating_the_database_changes_the_instance_id_and_reopening_keeps_it(tmp_path, clock):
    p = tmp_path / "analysts.db"
    a = AnalystStore(p, clock)
    first = a.instance_id
    a.close()
    b = AnalystStore(p, clock)
    assert b.instance_id == first and first.startswith("an-") and len(first) == 35
    b.close()
    assert AnalystStore.open_readonly(p, clock).instance_id == first
    p.unlink()
    for ext in ("-wal", "-shm"):
        (tmp_path / ("analysts.db" + ext)).unlink(missing_ok=True)
    c = AnalystStore(p, clock)
    assert c.instance_id != first
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        c.db.execute("UPDATE meta SET value='an-x'")
    c.close()


def test_bundle_envelope_counts_ids_and_hash_is_deterministic(store, valid):
    empty = store.pending_bundle()["envelope"]
    assert empty["count"] == 0 and empty["first_id"] is None and empty["last_id"] is None
    approved(store, valid)
    b1, b2 = store.pending_bundle(), store.pending_bundle()
    env = b1["envelope"]
    assert env["format"] == "analysts-outbox/1" and env["instance_id"] == store.instance_id and env["generated_at"].endswith("Z")
    assert env["count"] == len(b1["pending"]) > 1 and env["first_id"] == b1["pending"][0]["id"] and env["last_id"] == b1["pending"][-1]["id"]
    assert env["bundle_sha256"] == b2["envelope"]["bundle_sha256"] and len(env["bundle_sha256"]) == 64
    canon = json.dumps(b1["pending"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert env["bundle_sha256"] == hashlib.sha256(canon.encode()).hexdigest()
    assert set(b1["pending"][0]) == {"id", "thesis_id", "kind", "payload", "at"}
    store.confirm_filing(b1["pending"][0]["id"], registrar_ref=ref(store, b1["pending"][0]["id"]), actor="r")
    assert store.pending_bundle()["envelope"]["bundle_sha256"] != env["bundle_sha256"]


def test_same_rows_give_same_hash_in_two_databases_with_different_instance_ids(tmp_path, clock, valid):
    def build(name):
        s = AnalystStore(tmp_path / name / "analysts.db", clock)
        s.set_setting("max_counsel_rounds", 2, actor="test")
        s.set_setting("min_sample_n", 30, actor="test")
        approved(s, dict(valid))
        return s.pending_bundle()["envelope"]
    a, b = build("a"), build("b")
    assert a["instance_id"] != b["instance_id"] and a["bundle_sha256"] == b["bundle_sha256"]


def test_receipts_are_refused_for_another_instance_a_wrong_id_a_bad_shape_and_are_all_or_nothing(store, valid):
    approved(store, valid)
    ids = [f["id"] for f in store.pending_filings()]
    with pytest.raises(StoreError, match="instance"):
        store.confirm_filing(ids[0], registrar_ref=ref(store, ids[0], source="an-" + "0" * 32), actor="r")
    with pytest.raises(StoreError, match="names filing"):
        store.confirm_filing(ids[0], registrar_ref=ref(store, ids[1]), actor="r")
    for bad in ("reg-1", f"rg1:{store.instance_id}:{ids[0]}:xyz", "rg1:" + "a" * 100 + f":{ids[0]}:0123456789ab"):
        with pytest.raises(StoreError):
            store.confirm_filing(ids[0], registrar_ref=bad, actor="r")
    with pytest.raises(StoreError, match="no filing"):
        store.confirm_filing(9999, registrar_ref=ref(store, 9999), actor="r")
    with pytest.raises(StoreError, match="no filing"):
        store.confirm_filings([(ids[0], ref(store, ids[0])), (9999, ref(store, 9999))], actor="r")
    assert [f["id"] for f in store.pending_filings()] == ids
    store.confirm_filings([(i, ref(store, i)) for i in ids], actor="r")
    assert store.pending_filings() == []
