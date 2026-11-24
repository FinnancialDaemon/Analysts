"""The CLI: the narrow write path of each role, JSON in and out, nothing secret printed."""
import io
import json

import pytest

from analysts import cli
from analysts.config import get_instance

pytestmark = pytest.mark.unit


class Run:
    def __init__(self, tmp_path, clock):
        self.instance = get_instance("paper", tmp_path / "home")
        self.clock = clock

    def __call__(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        args = cli.build_parser().parse_args(list(argv))
        code = cli.run(args, self.instance, self.clock, io.StringIO(stdin), out, err)
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    return r


def test_draft_from_stdin_prints_id_state_and_hash(run, valid):
    code, out, err = run("thesis", "draft", stdin=json.dumps(valid))
    data = json.loads(out)
    assert code == 0 and data["id"] == 1 and data["state"] == "draft" and len(data["content_hash"]) == 64 and err == ""


def test_draft_from_a_file(run, valid, tmp_path, monkeypatch):
    f = tmp_path / "t.json"
    f.write_text(json.dumps(valid))
    monkeypatch.chdir(tmp_path)
    assert run("thesis", "draft", "--file", str(f))[0] == 0


def test_draft_file_outside_the_working_directory_is_refused(run, valid, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(valid))
    (work / "link.json").symlink_to(outside)
    monkeypatch.chdir(work)
    for path in (str(outside), "../outside.json", "link.json"):
        code, out, err = run("thesis", "draft", "--file", path)
        assert code == 1 and "working directory" in err, path


def test_non_thesis_json_does_not_echo_its_key_names(run, tmp_path):
    code, out, err = run("thesis", "draft", stdin=json.dumps({"secret_token_name": "x", "other": 1}))
    assert code == 1 and "secret_token_name" not in err and "not a thesis" in err


def test_bad_json_and_bad_thesis_exit_1_with_the_problems_on_stderr(run, valid):
    code, out, err = run("thesis", "draft", stdin="{not json")
    assert code == 1 and out == "" and "JSON" in err
    valid["quantity"] = 3
    code, out, err = run("thesis", "draft", stdin=json.dumps(valid))
    assert code == 1 and out == "" and "quantity" in err


def verdict_json(verdict="approve", concerns=()):
    return json.dumps({"verdict": verdict, "concerns": list(concerns), "reasoning": "ok", "model": "counsel-model", "vendor": "other-vendor"})


def test_full_manual_execution_flow_through_the_cli(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    h = json.loads(run("thesis", "request-counsel", "1")[1])["content_hash"]
    code, out, _ = run("counsel", "record", "1", "--version", "1", "--hash", h, stdin=verdict_json())
    assert code == 0 and json.loads(out)["state"] == "approved_by_counsel"
    code, out, _ = run("operator", "present", "1", "--note", "shown in chat")
    shown = json.loads(out)
    assert code == 0 and shown["state"] == "presented_to_user" and shown["recheck_required"] is False
    assert shown["plan"]["target"]["level"] == 205.0 and shown["counsel_record"][0]["verdict"] == "approve"
    code, out, _ = run("operator", "decide", "1", "--decision", "user_accepted", "--note", "I will place it by hand")
    assert code == 0 and json.loads(out)["state"] == "user_accepted"


def test_every_frozen_thesis_reaches_the_filing_outbox_and_receipts_clear_it(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    run("thesis", "request-counsel", "1")
    bundle = json.loads(run("filing", "pending")[1])
    pending, env = bundle["pending"], bundle["envelope"]
    assert [f["kind"] for f in pending] == ["frozen_thesis", "lifecycle"]
    assert env["count"] == 2 and env["format"] == "analysts-outbox/1" and env["instance_id"].startswith("an-")
    code, _, err = run("filing", "confirm", "1", "--registrar-ref", "rg1:an-other:1:0123456789ab")
    assert code == 1 and "instance" in err
    for f in pending:
        assert run("filing", "confirm", str(f["id"]), "--registrar-ref", f"rg1:{env['instance_id']}:{f['id']}:0123456789ab")[0] == 0
    after = json.loads(run("filing", "pending")[1])
    assert after["pending"] == [] and after["envelope"]["count"] == 0


def test_confirm_from_the_registrars_receipts_file(run, valid, tmp_path):
    run("thesis", "draft", stdin=json.dumps(valid))
    run("thesis", "request-counsel", "1")
    iid = json.loads(run("filing", "pending")[1])["envelope"]["instance_id"]
    good = tmp_path / "r.json"
    good.write_text(json.dumps({"source": iid, "receipts": [{"filing_id": i, "registrar_ref": f"rg1:{iid}:{i}:0123456789ab"} for i in (1, 2)]}))
    wrong = tmp_path / "w.json"
    wrong.write_text(json.dumps({"source": "an-x", "receipts": []}))
    assert run("filing", "confirm", "--receipts-file", str(wrong))[0] == 1
    code, out, _ = run("filing", "confirm", "--receipts-file", str(good))
    assert code == 0 and json.loads(out)["confirmed"] == [1, 2]
    assert json.loads(run("filing", "pending")[1])["pending"] == []


def test_stale_plans_are_listed_rechecked_and_expired_from_the_operator_group(run, valid, clock):
    from datetime import timedelta
    run("settings", "set", "proposal_ttl_hours", "24")
    run("thesis", "draft", stdin=json.dumps(valid))
    h = json.loads(run("thesis", "request-counsel", "1")[1])["content_hash"]
    run("counsel", "record", "1", "--version", "1", "--hash", h, stdin=verdict_json())
    clock.advance(timedelta(hours=30))
    assert [t["id"] for t in json.loads(run("operator", "stale")[1])["stale"]] == [1]
    assert json.loads(run("operator", "present", "1")[1])["recheck_required"] is True
    code, _, err = run("operator", "decide", "1", "--decision", "user_accepted")
    assert code == 1 and "recheck" in err
    assert run("operator", "recheck", "1", "--outcome", "still_valid", "--note", "levels hold")[0] == 0
    assert run("operator", "decide", "1", "--decision", "user_accepted")[0] == 0


def test_counsel_requires_changes_then_the_analyst_revises(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    h = json.loads(run("thesis", "request-counsel", "1")[1])["content_hash"]
    code, out, _ = run("counsel", "record", "1", "--version", "1", "--hash", h, stdin=verdict_json("require_changes", ["stop too tight"]))
    assert json.loads(out)["state"] == "disputed"
    valid["plan"]["stop"] = {"type": "price_below", "level": 175.0}
    code, out, _ = run("thesis", "revise", "1", stdin=json.dumps(valid))
    assert json.loads(out)["state"] == "revising"


def test_refused_transition_exits_1(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    code, out, err = run("operator", "present", "1")
    assert code == 1 and "approved" in err and out == ""


def test_show_wraps_evidence_quotes_as_untrusted(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    data = json.loads(run("thesis", "show", "1")[1])
    quote = data["content"]["evidence"][1]["quote"]
    assert quote == {"untrusted": True, "text": "NVDA cuts outlook"}
    assert data["content"]["rationale"] == {"llm_authored": True, "text": valid["rationale"]}


def test_list_and_state_filter(run, valid):
    run("thesis", "draft", stdin=json.dumps(valid))
    assert [t["id"] for t in json.loads(run("thesis", "list")[1])["theses"]] == [1]
    assert json.loads(run("thesis", "list", "--state", "approved_by_counsel")[1])["theses"] == []


def test_show_of_a_missing_thesis_is_an_error(run):
    code, _, err = run("thesis", "show", "99")
    assert code == 1 and "99" in err


def test_report_save_list_show(run):
    code, out, _ = run("report", "save", "--kind", "premarket", "--title", "Pre-market", stdin="Body text")
    rid = json.loads(out)["id"]
    assert code == 0
    assert json.loads(run("report", "show", str(rid))[1])["body"]["text"] == "Body text"
    assert json.loads(run("report", "list")[1])["reports"][0]["id"] == rid


def test_settings_show_lists_unset_values_and_set_rejects_garbage(run):
    shown = json.loads(run("settings", "show")[1])
    assert shown["max_counsel_rounds"] == 2 and shown["min_sample_n"] is None
    assert run("settings", "set", "min_sample_n", "abc")[0] == 1
    with pytest.raises(SystemExit):
        run("settings", "set", "nope", "1")


def test_the_analyst_command_groups_cannot_reach_operator_or_counsel_moves():
    parser = cli.build_parser()
    thesis_cmds = _choices(parser, "thesis")
    # `card` is the person's read-only plain-text view (no wake profile may run it: PROFILE_GROUPS)
    assert thesis_cmds == {"draft", "revise", "request-counsel", "withdraw", "shelve", "show", "list", "card"}
    assert _choices(parser, "counsel") == {"record"}
    assert _choices(parser, "operator") == {"brief", "plan", "ideas", "present", "decide", "recheck", "stale", "expire"}
    assert _choices(parser, "filing") == {"pending", "confirm"}


def _choices(parser, group):
    sub = next(a for a in parser._actions if a.dest == "cmd")
    inner = next(a for a in sub.choices[group]._actions if a.dest == "sub")
    return set(inner.choices)


def test_the_cli_module_imports_no_network_library():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(cli))
    top = {n.names[0].name.split(".")[0] for n in tree.body if isinstance(n, ast.Import)}
    top |= {(n.module or "").split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom)}
    assert not top & {"httpx", "socket", "urllib", "requests", "http", "mcp"}


def test_no_command_anywhere_mentions_orders_engines_or_gatekeepers():
    import inspect
    text = (inspect.getsource(cli)).lower()
    for word in ("gatekeeper", "engine proposal", "accepted_real", "propose"):
        assert word not in text, word


@pytest.mark.parametrize("kind", ["watchlist", "sweep"])
def test_report_kinds_for_scans_are_saved_and_listed(run, kind):
    code, out, _ = run("report", "save", "--kind", kind, "--title", "Sweep 2026-11-24", stdin="| DG | seasonal | 61 | score below floor | close above 50-day |")
    assert code == 0
    rows = json.loads(run("report", "list")[1])["reports"]
    assert rows[0]["kind"] == kind


def test_report_save_file_reads_inside_cwd_only(run, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "body.md").write_text("from file")
    code, out, _ = run("report", "save", "--kind", "premarket", "--title", "F", "--file", "body.md")
    assert code == 0
    assert json.loads(run("report", "show", str(json.loads(out)["id"]))[1])["body"]["text"] == "from file"
    outside = tmp_path.parent / "outside_body.md"
    outside.write_text("x")
    (tmp_path / "link.md").symlink_to(outside)
    for f in ("link.md", str(outside)):
        code, _, err = run("report", "save", "--kind", "k", "--title", "t", "--file", f)
        assert code == 1 and "current working directory" in err
    assert run("report", "save", "--kind", "k", "--title", "t", "--file", "missing.md")[0] == 1
