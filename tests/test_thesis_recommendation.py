"""The two optional thesis fields `recommendation` and `earnings`.

Their exact shapes are shared with the Registrar, so they are pinned here.
Older theses (without them) validate unchanged and keep their content hash.
"""
import copy

import pytest

from analysts import thesis
from analysts.errors import ThesisError
from conftest import NOW, VALID

pytestmark = pytest.mark.unit

# the content hash of conftest.VALID before these fields existed
OLD_HASH = "2032e6dcca550c9a0e57c53c60ac21f19031b863b17327246f1645e45ccefd98"


def with_(**kw):
    c = copy.deepcopy(VALID)
    c.update(kw)
    return c


def problems(content):
    with pytest.raises(ThesisError) as e:
        thesis.validate(content, now=NOW)
    return " | ".join(e.value.problems)


def test_an_old_thesis_is_unchanged_and_keeps_its_hash():
    out = thesis.validate(copy.deepcopy(VALID), now=NOW)
    assert "recommendation" not in out and "earnings" not in out
    assert thesis.content_hash(out) == OLD_HASH


@pytest.mark.parametrize("rec", [
    {"action": "enter", "reason": "R:R 1.5 a niveles medidos"},
    {"action": "wait", "reason": "falta confirmar",
     "wait_for": "cierre por encima de 190"},
    {"action": "avoid", "reason": "tasa base pobre"},
])
def test_each_action_is_valid_and_kept_exactly(rec):
    out = thesis.validate(with_(recommendation=rec), now=NOW)
    assert out["recommendation"] == rec
    assert thesis.content_hash(out) != OLD_HASH       # part of the hash


@pytest.mark.parametrize("rec, words", [
    ({"action": "wait", "reason": "x"}, "wait_for is required"),
    ({"action": "enter", "reason": "x", "wait_for": "y"},
     "wait_for is only allowed when action is wait"),
    ({"action": "avoid", "reason": "x", "wait_for": "y"},
     "wait_for is only allowed"),
    ({"action": "buy", "reason": "x"}, "recommendation.action must be one"),
    ({"action": "enter"}, "recommendation.reason must be non-empty"),
    ({"action": "enter", "reason": "x" * 301},
     "recommendation.reason is longer than 300"),
    ({"action": "wait", "reason": "x", "wait_for": "y" * 301},
     "recommendation.wait_for is longer than 300"),
    ({"action": "enter", "reason": "x", "note": "y"},
     "recommendation: unknown fields ['note']"),
    ("enter", "recommendation must be an object"),
])
def test_bad_recommendations_are_refused_with_a_clear_problem(rec, words):
    assert words in problems(with_(recommendation=rec))


def test_an_order_key_inside_the_recommendation_is_refused_by_name():
    rec = {"action": "enter", "reason": "x", "size": 100}
    text = problems(with_(recommendation=rec))
    assert "recommendation.size: an order is not a thesis field" in text


@pytest.mark.parametrize("e", [
    {"next_report_date": "2026-11-19", "inside_window": True,
     "source": "datafeeder"},
    {"next_report_date": "2026-12-19", "inside_window": False,
     "source": "datafeeder"},
    {"next_report_date": None, "inside_window": None, "source": "unknown"},
    {"next_report_date": None, "inside_window": None,
     "source": "datafeeder"},
])
def test_valid_earnings_are_kept_exactly(e):
    out = thesis.validate(with_(earnings=e), now=NOW)
    assert out["earnings"] == e


@pytest.mark.parametrize("e, words", [
    ({"next_report_date": None, "inside_window": True, "source": "unknown"},
     "inside_window must be null when next_report_date is null"),
    ({"next_report_date": "2026-13-01", "inside_window": True,
      "source": "datafeeder"}, "next_report_date must be a date"),
    ({"next_report_date": "19/11/2026", "inside_window": True,
      "source": "datafeeder"}, "next_report_date must be a date"),
    ({"next_report_date": "2026-11-19", "inside_window": "yes",
      "source": "datafeeder"}, "inside_window must be true, false or null"),
    ({"next_report_date": "2026-11-19", "inside_window": 1,
      "source": "datafeeder"}, "inside_window must be true, false or null"),
    ({"next_report_date": "2026-11-19", "inside_window": True,
      "source": "yahoo"}, "earnings.source must be one of"),
    ({"next_report_date": "2026-11-19", "inside_window": True},
     "earnings.source is required"),
    ({"next_report_date": "2026-11-19", "inside_window": True,
      "source": "datafeeder", "timing": "bmo"},
     "earnings: unknown fields ['timing']"),
    ([], "earnings must be an object"),
])
def test_bad_earnings_are_refused_with_a_clear_problem(e, words):
    assert words in problems(with_(earnings=e))


def test_both_fields_are_known_fields_and_optional():
    assert {"recommendation", "earnings"} <= thesis.FIELDS
    assert "recommendation" not in thesis.REQUIRED
    assert "earnings" not in thesis.REQUIRED


def test_a_next_report_date_before_as_of_is_refused():
    # VALID.as_of is 2026-11-10T14:00:00Z; a date before it is the LAST
    # report (levels gives both), not the next one. One day of slack keeps
    # a market-time as_of that is a day behind UTC valid.
    past = {"next_report_date": "2026-10-29", "inside_window": False,
            "source": "datafeeder"}
    assert "next_report_date is before as_of" in problems(
        with_(earnings=past))
    for day in ("2026-11-09", "2026-11-10"):
        e = dict(past, next_report_date=day, inside_window=True)
        assert thesis.validate(with_(earnings=e), now=NOW)["earnings"] == e


def test_next_report_date_refuses_non_ascii_digits():
    """Full-width digits match \\d unless the pattern is ASCII-only."""
    c = copy.deepcopy(VALID)
    c["earnings"] = {"next_report_date": "\uff12\uff10\uff12\uff16-12-01",
                     "inside_window": False, "source": "datafeeder"}
    with pytest.raises(ThesisError):
        thesis.validate(c, now=NOW)


def test_inside_window_that_contradicts_the_dates_is_refused_and_null_or_unknown_is_not():
    # as_of 2026-11-10, 3 weekdays -> 11-13, + 14 calendar days -> 2026-11-27
    bad = {"next_report_date": "2026-12-19", "inside_window": True, "source": "datafeeder"}
    assert "earnings.inside_window is true" in problems(with_(earnings=bad))
    bad = {"next_report_date": "2026-11-27", "inside_window": False, "source": "datafeeder"}
    assert "earnings.inside_window is false" in problems(with_(earnings=bad))
    ok = {"next_report_date": "2026-11-28", "inside_window": False, "source": "datafeeder"}
    assert thesis.validate(with_(earnings=ok), now=NOW)["earnings"] == ok
    for e in ({"next_report_date": "2026-12-19", "inside_window": None, "source": "datafeeder"},
              {"next_report_date": "2026-12-19", "inside_window": True, "source": "unknown"}):
        assert thesis.validate(with_(earnings=e), now=NOW)["earnings"] == e
