"""WR12: each role has its own command group; groups never merge; FINN_AGENT_ROLE unset fails closed to the least-privileged role (O4)."""
import pytest

from finn import roles
from finn_helpers import finn

from finn_fixtures import FakeServer, fhome, server  # noqa: F401  (fixtures)

pytestmark = pytest.mark.unit


def test_groups_are_fixed_and_least_privileged_is_the_default():
    assert roles.role_from_env({}) == "reader"
    assert roles.role_from_env({"FINN_AGENT_ROLE": "nonsense"}) == "reader"
    assert roles.GROUPS["reader"] == {"status", "fit", "size", "mcp"}
    assert "submit" not in roles.GROUPS["reader"] and "submit" in roles.GROUPS["operator"]
    assert "list add" in roles.GROUPS["operator"] and "list add" not in roles.GROUPS["reader"]
    assert "list rm" in roles.WRITES
    assert roles.GROUPS["scheduler"] == {"submissions poll"}
    assert "agent-check" in roles.GROUPS["person"] and "agent-check" not in roles.GROUPS["operator"]


def test_unset_role_refuses_a_write(fhome, server):
    code, out, err = finn("submit", "NVDA", "--said", "NVDA", "--consent", "yes")
    assert code == 1 and "role" in err and server.requests == []


def test_scheduler_cannot_submit(fhome, server, monkeypatch):
    monkeypatch.setenv("FINN_AGENT_ROLE", "scheduler")
    assert finn("submit", "NVDA", "--said", "NVDA", "--consent", "yes")[0] == 1 and server.requests == []
