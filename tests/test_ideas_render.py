"""The text view of `analysts operator ideas`: the latest earnings run's warnings in plain words, so an incomplete or degraded list is seen, and no
line saying Counsel reviewed what it did not."""
import pytest

from analysts import ideas
from analysts.store import AnalystStore
from test_candidates_operator import queue, vetted
from test_cli import Run
from test_filter_picks import save_run

pytestmark = pytest.mark.unit
COUNSEL_LINE = "Counsel revisó"
PICK_LINE = "sin tesis ni revisión de Counsel"


@pytest.fixture
def store(tmp_path, clock):
    s = AnalystStore(tmp_path / "a.db", clock)
    yield s
    s.close()


def text_of(store, clock, warnings, *symbols):
    run_id = save_run(store, *symbols)
    assert run_id
    shown = ideas.build(store, clock.now())
    shown["earnings_run"]["warnings"] = warnings
    return ideas.render(shown)


# every warning the filter and the refresh write (earnings_picks.py, earnings_refresh.py)
CASES = [
    ("price_requests_incomplete:5_failures_in_a_row:not_asked:12", ("LISTA INCOMPLETA", "5 fallos seguidos", "12")),
    ("price_requests_incomplete:time_limit_900s:not_asked:3", ("LISTA INCOMPLETA", "900", "3")),
    ("collection_left_behind:AAA,BBB,+4_more", ("LISTA INCOMPLETA", "AAA, BBB", "4 más")),
    ("bars_reread_failed:CCC", ("LISTA INCOMPLETA", "CCC")),
    ("rate_limited_symbols:7", ("LISTA INCOMPLETA", "7", "límite")),
    ("stage2_lookup_skipped:wake_in_progress", ("LISTA INCOMPLETA", "Analista")),
    ("stage2_lookup_skipped:lookup_in_progress", ("LISTA INCOMPLETA", "otra consulta")),
    ("stage2_stop_failed:exit 1", ("detener DataFeeder",)),
    ("stage2_start_failed:exit 1", ("findaemon start data",)),
    ("calendar_unconfirmed_left_out:4", ("4", "no confirmó")),
    ("calendar_confirmation_skipped:nasdaq", ("nasdaq", "cortad")),
    ("nasdaq_calendar_failed", ("Nasdaq", "falló")),
    ("nasdaq_calendar_partial:2_errors", ("Nasdaq", "incompleto")),
    ("earnings_window_beyond_calendar:2026-12-20:collected_to:2026-12-01", ("2026-12-20", "2026-12-01")),
    ("earnings_calendar_empty", ("vacío",)),
    ("earnings_calendar_truncated", ("recortado",)),
    ("market_cap_unavailable", ("capitalización",)),
    ("market_cap_unknown_excluded:9", ("9", "capitalización")),
    ("datafeeder_lists_unreadable", ("listas de DataFeeder",)),
    ("benchmark_bars_stale:2026-11-05", ("SPY", "2026-11-05")),
    ("data_date_behind:2026-11-09:expected:2026-11-10", ("2026-11-09", "2026-11-10", "esperaban")),
    ("nothing_scored_stale_bars:8_of_9", ("8 de 9", "viejos")),
    ("previous_list_replaced:2026-11-06:5_picks", ("2026-11-06", "5", "sustituyó")),
]


@pytest.mark.parametrize("warning,words", CASES)
def test_each_warning_of_the_latest_run_is_said_in_plain_words(store, clock, warning, words):
    out = text_of(store, clock, [warning], "NVDA")
    lines = [line for line in out.splitlines() if "AVISO" in line]
    assert len(lines) == 1, out
    for word in words:
        assert word in lines[0], (word, lines[0])
    assert warning.split(":")[0] not in out


def test_the_warnings_come_before_the_picks_and_show_with_none_left(store, clock):
    out = text_of(store, clock, ["earnings_calendar_truncated", "rate_limited_symbols:2"], "NVDA")
    assert out.index("recortado") < out.index("#1 NVDA") and out.index("límite") < out.index("#1 NVDA")
    out = text_of(store, clock, ["previous_list_replaced:2026-11-06:5_picks", "nothing_scored_stale_bars:8_of_9"])
    assert "sustituyó" in out and "8 de 9" in out and "ninguno vigente" in out


@pytest.mark.parametrize("odd", ["something_new:5", "price_requests_incomplete:odd", "data_date_behind"])
def test_an_unknown_or_malformed_warning_is_shown_as_written(store, clock, odd):
    assert f"AVISO: {odd}" in text_of(store, clock, [odd], "NVDA")


def test_a_clean_run_has_no_warning_line(store, clock):
    assert "AVISO" not in text_of(store, clock, [], "NVDA")


def test_unvetted_picks_are_not_said_to_be_vetted_by_counsel(store, clock):
    out = text_of(store, clock, [], "NVDA")
    assert COUNSEL_LINE not in out and "Counsel vetó" not in out and PICK_LINE in out
    assert "no son una recomendación de operar" in out and "Counsel vetted" in ideas.build(store, clock.now())["note"]
    assert "earnings_picks have no thesis" in ideas.build(store, clock.now())["note"]


def test_the_counsel_line_stands_with_the_vetted_ideas_only(tmp_path, clock, valid):
    run = Run(tmp_path, clock)
    assert run("settings", "set", "max_counsel_rounds", "2")[0] == 0
    queue(run, clock)
    vetted(run, clock, valid, 1, "NVDA")
    s = AnalystStore(run.instance.db_path, clock)
    save_run(s, "AMD")
    s.close()
    code, out, err = run("operator", "ideas")
    assert code == 0, err
    assert out.index("#1 NVDA") < out.index(COUNSEL_LINE) < out.index("CANDIDATOS PRE-REPORTE") < out.index(PICK_LINE)
    assert out.count(COUNSEL_LINE) == 1
