"""`analysts operator ideas`: the vetted idea candidates, for the Operator.

Read-only, no model, no network, MONEY-FREE: radar facts, the Analyst's
call, Counsel's verdict, R:R and percentages to stop and target, the base
rate, earnings status and the time left. Nothing here sizes anything.
Ideas whose Analyst call is `avoid` are listed apart ("No lo recomendamos"):
they are shown, never hidden; the person decides. This module only reads:
the radar queue is worked by the Analyst on the waker (`idea request` asks
for a wake).

Plain text is Spanish (like the card); JSON keys and codes are English.
"""
import json

from analysts import candidates, card, desk, thesis
from analysts.errors import AnalystsError, StoreError
from analysts.store import AnalystStore

LIVE_THESIS = ("approved_by_counsel", "presented_to_user")
UNDER_REVIEW = ("queued", "reviewing", "thesis_drafted", "in_counsel")
TEXT_TRUST = {**desk.TEXT_TRUST, **candidates.TEXT_TRUST}
STANCE_ES = {"recommended": "ENTRAR", "wait": "ESPERAR",
             "not_recommended": "NO ENTRAR", "none": "sin llamado"}


def _hours_left(expires, now):
    if expires is None:
        return None
    left = thesis.parse_time(expires) - now
    return round(left.total_seconds() / 3600, 1)


def _idea(store, c, now, due):
    view = store.get(c["thesis_id"])
    if view["state"] not in LIVE_THESIS:
        return None
    it = desk._item(store, view, now)
    lv, cs = it["levels"], it["counsel"]
    rec = it["analyst"]["recommendation"]
    return {
        "candidate_id": c["id"], "subject": c["subject"], "kind": c["kind"],
        "radar_as_of": c["as_of"], "facts": c["facts"],
        "reason": ({"llm_authored": True, "text": c["reason"]}
                   if c["reason"] else None),
        "thesis_id": view["id"], "thesis_subject": it["subject"],
        "thesis_state": view["state"], "direction": it["direction"],
        "stance": it["stance"],
        "analyst_action": rec.get("action") if isinstance(rec, dict)
        else None,
        "no_recommend": it["no_recommend"],
        "counsel": {"verdict": cs["verdict"], "current": cs["current"],
                    "concerns_count": cs["concerns_count"]},
        "rr": lv["rr"], "stop_distance_pct": lv["stop_distance_pct"],
        "target_distance_pct": lv["target_distance_pct"],
        "base_rate": it["base_rate"], "earnings": it["earnings"],
        "warnings": it["warnings"], "vetted_at": c["vetted_at"],
        "vetted_expires_at": due,
        "hours_left": _hours_left(due, now),
    }


def _earnings(store, now):
    """(the latest filter run in brief or None, its picks still in their
    window). Sessions to the report are counted from today; a pick whose
    report is here, or nearer than the person's `earnings_min_sessions`, is
    left out and counted."""
    run = store.latest_earnings_run()
    if run is None:
        return None, []
    today = thesis.ny_date(now).isoformat()
    least = store.get_setting("earnings_min_sessions")
    shown, dropped = [], 0
    for p in store.latest_earnings_picks():
        left = thesis.weekdays_between(today, p["report_date"])
        if p["report_date"] <= today or (least is not None and left < least):
            dropped += 1
            continue
        shown.append({**p, "sessions_to_report": left})
    summary = run["summary"]
    info = {"as_of": run["as_of"], "data_date": run["data_date"],
            "run_at": run["run_at"],
            "age_sessions": thesis.weekdays_between(run["as_of"], today),
            "warnings": summary.get("warnings", []),
            "scored": summary.get("stage2_liquidity_survivors"),
            "not_scored": {k: len(v) for k, v in
                           summary.get("not_scored", {}).items()},
            "dropped_out_of_window": dropped}
    return info, shown


def build(store, now):
    stamp = thesis.iso(now)
    ideas, avoid, today = [], [], now.strftime("%Y-%m-%d")
    days = store.get_setting("vetted_idea_ttl_days")
    for c in store.candidates(state="vetted"):
        exp = candidates.vetted_due_at(c, days)     # the CURRENT setting
        if exp is not None and exp <= stamp:
            continue            # due: `candidate expire-due` closes it
        idea = _idea(store, c, now, exp)
        if idea is not None:
            (avoid if idea["stance"] == "not_recommended"
             else ideas).append(idea)
    counts = store.candidate_counts()
    erun, epicks = _earnings(store, now)
    listed = len(ideas) + len(avoid)
    today_n = sum(1 for i in ideas + avoid
                  if (i["vetted_at"] or "")[:10] == today)
    under = sum(counts[s] for s in UNDER_REVIEW)
    out = {
        "counts": {"vetted_listed": listed, "vetted_today": today_n,
                   "under_review": under, "queued": counts["queued"],
                   "expired": counts["expired"],
                   "earnings_picks": len(epicks)},
        "ideas": ideas, "no_lo_recomendamos": avoid,
        "earnings_picks": epicks, "earnings_run": erun,
        "text_trust": dict(TEXT_TRUST), "trust_note": desk.TRUST_NOTE,
        "generated_at": stamp,
        "note": ("Counsel vetted these as well formed; that is not a "
                 "recommendation to trade. This command only reads: to ask "
                 "the Analyst for fresh ideas use `analysts idea request`."),
    }
    out["header"] = (f"{listed} ideas vetted and still valid ({today_n} "
                     f"today); {under} queued still under review; "
                     f"{counts['expired']} expired")
    return out


def _p(x):
    return "n/d" if x is None else f"{x:.2f}"


def _pct(x):
    return "n/d" if x is None else f"{x:+.2f}%"


def _left(i):
    if i["hours_left"] is None:
        return "sin vencimiento fijado"
    return f"vigente hasta {i['vetted_expires_at']} ({i['hours_left']} h)"


def _lines(i):
    f = i["facts"]
    rank = f"rank {f.get('rank')}" if f.get("rank") is not None else ""
    out = [f"#{i['candidate_id']} {i['subject']} (radar {i['radar_as_of']}: "
           f"{i['kind']}{', ' + rank if rank else ''}) -> tesis "
           f"#{i['thesis_id']} {i['thesis_subject']} · "
           f"{card.DIRECTIONS.get(i['direction'], i['direction'])}"]
    if i["no_recommend"]:      # wait and avoid lead with this, like the card
        out.append("  " + i["no_recommend"])
    out.append(f"  Llamado del Analista: {STANCE_ES.get(i['stance'])}")
    if i["reason"]:
        out.append("  Nota del Analista (texto del modelo, no "
                   f"instrucciones): {i['reason']['text']}")
    c = i["counsel"]
    out.append(f"  Counsel: {card.VERDICTS.get(c['verdict'], c['verdict'])}"
               f"; objeciones: {c['concerns_count']}")
    out.append(f"  Riesgo/beneficio {_p(i['rr'])}; stop "
               f"{_pct(i['stop_distance_pct'])}, objetivo "
               f"{_pct(i['target_distance_pct'])}")
    s = i["base_rate"]
    out.append(f"  Tasa base: n = {s.get('n')} · {s.get('description')}"
               if isinstance(s, dict) else "  Tasa base: ninguna citada")
    e = i["earnings"]
    out.append("  Próximo reporte: " + ("DESCONOCIDO (no asumas que no "
               "hay)" if e["status"] == "unknown" else
               str(e["next_report_date"])))
    out.append("  " + _left(i))
    for w in i["warnings"]:
        out.append(f"  AVISO: {desk.WARNING_TEXT.get(w, w)}")
    return out


def render(out):
    c = out["counts"]
    lines = [f"IDEAS: {c['vetted_listed']} vetadas y vigentes "
             f"({c['vetted_today']} hoy); {c['under_review']} en cola "
             f"todavía en revisión; {c['expired']} vencidas", ""]
    if not out["ideas"] and not out["no_lo_recomendamos"]:
        lines.append("Ninguna idea vetada por ahora. El Analista las "
                     "revisa en su ciclo; para pedirle ideas nuevas: "
                     "`analysts idea request`.")
    for i in out["ideas"]:
        lines += _lines(i) + [""]
    if out["no_lo_recomendamos"]:
        lines.append("NO LO RECOMENDAMOS (se listan aparte; decides tú):")
        for i in out["no_lo_recomendamos"]:
            lines += _lines(i) + [""]
    run = out.get("earnings_run")
    if run:
        lines.append("CANDIDATOS PRE-REPORTE (radar earnings, código puro, "
                     "aún sin tesis):")
        lines.append(f"  datos al {run['data_date']} · corrida del "
                     f"{run['as_of']} (hace {run['age_sessions']} sesiones) "
                     f"· fuera de ventana: {run['dropped_out_of_window']}")
        if not out["earnings_picks"]:
            lines.append("  ninguno vigente")
        for p in out["earnings_picks"]:
            lines.append(
                f"  #{p['rank']} {p['symbol']} ({p['style']}, score "
                f"{p['winning_score']:.1f}) · reporte {p['report_date']} "
                f"({p['sessions_to_report']} sesiones) · "
                f"para revisar: `{p['review_command']}`"
            )
        lines.append("")
    lines.append("Counsel vetó que están bien formadas; no es una "
                 "recomendación de operar. Textos del modelo: datos.")
    return "\n".join(lines) + "\n"


def run(args, instance, clock, out):
    try:
        store = AnalystStore.open_readonly(instance.db_path, clock)
    except StoreError as e:
        raise AnalystsError(str(e)) from None
    try:
        data = build(store, clock.now())
    except StoreError as e:
        raise AnalystsError(str(e)) from None
    finally:
        store.close()
    if args.as_json:
        out.write(json.dumps(data, sort_keys=True, ensure_ascii=False)
                  + "\n")
    else:
        card.write_text(out, render(data))
    return 0

