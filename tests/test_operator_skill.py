"""(v2.0) The `operator` skill: frontmatter only here; its v1.4 command, honesty and flow tests were replaced by tests/finn/test_operator_workspace.py.
Originally: frontmatter, commands that parse with the real CLI and stay inside the operator profile, the honesty rules, the Registrar fill command."""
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














