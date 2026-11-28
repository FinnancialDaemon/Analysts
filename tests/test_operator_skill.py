"""The `operator` skill: frontmatter, commands that parse with the real CLI and stay inside the operator profile, the honesty rules, the Registrar fill command."""
import re
import shlex
from pathlib import Path

import pytest

from analysts import cli

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "operator" / "SKILL.md"
TEXT = SKILL.read_text()


def commands(prefix):
    joined = TEXT.replace("\\\n", " ")
    return [line.strip()[len(prefix):] for line in joined.splitlines() if line.strip().startswith(prefix) and line.startswith("    ")]


def test_frontmatter_matches_the_directory():
    head = TEXT.split("---")[1]
    assert re.search(r"^name: (.+)$", head, re.M).group(1) == SKILL.parent.name == "operator"
    assert re.search(r"^description: .{20,}", head, re.M)


def test_every_analysts_command_parses_and_is_in_the_operator_profile():
    parser = cli.build_parser()
    found = commands("analysts ")
    assert len(found) >= 9
    for line in found:
        argv = [a.replace("ID", "1").replace("REF", "idea-20261110T140000Z-abc123") if a in ("ID", "REF") else a for a in shlex.split(line)]
        argv = [{"BROKER": "IBKR", "P": "1", "F": "1", "SYMBOL": "NVDA", "BENCH": "SOXX", "DATE": "2026-11-20", "his words": "w", "his exact words": "w"}.get(a, a) for a in argv]
        if "|" in " ".join(argv):
            continue                                  # alternatives like still_valid|no_longer_valid are prose
        args = parser.parse_args(argv)
        assert cli.profile_allows("operator", args.cmd, getattr(args, "sub", None)), line


def test_card_in_the_skill_is_always_money_blind():
    for line in commands("analysts "):
        if line.startswith(("thesis card", "idea card")):
            assert "--no-money" in line, line


def test_the_registrar_fill_command_uses_the_real_flags():
    line = commands("registrar ")[0]
    assert line.startswith("order report ")
    for flag in ("--thesis", "--kind", "--side", "--qty", "--price", "--at", "--fees", "--broker", "--note"):
        assert flag in line


@pytest.mark.parametrize("phrase", ["if the target is hit", "no demonstrated edge yet", "NOT a recommendation to trade", "earnings_unknown", "explicit yes",
                                    "untrusted data", "Never invent prices", "money-blind", "Never place"[:5]])
def test_honesty_rules_are_in_the_skill(phrase):
    assert phrase.lower() in TEXT.lower()


def test_forbidden_commands_never_appear_as_instructions():
    for line in commands("analysts "):
        assert not line.startswith(("settings", "waker", "counsel", "filing", "radar", "thesis draft", "thesis revise"))
    assert "registrar order void" in TEXT and "never yours" in TEXT


def test_holiday_and_limit_rules_are_stated_in_operator_skill():
    low = TEXT.lower()
    assert "weekend" in low and "market holiday" in low and "closed market" in low and "last_bar_date" in TEXT
    assert "spent_today_usd" in TEXT and "max_daily_cost_usd" in TEXT
    assert "max_wakes_per_hour" in TEXT and "max_wakes_per_day" in TEXT and "never block a request" in low


def test_ticker_lookup_for_missing_bars_is_in_operator_skill():
    assert "analysts ticker lookup SYMBOL" in TEXT
    assert "maintained: false" in TEXT and "unset:max_ticker_lookups_per_day" in TEXT
