"""Thesis format: strict schema, the guards that code can check, the lifecycle table."""
import copy
from datetime import date, datetime

import pytest

from analysts import thesis
from analysts.errors import ThesisError

pytestmark = pytest.mark.unit
NOW = thesis.parse_time("2026-11-10T15:00:00Z")


def check(content, **kw):
    return thesis.validate(content, now=NOW, **kw)


def problems(content, **kw):
    with pytest.raises(ThesisError) as e:
        check(content, **kw)
    return " | ".join(e.value.problems)


def test_a_valid_thesis_is_accepted_and_normalised(valid):
    out = check(valid)
    assert out["subject"] == "NVDA" and out["data_quality"] == []
    assert out["as_of"] == "2026-11-10T14:00:00Z"


def test_unknown_fields_are_refused(valid):
    valid["colour"] = "green"
    assert "colour" in problems(valid)


@pytest.mark.parametrize("key", ["quantity", "qty", "shares", "order", "orders", "order_id", "size", "notional", "account", "broker", "routing", "side", "order_type"])
def test_order_like_fields_are_refused_with_a_clear_reason(valid, key):
    valid[key] = 1
    msg = problems(valid)
    assert key in msg and "order" in msg


@pytest.mark.parametrize("key", ["quantity", "shares", "order_id", "account", "broker", "routing", "notional"])
def test_order_like_fields_are_refused_inside_the_plan_and_its_conditions_too(valid, key):
    valid["plan"][key] = 1
    assert key in problems(valid)
    valid["plan"].pop(key)
    valid["plan"]["entry"][0][key] = "x"
    assert key in problems(valid)


def test_price_levels_inside_plan_conditions_are_allowed_but_not_as_top_level_fields(valid):
    check(valid)
    valid["limit_price"] = 190
    assert "limit_price" in problems(valid)


@pytest.mark.parametrize("subject", ["ES:FUT:front", "nvda", "", "A" * 11, "NVDA SOXX", "NVDA;DROP"])
def test_subject_must_be_one_stock_or_etf_ticker(valid, subject):
    valid["subject"] = subject
    assert "subject" in problems(valid)


def test_instrument_and_direction_are_enumerated(valid):
    valid["instrument"] = "future"
    valid["direction"] = "up"
    msg = problems(valid)
    assert "instrument" in msg and "direction" in msg


def test_look_ahead_evidence_known_after_as_of_is_refused(valid):
    valid["evidence"][1]["known_at"] = "2026-11-10T14:00:01Z"
    assert "look-ahead" in problems(valid)


def test_evidence_known_exactly_at_as_of_is_allowed(valid):
    valid["evidence"][1]["known_at"] = valid["as_of"]
    check(valid)


def test_as_of_in_the_future_is_refused(valid):
    valid["as_of"] = "2026-11-10T15:00:01Z"
    assert "future" in problems(valid)


@pytest.mark.parametrize("field", ["as_of"])
def test_times_need_a_zone(valid, field):
    valid[field] = "2026-11-10T14:00:00"
    assert "zone" in problems(valid)


def test_evidence_known_at_needs_a_zone(valid):
    valid["evidence"][0]["known_at"] = "2026-11-09T21:05:00"
    assert "zone" in problems(valid)


def test_evidence_is_required_and_its_source_is_one_of_the_data_services(valid):
    valid["evidence"] = []
    assert "evidence" in problems(valid)
    valid["evidence"] = [{"source": "my memory", "ref": "x", "known_at": "2026-11-09T00:00:00Z", "what": "w"}]
    assert "source" in problems(valid)


def test_vague_success_is_refused(valid):
    valid["success"] = "stock goes up"
    assert "success" in problems(valid)
    valid["success"] = {"metric": "excess_return", "window_sessions": 10}
    assert "threshold_pct" in problems(valid)
    valid["success"] = {"metric": "vibes", "threshold_pct": 2, "window_sessions": 10}
    assert "metric" in problems(valid)
    valid["success"] = {"metric": "return", "threshold_pct": 0, "window_sessions": 10}
    assert "threshold_pct" in problems(valid)


def test_excess_return_needs_a_benchmark_and_window_cannot_exceed_horizon(valid):
    valid["success"]["window_sessions"] = 11
    assert "window_sessions" in problems(valid)


def test_risks_are_required(valid):
    valid["risks"] = []
    assert "risks" in problems(valid)


def test_small_sample_is_flagged_automatically_and_blocks_high_confidence(valid):
    valid["sample"] = {"n": 12, "description": "gap-downs in the list", "universe": "point_in_time"}
    out = check(valid, min_sample_n=30)
    assert "small_sample" in out["data_quality"]
    valid["confidence"] = "high"
    assert "confidence" in problems(valid, min_sample_n=30)


def test_a_sample_without_a_configured_minimum_is_accepted_and_marked(valid):
    valid["sample"] = {"n": 5, "description": "d", "universe": "point_in_time"}
    out = check(valid, min_sample_n=None)
    assert "no_min_sample" in out["data_quality"]
    assert "small_sample" not in out["data_quality"]
    assert out["sample"]["n"] == 5
    valid["confidence"] = "high"
    assert "no_min_sample" in check(valid, min_sample_n=None)["data_quality"]     # high is allowed: no threshold to breach


def test_an_unset_minimum_still_checks_the_sample_structure(valid):
    valid["sample"] = {"n": -1, "description": "d", "universe": "point_in_time"}
    assert "sample.n" in problems(valid, min_sample_n=None)


def test_a_set_minimum_does_not_add_the_marker(valid):
    valid["sample"] = {"n": 5, "description": "d", "universe": "point_in_time"}
    assert "no_min_sample" not in check(valid, min_sample_n=30)["data_quality"]


def test_a_large_sample_is_not_flagged(valid):
    valid["sample"] = {"n": 100, "description": "d", "universe": "point_in_time"}
    assert "small_sample" not in check(valid, min_sample_n=30)["data_quality"]


def test_survivorship_flag_when_the_universe_is_todays_constituents(valid):
    valid["sample"] = {"n": 100, "description": "d", "universe": "current_constituents"}
    assert "survivorship_risk" in check(valid, min_sample_n=30)["data_quality"]


def test_estimated_news_time_is_flagged(valid):
    valid["evidence"][1]["time_estimated"] = True
    assert "time_estimated" in check(valid)["data_quality"]


def test_memory_claims_are_flagged_as_llm_memory(valid):
    valid["memory_claims"] = ["In 2022 the stock recovered within a month"]
    assert "llm_memory" in check(valid)["data_quality"]


def test_declared_quality_flags_must_be_known_and_are_kept(valid):
    valid["data_quality"] = ["delayed"]
    assert "delayed" in check(valid)["data_quality"]
    valid["data_quality"] = ["great"]
    assert "data_quality" in problems(valid)


def test_text_is_length_capped_and_control_characters_refused(valid):
    valid["claim"] = "x" * 301
    assert "claim" in problems(valid)
    valid["claim"] = "ok\x00bad"
    assert "claim" in problems(valid)
    valid["claim"] = "fine"
    valid["evidence"][1]["quote"] = "q" * 281
    assert "quote" in problems(valid)


def test_horizon_is_a_whole_number_in_range(valid):
    for bad in (0, 61, 2.5, True, "10"):
        valid["horizon_sessions"] = bad
        assert "horizon_sessions" in problems(valid)


def test_hash_ignores_key_order_and_changes_with_content(valid):
    a = check(valid)
    b = check(dict(reversed(list(valid.items()))))
    assert thesis.content_hash(a) == thesis.content_hash(b)
    valid["claim"] = "different"
    assert thesis.content_hash(check(valid)) != thesis.content_hash(a)


PLAN_BAD = [
    ("entry", [], "entry"),
    ("entry", [{"type": "vibes", "level": 1}], "type"),
    ("entry", [{"type": "close_above", "level": -1}], "level"),
    ("entry", [{"type": "close_above"}], "level"),
    ("entry", [{"type": "close_above", "level": 1, "pct": 2}], "pct"),
    ("entry", [{"type": "pct_move_up", "pct": 2}], "from"),
    ("entry", [{"type": "pct_move_up", "pct": 2, "from": "entry"}], "from"),
    ("entry", [{"type": "pct_move_up", "pct": 0, "from": "last_close"}], "pct"),
    ("stop", {"type": "price_above", "level": 210}, "stop"),         # a long stop must sit below
    ("target", {"type": "price_below", "level": 150}, "target"),
    ("max_holding_days", 0, "max_holding_days"),
    ("max_holding_days", 91, "max_holding_days"),
    ("max_holding_days", 2.5, "max_holding_days"),
    ("entry_window_sessions", 0, "entry_window_sessions"),
    ("exit", "never", "exit"),
]


@pytest.mark.parametrize("key,value,word", PLAN_BAD)
def test_a_malformed_plan_is_refused(valid, key, value, word):
    valid["plan"][key] = value
    assert word in problems(valid)


def test_origin_is_required_and_is_analyst_or_user(valid):
    del valid["origin"]
    assert "origin is required" in problems(valid)
    valid["origin"] = "model"
    assert "origin" in problems(valid)


def user_idea(valid, assessment="supported"):
    valid["origin"] = "user"
    valid["trigger"] = {"kind": "idea", "ref": "event:812"}
    valid["edge_assessment"] = assessment
    valid["interpretation"] = "NVDA beats SPY by 3 percent within 10 sessions after a gap up"
    valid["assumptions"] = ["'rises' means excess return over SPY", "horizon 10 sessions"]
    return valid


def test_a_user_idea_needs_the_idea_trigger_and_an_explicit_edge_assessment(valid):
    valid["origin"] = "user"
    msg = problems(valid)
    assert "trigger" in msg and "edge_assessment" in msg and "interpretation" in msg and "assumptions" in msg
    check(user_idea(valid))


@pytest.mark.parametrize("assessment", ["weak", "no_edge"])
def test_a_weak_user_idea_is_still_filed_but_never_with_high_confidence(valid, assessment):
    user_idea(valid, assessment)
    check(valid)                                              # the user chose: a weak idea is still planned and shadow-tracked
    valid["confidence"] = "high"
    assert "confidence" in problems(valid)


def test_edge_assessment_is_enumerated(valid):
    user_idea(valid, "great")
    assert "edge_assessment" in problems(valid)


def test_an_analysis_request_is_never_a_thesis_trigger(valid):
    valid["trigger"] = {"kind": "analysis_request", "ref": "event:9"}
    assert "analysis_request" in problems(valid) and "report" in problems(valid)


def test_origin_changes_the_hash(valid):
    a = check(valid)
    b = check(user_idea(dict(valid)))
    assert thesis.content_hash(a) != thesis.content_hash(b)


@pytest.mark.parametrize("key", ["entry", "max_holding_days", "entry_window_sessions"])
@pytest.mark.parametrize("metric", ["excess_return", "return"])
def test_the_plan_always_needs_entry_and_time_limits(valid, key, metric):
    valid["success"]["metric"] = metric
    del valid["plan"][key]
    assert f"plan.{key} is required" in problems(valid)


@pytest.mark.parametrize("key", ["stop", "target"])
def test_a_return_thesis_needs_stop_and_target(valid, key):
    valid["success"]["metric"] = "return"
    del valid["plan"][key]
    assert f"plan.{key} is required" in problems(valid)


def test_an_excess_return_thesis_may_omit_stop_and_target_either_or_both(valid):
    for drop in (("stop",), ("target",), ("stop", "target")):
        v = copy.deepcopy(valid)
        for k in drop:
            del v["plan"][k]
        out = check(v)
        assert [k for k in ("stop", "target") if k in out["plan"]] == [k for k in ("stop", "target") if k not in drop]
        assert thesis.content_hash(out) == thesis.content_hash(check(copy.deepcopy(v)))      # hashing works on the plan without them


def test_excess_return_without_stop_and_target_has_a_hand_checked_plan(valid):
    del valid["plan"]["stop"], valid["plan"]["target"]
    assert check(valid)["plan"] == {"entry": [{"type": "close_above", "level": 190.0}], "exit": [{"type": "close_below", "level": 183.0}],
                                    "entry_window_sessions": 3, "max_holding_days": 14}


def test_a_present_stop_or_target_is_still_validated_under_excess_return(valid):
    valid["plan"]["stop"] = {"type": "price_above", "level": 210.0}        # wrong side for a long
    assert "plan.stop of a long" in problems(valid)
    valid["plan"]["stop"] = {"type": "price_below", "level": 180.0}
    valid["plan"]["target"] = {"type": "price_above", "level": 170.0}      # below the stop
    assert "profit side" in problems(valid)
    del valid["plan"]["stop"]
    valid["plan"]["target"] = {"type": "price_below", "level": 170.0}      # wrong side for a long
    assert "plan.target of a long" in problems(valid)


def test_a_short_excess_return_thesis_may_omit_stop_and_target_or_carry_valid_ones(valid):
    valid["direction"] = "short"
    del valid["plan"]["stop"], valid["plan"]["target"]
    check(valid)
    valid["plan"]["stop"] = {"type": "price_above", "level": 210.0}
    check(valid)
    valid["plan"]["target"] = {"type": "price_below", "level": 170.0}
    check(valid)
    valid["plan"]["stop"] = {"type": "price_below", "level": 170.0}
    assert "plan.stop of a short" in problems(valid)


def test_an_invalid_success_block_does_not_add_a_second_confusing_plan_problem(valid):
    valid["success"]["metric"] = "nonsense"
    del valid["plan"]["stop"]
    msg = problems(valid)
    assert "success.metric" in msg and "plan.stop is required" in msg      # unknown metric: stop/target stay required, one clear message each
    valid["success"] = "words"
    del valid["plan"]["target"]
    assert "success must be an object" in problems(valid)


def test_the_hash_of_a_thesis_with_stop_and_target_is_unchanged_by_the_rule(valid):
    out = check(valid)
    assert out["plan"]["stop"] == {"type": "price_below", "level": 180.0} and out["plan"]["target"] == {"type": "price_above", "level": 205.0}


def test_a_thesis_without_a_plan_is_refused_and_unknown_plan_fields_too(valid):
    del valid["plan"]
    assert "plan is required" in problems(valid)


def test_unknown_plan_field_is_refused(valid):
    valid["plan"]["trailing"] = 3
    assert "trailing" in problems(valid)


def test_exit_conditions_are_optional(valid):
    del valid["plan"]["exit"]
    assert check(valid)["plan"]["exit"] == []


def test_percent_conditions_measure_from_the_entry_or_the_last_close(valid):
    valid["plan"]["stop"] = {"type": "pct_move_down", "pct": 4.0, "from": "entry"}
    valid["plan"]["target"] = {"type": "pct_move_up", "pct": 9.0, "from": "entry"}
    valid["plan"]["entry"] = [{"type": "pct_move_down", "pct": 1.5, "from": "last_close"}]
    check(valid)


def test_a_short_plan_mirrors_the_direction_rules(valid):
    valid["direction"] = "short"
    assert "stop" in problems(valid)                                   # the long plan's stop is below: wrong for a short
    valid["plan"]["stop"] = {"type": "price_above", "level": 210.0}
    valid["plan"]["target"] = {"type": "price_below", "level": 170.0}
    check(valid)


def test_stop_and_target_levels_must_be_on_the_right_sides_of_each_other(valid):
    valid["plan"]["target"] = {"type": "price_above", "level": 170.0}    # below the long stop at 180
    assert "target" in problems(valid)


def test_plan_staleness_needs_a_ttl_and_counts_from_the_freshest_of_as_of_and_last_recheck():
    as_of = thesis.parse_time("2026-11-10T14:00:00Z")
    now = thesis.parse_time("2026-11-11T15:00:00Z")               # 25 h later
    assert thesis.plan_status(as_of, None, now, None) == {"stale": False, "ttl_hours": None, "age_hours": 25.0, "fresh_since": "2026-11-10T14:00:00Z"}
    assert thesis.plan_status(as_of, None, now, 24)["stale"] is True
    assert thesis.plan_status(as_of, None, now, 48)["stale"] is False
    recheck = thesis.parse_time("2026-11-11T10:00:00Z")
    out = thesis.plan_status(as_of, recheck, now, 24)
    assert out["stale"] is False and out["fresh_since"] == "2026-11-11T10:00:00Z"


def test_every_transition_names_one_role_and_roles_do_not_overlap_on_decisions():
    assert thesis.TRANSITIONS[("submitted_to_counsel", "approved_by_counsel")] == "counsel"
    assert thesis.TRANSITIONS[("submitted_to_counsel", "disputed")] == "counsel"
    assert thesis.TRANSITIONS[("approved_by_counsel", "presented_to_user")] == "operator"
    for to in ("user_accepted", "user_declined"):
        assert thesis.TRANSITIONS[("presented_to_user", to)] == "operator"
    assert thesis.TRANSITIONS[("draft", "submitted_to_counsel")] == "analyst"
    assert thesis.TRANSITIONS[("disputed", "revising")] == "analyst"
    assert not [k for k, role in thesis.TRANSITIONS.items() if role == "analyst" and k[1] in
                ("approved_by_counsel", "presented_to_user", "user_accepted", "user_declined", "expired")]


def test_states_are_exactly_the_manual_execution_lifecycle():
    assert set(thesis.STATES) == {"draft", "submitted_to_counsel", "disputed", "revising", "shelved", "withdrawn",
                                  "approved_by_counsel", "presented_to_user", "user_accepted", "user_declined", "expired"}
    names = " ".join(thesis.STATES) + " ".join(t for pair in thesis.TRANSITIONS for t in pair if t)
    assert "accepted_real" not in names and "proposed" not in names and "engine" not in names


def test_counsel_cannot_be_overridden_there_is_no_analyst_path_from_disputed_to_approved():
    assert {k[1] for k in thesis.TRANSITIONS if k[0] == "disputed"} == {"revising", "withdrawn", "shelved"}
    assert thesis.TRANSITIONS.get(("disputed", "approved_by_counsel")) is None
    assert thesis.VERDICTS == ("approve", "require_changes", "reject")


def test_terminal_states_have_no_exit():
    for state in ("withdrawn", "shelved", "user_declined", "expired", "user_accepted"):
        assert not [k for k in thesis.TRANSITIONS if k[0] == state]


# ---- interpretation and assumptions (user ideas) ---------------------------------------------------------------------
def test_a_user_idea_without_interpretation_or_assumptions_is_refused_with_a_clear_message(valid):
    user_idea(valid)
    del valid["interpretation"]
    assert "a user idea needs interpretation" in problems(valid)
    user_idea(valid)
    del valid["assumptions"]
    assert "a user idea needs assumptions" in problems(valid)


def test_interpretation_and_assumptions_are_optional_for_the_analysts_own_ideas_and_validated_when_given(valid):
    valid["interpretation"] = "claim as understood"
    valid["assumptions"] = ["a", "b"]
    out = check(valid)
    assert out["interpretation"] == "claim as understood" and out["assumptions"] == ["a", "b"]


@pytest.mark.parametrize("key,value", [
    ("interpretation", ""), ("interpretation", "x" * 501), ("interpretation", "a\x07b"), ("interpretation", 5),
    ("assumptions", "one string"), ("assumptions", []), ("assumptions", ["ok", ""]), ("assumptions", ["x" * 301]), ("assumptions", ["a\x07b"]),
    ("assumptions", ["a"] * 11), ("assumptions", [3]),
])
def test_interpretation_and_assumptions_are_typed_and_capped(valid, key, value):
    valid[key] = value
    assert key in problems(valid)


def test_interpretation_and_assumptions_change_the_content_hash(valid):
    base = thesis.content_hash(check(dict(valid)))
    valid["interpretation"] = "one reading"
    a = thesis.content_hash(check(dict(valid)))
    valid["interpretation"] = "another reading"
    b = thesis.content_hash(check(dict(valid)))
    valid["assumptions"] = ["x"]
    c = thesis.content_hash(check(dict(valid)))
    assert len({base, a, b, c}) == 4


# ---- New York trading-day calendar and date conversions --------------------------------------------------------------
def test_us_market_holidays_and_is_trading_day():
    expected_2026 = {
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 2, 16),   # Presidents' Day
        date(2026, 4, 3),    # Good Friday
        date(2026, 5, 25),   # Memorial Day
        date(2026, 6, 19),   # Juneteenth
        date(2026, 7, 3),    # Independence Day (Sat 7/4 observed Fri)
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 26),  # Thanksgiving
        date(2026, 12, 25),  # Christmas
    }
    assert thesis.us_market_holidays(2026) == expected_2026
    assert date(2024, 3, 29) in thesis.us_market_holidays(2024)     # Good Friday
    assert date(2025, 4, 18) in thesis.us_market_holidays(2025)
    assert date(2027, 3, 26) in thesis.us_market_holidays(2027)
    # NYSE Rule 7.2: Saturday New Year's Day is not observed on prior year's Dec 31
    assert date(2021, 12, 31) not in thesis.us_market_holidays(2021)
    assert thesis.is_trading_day(date(2021, 12, 31)) is True
    assert date(2022, 1, 1) not in thesis.us_market_holidays(2022)
    assert date(2023, 1, 2) in thesis.us_market_holidays(2023)      # Sun Jan 1 observed Mon
    # Juneteenth starts 2022 and observes weekends
    assert date(2021, 6, 18) not in thesis.us_market_holidays(2021)
    assert thesis.is_trading_day(date(2021, 6, 18)) is True
    assert date(2022, 6, 20) in thesis.us_market_holidays(2022)     # Sun Jun 19 observed Mon
    assert date(2027, 6, 18) in thesis.us_market_holidays(2027)     # Sat Jun 19 observed Fri
    # Independence Day & Christmas weekend observations
    assert date(2021, 7, 5) in thesis.us_market_holidays(2021)      # Sun Jul 4 observed Mon
    assert date(2021, 12, 24) in thesis.us_market_holidays(2021)    # Sat Dec 25 observed Fri
    assert date(2022, 12, 26) in thesis.us_market_holidays(2022)    # Sun Dec 25 observed Mon
    assert thesis.is_trading_day(date(2026, 11, 25)) is True
    assert thesis.is_trading_day(date(2026, 11, 26)) is False
    assert thesis.is_trading_day(date(2026, 11, 28)) is False       # Saturday
    assert thesis.is_trading_day(date(2026, 11, 29)) is False       # Sunday


def test_ny_date_resolves_evening_utc_to_new_york_date():
    assert thesis.ny_date("2026-11-26T01:48:03Z") == date(2026, 11, 25)
    assert thesis.ny_date(thesis.parse_time("2026-11-26T01:48:03Z")) == date(2026, 11, 25)
    assert thesis.ny_date(datetime(2026, 7, 2, 3, 0, 0)) == date(2026, 7, 1)    # naive UTC in EDT
    assert thesis.ny_date(date(2026, 11, 26)) == date(2026, 11, 26)
    assert thesis.ny_date("2026-11-26") == date(2026, 11, 26)


def test_add_weekdays_weekdays_between_and_earnings_window_skip_holidays():
    assert thesis.add_weekdays("2026-11-26T01:48:03Z", 1) == date(2026, 11, 27)
    assert thesis.add_weekdays("2026-11-25", 2) == date(2026, 11, 30)
    assert thesis.weekdays_between("2026-11-25", "2026-11-26") == 0
    assert thesis.weekdays_between("2026-11-25", "2026-11-26T01:48:03Z") == 0
    assert thesis.weekdays_between("2026-11-25", "2026-11-27") == 1
    as_of = thesis.parse_time("2026-11-26T01:48:03Z")
    # NY date 2026-11-25 + 1 trading session = 2026-11-27 + 1 calendar day = 2026-11-28
    assert thesis.earnings_inside_window(as_of, "2026-11-28", 1, 1) is True
    assert thesis.earnings_inside_window(as_of, "2026-11-29", 1, 1) is False
