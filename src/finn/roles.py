"""The command matrix of agent-interface.md section 3, in ONE place: the CLI gate (FINN_AGENT_ROLE), the generated host permissions and the tests
all read this table (change a role's commands in all three together). The label is not authentication (WR12): the host's own prompt is the enforcement.
Unset or unknown role fails closed to the least-privileged role (operator-tools.md O4, proposed)."""

LEAST = "reader"
GROUPS = {
    "reader": {"status", "fit", "size", "mcp"},
    "operator": {"status", "fit", "size", "mcp", "submit", "ticker request", "list add", "list rm", "submissions poll"},
    "scheduler": {"submissions poll"},                       # W11
    "person": {"status", "fit", "size", "mcp", "submit", "ticker request", "list add", "list rm", "submissions poll", "agent-check"},
    # The Server owner's own shell (R12, E5): `finn user` drives the services' local token CLIs. No agent role holds it and the generated host permissions deny it.
    "owner": {"user add", "user revoke", "user rotate", "user list", "user audit"},
}
# Commands that write to the Server or the Registrar's approval log: host ASK (WR12) and the approval row first.
WRITES = frozenset({"submit", "ticker request", "list add", "list rm"})
# Every `finn` command: a word or two. `submissions poll` is a read of the Server and a write to W7/W6 only (Y, no ask).
COMMANDS = frozenset().union(*GROUPS.values())


def role_from_env(env):
    r = env.get("FINN_AGENT_ROLE")
    return r if r in GROUPS else LEAST


def allows(role, command):
    return command in GROUPS.get(role, GROUPS[LEAST])
