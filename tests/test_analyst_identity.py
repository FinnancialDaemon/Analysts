"""Version identity (R-99): every frozen version carries WHO wrote it (Analyst vendor, model, prompt version, measured prompt hash) in the
outbox payload, OUTSIDE the hashed content, declared by the person (`waker identity set --profile analyst`), never invented."""
import hashlib
import json

import pytest

from analysts import store as store_mod, thesis
from analysts.store import AnalystStore
from test_cli import Run

pytestmark = pytest.mark.unit


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    return r


def j(res):
    assert res[0] == 0, res[2]
    return json.loads(res[1])


def frozen_payload(run, valid):
    j(run("thesis", "draft", stdin=json.dumps(valid)))
    j(run("thesis", "request-counsel", "1"))
    return next(f for f in j(run("filing", "pending"))["pending"] if f["kind"] == "frozen_thesis")["payload"]


def test_undeclared_identity_is_recorded_as_undeclared_not_invented(run, valid):
    p = frozen_payload(run, valid)
    ident = p["analyst_identity"]
    assert ident["status"] == "undeclared"
    assert ident["vendor"] is None and ident["model"] is None and ident["prompt_version"] is None
    assert ident["source"] == "person_declaration"


def test_declared_identity_is_stamped_at_freeze(run, valid):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "VendorA", "--model", "model-x", "--prompt-version", "analyst-v3"))
    ident = frozen_payload(run, valid)["analyst_identity"]
    assert (ident["status"], ident["vendor"], ident["model"], ident["prompt_version"]) == ("declared", "VendorA", "model-x", "analyst-v3")


def test_vendor_only_is_partial(run, valid):
    # only reachable from a database declared before the Analyst model was required: vendor set, model never set
    from analysts.store import AnalystStore
    st = AnalystStore(run.instance.db_path, run.clock)
    st.set_config("vendor.analyst", "VendorA", actor="test")
    st.close()
    assert frozen_payload(run, valid)["analyst_identity"]["status"] == "partial"


def test_stamp_is_outside_the_hashed_content_so_hashes_do_not_change(run, valid):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m"))
    p = frozen_payload(run, valid)
    assert "analyst_identity" not in p["content"]
    assert p["content_hash"] == thesis.content_hash(p["content"])
    # the identical content frozen under another identity has the same hash
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V2", "--model", "m2"))
    assert j(run("thesis", "show", "1"))["content_hash"] == p["content_hash"]


def test_stamp_is_covered_by_the_bundle_hash(run, valid):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m"))
    j(run("thesis", "draft", stdin=json.dumps(valid)))
    j(run("thesis", "request-counsel", "1"))
    b = j(run("filing", "pending"))
    canon = json.dumps(b["pending"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert b["envelope"]["bundle_sha256"] == hashlib.sha256(canon.encode()).hexdigest()
    assert "model" in canon and '"analyst_identity"' in canon


def test_prompt_hash_is_measured_from_the_agent_and_skill_files(run, valid):
    ident = frozen_payload(run, valid)["analyst_identity"]
    assert len(ident["prompt_sha256"]) == 64 and ident["prompt_files"] == ["agents/analyst.md", "skills/analyst/SKILL.md", "skills/thesis/SKILL.md"]
    assert store_mod.prompt_fingerprint()[0] == ident["prompt_sha256"]


def test_prompt_hash_changes_when_a_file_changes(tmp_path):
    (tmp_path / "agents").mkdir(); (tmp_path / "skills/analyst").mkdir(parents=True); (tmp_path / "skills/thesis").mkdir(parents=True)
    for rel in store_mod.PROMPT_FILES:
        (tmp_path / rel).write_text("a")
    h1 = store_mod.prompt_fingerprint(tmp_path)[0]
    (tmp_path / "agents/analyst.md").write_text("b")
    assert store_mod.prompt_fingerprint(tmp_path)[0] != h1
    assert store_mod.prompt_fingerprint(tmp_path / "missing") == (None, [])


def test_identity_show_lists_the_analyst_model_and_prompt_version(run):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m", "--prompt-version", "p1"))
    assert j(run("waker", "identity", "show"))["analyst"] == {"vendor": "V", "model": "m", "prompt_version": "p1"}


def test_analyst_redeclaration_replaces_every_value_not_keeps_old_ones(run):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m1", "--prompt-version", "p1"))
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V2", "--model", "m2"))
    assert j(run("waker", "identity", "show"))["analyst"] == {"vendor": "V2", "model": "m2", "prompt_version": None}


def test_analyst_model_is_required_like_counsels(run):
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V")[0] == 1
    assert j(run("waker", "identity", "show"))["analyst"] is None


def test_identity_validation_for_the_analyst(run):
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "v", "--model", "x" * 81)[0] == 1
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "v", "--model", "m", "--prompt-version", "x" * 81)[0] == 1
    assert run("waker", "identity", "set", "--profile", "counsel", "--vendor", "v", "--model", "m", "--prompt-version", "p")[0] == 1


def test_a_refused_call_writes_nothing_for_either_profile(run):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m1", "--prompt-version", "p1"))
    j(run("waker", "identity", "set", "--profile", "counsel", "--vendor", "C", "--model", "cm"))
    before = j(run("waker", "identity", "show"))
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V9", "--model", "m9", "--prompt-version", "x" * 81)[0] == 1
    assert run("waker", "identity", "set", "--profile", "counsel", "--vendor", "C9", "--model", "cm9", "--prompt-version", "p")[0] == 1
    assert run("waker", "identity", "set", "--profile", "counsel", "--vendor", "x" * 41, "--model", "cm9")[0] == 1
    assert j(run("waker", "identity", "show")) == before


def test_one_transaction_all_keys_or_none(run, monkeypatch):
    from analysts.store import AnalystStore
    orig = AnalystStore._put_config
    calls = []

    def boom(self, name, value, actor, now):
        calls.append(name)
        if len(calls) == 2:
            raise RuntimeError("disk")
        return orig(self, name, value, actor, now)
    monkeypatch.setattr(AnalystStore, "_put_config", boom)
    with pytest.raises(RuntimeError):
        run("waker", "identity", "set", "--profile", "analyst", "--vendor", "V", "--model", "m")
    monkeypatch.undo()
    assert j(run("waker", "identity", "show"))["analyst"] is None
