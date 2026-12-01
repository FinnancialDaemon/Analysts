"""The plan card: one thesis version as plain Spanish text for the person.

`analysts thesis card ID [--version V]` and `analysts idea card REF` print
it. It is for the person, not for agents: it opens analysts.db read-only,
reshapes what the thesis already says and computes only what code can
compute from the plan's own numbers. Risk/reward is shown when the entry,
the stop and the target are price levels; otherwise it says "no
calculable" (no number is ever invented).

The position size is the person's arithmetic, not the Analyst's: it is
shown, for each broker the person configured (`settings capital`), only
when the person gives the risk percent of THIS idea (`--risk-pct`, or the
optional fallback setting `risk_per_trade_pct`; no default) and
risk/reward is computable. The legacy `capital_for_sizing` is used only
when no broker capital exists. It is
computed at display time and never stored: a thesis carries no order
field (thesis.ORDER_KEYS). Nothing here places or records an order.
"""
import math
import re
import textwrap

from analysts import calc, idea, thesis, waker
from analysts.errors import AnalystsError, StoreError, ThesisError
from analysts.store import AnalystStore

WIDTH = 78
SIZING_SETTINGS = ("capital_for_sizing", "risk_per_trade_pct")
# never wrapped: each command stays on its own line, copyable as is
HINT_RISK = ("  tamaño: falta el riesgo de esta idea; dalo con:\n"
             "    analysts thesis card ID --risk-pct P")
NO_MONEY_LINE = ("  tamaño: se calcula después de tu 'go' sobre esta tesis, "
                 "en un paso aparte")
HINT_CAPITAL = ("  tamaño: falta el capital por bróker; fíjalo con:\n"
                "    analysts settings capital BROKER N MONEDA")
# Counsel's approval means "well formed and honestly assessed", never "trade this"; the Analyst's own recommendation is shown beside it.
APPROVAL_WORDING = "Revisión de Counsel: tesis bien formada (no es una recomendación de operar)"
STATES = {
    "draft": "borrador",
    "submitted_to_counsel": "en revisión de Counsel",
    "disputed": "objetada por Counsel",
    "revising": "en corrección por el Analista",
    "shelved": "archivada sin acuerdo",
    "withdrawn": "retirada",
    "approved_by_counsel": APPROVAL_WORDING,
    "presented_to_user": "presentada a ti",
    "user_accepted": "aceptada por ti",
    "user_declined": "rechazada por ti",
    "expired": "vencida",
}
VERDICTS = {"approve": "revisó: tesis bien formada (no es una recomendación de operar)", "require_changes": "pide cambios",
            "reject": "rechaza"}
EDGE = {"supported": "con respaldo", "weak": "débil",
        "no_edge": "sin ventaja"}
CONFIDENCE = {"low": "baja", "medium": "media", "high": "alta"}
DIRECTIONS = {"long": "LARGO (compra)", "short": "CORTO (venta en corto)"}
INSTRUMENTS = {"stock": "acción", "etf": "ETF"}
ORIGINS = {"analyst": "idea del Analista", "user": "tu idea",
           "earnings_filter": "pick del filtro pre-reporte"}
FLAGS = {
    "delayed": "datos con retraso",
    "unofficial": "datos no oficiales",
    "time_estimated": "la hora de alguna evidencia es estimada",
    "revised_possible": "precios que podrían revisarse",
    "small_sample": "muestra por debajo de tu min_sample_n",
    "stale": "datos viejos",
    "survivorship_risk": "riesgo de supervivencia (universo actual)",
    "llm_memory": "usa memoria del modelo (no es evidencia)",
    "no_min_sample": "no fijaste min_sample_n: no se aplicó mínimo",
}
EVENT_REF_RE = re.compile(r"^(?:event:)?([0-9]+)\Z")


def _clean(text):
    return thesis.CONTROL_RE.sub(" ", str(text))


def _n(x):
    return f"{x:.2f}"


def _pct(x):
    return f"{x:g}%"


def _wrap(text, indent="  ", hang="    "):
    return textwrap.fill(_clean(text), WIDTH, initial_indent=indent,
                         subsequent_indent=hang)


def _item(text, indent="    "):
    return textwrap.fill(_clean(text), WIDTH, initial_indent=indent + "- ",
                         subsequent_indent=indent + "  ")


def condition_text(c):
    """One plan condition in words."""
    if not isinstance(c, dict):
        return "(condición ilegible)"
    kind = c.get("type")
    if kind in thesis.LEVEL_TYPES:
        lvl = _n(c["level"])
        return {
            "price_above": f"el precio toca o supera {lvl} (intradía)",
            "price_below": f"el precio toca o baja de {lvl} (intradía)",
            "close_above": f"cierre diario por encima de {lvl}",
            "close_below": f"cierre diario por debajo de {lvl}",
        }[kind]
    if kind in thesis.PCT_TYPES:
        since = ("desde la entrada" if c.get("from") == "entry"
                 else "desde el último cierre conocido")
        verb = "sube" if kind == "pct_move_up" else "baja"
        return f"{verb} {_pct(c['pct'])} {since}"
    return "(condición ilegible)"


def _level(c):
    if (isinstance(c, dict) and c.get("type") in thesis.LEVEL_TYPES
            and thesis._number(c.get("level")) and c["level"] > 0):
        return c["level"]
    return None


def risk_reward(content):
    """(numbers, None) or (None, why not). Only from price levels, with the ONE definition of `calc.reward_risk_raw`: the entry is a single level
    or a zone of two level conditions (the midpoint is the reference entry); risk and reward are per share from that midpoint."""
    plan = content.get("plan") or {}
    stop, target = _level(plan.get("stop")), _level(plan.get("target"))
    if "stop" not in plan or "target" not in plan:
        return None, "el plan no tiene stop y objetivo"
    if stop is None or target is None:
        return None, "el stop o el objetivo no es un nivel de precio"
    levels = [_level(c) for c in plan.get("entry") or []]
    levels = [x for x in levels if x is not None]
    if not levels:
        return None, "la entrada no es un nivel de precio"
    if len(levels) > 2:
        return None, "hay varias condiciones de entrada con nivel"
    try:
        r = calc.reward_risk_raw(min(levels), max(levels), stop, target, "short" if content.get("direction") == "short" else "long")
    except AnalystsError:
        return None, "la entrada no está entre el stop y el objetivo"
    short = content.get("direction") == "short"
    worst = min(levels) if short else max(levels)     # the fill that costs most: a long fills at the top of the zone, a short at the bottom
    return {"entry": r["midpoint"], "entry_low": min(levels), "entry_high": max(levels), "entry_worst": worst, "stop": stop, "target": target,
            "risk": r["risk"], "risk_worst": abs(worst - stop), "reward": r["reward"], "rr": r["reward_risk"]}, None


def position_size(rr, settings, capital=None, fx=1):
    """(numbers, None) or (None, the line to print instead).

    `capital` overrides the legacy capital_for_sizing; `fx` converts the
    plan's price currency into the capital's (1 = same currency)."""
    cap = capital if capital is not None else settings.get("capital_for_sizing")
    pct = settings.get("risk_pct")
    if pct is None:
        pct = settings.get("risk_per_trade_pct")
    ok = all(thesis._number(v) and v > 0 for v in (cap, pct, fx))
    if not ok or pct > 100:
        return None, HINT_RISK
    if rr is None:
        return None, ("tamaño: no calculable (hace falta entrada, stop y "
                      "objetivo en niveles de precio)")
    budget = cap * pct / 100
    # size from the WORST edge of the entry zone (one level: the same as the midpoint), so a fill at the bad edge still respects the limit;
    # the displayed R:R keeps the midpoint (the one definition in calc.reward_risk_raw)
    risk = rr.get("risk_worst", rr["risk"]) * fx
    shares = math.floor(budget / risk + 1e-9)
    return {"shares": shares, "budget": budget, "capital": cap, "pct": pct,
            "max_loss": shares * risk,
            "exposure": shares * rr.get("entry_worst", rr["entry"]) * fx}, None


def _capitals(settings):
    """[(label, amount, currency or None)] for the sizes to show."""
    caps = settings.get("capitals") or {}
    if caps:
        return [(b, v["amount"], v["currency"]) for b, v in sorted(caps.items())]
    legacy = settings.get("capital_for_sizing")
    return [("capital_for_sizing", legacy, None)] if legacy else []


def recommendation_head(rec):
    """The Analyst's recommendation as one Spanish word group."""
    action = rec.get("action") if isinstance(rec, dict) else None
    return {"enter": "ENTRAR", "wait": "ESPERAR",
            "avoid": "NO ENTRAR"}.get(action, "sin veredicto")


def stance(rec):
    """The Analyst's own call as a code: recommended | wait | not_recommended | none."""
    action = rec.get("action") if isinstance(rec, dict) else None
    return {"enter": "recommended", "wait": "wait", "avoid": "not_recommended"}.get(action, "none")


def _nodot(text):
    """Model text without its trailing periods and spaces, so the sentence we add after it does not print '..'."""
    return str(text).strip().rstrip(".").rstrip()


def no_recommend_text(c):
    """The plain 'we do not recommend this' sentence, in numbers, or None when the Analyst's call is enter or absent.

    Nothing here is new judgment: it restates the Analyst's own `avoid` or `wait` with the R:R, the edge and the base rate already in the thesis.
    The person can still decide otherwise, explicitly."""
    kind = stance(c.get("recommendation"))
    if kind not in ("not_recommended", "wait"):
        return None
    rec = c["recommendation"]
    rr, _ = risk_reward(c)
    s = c.get("sample")
    parts = [f"Riesgo/beneficio {rr['rr']:.2f}" if rr else "riesgo/beneficio no calculable",
             f"ventaja: {EDGE.get(c.get('edge_assessment'), 'no evaluada')}",
             f"tasa base: n = {s.get('n')}, {_nodot(s.get('description'))}" if isinstance(s, dict) else "tasa base: ninguna citada"]
    if kind == "wait":
        head = "TODAVÍA NO LO RECOMENDAMOS: el Analista dice ESPERAR"
        tail = f" Solo si pasa: {_nodot(rec.get('wait_for'))}." if rec.get("wait_for") else ""
    else:
        head = "NO LO RECOMENDAMOS: el Analista dice NO ENTRAR"
        tail = ""
    why = f" Motivo: {_nodot(rec['reason'])}." if rec.get("reason") else ""
    return (f"{head}. {'; '.join(parts)}.{why}{tail} Si aun así quieres operarla, dilo explícitamente: es decisión tuya, "
            "no una recomendación nuestra.")


def _verdict_lines(rec):
    if not isinstance(rec, dict):
        return ["VEREDICTO DEL ANALISTA: sin veredicto (la tesis no trae "
                "recommendation)"]
    action = rec.get("action")
    head = recommendation_head(rec)
    lines = [f"VEREDICTO DEL ANALISTA: {head}"]
    if action == "wait" and rec.get("wait_for"):
        lines.append(_wrap(f"Esperar a: {rec['wait_for']}"))
    if rec.get("reason"):
        lines.append(_wrap(f"Motivo: {rec['reason']}"))
    return lines


def _plan_lines(c):
    plan = c.get("plan") or {}
    out = ["PLAN (lo que el Registrar simula; tú decides y operas a mano)"]
    window = plan.get("entry_window_sessions")
    out.append(f"  Entrada (deben cumplirse todas), ventana de {window} "
               "sesiones:")
    out += [_item(condition_text(x)) for x in plan.get("entry") or []]
    relative = (c.get("success") or {}).get("metric") == "excess_return"
    for key, name in (("stop", "Stop"), ("target", "Objetivo")):
        if key in plan:
            out.append(_wrap(f"{name}: {condition_text(plan[key])}"))
        else:
            why = " (tesis relativa, excess_return)" if relative else ""
            out.append(f"  {name}: no definido{why}")
    exits = plan.get("exit") or []
    if exits:
        out.append("  Salida anticipada (basta una):")
        out += [_item(condition_text(x)) for x in exits]
    else:
        out.append("  Salida anticipada: ninguna además del stop y objetivo")
    out.append(f"  Tenencia máxima: {plan.get('max_holding_days')} días "
               "naturales")
    s = c.get("success") or {}
    bench = c.get("benchmark")
    out.append(f"  Horizonte: {c.get('horizon_sessions')} sesiones; "
               f"referencia: {bench}")
    what = ("rendimiento en exceso sobre " + str(bench)
            if s.get("metric") == "excess_return"
            else "rendimiento propio")
    out.append(_wrap(f"Éxito: {what} de al menos "
                     f"{_pct(s.get('threshold_pct'))} en "
                     f"{s.get('window_sessions')} sesiones"))
    return out


def _rr_lines(c, settings, thesis_id="ID", no_money=False):
    rr, why = risk_reward(c)
    if rr is None:
        out = [f"  Riesgo/beneficio: no calculable ({why})"]
    else:
        out = [_wrap(f"Riesgo/beneficio: {rr['rr']:.2f} (beneficio "
                     f"{_n(rr['reward'])} / riesgo {_n(rr['risk'])} por "
                     f"título; entrada de referencia {_n(rr['entry'])}, "
                     f"stop {_n(rr['stop'])}, objetivo "
                     f"{_n(rr['target'])})")]
    if no_money:
        return out + [NO_MONEY_LINE]
    return out + _size_lines(rr, settings, thesis_id)


def _size_lines(rr, settings, thesis_id):
    caps = _capitals(settings)
    pct = settings.get("risk_pct")
    if pct is None:
        pct = settings.get("risk_per_trade_pct")
    if not caps:
        return [HINT_CAPITAL] + ([] if pct else [HINT_RISK])
    if not (thesis._number(pct) and 0 < pct <= 100):
        return [HINT_RISK.replace("card ID", f"card {thesis_id}")]
    if rr is None:
        return [_wrap("tamaño: no calculable (hace falta entrada, stop y "
                      "objetivo en niveles de precio)")]
    fx = settings.get("fx")
    out = [f"  tamaño con tus parámetros (no es una orden), riesgo de esta "
           f"idea {_pct(pct)}; se calcula con el peor extremo de la zona de "
           "entrada, así que la pérdida hasta el stop no pasa de tu límite:"]
    used_fx = False
    for label, amount, cur in caps:
        unit = f" {cur}" if cur else ""
        if cur == "USD":
            bfx = 1                      # plan prices are USD: --fx never applies to a USD capital
        elif cur is not None and fx is None:
            out.append(_wrap(f"{label} (capital {_n(amount)}{unit}): falta "
                             f"--fx ({cur} por 1 USD); sin conversión no se "
                             "calcula el tamaño", indent="    ", hang="      "))
            continue
        else:
            bfx = fx or 1
        used_fx = used_fx or bfx != 1
        size, _ = position_size(rr, dict(settings, risk_pct=pct), amount, bfx)
        out.append(_wrap(f"{label} (capital {_n(amount)}{unit}): "
                         f"{size['shares']} títulos; pérdida hasta el stop "
                         f"{_n(size['max_loss'])} (tu límite {_n(size['budget'])}"
                         f"); exposición a la entrada {_n(size['exposure'])}",
                         indent="    ", hang="      "))
        if size["shares"] == 0:
            out.append(_wrap("el riesgo por título supera tu presupuesto: "
                             "no cabe ni un título",
                             indent="      ", hang="      "))
        elif size["exposure"] > size["capital"]:
            out.append(_wrap("ojo: la exposición a la entrada supera tu "
                             "capital", indent="      ", hang="      "))
    if used_fx:
        out.append(_wrap(f"conversión usada (solo capitales que no son USD): 1 USD = {fx:g} "
                         "unidades de capital", indent="    ", hang="    "))
    elif any(cur is None for _, _, cur in caps):
        out.append(_wrap("supone que los precios del plan están en la misma "
                         "moneda que tu capital; si no, usa --fx",
                         indent="    ", hang="    "))
    return out


def earnings_inside_window(c):
    """True / False computed in code from earnings.next_report_date, as_of and the plan, or None when it cannot be (no date, or the plan fields are
    missing). The stored `inside_window` is the model's claim and is never trusted here."""
    e, plan = c.get("earnings"), c.get("plan") or {}
    if not isinstance(e, dict) or e.get("next_report_date") is None or e.get("source") == "unknown":
        return None
    try:
        return thesis.earnings_inside_window(thesis.parse_time(c["as_of"]), e["next_report_date"], plan.get("entry_window_sessions"),
                                             plan.get("max_holding_days"))
    except (ThesisError, KeyError, TypeError, ValueError):
        return None


def _earnings_lines(c):
    e = c.get("earnings")
    out = ["RESULTADOS TRIMESTRALES (earnings)"]
    if not isinstance(e, dict):
        return out + ["  La tesis no trae dato de resultados."]
    src = e.get("source")
    date = e.get("next_report_date")
    if date is not None and src == "unknown":
        date = None                      # a date with source unknown is not a known date
    if date is None and src == "unknown":
        out.append("  Próximo reporte: desconocido (fuente: unknown)")
    elif date is None:
        out.append(f"  Próximo reporte: sin fecha conocida (fuente: {src})")
    else:
        out.append(f"  Próximo reporte: {date} (fuente: {src})")
    inside = earnings_inside_window(c)
    word = {True: "sí", False: "no", None: "no se sabe"}.get(inside, "?")
    out.append(f"  ¿Cae dentro de la ventana del plan?: {word}")
    if date is not None and e.get("inside_window") in (True, False) and inside is not None and e["inside_window"] != inside:
        out.append(_wrap("AVISO (earnings_window_mismatch): la tesis dice "
                         f"{'sí' if e['inside_window'] else 'no'} pero el cálculo con as_of, la ventana de entrada y la tenencia máxima da "
                         f"{word}; se muestra el cálculo."))
    if inside is True:
        out.append(_wrap("AVISO: el reporte de resultados cae dentro de la "
                         "ventana del plan. El precio puede abrir con un "
                         "salto más allá del stop, y entonces el stop no "
                         "limita la pérdida."))
    return out


def _counsel_lines(verdicts, shown, rec=None):
    out = ["COUNSEL (tiene el veto)"]
    if not verdicts:
        return out + ["  Sin veredicto de Counsel todavía: "
                      "no hay revisión de Counsel."]
    last = verdicts[-1]
    name = VERDICTS.get(last.get("verdict"), last.get("verdict"))
    note = "" if last.get("version") == shown else (
        f" (sobre la versión {last.get('version')}, no la mostrada)")
    out.append(_wrap(f"Última ronda: versión {last.get('version')}, "
                     f"Counsel {name}{note}; modelo {last.get('model')}, "
                     f"proveedor {last.get('vendor')}, {last.get('at')}"))
    if last.get("verdict") == "approve":
        out.append(_wrap("Recomendación del Analista, aparte: "
                         f"{recommendation_head(rec)}"))
    concerns = last.get("concerns") or []
    if concerns:
        out.append("  Objeciones:")
        out += [_item(x) for x in concerns]
    else:
        out.append("  Objeciones: ninguna")
    if last.get("reasoning"):
        out.append(_wrap(f"Razonamiento: {last['reasoning']}"))
    earlier = [f"v{v.get('version')} {VERDICTS.get(v.get('verdict'), '?')}"
               for v in verdicts[:-1]]
    if earlier:
        out.append(_wrap("Rondas anteriores: " + ", ".join(earlier)))
    return out


def _status_lines(status):
    if status is None:
        return ["  Vigencia: se evalúa sobre la última versión, no sobre "
                "esta."]
    age, ttl = status.get("age_hours"), status.get("ttl_hours")
    since = status.get("fresh_since")
    if ttl is None:
        return [_wrap(f"Vigencia: sin límite (no fijaste proposal_ttl_hours);"
                      f" edad {age} h desde {since}")]
    if status.get("stale"):
        return [_wrap(f"Vigencia: VENCIDO, edad {age} h, más que tu límite "
                      f"de {ttl} h (desde {since}); hay que revalidarlo "
                      "con datos actuales antes de actuar")]
    return [_wrap(f"Vigencia: vigente, edad {age} h de un límite de {ttl} h"
                  f" (desde {since})")]


def render(view, *, settings, plan_status=None, no_money=False):
    """The card text for one thesis version (store.get output)."""
    c = view["content"]
    shown = view.get("shown_version", view.get("version"))
    state = view.get("state")
    bar = "=" * WIDTH
    lines = [bar,
             f"TARJETA DEL PLAN: tesis #{view.get('id')}, versión {shown} "
             f"de {view.get('version')}",
             f"{c.get('subject')} · "
             f"{INSTRUMENTS.get(c.get('instrument'), c.get('instrument'))}"
             f" · {DIRECTIONS.get(c.get('direction'), c.get('direction'))}"
             f" · {ORIGINS.get(c.get('origin'), c.get('origin'))}",
             f"Estado: {STATES.get(state, state)} · datos a "
             f"{c.get('as_of')}",
             f"Hash: {thesis.content_hash(c)[:16]}",
             bar, ""]
    no_rec = no_recommend_text(c)
    if no_rec:
        lines += [_wrap(no_rec, indent="", hang="  "), ""]
    lines += _verdict_lines(c.get("recommendation"))
    edge = c.get("edge_assessment")
    conf = c.get("confidence")
    lines.append(f"Ventaja: {EDGE.get(edge, 'no evaluada')} · Confianza: "
                 f"{CONFIDENCE.get(conf, conf)}")
    lines += ["", "TESIS", _wrap(c.get("claim", ""), hang="  ")]
    if c.get("interpretation"):
        lines.append(_wrap(f"Cómo se entendió la idea: "
                           f"{c['interpretation']}"))
    if c.get("assumptions"):
        lines.append("  Supuestos:")
        lines += [_item(x) for x in c["assumptions"]]
    lines += [""] + _plan_lines(c) + _rr_lines(c, settings, view.get("id", "ID"),
                                         no_money)
    lines += [""] + _earnings_lines(c)
    lines += ["", "MUESTRA Y TASA BASE"]
    s = c.get("sample")
    if isinstance(s, dict):
        lines.append(f"  n = {s.get('n')} · universo: {s.get('universe')}")
        lines.append(_wrap(f"Tasa base: {s.get('description')}"))
    else:
        lines.append("  Sin muestra: la tesis no cita una tasa base.")
    lines += ["", "CALIDAD DE DATOS"]
    flags = c.get("data_quality") or []
    lines += ([_item(f"{f}: {FLAGS.get(f, f)}", "  ") for f in flags]
              or ["  sin marcas"])
    lines += ["", "RIESGOS"]
    lines += [_item(r, "  ") for r in c.get("risks") or []]
    lines += ["", "INVALIDACIÓN", _wrap(c.get("invalidation", ""), hang="  ")]
    if c.get("rationale"):
        lines += ["", "RAZONAMIENTO DEL ANALISTA (texto del modelo, no un "
                  "hecho)", _wrap(c["rationale"], hang="  ")]
    lines += [""] + _counsel_lines(view.get("verdicts") or [], shown,
                                    c.get("recommendation"))
    lines += ["", "ESTADO"]
    lines.append(f"  Ciclo de vida: {STATES.get(state, state)}")
    lines += _status_lines(plan_status)
    lines += ["", _wrap("Esto es una idea con un plan, no una orden. Tú "
                        "decides y colocas cualquier orden a mano.",
                        indent="", hang=""), ""]
    return "\n".join(lines)


def _check_risk(risk_pct, fx):
    if risk_pct is not None and not (risk_pct == risk_pct and 0 < risk_pct <= 100):
        raise AnalystsError("--risk-pct must be a number above 0 and at most 100")
    if fx is not None and not (fx == fx and 0 < fx < float("inf")):
        raise AnalystsError("--fx must be a number above 0")


def card_for(store, thesis_id, version=None, risk_pct=None, fx=None,
             no_money=False):
    view = store.get(thesis_id, version)
    latest = view["shown_version"] == view["version"]
    status = store.plan_status(thesis_id) if latest else None
    _check_risk(risk_pct, fx)
    settings = {k: store.get_setting(k) for k in SIZING_SETTINGS}
    settings.update(capitals=store.capitals(), risk_pct=risk_pct, fx=fx)
    return render(view, settings=settings, plan_status=status,
                  no_money=no_money)


def _hub_event_id(instance, ref):
    """The hub event id of an idea ref, or None when the hub cannot say."""
    try:
        token = idea.read_token(instance.token_file("eventhub"))
        url = instance.service_url("eventhub")
        event = idea._find_event(url, token, ref)
    except (idea.Unreachable, idea.Refused, AnalystsError, OSError):
        return None
    return None if event is None else event.get("id")


def idea_thesis_id(store, instance, ref):
    """The latest thesis linked to an idea ID or a hub event id."""
    m = EVENT_REF_RE.match(ref)
    if m:
        refs = waker.trigger_forms([m.group(1)])
    elif idea.REF_RE.match(ref):
        found = _hub_event_id(instance, ref)
        refs = waker.trigger_forms([] if found is None else [found], [ref])
    else:
        raise AnalystsError("not an idea ID (idea-YYYYMMDDTHHMMSSZ-xxxxxx) "
                            "or a hub event id")
    linked = [s for s, c in idea._idea_theses(store)
              if waker.names_event(c["trigger"].get("ref"), refs)]
    if not linked:
        raise AnalystsError(f"no thesis is linked to {ref} yet "
                            f"(see: analysts idea show {ref})")
    return max(s["id"] for s in linked)


def write_text(out, text):
    """Write UTF-8 even when the terminal's encoding is not UTF-8."""
    enc = (getattr(out, "encoding", None) or "utf-8").lower()
    if hasattr(out, "buffer") and enc.replace("-", "") != "utf8":
        out.flush()
        out.buffer.write(text.encode("utf-8"))
        out.buffer.flush()
    else:
        out.write(text)


def run(args, instance, clock, out, err):
    """`thesis card` and `idea card`: read-only, plain text on stdout."""
    try:
        store = AnalystStore.open_readonly(instance.db_path, clock)
    except StoreError as e:
        raise AnalystsError(str(e)) from None
    try:
        if args.cmd == "idea":
            text = card_for(store, idea_thesis_id(store, instance, args.ref),
                            risk_pct=args.risk_pct, fx=args.fx,
                            no_money=getattr(args, "no_money", False))
        else:
            text = card_for(store, args.id, args.version,
                            risk_pct=args.risk_pct, fx=args.fx,
                            no_money=getattr(args, "no_money", False))
    finally:
        store.close()
    write_text(out, text)
    return 0
