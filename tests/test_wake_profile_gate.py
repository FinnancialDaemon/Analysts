"""Defence in depth for the role split: a session the waker started carries ANALYSTS_WAKE_PROFILE, and the CLI itself then refuses every command
outside that profile's group, whatever the host's allow-list says. The Analyst profile cannot record a verdict; Counsel cannot edit a thesis.
The person (no variable set) and the Operator keep the whole CLI. The variable is a label the launcher sets, not authentication."""
import json

import pytest

from analysts import cli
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


def submitted(run, valid):
    t = j(run("thesis", "draft", stdin=json.dumps(valid)))
    j(run("thesis", "request-counsel", str(t["id"])))
    return t


def verdict(**kw):
    return json.dumps({"verdict": "approve", "concerns": [], "reasoning": "holds", "model": "self-declared", "vendor": "self-declared", **kw})


def record(run, t, **kw):
    return run("counsel", "record", str(t["id"]), "--version", "1", "--hash", t["content_hash"], stdin=verdict(**kw))


def state(run, tid):
    return j(run("thesis", "show", str(tid)))["state"]


# ---- the Analyst profile --------------------------------------------------------------------------------------------
def test_the_analyst_profile_cannot_record_a_verdict(run, valid, monkeypatch):
    t = submitted(run, valid)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    code, out, err = record(run, t)
    assert code == 1 and "analyst" in err and out == ""
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    assert state(run, t["id"]) == "submitted_to_counsel" and j(run("thesis", "show", str(t["id"])))["verdicts"] == []


@pytest.mark.parametrize("argv", [
    ("operator", "stale"), ("filing", "pending"), ("settings", "show"), ("settings", "set", "max_counsel_rounds", "9"),
    ("waker", "status"), ("waker", "pause"), ("waker", "launcher", "set", "--", "x"), ("operator", "present", "1"),
    ("ticker", "lookup", "AAPL"),
])
def test_the_analyst_profile_has_no_other_groups(run, monkeypatch, argv):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    assert run(*argv)[0] == 1


def test_the_analyst_profile_keeps_its_own_group(run, valid, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    t = j(run("thesis", "draft", stdin=json.dumps(valid)))
    assert j(run("thesis", "request-counsel", str(t["id"])))["state"] == "submitted_to_counsel"
    assert j(run("thesis", "list"))["theses"]
    assert j(run("thesis", "show", str(t["id"])))["id"] == t["id"]
    assert run("report", "save", "--kind", "analysis_request", "--title", "t", stdin="body")[0] == 0
    t2 = j(run("thesis", "draft", stdin=json.dumps({**valid, "subject": "AMD"})))
    assert j(run("thesis", "withdraw", str(t2["id"]), "--note", "x"))["state"] == "withdrawn"


# ---- the Counsel profile --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("argv", [
    ("thesis", "draft"), ("thesis", "revise", "1"), ("thesis", "request-counsel", "1"), ("thesis", "withdraw", "1", "--note", "x"),
    ("thesis", "shelve", "1", "--note", "x"), ("report", "save", "--kind", "k", "--title", "t"), ("operator", "stale"), ("settings", "show"),
    ("filing", "pending"), ("waker", "status"), ("ticker", "lookup", "AAPL"),
])
def test_the_counsel_profile_cannot_edit_a_thesis_or_use_other_groups(run, valid, monkeypatch, argv):
    t = submitted(run, valid)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    code, out, err = run(*argv, stdin=json.dumps(valid))
    assert code == 1 and out == "" and "counsel" in err
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    assert state(run, t["id"]) == "submitted_to_counsel" and len(j(run("thesis", "list"))["theses"]) == 1


def test_the_counsel_profile_can_read_theses(run, valid, monkeypatch):
    t = submitted(run, valid)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    assert j(run("thesis", "show", str(t["id"])))["state"] == "submitted_to_counsel"
    assert len(j(run("thesis", "list"))["theses"]) == 1


def set_identity(run, analyst="vendorA", counsel="vendorB", model="big-model"):
    j(run("waker", "identity", "set", "--profile", "analyst", "--vendor", analyst, "--model", "analyst-model"))
    j(run("waker", "identity", "set", "--profile", "counsel", "--vendor", counsel, "--model", model))


def test_counsel_records_with_the_persons_declared_identity_not_its_own_claim(run, valid, monkeypatch):
    t = submitted(run, valid)
    set_identity(run)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    got = j(record(run, t))
    assert got["state"] == "approved_by_counsel"
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    v = j(run("thesis", "show", str(t["id"])))["verdicts"][0]
    assert (v["vendor"], v["model"]) == ("vendorB", "big-model")


def test_counsel_cannot_record_without_a_declared_identity_or_with_the_analysts_vendor(run, valid, monkeypatch):
    t = submitted(run, valid)
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    assert record(run, t)[0] == 1
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    set_identity(run, analyst="Acme", counsel=" acme ")
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    code, _, err = record(run, t)
    assert code == 1 and "vendor" in err
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    assert state(run, t["id"]) == "submitted_to_counsel"


def test_the_person_without_a_profile_keeps_the_whole_cli_and_the_verdict_text_as_given(run, valid):
    t = submitted(run, valid)
    code, out, err = record(run, t, model="m1", vendor="v1")
    assert code == 0, err
    assert j(run("thesis", "show", str(t["id"])))["verdicts"][0]["vendor"] == "v1"


# ---- unknown profiles and spoofing ----------------------------------------------------------------------------------
def test_an_unknown_profile_value_fails_closed(run, valid, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "nobody")
    assert run("thesis", "list")[0] == 1 and run("settings", "show")[0] == 1


def test_a_profile_cannot_choose_its_own_actor_name(run, valid, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "analyst")
    args = cli.build_parser().parse_args(["--actor", "counsel", "thesis", "list"])
    assert cli.effective_actor(args) is None
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    assert cli.effective_actor(args) == "counsel"


def test_mcp_is_allowed_for_both_profiles_because_the_host_starts_it_as_a_child():
    assert cli.profile_allows("analyst", "mcp", None) and cli.profile_allows("counsel", "mcp", None)
    assert not cli.profile_allows("analyst", "counsel", "record") and not cli.profile_allows("counsel", "thesis", "draft")
    assert cli.profile_allows("counsel", "counsel", "record") and cli.profile_allows("analyst", "thesis", "request-counsel")
    assert cli.profile_allows("operator", "ticker", "lookup")
    assert not cli.profile_allows("analyst", "ticker", "lookup")
    assert not cli.profile_allows("counsel", "ticker", "lookup")


def test_operator_profile_allows_ticker_lookup_in_cli(run, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    code, out, err = run("ticker", "lookup", "AAPL")
    assert code == 1 and err == ""
    assert json.loads(out)["reason"] == "unset:max_ticker_lookups_per_day"


# ---- the person's commands for the Counsel runner --------------------------------------------------------------------
def test_launcher_per_profile_and_identity_commands(run):
    assert j(run("waker", "launcher", "set", "--profile", "counsel", "--", "opencode", "run", "--agent", "counsel"))["launcher"] == ["opencode", "run", "--agent", "counsel"]
    assert j(run("waker", "launcher", "show", "--profile", "counsel"))["launcher"] == ["opencode", "run", "--agent", "counsel"]
    assert j(run("waker", "launcher", "show"))["launcher"] is None            # the analyst launcher is separate
    st = j(run("waker", "status"))
    assert st["launchers"] == {"analyst": False, "counsel": True} and st["identity"] == {"analyst": None, "counsel": None}
    set_identity(run)
    assert j(run("waker", "identity", "show"))["counsel"] == {"vendor": "vendorB", "model": "big-model"}
    assert j(run("waker", "launcher", "clear", "--profile", "counsel"))["launcher"] is None


def test_identity_validation(run):
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "", "--model", "m")[0] == 1
    assert run("waker", "identity", "set", "--profile", "counsel", "--vendor", "v")[0] == 1          # counsel needs a model
    assert run("waker", "identity", "set", "--profile", "analyst", "--vendor", "v", "--model", "m")[0] == 0         # the Analyst model is declared since R-99
    assert run("waker", "identity", "set", "--profile", "counsel", "--vendor", "x" * 41, "--model", "m")[0] == 1


def test_status_lists_open_rounds_and_requeue_works(run, valid):
    t = submitted(run, valid)
    st = j(run("waker", "status"))
    assert st["counsel_rounds"] == [{"thesis_id": t["id"], "version": 1, "content_hash": t["content_hash"], "final": False, "last_decision": None}]
    assert run("waker", "counsel", "requeue", str(t["id"]))[0] == 1            # not woken yet: nothing to requeue
    assert j(run("waker", "counsel", "rounds"))["rounds"][0]["thesis_id"] == t["id"]
