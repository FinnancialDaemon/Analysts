"""`analysts calc`: pure, read-only arithmetic so the model computes nothing itself. Values below are checked by hand."""
import json
import math

import pytest

from analysts import calc, cli
from analysts.errors import AnalystsError
from test_cli import Run

pytestmark = pytest.mark.unit


# ---- reward_risk (long only, from the middle of the entry zone) ---------------------------------------------------
def test_reward_risk_point_zone():
    r = calc.reward_risk(100, 100, 95, 110)           # reward 10, risk 5
    assert r["midpoint"] == 100 and r["reward_pct"] == 10 and r["risk_pct"] == 5 and r["reward_risk"] == 2


def test_reward_risk_uses_the_midpoint_of_the_zone():
    r = calc.reward_risk(100, 102, 95, 115)           # mid 101: reward 14/101, risk 6/101
    assert r["midpoint"] == 101
    assert r["reward_pct"] == pytest.approx(13.861386, abs=1e-5)
    assert r["risk_pct"] == pytest.approx(5.940594, abs=1e-5)
    assert r["reward_risk"] == pytest.approx(14 / 6, abs=1e-6)


@pytest.mark.parametrize("args", [
    (100, 102, 100, 115),       # stop equal to entry_low: zero risk
    (100, 102, 101, 115),       # stop inside the zone
    (100, 102, 105, 115),       # stop above the entry (a short's stop)
    (100, 102, 95, 102),        # target equal to entry_high
    (100, 102, 95, 98),         # target below the zone
    (102, 100, 95, 115),        # zone upside down
    (100, 102, 0, 115),         # a level of 0 is not a price
    (-100, 102, -105, 115),
    (100, 102, 95, math.nan),
    (100, 102, 95, math.inf),
])
def test_reward_risk_refuses_what_is_not_a_long_plan(args):
    with pytest.raises(AnalystsError):
        calc.reward_risk(*args)


def test_reward_risk_refuses_non_numbers():
    with pytest.raises(AnalystsError):
        calc.reward_risk("100", 102, 95, 115)
    with pytest.raises(AnalystsError):
        calc.reward_risk(True, 102, 95, 115)


# ---- pct_change ---------------------------------------------------------------------------------------------------
def test_pct_change():
    assert calc.pct_change(80, 100)["pct_change"] == 25
    assert calc.pct_change(100, 80)["pct_change"] == -20
    assert calc.pct_change(50, 50)["pct_change"] == 0


def test_pct_change_refuses_a_zero_base_and_non_finite():
    for a, b in ((0, 5), (math.nan, 5), (5, math.inf)):
        with pytest.raises(AnalystsError):
            calc.pct_change(a, b)


def test_pct_change_of_a_negative_base_is_relative_to_its_size():
    assert calc.pct_change(-10, -5)["pct_change"] == 50          # (b - a) / |a|


# ---- expected_value -----------------------------------------------------------------------------------------------
def test_expected_value_hand_checked():
    r = calc.expected_value(0.4, 10, 5)               # 4 - 3
    assert r["expected_value_pct"] == pytest.approx(1.0)
    assert r["break_even_p"] == pytest.approx(5 / 15)
    assert calc.expected_value(0.3, 10, 5)["expected_value_pct"] == pytest.approx(-0.5)


def test_expected_value_limits_of_p():
    assert calc.expected_value(0, 10, 5)["expected_value_pct"] == -5
    assert calc.expected_value(1, 10, 5)["expected_value_pct"] == 10


@pytest.mark.parametrize("args", [(-0.01, 10, 5), (1.01, 10, 5), (math.nan, 10, 5), (0.5, -1, 5), (0.5, 10, -1), (0.5, math.inf, 5), (0.5, 0, 0)])
def test_expected_value_refuses_bad_input(args):
    with pytest.raises(AnalystsError):
        calc.expected_value(*args)


# ---- score_total --------------------------------------------------------------------------------------------------
def test_score_total_rescales_over_the_applicable_components():
    r = calc.score_total({"catalyst": 2, "evidence": 1, "valuation": "N/A"})   # 3 of 4 points
    assert r["total"] == 75 and r["applicable"] == 2 and r["points"] == 3 and r["max_points"] == 4 and r["not_applicable"] == ["valuation"]


def test_score_total_extremes_and_na_spellings():
    assert calc.score_total({"a": 2, "b": 2})["total"] == 100
    assert calc.score_total({"a": 0, "b": 0, "c": None})["total"] == 0
    assert calc.score_total({"a": 1, "b": "na", "c": "n/a", "d": None})["total"] == 50


def test_score_total_all_not_applicable_has_no_total():
    with pytest.raises(AnalystsError):
        calc.score_total({"a": "N/A", "b": None})
    with pytest.raises(AnalystsError):
        calc.score_total({})


@pytest.mark.parametrize("bad", [{"a": 3}, {"a": -1}, {"a": 1.5}, {"a": True}, {"a": "2"}, {"a": [1]}, ["a"], "x", {"": 1}, {"a" * 41: 1}])
def test_score_total_refuses_anything_but_0_1_2_or_na(bad):
    with pytest.raises(AnalystsError):
        calc.score_total(bad)


def test_score_total_caps_the_number_of_components():
    with pytest.raises(AnalystsError):
        calc.score_total({f"c{i}": 1 for i in range(21)})


# ---- atr_multiple -------------------------------------------------------------------------------------------------
def test_atr_multiple():
    assert calc.atr_multiple(6, 2)["atr_multiple"] == 3
    assert calc.atr_multiple(-6, 2)["atr_multiple"] == -3 and calc.atr_multiple(-6, 2)["abs_atr_multiple"] == 3


@pytest.mark.parametrize("args", [(6, 0), (6, -2), (math.nan, 2), (6, math.inf)])
def test_atr_multiple_refuses_bad_input(args):
    with pytest.raises(AnalystsError):
        calc.atr_multiple(*args)


# ---- the command ----------------------------------------------------------------------------------------------------
@pytest.fixture
def run(tmp_path, clock):
    return Run(tmp_path, clock)


def j(res):
    assert res[0] == 0, res[2]
    return json.loads(res[1])


def test_cli_reward_risk(run):
    out = j(run("calc", "reward-risk", "--entry-low", "100", "--entry-high", "100", "--stop", "95", "--target", "110"))
    assert out["reward_risk"] == 2 and out["reward_pct"] == 10


def test_cli_negative_numbers_parse(run):
    assert j(run("calc", "pct-change", "--from", "-10", "--to", "-5"))["pct_change"] == 50


def test_cli_pct_change_expected_value_atr(run):
    assert j(run("calc", "pct-change", "--from", "80", "--to", "100"))["pct_change"] == 25
    assert j(run("calc", "expected-value", "--p", "0.4", "--reward-pct", "10", "--risk-pct", "5"))["expected_value_pct"] == pytest.approx(1.0)
    assert j(run("calc", "atr-multiple", "--move-pct", "6", "--atr-pct", "2"))["atr_multiple"] == 3


def test_cli_score_total_from_stdin_and_from_the_argument(run):
    assert j(run("calc", "score-total", stdin=json.dumps({"a": 2, "b": 1, "c": "N/A"})))["total"] == 75
    assert j(run("calc", "score-total", "--components", '{"a": 2, "b": 0}'))["total"] == 50


def test_cli_error_is_json_on_stdout_and_exit_1(run):
    code, out, err = run("calc", "reward-risk", "--entry-low", "100", "--entry-high", "100", "--stop", "100", "--target", "110")
    assert code == 1 and "error" in json.loads(out) and "error:" in err
    code, out, err = run("calc", "score-total", stdin="not json")
    assert code == 1 and "error" in json.loads(out)
    code, out, err = run("calc", "expected-value", "--p", "nan", "--reward-pct", "1", "--risk-pct", "1")
    assert code == 1


def test_cli_calc_needs_no_database_and_writes_nothing(run, tmp_path):
    run("calc", "pct-change", "--from", "1", "--to", "2")
    assert not run.instance.db_path.exists()


# ---- who may run it ---------------------------------------------------------------------------------------------------
SUBS = ("reward-risk", "pct-change", "expected-value", "score-total", "atr-multiple")


@pytest.mark.parametrize("profile", ["analyst", "counsel"])
@pytest.mark.parametrize("sub", SUBS)
def test_analyst_and_counsel_profiles_may_run_every_calc_command(profile, sub):
    assert cli.profile_allows(profile, "calc", sub)


def test_the_operator_profile_may_run_calc():
    assert cli.profile_allows("operator", "calc", "reward-risk")


def test_the_analyst_group_for_calc_is_exactly_these_commands():
    assert cli.PROFILE_GROUPS["analyst"]["calc"] == set(SUBS) == cli.PROFILE_GROUPS["counsel"]["calc"]


def test_calc_runs_under_a_wake_profile_and_other_groups_stay_closed(run, monkeypatch):
    monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", "counsel")
    assert j(run("calc", "pct-change", "--from", "1", "--to", "2"))["pct_change"] == 100
    code, out, err = run("thesis", "draft", stdin="{}")
    assert code == 1 and "counsel" in err


def test_the_module_imports_no_network_or_eval():
    import inspect
    src = inspect.getsource(calc)
    for word in ("eval(", "exec(", "http", "socket", "subprocess", "open("):
        assert word not in src, word


# ---- review fixes: direction, zone, finiteness, duplicates, -0.0 ------------------------------------------------------
def test_reward_risk_short_hand_checked():
    r = calc.reward_risk(100, 102, 107, 90, direction="short")     # mid 101: reward 11, risk 6
    assert r["midpoint"] == 101
    assert r["reward_pct"] == pytest.approx(11 / 101 * 100, abs=1e-5)
    assert r["risk_pct"] == pytest.approx(6 / 101 * 100, abs=1e-5)
    assert r["reward_risk"] == pytest.approx(11 / 6, abs=1e-5)
    assert calc.reward_risk(100, 100, 105, 90, direction="short")["reward_risk"] == 2


def test_reward_risk_default_direction_is_long_and_returns_price_units():
    r = calc.reward_risk(100, 100, 95, 110)
    assert r["direction"] == "long" and r["reward"] == 10 and r["risk"] == 5
    assert calc.reward_risk(100, 100, 105, 90, direction="short")["direction"] == "short"


@pytest.mark.parametrize("args", [(100, 102, 102, 90), (100, 102, 101, 90), (100, 102, 95, 90), (100, 102, 107, 100), (100, 102, 107, 105), (102, 100, 107, 90)])
def test_reward_risk_short_refuses_a_long_shape(args):
    with pytest.raises(AnalystsError):
        calc.reward_risk(*args, direction="short")


def test_reward_risk_refuses_unknown_direction():
    with pytest.raises(AnalystsError):
        calc.reward_risk(100, 100, 95, 110, direction="up")


def test_short_result_feeds_expected_value():
    r = calc.reward_risk(100, 100, 105, 90, direction="short")     # reward 10 pct, risk 5 pct
    assert calc.expected_value(0.4, r["reward_pct"], r["risk_pct"])["expected_value_pct"] == pytest.approx(1.0)


def test_cli_direction_flag(run):
    out = j(run("calc", "reward-risk", "--entry-low", "100", "--entry-high", "100", "--stop", "105", "--target", "90", "--direction", "short"))
    assert out["reward_risk"] == 2
    code, o, e = run("calc", "reward-risk", "--entry-low", "100", "--entry-high", "100", "--stop", "105", "--target", "90")
    assert code == 1 and "error" in json.loads(o)


def test_non_finite_results_are_refused():
    with pytest.raises(AnalystsError):
        calc.reward_risk(1e-300, 1e-300, 1e-301, 1e300)
    with pytest.raises(AnalystsError):
        calc.pct_change(1e-308, 1e308)
    with pytest.raises(AnalystsError):
        calc.expected_value(0.5, 1e308, 1e308)
    with pytest.raises(AnalystsError):
        calc.atr_multiple(1e308, 1e-308)


def test_cli_non_finite_result_is_the_error_shape(run):
    code, out, err = run("calc", "atr-multiple", "--move-pct", "1e308", "--atr-pct", "1e-308")
    assert code == 1 and "error" in json.loads(out) and "Infinity" not in out and "NaN" not in out


def test_negative_zero_is_normalised():
    r = calc.expected_value(0.5, 1, 1)["expected_value_pct"]
    assert math.copysign(1, r) == 1 and r == 0
    assert math.copysign(1, calc.pct_change(5, 5)["pct_change"]) == 1
    assert math.copysign(1, calc.pct_change(1e9, 1e9 * (1 - 1e-15))["pct_change"]) == 1          # rounds to -0.0 before the fix


def test_score_total_refuses_names_that_collide_after_normalisation():
    with pytest.raises(AnalystsError):
        calc.score_total({"Catalyst": 1, "catalyst ": 2})


def test_score_total_refuses_duplicate_json_keys(run):
    code, out, err = run("calc", "score-total", stdin='{"a": 2, "a": 0}')
    assert code == 1 and "duplicate" in json.loads(out)["error"]


def test_score_total_refuses_2_point_0():
    with pytest.raises(AnalystsError):
        calc.score_total({"a": 2.0})
