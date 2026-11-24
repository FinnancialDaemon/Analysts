"""`analysts thesis card` and `analysts idea card`: the person's card.

The card is plain Spanish text. It computes risk/reward only from price
levels, shows a position size only with the person's two sizing settings,
and never stores the size: the thesis content stays free of order keys.
"""
import io
import json
import os
import subprocess
import sys
from datetime import timedelta

import pytest

from analysts import card, thesis
from test_cli import Run, verdict_json

pytestmark = pytest.mark.unit

IDEA = "idea-20261110T140000Z-abc123"


@pytest.fixture
def run(tmp_path, clock):
    r = Run(tmp_path, clock)
    assert r("settings", "set", "max_counsel_rounds", "2")[0] == 0
    return r


def draft(run, content):
    code, out, err = run("thesis", "draft", stdin=json.dumps(content))
    assert code == 0, err
    return json.loads(out)


def show_card(run, *argv):
    code, out, err = run(*argv)
    assert code == 0, err
    return out


def absolute(valid, **kw):
    valid["success"]["metric"] = "return"
    valid.update(kw)
    return valid


def user_idea(valid, ref=IDEA):
    valid.update(origin="user", trigger={"kind": "idea", "ref": ref},
                 edge_assessment="weak", confidence="low",
                 interpretation="NVDA sube más que SOXX tras la caída",
                 assumptions=["ventana de 10 sesiones", "SOXX de referencia"])
    return valid


@pytest.mark.parametrize("rec, head", [
    ({"action": "enter", "reason": "niveles medidos"}, "ENTRAR"),
    ({"action": "avoid", "reason": "tasa base pobre"}, "NO ENTRAR"),
])
def test_enter_and_avoid_verdicts(run, valid, rec, head):
    t = draft(run, absolute(valid, recommendation=rec))
    out = show_card(run, "thesis", "card", str(t["id"]))
    assert f"VEREDICTO DEL ANALISTA: {head}\n" in out
    assert rec["reason"] in out


def test_wait_verdict_names_what_to_wait_for(run, valid):
    rec = {"action": "wait", "reason": "falta confirmación",
           "wait_for": "un cierre por encima de 190"}
    t = draft(run, absolute(valid, recommendation=rec))
    out = show_card(run, "thesis", "card", str(t["id"]))
    assert "VEREDICTO DEL ANALISTA: ESPERAR" in out
    assert "Esperar a: un cierre por encima de 190" in out


def test_no_recommendation_says_so(run, valid):
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    assert "VEREDICTO DEL ANALISTA: sin veredicto" in out
    assert "La tesis no trae dato de resultados." in out


def test_the_card_shows_the_plan_and_computes_risk_reward(run, valid):
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    for part in ("NVDA · acción · LARGO (compra)", "Estado: borrador",
                 "cierre diario por encima de 190.00",
                 "Stop: el precio toca o baja de 180.00 (intradía)",
                 "Objetivo: el precio toca o supera 205.00 (intradía)",
                 "cierre diario por debajo de 183.00",
                 "Tenencia máxima: 14 días", "ventana de 3 sesiones",
                 "Horizonte: 10 sesiones; referencia: SOXX",
                 "a sector-wide selloff may continue",
                 "Daily close below 180 before session 5",
                 "Sin veredicto de Counsel todavía"):
        assert part in out, part
    # R:R = |205 - 190| / |190 - 180| = 1.5
    assert "Riesgo/beneficio: 1.50 (beneficio 15.00 / riesgo 10.00" in out


def test_a_percent_stop_is_not_calculable(run, valid):
    valid = absolute(valid)
    valid["plan"]["stop"] = {"type": "pct_move_down", "pct": 5,
                             "from": "entry"}
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    assert "Stop: baja 5% desde la entrada" in out
    assert ("Riesgo/beneficio: no calculable (el stop o el objetivo no es "
            "un nivel de precio)") in out
    assert "títulos" not in out


def test_a_relative_thesis_without_stop_and_target(run, valid):
    del valid["plan"]["stop"], valid["plan"]["target"]
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    assert "Stop: no definido (tesis relativa, excess_return)" in out
    assert "Objetivo: no definido (tesis relativa, excess_return)" in out
    assert "no calculable (el plan no tiene stop y objetivo)" in out


def test_sizing_needs_capital_and_idea_risk_and_is_never_stored(run, valid):
    t = draft(run, absolute(valid))
    before = json.loads(run("thesis", "show", "1")[1])["content"]
    out = show_card(run, "thesis", "card", "1")
    assert card.HINT_CAPITAL + "\n" in out and card.HINT_RISK + "\n" in out
    assert "tamaño con tus parámetros" not in out
    assert run("settings", "capital", "Actinver", "25000", "USD")[0] == 0
    out = show_card(run, "thesis", "card", "1")
    assert "tamaño con tus parámetros" not in out       # capital alone: no risk
    assert "analysts thesis card 1 --risk-pct P" in out
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1")
    # floor(25000 * 1 / 100 / |190 - 180|) = 25
    assert "riesgo de esta idea 1%" in out
    assert "Actinver (capital 25000.00 USD): 25 títulos" in out
    after = json.loads(run("thesis", "show", "1")[1])
    assert after["content"] == before and after["version"] == 1
    assert after["content_hash"] == t["content_hash"]
    assert not [k for k in json.dumps(after["content"]).lower().split('"')
                if k in thesis.ORDER_KEYS]


def test_one_size_per_broker_and_fx_applies_only_to_non_usd_brokers(run, valid):
    draft(run, absolute(valid))
    assert run("settings", "capital", "Actinver", "25000", "MXN")[0] == 0
    assert run("settings", "capital", "IBKR", "11000", "USD")[0] == 0
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1.5")
    assert "Actinver (capital 25000.00 MXN): falta --fx (MXN por 1 USD)" in out
    assert "Actinver (capital 25000.00 MXN): " in out and "títulos" not in out.split("IBKR")[0].split("Actinver")[1]
    assert "IBKR (capital 11000.00 USD): 16 títulos" in out       # 165/10
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1.5",
                    "--fx", "20")
    assert "Actinver (capital 25000.00 MXN): 1 títulos" in out    # 375/200
    assert "IBKR (capital 11000.00 USD): 16 títulos" in out       # USD ignores --fx
    assert "falta --fx" not in out and "1 USD = 20" in out


def test_all_non_usd_brokers_without_fx_get_no_size(run, valid):
    draft(run, absolute(valid))
    run("settings", "capital", "A", "25000", "MXN")
    run("settings", "capital", "B", "9000", "EUR")
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1")
    assert "falta --fx (MXN por 1 USD)" in out and "falta --fx (EUR por 1 USD)" in out and "títulos" not in out


def test_sizing_uses_the_worst_edge_of_an_entry_zone(run, valid):
    valid = absolute(valid)
    valid["plan"]["entry"] = [{"type": "close_above", "level": 188.0}, {"type": "price_below", "level": 192.0}]
    draft(run, valid)
    run("settings", "capital", "B", "25000", "USD")
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1")
    # worst fill 192, risk 12: floor(250 / 12) = 20 shares, loss 240 <= 250; R:R keeps the midpoint 190
    assert "20 títulos" in out and "peor extremo" in out and "Riesgo/beneficio: 1.50" in out


def test_no_recommend_text_has_no_double_periods():
    c = {"recommendation": {"action": "wait", "reason": "mala base.", "wait_for": "un cierre firme."}, "plan": {}}
    text = card.no_recommend_text(c)
    assert ".." not in text and "Motivo: mala base." in text and "Solo si pasa: un cierre firme." in text


def test_capital_settings_validate_show_and_clear(run):
    assert run("settings", "capital", "X", "0", "MXN")[0] == 1
    assert run("settings", "capital", "X", "abc", "MXN")[0] == 1
    assert run("settings", "capital", "X", "10", "mxn")[0] == 1
    assert run("settings", "capital", "../x", "10", "MXN")[0] == 1
    assert run("settings", "capital", "Mi Broker", "10.5", "USD")[0] == 0
    shown = json.loads(run("settings", "show")[1])
    assert shown["capital"] == {"Mi Broker": {"amount": 10.5,
                                              "currency": "USD"}}
    assert json.loads(run("settings", "capital-clear", "Mi Broker")[1]) == {"changed": True}
    assert json.loads(run("settings", "show")[1])["capital"] == {}


def test_bad_risk_pct_or_fx_is_refused(run, valid):
    draft(run, absolute(valid))
    for flag, v in (("--risk-pct", "0"), ("--risk-pct", "101"),
                    ("--risk-pct", "nan"), ("--fx", "0"), ("--fx", "-2")):
        assert run("thesis", "card", "1", flag, v)[0] == 1


def test_fallback_risk_setting_and_legacy_capital_still_work(run, valid):
    draft(run, absolute(valid))
    run("settings", "set", "capital_for_sizing", "100000")
    run("settings", "set", "risk_per_trade_pct", "1")
    out = show_card(run, "thesis", "card", "1")
    # floor(100000 * 1 / 100 / 10) = 100
    assert "capital_for_sizing (capital 100000.00): 100 títulos" in out
    # a per-idea risk beats the fallback; broker capital beats the legacy one
    run("settings", "capital", "B1", "10000", "USD")
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "2")
    assert "B1 (capital 10000.00 USD): 20 títulos" in out
    assert "capital_for_sizing" not in out


def test_sizing_rounds_down_and_warns_when_nothing_fits(run, valid):
    draft(run, absolute(valid))
    run("settings", "capital", "B", "1000", "USD")
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "0.5")
    # floor(1000 * 0.5 / 100 / 10) = floor(0.5) = 0
    assert "0 títulos" in out
    assert "no cabe ni un título" in out


def test_no_sizing_line_when_risk_reward_is_not_calculable(run, valid):
    del valid["plan"]["stop"], valid["plan"]["target"]
    draft(run, valid)
    run("settings", "capital", "B", "100000", "MXN")
    out = show_card(run, "thesis", "card", "1", "--risk-pct", "1")
    assert "tamaño: no calculable" in out and "títulos" not in out


@pytest.mark.parametrize("value", ["0", "-1", "100.5", "abc", "nan"])
def test_the_risk_setting_is_a_number_above_0_up_to_100(run, value):
    assert run("settings", "set", "risk_per_trade_pct", value)[0] == 1


def test_the_sizing_settings_accept_decimals_and_have_no_default(run):
    shown = json.loads(run("settings", "show")[1])
    assert shown["capital_for_sizing"] is None
    assert shown["risk_per_trade_pct"] is None
    assert shown["capital"] == {}
    assert run("settings", "set", "risk_per_trade_pct", "0.75")[0] == 0
    assert run("settings", "set", "capital_for_sizing", "2500.5")[0] == 0
    assert run("settings", "set", "capital_for_sizing", "0")[0] == 1
    shown = json.loads(run("settings", "show")[1])
    assert shown["risk_per_trade_pct"] == 0.75
    assert shown["capital_for_sizing"] == 2500.5


def test_earnings_inside_the_window_get_a_warning(run, valid):
    e = {"next_report_date": "2026-11-19", "inside_window": True,
         "source": "datafeeder"}
    out = show_card(run, "thesis", "card",
                    str(draft(run, absolute(valid, earnings=e))["id"]))
    assert "Próximo reporte: 2026-11-19 (fuente: datafeeder)" in out
    assert "¿Cae dentro de la ventana del plan?: sí" in out
    assert "AVISO: el reporte de resultados cae dentro" in out


def test_earnings_outside_or_unknown_have_no_warning(run, valid):
    e = {"next_report_date": None, "inside_window": None,
         "source": "unknown"}
    out = show_card(run, "thesis", "card",
                    str(draft(run, absolute(valid, earnings=e))["id"]))
    assert "Próximo reporte: desconocido (fuente: unknown)" in out
    assert "no se sabe" in out and "AVISO" not in out


def test_counsel_concerns_of_the_latest_round_are_shown(run, valid):
    t = draft(run, valid)
    h = json.loads(run("thesis", "request-counsel", "1")[1])["content_hash"]
    v = verdict_json("require_changes", ["plan.stop: nivel redondo"])
    assert run("counsel", "record", "1", "--version", "1", "--hash", h,
               stdin=v)[0] == 0
    out = show_card(run, "thesis", "card", str(t["id"]))
    assert "Counsel pide cambios" in out and "plan.stop: nivel redondo" in out
    assert "Ciclo de vida: objetada por Counsel" in out
    valid["plan"]["stop"]["level"] = 181.37
    assert run("thesis", "revise", "1", stdin=json.dumps(valid))[0] == 0
    h2 = json.loads(run("thesis", "request-counsel", "1")[1])["content_hash"]
    assert run("counsel", "record", "1", "--version", "2", "--hash", h2,
               stdin=verdict_json("approve", ["entrada tardía"]))[0] == 0
    out = show_card(run, "thesis", "card", "1")
    assert ("versión 2, Counsel revisó: tesis bien formada (no es una "
            "recomendación de operar)") in " ".join(out.split())
    assert "entrada tardía" in out
    assert "Rondas anteriores: v1 pide cambios" in out
    assert "nivel redondo" not in out
    old = show_card(run, "thesis", "card", "1", "--version", "1")
    assert "versión 1 de 2" in old and "180.00" in old
    assert "se evalúa sobre la última versión" in old


def test_the_plan_staleness_uses_the_persons_ttl(run, valid, clock):
    draft(run, valid)
    assert "Vigencia: sin límite" in show_card(run, "thesis", "card", "1")
    run("settings", "set", "proposal_ttl_hours", "24")
    assert "Vigencia: vigente" in show_card(run, "thesis", "card", "1")
    clock.advance(timedelta(hours=30))
    assert "Vigencia: VENCIDO" in show_card(run, "thesis", "card", "1")


def test_sample_and_flags_are_shown(run, valid):
    valid["sample"] = {"n": 12, "description": "caídas con noticia, 2019+",
                       "universe": "current_constituents"}
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    assert "n = 12 · universo: current_constituents" in out
    assert "Tasa base: caídas con noticia, 2019+" in out
    assert "survivorship_risk: riesgo de supervivencia" in out
    assert "no_min_sample" in out


def test_idea_card_shows_the_latest_thesis_of_the_idea(run, valid):
    other = user_idea(json.loads(json.dumps(valid)),
                      ref="idea-20261110T140000Z-ffffff")
    draft(run, user_idea(json.loads(json.dumps(valid))))
    draft(run, other)
    rec = {"action": "avoid", "reason": "sin ventaja medible"}
    draft(run, user_idea(json.loads(json.dumps(valid)))
          | {"recommendation": rec})
    out = show_card(run, "idea", "card", IDEA)
    assert "tesis #3" in out and "NO ENTRAR" in out and "tu idea" in out
    assert "Supuestos:" in out and "SOXX de referencia" in out
    assert "Cómo se entendió la idea:" in out


def test_idea_card_by_hub_event_id_and_unknown_refs(run, valid):
    draft(run, user_idea(valid, ref="event:42"))
    assert "tesis #1" in show_card(run, "idea", "card", "42")
    code, _, err = run("idea", "card", "idea-20261110T140000Z-000000")
    assert code == 1 and "no thesis is linked" in err
    code, _, err = run("idea", "card", "nonsense")
    assert code == 1 and "not an idea ID" in err


def test_card_of_a_missing_thesis_is_an_error(run):
    code, out, err = run("thesis", "card", "9")
    assert code == 1 and "not found" in err and out == ""


def test_a_wake_profile_cannot_run_the_card(run, valid, monkeypatch):
    draft(run, valid)
    for profile in ("analyst", "counsel"):
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
        code, _, err = run("thesis", "card", "1")
        assert code == 1 and "may not run" in err


def test_write_text_is_utf8_even_on_an_ascii_terminal():
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="ascii")
    card.write_text(out, "Éxito: tamaño ¿sí?\n")
    assert raw.getvalue().decode("utf-8") == "Éxito: tamaño ¿sí?\n"


def test_the_real_command_prints_accents_as_utf8(run, valid, tmp_path):
    valid["rationale"] = "Caída del 4 %: reversión según la muestra; señal."
    draft(run, valid)
    env = dict(os.environ, PYTHONIOENCODING="ascii",
               PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, "-m", "analysts", "--home",
                        str(tmp_path / "home"), "--instance", "paper",
                        "thesis", "card", "1"], env=env, capture_output=True)
    assert r.returncode == 0, r.stderr
    text = r.stdout.decode("utf-8")
    assert "reversión según la muestra; señal" in text
    assert "INVALIDACIÓN" in text and "Éxito" in text


def test_every_line_of_the_card_fits_a_terminal(run, valid):
    valid["rationale"] = "palabra " * 200
    out = show_card(run, "thesis", "card", str(draft(run, valid)["id"]))
    assert max(len(line) for line in out.splitlines()) <= card.WIDTH


def test_the_sizing_hints_are_commands_that_parse():
    from analysts import cli
    lines = [x.strip() for x in (card.HINT_RISK + "\n" + card.HINT_CAPITAL).splitlines()]
    cmds = [x for x in lines if x.startswith("analysts ")]
    assert len(cmds) == 2
    p = cli.build_parser()
    a = p.parse_args([w if w != "ID" else "1" for w in cmds[0].split()[1:-1]] + ["1.5"])
    assert (a.cmd, a.sub, a.risk_pct) == ("thesis", "card", 1.5)
    a = p.parse_args(cmds[1].split()[1:-2] + ["5", "MXN"])
    assert (a.cmd, a.sub, a.broker) == ("settings", "capital", "BROKER")
    assert all(len(x) <= card.WIDTH for x in (card.HINT_RISK + "\n" + card.HINT_CAPITAL).splitlines())


def test_risk_reward_for_a_short_plan():
    c = {"direction": "short", "plan": {
        "entry": [{"type": "close_below", "level": 100}],
        "stop": {"type": "price_above", "level": 105},
        "target": {"type": "price_below", "level": 90}}}
    rr, why = card.risk_reward(c)
    assert why is None and rr["rr"] == pytest.approx(2.0)
    size, _ = card.position_size(rr, {"capital_for_sizing": 10000,
                                      "risk_per_trade_pct": 1})
    assert size["shares"] == 20 and size["max_loss"] == pytest.approx(100)
    # the same levels read as a long are not between stop and target
    assert card.risk_reward(dict(c, direction="long"))[0] is None


def test_risk_reward_uses_the_midpoint_of_a_two_level_entry_zone():
    c = {"direction": "long", "plan": {
        "entry": [{"type": "close_above", "level": 100}, {"type": "price_below", "level": 102}],
        "stop": {"type": "price_below", "level": 95},
        "target": {"type": "price_above", "level": 115}}}
    rr, why = card.risk_reward(c)
    assert why is None and rr["entry"] == 101 and rr["risk"] == 6 and rr["reward"] == 14 and rr["rr"] == pytest.approx(14 / 6)
    # a stop inside the zone is not a plan
    assert card.risk_reward(dict(c, plan=dict(c["plan"], stop={"type": "price_below", "level": 101})))[0] is None
    # three level conditions stay ambiguous
    three = dict(c, plan=dict(c["plan"], entry=c["plan"]["entry"] + [{"type": "close_above", "level": 99}]))
    assert card.risk_reward(three)[0] is None


def test_risk_reward_short_zone():
    c = {"direction": "short", "plan": {
        "entry": [{"type": "close_below", "level": 102}, {"type": "price_above", "level": 100}],
        "stop": {"type": "price_above", "level": 107},
        "target": {"type": "price_below", "level": 90}}}
    rr, why = card.risk_reward(c)
    assert why is None and rr["entry"] == 101 and rr["risk"] == 6 and rr["reward"] == 11


def test_card_and_calc_agree_on_the_definition():
    from analysts import calc
    c = {"direction": "long", "plan": {"entry": [{"type": "close_above", "level": 100}, {"type": "price_below", "level": 102}],
                                       "stop": {"type": "price_below", "level": 95}, "target": {"type": "price_above", "level": 115}}}
    assert card.risk_reward(c)[0]["rr"] == pytest.approx(calc.reward_risk(100, 102, 95, 115)["reward_risk"], abs=1e-6)


# ---- wording: Counsel's approval is not a recommendation to trade ------------------------------------------------------
def approve_it(run, valid, rec):
    t = draft(run, absolute(valid, recommendation=rec))
    h = json.loads(run("thesis", "request-counsel", str(t["id"]))[1])["content_hash"]
    assert run("counsel", "record", str(t["id"]), "--version", "1", "--hash", h, stdin=verdict_json("approve"))[0] == 0
    return t["id"]


def test_approval_wording_never_reads_as_a_recommendation(run, valid):
    tid = approve_it(run, valid, {"action": "avoid", "reason": "tasa base pobre"})
    out = show_card(run, "thesis", "card", str(tid))
    assert "aprobada por Counsel" not in out and "Counsel aprueba" not in out
    assert "Revisión de Counsel: tesis bien formada (no es una recomendación de operar)" in out
    assert "VEREDICTO DEL ANALISTA: NO ENTRAR" in out
    # the Analyst's own recommendation sits right beside Counsel's review
    assert "Recomendación del Analista, aparte: NO ENTRAR" in out


def test_card_without_money_never_shows_a_size_and_says_when_it_comes(run, valid):
    tid = approve_it(run, valid, {"action": "enter", "reason": "niveles"})
    assert run("settings", "capital", "IBKR", "25000", "USD")[0] == 0
    assert run("settings", "set", "risk_per_trade_pct", "1")[0] == 0
    assert "25 títulos" in show_card(run, "thesis", "card", str(tid))
    out = show_card(run, "thesis", "card", str(tid), "--no-money")
    assert "títulos" not in out and "25000" not in out and "capital" not in out.lower()
    assert "después de tu" in out and "Riesgo/beneficio: 1.50" in out


# ---- "No lo recomendamos": the Analyst's own no-entry call leads the card ----------------------------------------
def test_avoid_card_leads_with_we_do_not_recommend_and_the_numbers(run, valid):
    rec = {"action": "avoid", "reason": "tasa base pobre"}
    t = draft(run, absolute(valid, recommendation=rec, edge_assessment="no_edge"))
    out = show_card(run, "thesis", "card", str(t["id"]), "--no-money")
    first = out.split("\n", 7)[7]
    assert first.startswith("NO LO RECOMENDAMOS")
    head = first.split("VEREDICTO")[0]
    assert "Riesgo/beneficio 1.50" in head and "sin ventaja" in head and "tasa base" in head.lower()
    assert "tasa base pobre" in head
    assert "acept" not in head.lower()
    assert "explícit" in head                       # the person can still override, explicitly


def test_enter_card_has_no_we_do_not_recommend_line(run, valid):
    t = draft(run, absolute(valid, recommendation={"action": "enter", "reason": "niveles"}))
    assert "NO LO RECOMENDAMOS" not in show_card(run, "thesis", "card", str(t["id"]))


def test_wait_card_says_not_yet(run, valid):
    rec = {"action": "wait", "reason": "falta confirmación", "wait_for": "cierre sobre 190"}
    t = draft(run, absolute(valid, recommendation=rec))
    assert "TODAVÍA NO LO RECOMENDAMOS" in show_card(run, "thesis", "card", str(t["id"]))


def test_card_recomputes_the_earnings_window_and_warns_on_a_mismatch(run, valid):
    e = {"next_report_date": "2026-11-19", "inside_window": True, "source": "datafeeder"}
    t = draft(run, absolute(valid, earnings=e))
    # the stored claim is rewritten behind validation, as an old thesis could carry it
    v = json.loads(run("thesis", "show", str(t["id"]))[1])
    v["content"]["earnings"]["inside_window"] = False
    assert card._earnings_lines(v["content"])[2].endswith("sí")
    assert any("earnings_window_mismatch" in x for x in card._earnings_lines(v["content"]))


def test_a_date_with_source_unknown_counts_as_unknown_on_the_card():
    c = {"earnings": {"next_report_date": "2026-11-19", "inside_window": None, "source": "unknown"}}
    out = card._earnings_lines(c)
    assert "desconocido" in out[1] and "no se sabe" in out[2]
