"""Unit tests for `finn man [TOPIC]` and `finn --help` mention."""
import pytest

from finn import cli, man
from finn_helpers import finn

pytestmark = pytest.mark.unit


def test_man_overview_covers_groups_roles_consent_and_paper_gate():
    code, out, err = finn("man")
    assert code == 0 and err == ""
    for group in ("status", "submit", "submissions", "fit", "size", "ticker", "list", "news", "predictor", "scores", "mcp"):
        assert group in out, group
    assert "FINN_AGENT_ROLE=operator" in out
    assert "--consent yes" in out
    assert "paper only" in out.lower()


@pytest.mark.parametrize("topic", list(man.VALID_TOPICS) + ["scores", "STATUS"])
def test_man_valid_topics(topic):
    code, out, err = finn("man", topic)
    assert code == 0 and err == ""
    assert len(out.strip()) > 40


def test_man_unknown_topic_exits_nonzero_with_valid_topics():
    code, out, err = finn("man", "no-such-topic")
    assert code != 0 and out == ""
    assert "no-such-topic" in err
    for topic in man.VALID_TOPICS:
        assert topic in err, topic


def test_help_mentions_man():
    help_text = cli.build_parser().format_help()
    assert "man" in help_text
    assert "finn man" in help_text
