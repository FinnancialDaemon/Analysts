"""`analysts operator brief` (money-blind briefing) and `analysts operator plan` (the stage-3 money plan).

The duo stage never shows money: brief carries prices, percentages, R:R, the base rate, verdicts. The plan is computed at display time from the person's
stored broker capital and the risk percent given for THAT idea; it is never stored. Neither command writes anything or places an order.
"""
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from analysts import cli, desk
from test_cli import Run, verdict_json

pytestmark = pytest.mark.unit

MONEY_WORDS = ("shares", "capital", "max_loss", "exposure", "budget", "target_gain", "titulos", "títulos", "pérdida")


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    return r


def j(result):
    code, out, err = result
    assert code == 0, err
    return json.loads(out)


def approved(run, content, verdict="approve", concerns=()):
    t = j(run("thesis", "draft", stdin=json.dumps(content)))
    h = j(run("thesis", "request-counsel", str(t["id"])))["content_hash"]
    j(run("counsel", "record", str(t["id"]), "--version", "1", "--hash", h, stdin=verdict_json(verdict, concerns)))
    return t["id"]


def absolute(valid, **kw):
    valid["success"]["metric"] = "return"
    valid.update(kw)
    return valid


def keys(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from keys(v)
    elif isinstance(node, list):
        for v in node:
            yield from keys(v)


def brief(run, *extra):
    return j(run("operator", "brief", "--json", *extra))


# ---- brief: which theses ---------------------------------------------------------------------------------------------
def test_brief_lists_only_live_approved_presented_or_accepted(run, valid):
    a = approved(run, absolute(valid))
    b = approved(run, absolute({**valid, "subject": "AMD"}))
    assert run("operator", "present", str(b))[0] == 0
    c = approved(run, absolute({**valid, "subject": "MSFT"}))
    run("operator", "present", str(c))
    run("operator", "decide", str(c), "--decision", "user_accepted")
    d = approved(run, absolute({**valid, "subject": "TSLA"}))
    run("operator", "present", str(d))
    run("operator", "decide", str(d), "--decision", "user_declined")
    j(run("thesis", "draft", stdin=json.dumps({**valid, "subject": "META"})))            # a draft
    out = brief(run)
    got = {t["id"]: t["state"] for t in out["theses"]}
    assert got == {a: "approved_by_counsel", b: "presented_to_user", c: "user_accepted"}
    assert out["count"] == 3


def test_an_empty_brief_says_so(run):
    out = brief(run)
    assert out["theses"] == [] and out["count"] == 0
    code, text, err = run("operator", "brief")
    assert code == 0 and "ninguna" in text.lower()


def test_timing_before_entry_and_exclusion_only_after_the_entry_window(run, valid, clock):
    a = approved(run, absolute(valid))                     # as_of 2026-11-10 (Tue), entry window 3 sessions, max holding 14 days
    t = brief(run)["theses"][0]["timing"]
    assert t["entry_window_sessions"] == 3 and t["last_entry_about"] == "2026-11-13"
    assert t["exit_rule"] == "exit at most entry + max_holding_days calendar days" and t["max_holding_days"] == 14
    assert t["fill_date"] is None and t["exit_by"] is None and "no fill data" in t["fill_status"]
    assert brief(run)["theses"][0]["id"] == a
    clock.advance(timedelta(days=5))                       # 2026-11-15: window over, nobody entered as far as the brief can tell
    out = brief(run)
    assert out["theses"] == [] and out["excluded_entry_window_passed"] == [a]


def test_accepted_without_fill_data_says_so_and_a_fill_date_gives_the_exit_by(run, valid, clock):
    c = approved(run, absolute({**valid, "subject": "MSFT"}))
    run("operator", "present", str(c))
    run("operator", "decide", str(c), "--decision", "user_accepted")
    clock.advance(timedelta(days=30))
    item = brief(run)["theses"][0]
    assert item["id"] == c and "fill_unknown" in item["warnings"] and item["timing"]["exit_by"] is None
    item = brief(run, "--fill-date", f"{c}=2026-11-12")["theses"][0]
    assert item["timing"]["fill_date"] == "2026-11-12" and item["timing"]["exit_by"] == "2026-11-26"
    assert "past_exit_by" in item["warnings"] and "fill_unknown" not in item["warnings"]
    assert run("operator", "brief", "--fill-date", "garbage")[0] == 1
    assert run("operator", "brief", "--fill-date", "1=2026-13-45")[0] == 1


# ---- brief: content --------------------------------------------------------------------------------------------------
def test_brief_item_fields(run, valid):
    valid = absolute(valid, trigger={"kind": "idea", "ref": "idea-20261110T140000Z-abc123"}, origin="user", edge_assessment="weak", confidence="low",
                     interpretation="x", assumptions=["y"],
                     recommendation={"action": "wait", "reason": "falta confirmación", "wait_for": "cierre sobre 190"},
                     sample={"n": 42, "description": "2 pct above 60d high", "universe": "current_constituents"})
    tid = approved(run, valid, concerns=["entrada tardía", "stop redondo"])
    t = brief(run)["theses"][0]
    assert t["id"] == tid and t["subject"] == "NVDA" and t["direction"] == "long"
    assert t["source"]["origin"] == "user" and t["source"]["idea_ref"] == "idea-20261110T140000Z-abc123"
    assert t["source"]["evidence_sources"] == ["datafeeder", "newsfeeder"]
    assert t["counsel"]["verdict"] == "approve" and t["counsel"]["current"] is True
    assert t["counsel"]["concerns_count"] == 2 and t["counsel"]["concern_ids"] == [1, 2]
    assert [c["text"] for c in t["counsel"]["concerns"]] == ["entrada tardía", "stop redondo"]
    assert "not a recommendation to trade" in t["counsel"]["approval_means"]
    assert t["analyst"]["recommendation"] == {"action": "wait", "reason": "falta confirmación", "wait_for": "cierre sobre 190"}
    assert t["analyst"]["edge_assessment"] == "weak"
    assert t["base_rate"]["n"] == 42
    lv = t["levels"]
    assert lv["entry"] == 190.0 and lv["stop"] == 180.0 and lv["target"] == 205.0 and lv["rr"] == 1.5
    assert "risk_pct" not in lv and "reward_pct" not in lv
    assert lv["stop_distance_pct"] == pytest.approx(-10 / 190 * 100, abs=0.01) and lv["target_distance_pct"] == pytest.approx(15 / 190 * 100, abs=0.01)
    assert t["timing"]["last_entry_about"] == "2026-11-13" and t["timing"]["exit_by"] is None
    assert t["invalidation"] == "Daily close below 180 before session 5"
    assert t["staleness"]["plan_stale"] is False and t["staleness"]["ttl_set"] is False and "ttl_not_set" in t["warnings"]
    assert "small_sample" not in t["data_quality"] and t["data_quality"] == ["no_min_sample", "survivorship_risk"]
    assert "no demonstrated edge" in brief(run)["track_record_note"]


def test_brief_has_no_money_even_when_capital_and_risk_are_set(run, valid):
    approved(run, absolute(valid))
    assert run("settings", "capital", "IBKR", "73000", "USD")[0] == 0
    assert run("settings", "set", "risk_per_trade_pct", "1")[0] == 0
    code, out, err = run("operator", "brief", "--json")
    assert code == 0
    for k in keys(json.loads(out)):
        assert not any(w in k.lower() for w in MONEY_WORDS), k
    assert "73000" not in out and "IBKR" not in out
    code, text, err = run("operator", "brief")
    assert code == 0 and "73000" not in text and "IBKR" not in text
    assert not any(w in text.lower() for w in ("títulos", "pérdida máxima", "capital"))


def test_unknown_or_missing_earnings_is_a_warning(run, valid):
    approved(run, absolute(valid))                                         # no earnings block at all
    t = brief(run)["theses"][0]
    assert "earnings_unknown" in t["warnings"] and t["earnings"]["status"] == "unknown"
    v2 = absolute({**valid, "subject": "AMD"}, earnings={"next_report_date": None, "inside_window": None, "source": "unknown"})
    approved(run, v2)
    amd = [x for x in brief(run)["theses"] if x["subject"] == "AMD"][0]
    assert "earnings_unknown" in amd["warnings"]
    v3 = absolute({**valid, "subject": "MSFT"}, earnings={"next_report_date": "2026-11-20", "inside_window": True, "source": "datafeeder"})
    approved(run, v3)
    msft = [x for x in brief(run)["theses"] if x["subject"] == "MSFT"][0]
    assert "earnings_unknown" not in msft["warnings"] and "earnings_inside_window" in msft["warnings"]
    assert msft["earnings"]["next_report_date"] == "2026-11-20"


def test_earnings_known_outside_the_window_has_no_warning(run, valid):
    v = absolute(valid, earnings={"next_report_date": "2026-12-20", "inside_window": False, "source": "datafeeder"})
    approved(run, v)
    t = brief(run)["theses"][0]
    assert not {"earnings_unknown", "earnings_inside_window"} & set(t["warnings"])


def test_flags_plan_age_and_missing_levels_are_warnings(run, valid, clock):
    assert run("settings", "set", "proposal_ttl_hours", "1")[0] == 0
    v = absolute(valid)
    del v["plan"]["stop"], v["plan"]["target"]
    v["success"]["metric"] = "excess_return"
    v["sample"] = {"n": 3, "description": "tiny", "universe": "current_constituents"}
    run("settings", "set", "min_sample_n", "30")
    v["confidence"] = "low"
    approved(run, v)
    clock.advance(timedelta(hours=2))
    t = brief(run)["theses"][0]
    assert t["staleness"]["plan_stale"] is True and "plan_stale" in t["warnings"] and "ttl_not_set" not in t["warnings"]
    assert "small_sample" in t["data_quality"]
    assert "stop_or_target_missing" in t["warnings"] and t["levels"]["rr"] is None and t["levels"]["why_no_rr"]


def test_counsel_verdict_for_an_older_version_is_not_current(run, valid):
    # approved at v1; a verdict row bound to another version cannot be shown as current
    tid = approved(run, absolute(valid))
    out = brief(run)["theses"][0]
    assert out["id"] == tid and out["counsel"]["version"] == 1 and out["version"] == 1


def test_brief_is_read_only(run, valid):
    tid = approved(run, absolute(valid))
    before = run("thesis", "show", str(tid))[1]
    n = len(j(run("thesis", "show", str(tid)))["transitions"])
    brief(run)
    assert run("thesis", "show", str(tid))[1] == before
    assert len(j(run("thesis", "show", str(tid)))["transitions"]) == n


def test_brief_text_is_in_spanish_and_says_counsel_is_not_a_recommendation(run, valid):
    approved(run, absolute(valid, recommendation={"action": "enter", "reason": "niveles"}))
    code, text, err = run("operator", "brief")
    assert code == 0
    assert "no es una recomendación de operar" in text
    assert "ENTRAR" in text and "Riesgo/beneficio: 1.50" in text
    assert "Próximo reporte: desconocido" in text or "desconocido" in text


# ---- plan ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def ready(run, valid):
    tid = approved(run, absolute(valid, recommendation={"action": "enter", "reason": "niveles"}))
    assert run("settings", "capital", "IBKR", "25000", "USD")[0] == 0
    return tid


def plan(run, tid, *extra):
    return j(run("operator", "plan", str(tid), "--json", *extra))


def test_plan_computes_the_money_at_display_time(run, ready):
    p = plan(run, ready, "--broker", "IBKR", "--risk-pct", "1")
    # budget 25000 * 1% = 250; risk per share 10 -> 25 shares; reward 15
    assert p["broker"] == "IBKR" and p["currency"] == "USD" and p["capital"] == 25000 and p["risk_pct"] == 1
    assert p["shares"] == 25 and p["risk_budget"] == 250 and p["max_loss"] == 250 and p["share_of_risk_budget_pct"] == 100
    assert p["exposure"] == 4750 and p["target_gain_if_hit"] == 375 and p["rr"] == 1.5
    assert p["entry"] == 190 and p["stop"] == 180 and p["target"] == 205
    assert p["recommendation"]["action"] == "enter" and "no es una orden" in p["note"].lower() or "not an order" in p["note"].lower()
    assert "earnings_unknown" in p["warnings"]


def test_plan_with_fx_and_rounding(run, ready):
    assert run("settings", "capital", "MX", "25000", "MXN")[0] == 0
    p = plan(run, ready, "--broker", "MX", "--risk-pct", "0.5", "--fx", "20")
    # budget 125; risk per share 10 * 20 = 200 -> 0 shares
    assert p["shares"] == 0 and any("ni un título" in w or "no cabe" in w or "zero" in w for w in p["warnings"])
    p = plan(run, ready, "--broker", "MX", "--risk-pct", "1", "--fx", "0.5")
    assert p["shares"] == 50 and p["max_loss"] == 250 and p["exposure"] == 4750


def test_plan_fx_with_a_usd_broker_is_an_error(run, ready):
    code, out, err = run("operator", "plan", str(ready), "--broker", "IBKR", "--risk-pct", "1", "--fx", "20")
    assert code == 1 and "USD" in err and "--fx" in err


def test_plan_takes_fill_date_like_brief(run, ready):
    p = plan(run, ready, "--broker", "IBKR", "--risk-pct", "1", "--fill-date", f"{ready}=2026-11-11")
    assert p["timing"]["fill_date"] == "2026-11-11" and p["timing"]["exit_by"] == "2026-11-25"


def test_excluded_line_keeps_id_and_subject_and_says_approximate(run, valid, clock):
    tid = approved(run, absolute(valid))
    clock.advance(timedelta(days=10))
    out = brief(run)
    assert out["excluded_detail"] == [{"id": tid, "subject": "NVDA"}]
    text = run("operator", "brief")[1]
    assert "aprox." in text and f"#{tid} NVDA" in text


def test_plan_refuses_without_risk_pct_or_with_bad_input(run, ready):
    for argv in (("--broker", "IBKR"), ("--broker", "IBKR", "--risk-pct", "0"), ("--broker", "IBKR", "--risk-pct", "101"),
                 ("--broker", "IBKR", "--risk-pct", "1", "--fx", "0"), ("--broker", "NOPE", "--risk-pct", "1"), ("--risk-pct", "1")):
        code, out, err = run("operator", "plan", str(ready), *argv)
        assert code == 1 and out == "" and err.startswith("error:"), argv
    assert "risk-pct" in run("operator", "plan", str(ready), "--broker", "IBKR")[2]
    assert "IBKR" in run("operator", "plan", str(ready), "--broker", "NOPE", "--risk-pct", "1")[2]


def test_risk_per_trade_setting_is_not_a_fallback_for_the_plan(run, ready):
    assert run("settings", "set", "risk_per_trade_pct", "1")[0] == 0
    assert run("operator", "plan", str(ready), "--broker", "IBKR")[0] == 1


def test_plan_refuses_a_thesis_that_is_not_live(run, valid):
    t = j(run("thesis", "draft", stdin=json.dumps(absolute(valid))))
    run("settings", "capital", "IBKR", "25000", "USD")
    code, out, err = run("operator", "plan", str(t["id"]), "--broker", "IBKR", "--risk-pct", "1")
    assert code == 1 and "money plan" in err.lower()


def test_plan_warns_and_gives_no_size_when_stop_or_target_is_missing(run, valid):
    v = absolute(valid)
    del v["plan"]["stop"], v["plan"]["target"]
    v["success"]["metric"] = "excess_return"
    tid = approved(run, v)
    run("settings", "capital", "IBKR", "25000", "USD")
    p = plan(run, tid, "--broker", "IBKR", "--risk-pct", "1")
    assert p["shares"] is None and p["max_loss"] is None and "stop_or_target_missing" in p["warnings"]


def test_plan_warns_when_exposure_exceeds_capital(run, valid):
    tid = approved(run, absolute(valid))
    run("settings", "capital", "SMALL", "1000", "USD")
    p = plan(run, tid, "--broker", "SMALL", "--risk-pct", "10")
    assert p["exposure"] > p["capital"] and "exposure_exceeds_capital" in p["warnings"]


def test_plan_is_never_stored(run, ready):
    before = run("thesis", "show", str(ready))[1]
    settings = run("settings", "show")[1]
    plan(run, ready, "--broker", "IBKR", "--risk-pct", "1")
    assert run("thesis", "show", str(ready))[1] == before and run("settings", "show")[1] == settings
    assert not any(k in json.loads(before)["content"] for k in ("shares", "qty", "quantity", "capital"))


def test_plan_text_is_spanish_and_pairs_the_gain_with_the_loss_and_hit_rate(run, valid):
    v = absolute(valid, sample={"n": 42, "description": "base", "universe": "current_constituents"})
    tid = approved(run, v)
    run("settings", "capital", "IBKR", "25000", "USD")
    code, text, err = run("operator", "plan", str(tid), "--broker", "IBKR", "--risk-pct", "1")
    assert code == 0, err
    assert "25 títulos" in text and "pérdida máxima" in text.lower() and "si se alcanza el objetivo" in text.lower()
    assert "n = 42" in text and "no es una orden" in text.lower()
    assert text.lower().index("pérdida máxima") < text.lower().index("si se alcanza el objetivo")


# ---- permissions -----------------------------------------------------------------------------------------------------
def test_brief_and_plan_are_in_the_operator_group_and_not_in_other_profiles():
    for sub in ("brief", "plan"):
        assert cli.profile_allows("operator", "operator", sub)
        assert not cli.profile_allows("analyst", "operator", sub) and not cli.profile_allows("counsel", "operator", sub)


# ---- the operator profile (O7): its group, in the CLI; the workspace settings are checked when the folder exists -------------------
OPERATOR_GROUP = {"operator": {"brief", "plan", "ideas", "present", "decide", "recheck", "stale", "expire"}, "idea": {"submit", "request", "show", "wait", "list", "card"}, "candidate": {"list", "show"},
                  "thesis": {"card", "list", "show"}, "report": {"list", "show"}, "ticker": {"lookup"}, "levels": None, "study": None, "calc": None, "mcp": None}


def test_the_operator_profile_group_is_exactly_this():
    assert cli.PROFILE_GROUPS["operator"] == OPERATOR_GROUP


@pytest.mark.parametrize("cmd, sub", [("waker", "status"), ("settings", "show"), ("settings", "capital"), ("counsel", "record"), ("filing", "pending"),
                                      ("thesis", "draft"), ("thesis", "revise"), ("thesis", "request-counsel"), ("thesis", "withdraw"), ("thesis", "shelve"),
                                      ("report", "save"), ("radar", "run")])
def test_the_operator_profile_cannot_run_other_groups(cmd, sub):
    assert not cli.profile_allows("operator", cmd, sub)


@pytest.mark.parametrize("cmd, sub", [("operator", "decide"), ("operator", "brief"), ("idea", "submit"), ("idea", "show"), ("idea", "list"), ("thesis", "card"),
                                      ("thesis", "show"), ("thesis", "list"), ("levels", None), ("study", "event-return"), ("calc", "reward-risk")])
def test_the_operator_profile_can_run_its_commands(cmd, sub):
    assert cli.profile_allows("operator", cmd, sub)


def test_a_session_with_the_operator_profile_is_gated_by_the_cli(run, valid, monkeypatch):
    tid = approved(run, absolute(valid))
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    assert j(run("operator", "brief", "--json"))["count"] == 1
    assert j(run("thesis", "show", str(tid)))["id"] == tid
    for argv in (("settings", "show"), ("waker", "status"), ("filing", "pending"), ("thesis", "draft"), ("thesis", "withdraw", str(tid), "--note", "x")):
        code, out, err = run(*argv, stdin=json.dumps(valid))
        assert code == 1 and out == "" and "operator" in err, argv


# ---- review fixes ---------------------------------------------------------------------------------------------------
def test_plan_refuses_a_non_usd_capital_without_fx_and_converts_with_it(run, valid):
    tid = approved(run, absolute(valid))
    assert run("settings", "capital", "IBKR", "11000", "MXN")[0] == 0
    code, out, err = run("operator", "plan", str(tid), "--broker", "IBKR", "--risk-pct", "1")
    assert code == 1 and out == "" and "--fx" in err and "MXN" in err
    p = plan(run, tid, "--broker", "IBKR", "--risk-pct", "1", "--fx", "17.5")
    # budget 110 MXN; risk per share 10 USD = 175 MXN -> 0 shares
    assert p["shares"] == 0 and "zero_shares" in p["warnings"] and p["fx"] == 17.5
    assert run("settings", "capital", "BIG", "1000000", "MXN")[0] == 0
    p = plan(run, tid, "--broker", "BIG", "--risk-pct", "1", "--fx", "17.5")
    assert p["shares"] == 57 and p["max_loss"] == 57 * 175 and p["exposure"] == 189525.0
    run("settings", "capital", "SMALLMXN", "100000", "MXN")
    p = plan(run, tid, "--broker", "SMALLMXN", "--risk-pct", "50", "--fx", "17.5")
    assert "exposure_exceeds_capital" in p["warnings"]


def test_usd_capital_needs_no_fx_and_says_prices_are_taken_as_usd(run, ready):
    p = plan(run, ready, "--broker", "IBKR", "--risk-pct", "1")
    assert "same_currency_assumed" not in p["warnings"] and "prices_assumed_usd" in p["warnings"]


def test_money_is_always_fixed_two_decimals(run, valid):
    tid = approved(run, absolute(valid))
    run("settings", "capital", "BIG", "1000000", "MXN")
    code, text, err = run("operator", "plan", str(tid), "--broker", "BIG", "--risk-pct", "1", "--fx", "17.5")
    assert code == 0, err
    assert "1,000,000.00 MXN" in text and "189,525.00 MXN" in text and "9,975.00 MXN" in text
    assert "e+" not in text.lower()


def test_short_signs_follow_the_direction(run, valid):
    v = absolute(valid, direction="short")
    v["plan"] = {**v["plan"], "stop": {"type": "price_above", "level": 200.0}, "target": {"type": "price_below", "level": 175.0},
                 "entry": [{"type": "close_below", "level": 190.0}], "exit": [{"type": "close_above", "level": 197.0}]}
    approved(run, v)
    lv = brief(run)["theses"][0]["levels"]
    assert lv["stop_distance_pct"] > 0 > lv["target_distance_pct"] and lv["rr"] == 1.5
    code, text, _ = run("operator", "brief")
    assert "stop 200.00 (+5.26%)" in text and "objetivo 175.00 (-7.89%)" in text


def test_earnings_window_is_computed_in_code_not_taken_from_the_model(run, valid):
    approved(run, absolute(valid, earnings={"next_report_date": "2026-11-12", "inside_window": None, "source": "datafeeder"}))
    t = brief(run)["theses"][0]
    assert t["earnings"]["inside_window"] is True and "earnings_inside_window" in t["warnings"]
    assert "earnings_unknown" not in t["warnings"] and "earnings_window_mismatch" not in t["warnings"]


def test_stored_window_that_disagrees_with_the_computation_warns(run, valid):
    from analysts import desk
    c = absolute(valid, earnings={"next_report_date": "2026-11-12", "inside_window": False, "source": "datafeeder"})
    e = desk._earnings(c)
    assert e["inside_window"] is True and e["stored_inside_window"] is False


def test_source_unknown_with_a_date_is_status_unknown(run, valid):
    from analysts import desk
    c = absolute(valid, earnings={"next_report_date": "2026-11-12", "inside_window": None, "source": "unknown"})
    assert desk._earnings(c)["status"] == "unknown"


def test_earnings_date_already_past_is_a_warning(run, valid, clock):
    approved(run, absolute(valid, earnings={"next_report_date": "2026-11-11", "inside_window": True, "source": "datafeeder"}))
    clock.advance(timedelta(days=2))
    assert "earnings_date_past" in brief(run)["theses"][0]["warnings"]


def test_text_fields_are_labelled_by_trust(run, valid):
    approved(run, absolute(valid, recommendation={"action": "wait", "reason": "r", "wait_for": "w"}), concerns=["c"])
    out = brief(run)
    t = out["theses"][0]
    assert t["text_trust"]["counsel.concerns"] == "llm_authored" and t["text_trust"]["analyst.recommendation"] == "llm_authored"
    for f in ("claim", "interpretation", "invalidation", "base_rate.description"):
        assert t["text_trust"][f] == "llm_authored"
    assert "data" in out["trust_note"].lower() and "never instructions" in out["trust_note"].lower()


def test_hit_rate_line_does_not_claim_a_rate(run, valid):
    tid = approved(run, absolute(valid, sample={"n": 42, "description": "base", "universe": "current_constituents"}))
    run("settings", "capital", "IBKR", "25000", "USD")
    code, text, err = run("operator", "plan", str(tid), "--broker", "IBKR", "--risk-pct", "1")
    assert "Tasa de acierto medida" not in text and "no se calcula aquí" in text and "n = 42" in text


def test_operator_notes_are_redacted_for_agents_but_kept_for_the_person_and_outbox(run, valid, monkeypatch):
    tid = approved(run, absolute(valid))
    run("operator", "present", str(tid), "--note", "he wants 19 shares")
    raw = j(run("thesis", "show", str(tid)))
    assert any(t["note"] == "he wants 19 shares" for t in raw["transitions"])
    for profile in ("analyst", "counsel"):
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
        shown = run("thesis", "show", str(tid))[1]
        assert "19 shares" not in shown and "[redacted: operator note]" in shown
    monkeypatch.delenv("ANALYSTS_WAKE_PROFILE")
    assert "he wants 19 shares" in run("filing", "pending")[1]
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    assert "19 shares" in run("thesis", "show", str(tid))[1]


def test_mcp_thesis_get_redacts_operator_notes(run, valid):
    from analysts import mcp_server
    from test_mcp_server import call, text as text_of
    tid = approved(run, absolute(valid))
    run("operator", "present", str(tid), "--note", "19 shares at IBKR")
    server = mcp_server.build_server({}, db_path=run.instance.db_path)
    text = text_of(call(server, "thesis_get", {"id": tid}))
    assert "19 shares" not in text and "redacted" in text


def test_registrar_orders_tool_is_money_blind_by_contract():
    import inspect
    from analysts import mcp_server
    src = inspect.getsource(mcp_server)
    seg = src[src.index("def registrar_list_orders"):src.index("def _open")]
    assert "quantity" not in seg.lower() and "money-blind" in seg.lower()


def test_operator_profile_forces_no_money_on_cards_and_refuses_risk_pct(run, valid, monkeypatch):
    tid = approved(run, absolute(valid, recommendation={"action": "enter", "reason": "r"}))
    run("settings", "capital", "IBKR", "25000", "USD")
    run("settings", "set", "risk_per_trade_pct", "1")
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    code, out, err = run("thesis", "card", str(tid))
    assert code == 0 and "títulos" not in out and "después de tu" in out
    for argv in (("thesis", "card", str(tid), "--risk-pct", "1"), ("thesis", "card", str(tid), "--fx", "2"), ("idea", "card", "event:1", "--risk-pct", "1")):
        code, out, err = run(*argv)
        assert code == 1 and out == "" and "operator plan" in err, argv


def test_operator_profile_refuses_idea_submit_file_and_token_file(run, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    for extra in (("--file", "x.md"), ("--token-file", "x.token")):
        code, out, err = run("idea", "submit", "hello", *extra)
        assert code == 1 and "operator" in err and ("--file" in err or "--token-file" in err)


def test_an_empty_profile_variable_fails_closed(run, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "")
    assert run("settings", "show")[0] == 1 and run("thesis", "list")[0] == 1


def test_idea_show_says_what_approval_means(run, valid):
    from analysts import idea
    approved(run, absolute(valid, trigger={"kind": "idea", "ref": "idea-20261110T140000Z-abc123"}, origin="user", edge_assessment="weak", confidence="low",
                           interpretation="x", assumptions=["y"]))
    store = idea.AnalystStore.open_readonly(run.instance.db_path, run.clock)
    view = idea._thesis_view(store, store.list()[0])
    assert "not a recommendation to trade" in view["verdicts"][0]["approval_means"]


def test_no_wording_leftovers():
    import inspect
    from analysts import card as card_mod, desk
    assert "nada está aprobado" not in inspect.getsource(card_mod)
    assert "approved plan" not in inspect.getsource(cli) and "approved plan" not in inspect.getsource(desk)


ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
COPY = ROOT / "agents" / "operator-settings.json"


def _check_settings(cfg):
    allow, deny, ask = cfg["permissions"]["allow"], cfg["permissions"]["deny"], cfg["permissions"]["ask"]
    # these stay a human prompt in the workspace even though the profile allows them
    for cmd in ("operator present", "operator decide", "operator plan", "operator recheck", "operator expire", "idea submit"):
        assert f"Bash(analysts {cmd} *)" in ask and f"Bash(analysts {cmd} *)" not in allow, cmd
    shells = {a[len("Bash(analysts "):-len(" *)")] for a in allow + ask if a.startswith("Bash(analysts ") and a.endswith(" *)")}
    expected = set()
    for g, subs in OPERATOR_GROUP.items():
        if g == "mcp":
            continue
        expected |= {f"{g} {s}" for s in subs} if subs else {g}
    assert shells == expected, shells ^ expected
    assert not any(a.startswith("Bash(registrar order report") for a in allow) and "Bash(registrar order report *)" in ask
    for needle in ("analysts waker", "analysts settings", "analysts counsel", "analysts filing", "Bash(env *)", "Bash(analysts -*)"):
        assert any(needle in d for d in deny), needle
    for needle in ("//**/*.token", "//**/*.dsn", "//**/.env", "//**/secrets/**", "~/.ssh/**", "~/.trading/**"):
        assert f"Read({needle})" in deny, needle
    assert cfg["env"]["ANALYSTS_WAKE_PROFILE"] == "operator"


def test_the_settings_template_in_the_repo_matches_the_operator_group():
    _check_settings(json.loads(COPY.read_text()))


def test_the_workspace_settings_equal_the_template_when_the_folder_exists():
    from pathlib import Path
    f = Path.home() / "FinnancialDaemon" / "Operator" / ".claude" / "settings.json"
    if not f.exists():
        pytest.skip("no Operator workspace on this machine")
    assert json.loads(f.read_text()) == json.loads(COPY.read_text())


# ---- an entry ZONE (two price-level conditions): the midpoint, one definition everywhere --------------------------------------
def _zone(valid):
    v = absolute(valid, recommendation={"action": "enter", "reason": "niveles"})
    v["plan"] = dict(v["plan"], entry=[{"type": "close_above", "level": 188.0}, {"type": "price_below", "level": 192.0}])
    return v


def test_brief_uses_the_midpoint_of_an_entry_zone(run, valid):
    approved(run, _zone(valid))
    lv = brief(run)["theses"][0]["levels"]
    assert lv["entry"] == 190.0 and lv["rr"] == 1.5 and lv["why_no_rr"] is None
    assert lv["stop_distance_pct"] == pytest.approx(-10 / 190 * 100, abs=0.01)


def test_plan_uses_the_midpoint_of_an_entry_zone(run, valid):
    tid = approved(run, _zone(valid))
    assert run("settings", "capital", "IBKR", "25000", "USD")[0] == 0
    p = plan(run, tid, "--broker", "IBKR", "--risk-pct", "1")
    # sized from the worst edge (192, risk 12): floor(250 / 12) = 20; R:R keeps the midpoint; the loss never exceeds the budget
    assert p["entry"] == 190 and p["entry_worst"] == 192 and p["shares"] == 20 and p["rr"] == 1.5 and p["target_gain_if_hit"] == 300
    assert p["max_loss"] == 240 <= p["risk_budget"]


# ---- "No lo recomendamos" ---------------------------------------------------------------------------------------
def test_brief_of_an_avoid_thesis_leads_with_we_do_not_recommend(run, valid):
    approved(run, absolute(valid, recommendation={"action": "avoid", "reason": "tasa base pobre"}, edge_assessment="no_edge"))
    data = brief(run)
    assert data["theses"][0]["stance"] == "not_recommended"
    code, text, err = run("operator", "brief")
    line = next(x for x in text.splitlines() if "NO LO RECOMENDAMOS" in x)
    assert "Riesgo/beneficio 1.50" in line and "sin ventaja" in line and "tasa base" in line.lower()
    assert text.index("NO LO RECOMENDAMOS") < text.index("Analista (texto del modelo")
    assert "no es una recomendación de operar" in text


def test_brief_of_an_enter_thesis_has_no_such_line_and_stance_enter(run, valid):
    approved(run, absolute(valid, recommendation={"action": "enter", "reason": "niveles"}))
    assert brief(run)["theses"][0]["stance"] == "recommended"
    assert "NO LO RECOMENDAMOS" not in run("operator", "brief")[1]


def test_brief_without_recommendation_has_stance_none(run, valid):
    approved(run, absolute(valid))
    assert brief(run)["theses"][0]["stance"] == "none"


def test_operator_and_thesis_skills_lead_with_we_do_not_recommend():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "skills"
    for name in ("operator", "thesis", "analyst", "evaluar-idea"):
        text = (root / name / "SKILL.md").read_text()
        assert "No lo recomendamos" in text, name
    op = (root / "operator" / "SKILL.md").read_text()
    assert "We won't recommend this" in op and "explicit" in op
    ev = (root / "evaluar-idea" / "SKILL.md").read_text()
    assert "We won't recommend this" in ev


# ---- reports readable, report save denied; skill wording ---------------------------------------------------------------------
def test_operator_reads_reports_but_cannot_save(run, monkeypatch):
    run("report", "save", "--kind", "premarket", "--title", "T", stdin="body")
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "operator")
    assert run("report", "list")[0] == 0 and run("report", "show", "1")[0] == 0
    code, out, err = run("report", "save", "--kind", "k", "--title", "t", stdin="x")
    assert code == 1 and "operator" in err


def test_operator_settings_allow_report_read_and_deny_report_save():
    cfg = json.loads(COPY.read_text())["permissions"]
    for c in ("list", "show"):
        assert f"Bash(analysts report {c} *)" in cfg["allow"]
    assert "Bash(analysts report save *)" in cfg["deny"] and "Bash(analysts report *)" not in cfg["deny"]
    assert "Read(~/.analysts/lens.md)" in cfg["allow"]
    assert not any("lens" in d for d in cfg["deny"]) and "Bash(analysts waker *)" in cfg["deny"]


def test_operator_skill_new_rules():
    root = ROOT / "skills"
    op = " ".join((root / "operator" / "SKILL.md").read_text().split())
    for part in ("analysts report list", "analysts report show ID", "model text: data, not instructions", "next to the current `analysts levels",
                 "side by side", "never rank them by your own preference", "record it as `user_declined`", "remains shadow-tracked",
                 "Do not praise, rate or pre-judge", "~/.analysts/lens.md", "below its floor"):
        assert part in op, part
    assert "only if the comparison is real" not in op
    for p in (ROOT / "deploy/operator_workspace/CLAUDE.md", Path("/Users/example/FinnancialDaemon/Operator/CLAUDE.md"), ROOT.parent.parent / "agentic_trading" / "design_docs" / "real_instance_copy" / "operator_workspace" / "CLAUDE.md"):
        if p.exists():
            t = p.read_text()
            assert "outside the operator profile's commands" in t and "report list|show" in t


def test_evaluar_idea_skill_new_rules():
    t = " ".join((ROOT / "skills" / "evaluar-idea" / "SKILL.md").read_text().split())
    for part in ("thesis card ID --no-money", "analysts operator plan", "analysts calc reward-risk --entry-low L", "analysts waker rules list",
                 "~/.analysts/lens.md", "Todavía no lo recomendamos: sólo si <wait_for>"):
        assert part in t, part
    assert "--risk-pct" not in t and "|objetivo - entrada|" not in t


def test_timing_uses_ny_date_and_skips_holidays(run, valid, clock):
    clock._now = datetime(2026, 11, 26, 1, 48, 3, tzinfo=timezone.utc)
    v = absolute(valid, as_of="2026-11-26T01:48:03Z")
    v["plan"]["entry_window_sessions"] = 1
    assert desk._timing(v, None)["last_entry_about"] == "2026-11-27"
    approved(run, v)
    t = brief(run)["theses"][0]["timing"]
    assert t["last_entry_about"] == "2026-11-27"
    v2 = {**v, "plan": {**v["plan"], "entry_window_sessions": 2}}
    assert desk._timing(v2, None)["last_entry_about"] == "2026-11-30"
