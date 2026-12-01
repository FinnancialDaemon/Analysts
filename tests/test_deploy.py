"""Deploy kit: portability, politics, config precedence, notify chain,
operator rendering. Bash against stubs in temp dirs; no network."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy_support import (LAUNCHERS, ROOT, pilot, write_env_file,
                            write_exec)  # noqa: F401

pytestmark = pytest.mark.unit

DEPLOY = ROOT / "deploy"
# the live masters (a copy of a real instance) are compared only on
# request: ANALYSTS_CHECK_MASTERS=1 and ANALYSTS_MASTERS_DIR=<dir>;
# no machine-specific path lives in the default run
OLD = Path(os.environ["ANALYSTS_MASTERS_DIR"]) \
    if os.environ.get("ANALYSTS_MASTERS_DIR") else None
SHELL = sorted(DEPLOY.rglob("*.sh"))
TEXT = [p for p in DEPLOY.rglob("*")
        if p.is_file() and p.suffix in (".sh", ".py", ".md", ".env",
                                        ".example", ".template")]
NAMES = ("analyst_launcher.sh", "counsel_launcher.sh", "counsel_run.py",
         "counsel_notools.md", "with_timeout.py", "dryrun_launcher.sh",
         "common.sh", "daily_after_close.sh", "launchers.env.example")


BASH = shutil.which("bash")


def sh(script, env, stdin="", *args):
    return subprocess.run([BASH, str(script), *args], input=stdin,
                          env=env, capture_output=True, text=True,
                          timeout=120)


# ---- portability ---------------------------------------------------------
def test_contract_files_exist():
    for n in NAMES:
        assert (LAUNCHERS / n).is_file(), n
    for n in ("CLAUDE.md", "README.md", "mcp.json.template"):
        assert (DEPLOY / "operator_workspace" / n).is_file(), n
    for n in ("render_operator.sh", "render_claude_mcp.sh", "README.md"):
        assert (DEPLOY / n).is_file(), n


@pytest.mark.parametrize("p", TEXT, ids=lambda p: p.name)
def test_no_user_paths_or_homebrew_only_code(p):
    t = p.read_text()
    assert "/Users/" not in t
    if p.suffix == ".sh":
        assert "brew " not in t
        for ln in t.splitlines():
            if "/opt/homebrew" in ln:
                assert ln.lstrip().startswith("export PATH=") or \
                    ln.lstrip().startswith("#"), ln


@pytest.mark.parametrize("p", TEXT, ids=lambda p: p.name)
def test_lf_endings(p):
    assert b"\r" not in p.read_bytes()


@pytest.mark.parametrize("p", SHELL, ids=lambda p: p.name)
def test_shell_syntax_and_shebang(p):
    assert subprocess.run(["bash", "-n", str(p)]).returncode == 0
    assert p.read_text().startswith("#!/usr/bin/env bash\n")
    assert os.access(p, os.X_OK)


def test_python_files_compile():
    for n in ("counsel_run.py", "with_timeout.py"):
        src = (LAUNCHERS / n).read_text()
        compile(src, n, "exec")
        assert src.startswith("#!/usr/bin/env python3")


def test_notools_copy_equals_the_agents_file():
    assert (LAUNCHERS / "counsel_notools.md").read_bytes() == \
        (ROOT / "agents" / "counsel_notools.md").read_bytes()


def test_live_masters_are_not_modified():
    if os.environ.get("ANALYSTS_CHECK_MASTERS") != "1":
        pytest.skip("set ANALYSTS_CHECK_MASTERS=1 and ANALYSTS_MASTERS_DIR "
                    "to compare the live masters")
    if OLD is None or not OLD.exists():
        pytest.skip("ANALYSTS_MASTERS_DIR is not set or does not exist")
    r = subprocess.run(["git", "-C", str(OLD), "status", "--porcelain",
                        "--", str(OLD)], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    assert r.stdout.strip() == "", r.stdout


# ---- the example file and the politics ----------------------------------
POLITICS = ("S7_ANALYST_MODEL", "S7_COUNSEL_MODEL",
            "S7_ANALYST_BUDGET_USD", "S7_TIMEOUT_S")


def example_values():
    out = {}
    for ln in (LAUNCHERS / "launchers.env.example").read_text().splitlines():
        if ln and not ln.startswith(("#", " ")) and "=" in ln:
            k, v = ln.split("=", 1)
            out[k] = v
    return out


def test_example_leaves_politics_empty_with_a_comment():
    vals = example_values()
    for k in POLITICS:
        assert vals[k] == "", k
    text = (LAUNCHERS / "launchers.env.example").read_text()
    assert "POLITICS" in text and "no default" in text
    for k in ("ANALYSTS_BIN", "REGISTRAR_BIN", "REGISTRAR_HOME",
              "REGISTRAR_SRC", "BUNDLES_DIR", "DATAFEEDER_URL",
              "S7_MCP_CONFIG", "S7_CLAUDE_BIN", "S7_AGY_BIN"):
        assert k in vals, k


def test_politics_have_no_default_in_code():
    for n in ("common.sh", "analyst_launcher.sh", "counsel_launcher.sh"):
        t = (LAUNCHERS / n).read_text()
        for k in POLITICS:
            assert not re.search(r"\$\{%s:?-[^}]" % k, t), (n, k)
    t = (LAUNCHERS / "counsel_run.py").read_text()
    assert '"S7_TIMEOUT_S", "1500"' not in t


@pytest.mark.parametrize("script,key", [
    ("analyst_launcher.sh", "S7_ANALYST_MODEL"),
    ("analyst_launcher.sh", "S7_ANALYST_BUDGET_USD"),
    ("analyst_launcher.sh", "S7_TIMEOUT_S"),
    ("counsel_launcher.sh", "S7_COUNSEL_MODEL"),
    ("counsel_launcher.sh", "S7_TIMEOUT_S"),
])
@pytest.mark.parametrize("how", ["absent", "empty"])
def test_missing_politics_exit_2_naming_key_and_file(pilot, script, key,
                                                     how):
    write_env_file(pilot["ah"], pilot["bin"], **{key: None if how ==
                                                  "absent" else ""})
    r = sh(LAUNCHERS / script, pilot["env"], "x\n")
    assert r.returncode == 2
    assert key in r.stderr
    assert str(pilot["ah"] / "config" / "launchers.env") in r.stderr
    assert not (pilot["rec"] / "claude.argv").exists()
    assert not (pilot["rec"] / "agy.argv").exists()


def test_no_env_file_at_all_exits_2(pilot):
    (pilot["ah"] / "config" / "launchers.env").unlink()
    r = sh(LAUNCHERS / "analyst_launcher.sh", pilot["env"], "x\n")
    assert r.returncode == 2 and "launchers.env" in r.stderr


def test_counsel_run_alone_refuses_without_a_timeout(pilot):
    env = dict(pilot["env"], S7_PILOT_HOME=str(pilot["ah"]))
    prompt = "thesis 7, version 1, content hash " + "a" * 64 + "\n"
    r = subprocess.run([sys.executable, str(LAUNCHERS / "counsel_run.py")],
                       input=prompt, env=env, capture_output=True,
                       text=True)
    assert r.returncode == 2
    assert not (pilot["rec"] / "agy.argv").exists()


def test_dryrun_needs_no_config(pilot):
    (pilot["ah"] / "config" / "launchers.env").unlink()
    r = sh(LAUNCHERS / "dryrun_launcher.sh", pilot["env"], "hi\n")
    assert r.returncode == 0


# ---- precedence ----------------------------------------------------------
def argv_of(pilot):
    return (pilot["rec"] / "claude.argv").read_text().split("\0")


def test_file_values_are_used(pilot):
    write_env_file(pilot["ah"], pilot["bin"], S7_ANALYST_MODEL="from-file",
                   S7_ANALYST_BUDGET_USD="0.75")
    r = sh(LAUNCHERS / "analyst_launcher.sh", pilot["env"], "x\n")
    assert r.returncode == 0, r.stderr
    a = argv_of(pilot)
    assert a[a.index("--model") + 1] == "from-file"
    assert a[a.index("--max-budget-usd") + 1] == "0.75"


def test_environment_wins_over_the_file(pilot):
    write_env_file(pilot["ah"], pilot["bin"], S7_ANALYST_MODEL="from-file")
    env = dict(pilot["env"], S7_ANALYST_MODEL="from-env")
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    a = argv_of(pilot)
    assert a[a.index("--model") + 1] == "from-env"


def test_empty_environment_does_not_override_the_file(pilot):
    env = dict(pilot["env"], S7_ANALYST_MODEL="")
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    a = argv_of(pilot)
    assert a[a.index("--model") + 1] == "model-a"


def test_old_s7_analysts_bin_override_wins(pilot):
    other = pilot["tmp"] / "other"
    other.mkdir()
    shutil.copy(pilot["bin"] / "analysts", other / "analysts")
    env = dict(pilot["env"], S7_ANALYSTS_BIN=str(other / "analysts"))
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    assert (pilot["rec"] / "claude.env").exists()
    path = json.loads((pilot["rec"] / "claude.env").read_text())
    assert "PATH" in path


def test_home_defaults_to_dot_analysts(pilot):
    env = {k: v for k, v in pilot["env"].items() if k != "ANALYSTS_HOME"}
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    assert (pilot["ah"] / "logs" / "launchers.log").exists()


def test_claude_bin_resolved_from_path_then_local_bin(pilot):
    env = dict(pilot["env"])
    env["PATH"] = f"{pilot['bin']}:/usr/bin:/bin"
    # found on PATH (stub claude is in bin)
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    (pilot["rec"] / "claude.argv").unlink()
    # not on PATH, found in ~/.local/bin
    local = pilot["home"] / ".local" / "bin"
    local.mkdir(parents=True)
    shutil.move(str(pilot["bin"] / "claude"), str(local / "claude"))
    assert sh(LAUNCHERS / "analyst_launcher.sh", env, "x\n").returncode == 0
    assert (pilot["rec"] / "claude.argv").exists()


# ---- daily_after_close: notify chain, config, nightly --------------------
TOOLS = ("bash", "date", "mkdir", "mv", "cp", "rm", "cat", "head", "tr", "wc",
         "dirname", "chmod", "mktemp", "basename", "python3", "env", "ls",
         "sed", "awk", "grep", "readlink", "cmp", "sleep", "uname")


def daily_env(tmp_path, notifiers=(), display=None, pg=True, feeder=True,
              nightly=True, **file_extra):
    home = tmp_path / "home"
    ah = home / ".analysts"
    stubs, tools = tmp_path / "stubs", tmp_path / "tools"
    for d in (stubs, tools, home):
        d.mkdir(parents=True, exist_ok=True)
    for t in TOOLS:
        p = shutil.which(t)
        if p and not (tools / t).exists():
            (tools / t).symlink_to(p)
    write_exec(stubs / "pg_isready", f"#!/usr/bin/env bash\n"
               f'echo "$@" >> "{tmp_path}/pg_args"\n'
               f"exit {0 if pg else 2}\n")
    write_exec(stubs / "curl", f"#!/usr/bin/env bash\n"
               f'echo "$@" >> "{tmp_path}/curl_args"\n'
               f"exit {0 if feeder else 7}\n")
    for n in notifiers:
        write_exec(stubs / n, f'#!/usr/bin/env bash\necho "{n} $*" >> '
                   f'"{tmp_path}/notified"\n')
    write_exec(stubs / "analysts",
               f'#!/usr/bin/env bash\necho "$@" >> "{tmp_path}/calls"\n')
    src = tmp_path / "regsrc"
    if nightly:
        write_exec(src / "scripts" / "nightly.sh",
                   f"#!/usr/bin/env bash\n"
                   f'echo "$REGISTRAR_HOME|$BUNDLES_DIR|$ANALYSTS_BIN|'
                   f'$REGISTRAR_BIN" > "{tmp_path}/nightly_ran"\n')
    vals = {"ANALYSTS_BIN": str(stubs / "analysts"),
            "REGISTRAR_BIN": "/x/registrar", "REGISTRAR_SRC": str(src),
            "REGISTRAR_HOME": "/x/reg", "BUNDLES_DIR": "/x/bundles"}
    vals.update(file_extra)
    (ah / "config").mkdir(parents=True)
    (ah / "config" / "launchers.env").write_text(
        "".join(f"{k}={v}\n" for k, v in vals.items()))
    env = {"HOME": str(home), "PATH": f"{stubs}:{tools}"}
    if display:
        env["DISPLAY"] = display
    return env, home


DAILY = LAUNCHERS / "daily_after_close.sh"


def test_notify_prefers_osascript(tmp_path):
    env, _ = daily_env(tmp_path, ("osascript", "notify-send"), ":0",
                       feeder=False)
    assert sh(DAILY, env).returncode != 0
    n = (tmp_path / "notified").read_text()
    assert n.startswith("osascript") and "notify-send" not in n


def test_notify_send_needs_a_display(tmp_path):
    env, _ = daily_env(tmp_path, ("notify-send",), ":0", feeder=False)
    sh(DAILY, env)
    assert "dependency down (datafeeder)" in \
        (tmp_path / "notified").read_text()
    other = tmp_path / "b"
    other.mkdir()
    env, home = daily_env(other, ("notify-send",), None, feeder=False)
    sh(DAILY, env)
    assert not (other / "notified").exists()


def test_notify_falls_back_to_the_log_line(tmp_path):
    env, home = daily_env(tmp_path, (), None, feeder=False)
    assert sh(DAILY, env).returncode != 0
    log = (home / ".analysts/logs/daily_after_close.log").read_text()
    assert "NOTIFY: radar not run: dependency down (datafeeder)" in log
    assert not (tmp_path / "notified").exists()


def test_daily_uses_config_for_url_and_nightly(tmp_path):
    env, home = daily_env(tmp_path, DATAFEEDER_URL="http://127.0.0.1:9999")
    r = sh(DAILY, env)
    assert r.returncode == 0, r.stderr
    assert "http://127.0.0.1:9999/v1/health" in \
        (tmp_path / "curl_args").read_text()
    got = (tmp_path / "nightly_ran").read_text().strip()
    assert got.startswith("/x/reg|/x/bundles|")
    assert got.endswith("|/x/registrar")


def test_daily_explicit_nightly_wins_over_src(tmp_path):
    env, home = daily_env(tmp_path, nightly=False)
    alt = tmp_path / "alt.sh"
    write_exec(alt, f'#!/usr/bin/env bash\necho alt > "{tmp_path}/alt"\n')
    env["REGISTRAR_NIGHTLY"] = str(alt)
    assert sh(DAILY, env).returncode == 0
    assert (tmp_path / "alt").exists()


def test_daily_without_a_nightly_script_fails_loudly(tmp_path):
    env, home = daily_env(tmp_path, nightly=False)
    r = sh(DAILY, env)
    assert r.returncode != 0
    log = (home / ".analysts/logs/daily_after_close.log").read_text()
    assert "nightly FAILED: no nightly script" in log


def test_daily_without_analysts_bin_exits_2(tmp_path):
    env, home = daily_env(tmp_path, ANALYSTS_BIN="/no/such/analysts")
    assert sh(DAILY, env).returncode == 2


def pg_args(tmp_path):
    return (tmp_path / "pg_args").read_text().splitlines()


def test_daily_pg_isready_names_its_target_by_default(tmp_path):
    env, _ = daily_env(tmp_path)
    assert sh(DAILY, env).returncode == 0
    assert pg_args(tmp_path) == ["-q -t 5 -h localhost -p 5432"]


def test_daily_pg_isready_uses_pghost_and_pgport_of_launchers_env(tmp_path):
    env, _ = daily_env(tmp_path, PGHOST="/tmp/pg-me", PGPORT="5433")
    assert sh(DAILY, env).returncode == 0
    assert pg_args(tmp_path) == ["-q -t 5 -h /tmp/pg-me -p 5433"]


def test_daily_pg_isready_port_alone_keeps_localhost(tmp_path):
    env, _ = daily_env(tmp_path, PGPORT="5440")
    assert sh(DAILY, env).returncode == 0
    assert pg_args(tmp_path) == ["-q -t 5 -h localhost -p 5440"]


def test_daily_pg_environment_wins_over_the_file(tmp_path):
    env, _ = daily_env(tmp_path, PGHOST="/tmp/from-file", PGPORT="5433")
    env.update(PGHOST="/tmp/from-env", PGPORT="5444")
    assert sh(DAILY, env).returncode == 0
    assert pg_args(tmp_path) == ["-q -t 5 -h /tmp/from-env -p 5444"]


def test_daily_pg_down_on_the_named_target_skips_nightly(tmp_path):
    env, home = daily_env(tmp_path, pg=False, PGHOST="/tmp/pg-me")
    assert sh(DAILY, env).returncode != 0
    assert "-h /tmp/pg-me" in pg_args(tmp_path)[0]
    assert not (tmp_path / "nightly_ran").exists()


def test_example_documents_the_optional_pg_keys_unset():
    t = (LAUNCHERS / "launchers.env.example").read_text()
    assert "#PGHOST=" in t and "#PGPORT=" in t
    assert "PGHOST" not in example_values()
    assert "PGPORT" not in example_values()


def test_daily_never_starts_postgres_or_feeders():
    t = DAILY.read_text()
    for bad in ("pg_ctl", "brew services", "systemctl", "pg_ctlcluster",
                "service postgresql", "datafeeder start"):
        assert bad not in t, bad
    assert "usr/lib/postgresql" in t and "osascript" in t
    assert "notify-send" in t


# ---- render_operator / render_claude_mcp ---------------------------------
RENDER = DEPLOY / "render_operator.sh"
BIN, AH = "/opt/a/.venv/bin/analysts", "/home/p/.analysts"


def render(dest, *extra, bin_=BIN, ah=AH):
    return subprocess.run(["bash", str(RENDER), str(dest), bin_, ah,
                           *extra], capture_output=True, text=True)


def test_render_operator_creates_the_workspace(tmp_path):
    d = tmp_path / "Operator"
    r = render(d)
    assert r.returncode == 0, r.stderr
    for n in ("CLAUDE.md", "README.md"):
        assert (d / n).read_bytes() == \
            (DEPLOY / "operator_workspace" / n).read_bytes()
    mcp = (d / ".mcp.json").read_text()
    assert "@@" not in mcp
    cfg = json.loads(mcp)["mcpServers"]["analysts"]
    assert cfg == {"command": BIN, "args": ["--home", AH, "mcp"]}
    assert (d / ".claude/settings.json").read_bytes() == \
        (ROOT / "agents/operator-settings.json").read_bytes()
    link = d / ".claude/skills/operator"
    assert link.is_symlink()
    assert os.readlink(link) == str(ROOT / "skills/operator")
    assert (link / "SKILL.md").is_file()
    assert not (d / ".claude/settings.local.json").exists()


def test_render_operator_is_idempotent(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    before = {p: p.stat().st_mtime_ns for p in d.rglob("*")
              if p.is_file()}
    assert render(d).returncode == 0
    after = {p: p.stat().st_mtime_ns for p in d.rglob("*")
             if p.is_file()}
    assert before == after


def test_render_operator_refuses_to_overwrite_and_shows_a_diff(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    (d / "CLAUDE.md").write_text("my own text\n")
    (d / "README.md").write_text("changed too\n")
    r = render(d)
    assert r.returncode == 1
    assert "my own text" in r.stderr and "---" in r.stderr
    assert "refused" in r.stderr
    assert (d / "CLAUDE.md").read_text() == "my own text\n"
    assert (d / "README.md").read_text() == "changed too\n"


def test_render_operator_refusal_writes_nothing_at_all(tmp_path):
    d = tmp_path / "Operator"
    d.mkdir()
    (d / "README.md").write_text("mine\n")
    assert render(d).returncode == 1
    assert not (d / "CLAUDE.md").exists()
    assert not (d / ".mcp.json").exists()


def test_render_operator_force_overwrites(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    (d / "CLAUDE.md").write_text("my own text\n")
    assert render(d, "--force").returncode == 0
    assert (d / "CLAUDE.md").read_bytes() == \
        (DEPLOY / "operator_workspace/CLAUDE.md").read_bytes()


def test_render_operator_changed_args_need_force(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    assert render(d, ah="/elsewhere").returncode == 1
    assert render(d, "--force", ah="/elsewhere").returncode == 0
    assert "/elsewhere" in (d / ".mcp.json").read_text()


def test_render_operator_wrong_link_is_refused(tmp_path):
    d = tmp_path / "Operator"
    (d / ".claude/skills").mkdir(parents=True)
    (d / ".claude/skills/operator").symlink_to("/somewhere/else")
    assert render(d).returncode == 1
    assert render(d, "--force").returncode == 0
    assert os.readlink(d / ".claude/skills/operator") == \
        str(ROOT / "skills/operator")


def test_render_operator_ampersand_in_a_path_is_literal(tmp_path):
    # bash 5.2+ treats & in a ${var//pat/repl} replacement as the match
    d = tmp_path / "Operator"
    r = render(d, bin_="/opt/a&b/.venv/bin/analysts",
               ah="/home/p&q/.analysts")
    assert r.returncode == 0, r.stderr
    cfg = json.loads((d / ".mcp.json").read_text())["mcpServers"]["analysts"]
    assert cfg == {"command": "/opt/a&b/.venv/bin/analysts",
                   "args": ["--home", "/home/p&q/.analysts", "mcp"]}
    assert "@@" not in (d / ".mcp.json").read_text()
    # and it stays idempotent with such a path
    assert render(d, bin_="/opt/a&b/.venv/bin/analysts",
                  ah="/home/p&q/.analysts").returncode == 0


def test_render_operator_check_clean_and_missing_write_nothing(tmp_path):
    d = tmp_path / "Operator"
    r = render(d, "--check")
    assert r.returncode == 0, r.stderr
    assert not d.exists()
    assert render(d).returncode == 0
    before = {p: p.stat().st_mtime_ns for p in d.rglob("*") if p.is_file()}
    r = render(d, "--check")
    assert r.returncode == 0 and "up to date" in r.stdout + r.stderr
    assert before == {p: p.stat().st_mtime_ns for p in d.rglob("*")
                      if p.is_file()}


def test_render_operator_check_conflict_prints_diff_exit_1(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    (d / "CLAUDE.md").write_text("my own text\n")
    (d / ".claude/skills/operator").unlink()
    r = render(d, "--check")
    assert r.returncode == 1
    out = r.stdout + r.stderr
    assert "my own text" in out and "---" in out
    assert (d / "CLAUDE.md").read_text() == "my own text\n"
    assert not (d / ".claude/skills/operator").exists()   # nothing repaired
    # --force does not turn --check into a writer
    r = render(d, "--check", "--force")
    assert r.returncode == 1
    assert (d / "CLAUDE.md").read_text() == "my own text\n"


def test_render_operator_check_wrong_link_is_a_conflict(tmp_path):
    d = tmp_path / "Operator"
    (d / ".claude/skills").mkdir(parents=True)
    (d / ".claude/skills/operator").symlink_to("/somewhere/else")
    assert render(d, "--check").returncode == 1
    assert os.readlink(d / ".claude/skills/operator") == "/somewhere/else"
    assert not (d / "CLAUDE.md").exists()


def test_render_operator_newline_in_a_path_is_refused(tmp_path):
    assert render(tmp_path / "y", ah="/a\nb").returncode == 2
    assert not (tmp_path / "y").exists()


def test_render_operator_usage_and_bad_paths(tmp_path):
    r = subprocess.run(["bash", str(RENDER), str(tmp_path / "x")],
                       capture_output=True, text=True)
    assert r.returncode == 2
    assert render(tmp_path / "y", bin_='/a"b').returncode == 2
    assert not (tmp_path / "y").exists()


def test_operator_settings_keep_the_deny_rules(tmp_path):
    d = tmp_path / "Operator"
    assert render(d).returncode == 0
    cfg = json.loads((d / ".claude/settings.json").read_text())
    assert cfg["env"]["ANALYSTS_WAKE_PROFILE"] == "operator"
    assert "Bash(analysts ticker lookup *)" in cfg["permissions"]["allow"]
    deny = cfg["permissions"]["deny"]
    for rule in ("Bash(analysts waker *)", "Bash(analysts counsel *)",
                 "Bash(analysts settings *)",
                 "Bash(analysts candidate review *)"):
        assert rule in deny, rule
    assert any("secrets" in x for x in deny)
    assert any(".token" in x for x in deny)


def test_operator_claude_md_keeps_the_rules():
    t = (DEPLOY / "operator_workspace/CLAUDE.md").read_text()
    for part in ("operator ideas", "outside the operator profile's "
                 "commands", "report list|show", "Todavía no",
                 "You never", "analysts ticker lookup SYMBOL"):
        assert part in t, part
    assert "wait_for" not in next(
        x for x in t.splitlines() if x.startswith("`analysts operator ideas"))


def test_render_claude_mcp(tmp_path):
    out = tmp_path / "sub" / "claude-mcp.json"
    r = subprocess.run(["bash", str(DEPLOY / "render_claude_mcp.sh"), BIN,
                        AH, str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    cfg = json.loads(out.read_text())
    assert list(cfg) == ["mcpServers"] and list(cfg["mcpServers"]) == \
        ["analysts"]
    assert cfg["mcpServers"]["analysts"] == {
        "command": BIN, "args": ["--home", AH, "mcp"]}
    assert "@@" not in out.read_text()
    r = subprocess.run(["bash", str(DEPLOY / "render_claude_mcp.sh"), BIN],
                       capture_output=True, text=True)
    assert r.returncode == 2


def test_template_has_exactly_the_two_placeholders():
    t = (DEPLOY / "operator_workspace/mcp.json.template").read_text()
    assert t.count("@@ANALYSTS_BIN@@") == 1
    assert t.count("@@ANALYSTS_HOME@@") == 1
    assert t.count("@@") == 4


# ---- style ---------------------------------------------------------------
def test_new_test_files_keep_lines_under_79_characters():
    for name in ("test_deploy.py", "deploy_support.py",
                 "test_ticker_lookup.py", "test_earnings_picks.py",
                 "test_earnings_decisions.py", "test_earnings_refresh.py"):
        text = (ROOT / "tests" / name).read_text().splitlines()
        for i, line in enumerate(text, 1):
            assert len(line) < 79, (name, i)
