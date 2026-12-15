"""install.sh and setup.sh: offline, in temp dirs, with a fake HOME. install.sh runs against a stub Python (no real pip, no network);
setup.sh runs the real `analysts` CLI against a temp home."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FAKE_PY = """#!/bin/sh
# stub python 3.12: logs every call; `-m venv DIR` makes DIR/bin/python as another stub
echo "$0 $*" >> "$STUB_LOG"
case "$1" in
  -c) echo "${STUB_VERSION:-3.12}" ;;
  -m) if [ "$2" = venv ]; then mkdir -p "$3/bin"; cp "$0" "$3/bin/python"; chmod +x "$3/bin/python"; fi ;;
esac
exit 0
"""
TOKEN = "an_SECRET_token_value_123"


def sh(args, cwd, env=None, stdin=None):
    e = {"PATH": "/usr/bin:/bin", **(env or {})}
    return subprocess.run(["bash", *map(str, args)], cwd=cwd, env=e, input=stdin, text=True, capture_output=True, timeout=120)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    for f in ("install.sh", "setup.sh", "requirements.lock", "requirements-mcp.lock"):
        shutil.copy(REPO / f, r / f)
    return r


@pytest.fixture
def stub(tmp_path):
    p = tmp_path / "fakepy" / "python3.12"
    p.parent.mkdir()
    p.write_text(FAKE_PY)
    p.chmod(0o755)
    return p


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "fakehome"
    home.mkdir()
    return {"HOME": str(home), "STUB_LOG": str(tmp_path / "stub.log")}


def log(env):
    p = Path(env["STUB_LOG"])
    return p.read_text().splitlines() if p.exists() else []


def test_scripts_are_valid_bash():
    for name in ("install.sh", "setup.sh"):
        assert subprocess.run(["bash", "-n", str(REPO / name)]).returncode == 0
        assert os.access(REPO / name, os.X_OK)
        assert "set -euo pipefail" in (REPO / name).read_text()
        assert not [x for x in (REPO / name).read_text().splitlines() if "sudo" in x and "never uses sudo" not in x
                    and "apt install" not in x and not x.lstrip().startswith("#")]


# ---- lock files ---------------------------------------------------------------------------------------------------
def _pins(name):
    return {m.group(1).lower(): m.group(2) for line in (REPO / name).read_text().splitlines()
            if (m := re.match(r"^([A-Za-z0-9_.-]+)==(\S+)$", line))}


def test_lock_files_hold_the_exact_pins_of_pyproject():
    import tomllib
    proj = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    wanted = list(proj["dependencies"]) + proj["optional-dependencies"]["mcp"] + proj["optional-dependencies"]["test"]
    locked = {**_pins("requirements.lock"), **_pins("requirements-mcp.lock")}
    for spec in wanted:
        name, version = spec.split("==")
        assert locked.get(name.lower()) == version, spec
    assert "mcp" in _pins("requirements-mcp.lock") and "mcp" not in _pins("requirements.lock")
    for name in ("requirements.lock", "requirements-mcp.lock"):          # every line is a pin or a comment: nothing floats
        for line in (REPO / name).read_text().splitlines():
            assert line.startswith("#") or re.match(r"^[A-Za-z0-9_.-]+==\S+$", line), line


# ---- install.sh ------------------------------------------------------------------------------------------------
def test_install_help_and_unknown_option(root, env):
    r = sh(["install.sh", "-h"], root, env)
    assert r.returncode == 0 and "--with-tests" in r.stdout and "--dry-run" in r.stdout and "--python" in r.stdout and "--no-mcp" in r.stdout
    r = sh(["install.sh", "--bogus"], root, env)
    assert r.returncode == 2 and "unknown option" in r.stderr
    assert sh(["install.sh", "--python"], root, env).returncode == 2


def test_install_missing_python_gives_hint(root, env, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("bash", "sh", "env", "dirname", "basename", "uname",
                 "mkdir", "rm", "cat", "sed", "grep", "tr", "head"):
        found = shutil.which(tool)
        if found:
            (bindir / tool).symlink_to(found)
    # PATH has no python3.12
    r = sh(["install.sh"], root, {**env, "PATH": str(bindir)})
    assert r.returncode == 1
    assert "brew install python@3.12" in r.stderr and "apt install python3.12" in r.stderr
    assert not (root / ".venv").exists()


def test_install_wrong_python_version(root, env, stub):
    r = sh(["install.sh", "--python", stub], root, {**env, "STUB_VERSION": "3.11"})
    assert r.returncode == 1 and "3.12 is required" in r.stderr and not (root / ".venv").exists()


def test_install_missing_lock_file(root, env, stub):
    (root / "requirements.lock").unlink()
    r = sh(["install.sh", "--python", stub], root, env)
    assert r.returncode == 1 and "requirements.lock not found" in r.stderr


def test_install_dry_run_changes_nothing(root, env, stub):
    r = sh(["install.sh", "--dry-run", "--python", stub], root, env)
    assert r.returncode == 0 and "dry run" in r.stdout and "requirements.lock" in r.stdout
    assert not (root / ".venv").exists()
    assert not any(" -m pip" in line or " -m venv" in line for line in log(env))


def test_install_steps_mcp_default_and_flags(root, env, stub):
    r = sh(["install.sh", "--python", stub], root, env)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "requirements-mcp.lock" in out and ".[mcp]" in out and "./setup.sh" in out
    assert out.index("requirements.lock") < out.index("requirements-mcp.lock") < out.index("install --disable-pip-version-check -q -e .") < out.index("pip check")
    assert "sudo" not in out and (root / ".venv/bin/python").exists()
    assert any(l.endswith(" -m pip check") for l in log(env))          # pip check really ran
    assert any("-r requirements.lock" in l for l in log(env)) and any("-r requirements-mcp.lock" in l for l in log(env))
    assert "test extra (use --with-tests)" in out.split("Left alone")[1]
    assert not Path(env["HOME"], ".analysts").exists()           # the data home is never created
    shutil.rmtree(root / ".venv")
    r = sh(["install.sh", "--python", stub, "--no-mcp", "--with-tests"], root, env)
    assert r.returncode == 0 and ".[test]" in r.stdout and ".[mcp" not in r.stdout and "test extra" not in r.stdout.split("Left alone")[1]
    assert "requirements-mcp.lock" not in r.stdout.split("Left alone")[0] and "MCP packages (--no-mcp)" in r.stdout
    shutil.rmtree(root / ".venv")
    r = sh(["install.sh", "--python", stub, "--with-tests"], root, env)
    assert ".[mcp,test]" in r.stdout


def test_install_missing_mcp_lock_is_an_error(root, env, stub):
    (root / "requirements-mcp.lock").unlink()
    r = sh(["install.sh", "--python", stub], root, env)
    assert r.returncode == 1 and "requirements-mcp.lock not found" in r.stderr
    assert sh(["install.sh", "--python", stub, "--no-mcp"], root, env).returncode == 0


def test_install_is_idempotent(root, env, stub):
    assert sh(["install.sh", "--python", stub], root, env).returncode == 0
    marker = root / ".venv/bin/python"
    marker.write_text(marker.read_text() + "# mine\n")          # a re-run must not recreate the venv
    before = log(env)
    r = sh(["install.sh", "--python", stub], root, env)
    assert r.returncode == 0 and ".venv exists: kept" in r.stdout
    assert "# mine" in marker.read_text()
    assert not [x for x in log(env)[len(before):] if " -m venv" in x]


def test_install_real_dry_run_with_the_real_python(root, env):
    """Not a stub: the real interpreter of this environment (3.12), --dry-run, nothing created."""
    r = sh(["install.sh", "--dry-run", "--python", sys.executable, "--with-tests"], root, env)
    assert r.returncode == 0, r.stderr
    assert "python: " in r.stdout and "(3.12)" in r.stdout and "dry run" in r.stdout
    assert f"+ {sys.executable} -m venv" in r.stdout and "-r requirements.lock" in r.stdout and ".[mcp,test]" in r.stdout
    assert not (root / ".venv").exists() and not Path(env["HOME"], ".analysts").exists()


# ---- setup.sh ---------------------------------------------------------------------------------------------------
@pytest.fixture
def ready(root):
    """A repo copy whose .venv/bin/{python,analysts} run this test environment's analysts."""
    b = root / ".venv" / "bin"
    b.mkdir(parents=True)
    (b / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (b / "analysts").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m analysts "$@"\n')
    for f in b.iterdir():
        f.chmod(0o755)
    return root


@pytest.fixture
def senv(env):
    return {**env, "PYTHONPATH": str(REPO / "src")}


def cli(ready, senv, home, *args, **kw):
    return sh(["setup.sh", "--home", home, *args], ready, senv, **kw)


def mode(p):
    return stat.S_IMODE(Path(p).stat().st_mode)


def test_setup_requires_install(root, senv, tmp_path):
    r = sh(["setup.sh", "--home", tmp_path / "h", "--non-interactive"], root, senv)
    assert r.returncode == 1 and "install.sh" in r.stderr and not (tmp_path / "h").exists()


def test_setup_help_and_unknown(ready, senv):
    out = sh(["setup.sh", "-h"], ready, senv).stdout
    for flag in ("--home", "--instance", "--non-interactive", "--register-mcp", "--register-mcp-run"):
        assert flag in out
    r = sh(["setup.sh", "--nope"], ready, senv)
    assert r.returncode == 2 and "unknown option" in r.stderr


def test_setup_prepares_home_notes_and_db(ready, senv, tmp_path):
    home = tmp_path / "h"
    r = cli(ready, senv, home, "--non-interactive")
    assert r.returncode == 0, r.stdout + r.stderr
    for d in (home, home / "secrets", home / "notes"):
        assert d.is_dir() and mode(d) == 0o700, d
    db = home / "instances" / "default" / "analysts.db"
    assert db.exists() and mode(db) == 0o600
    assert not list((home / "secrets").iterdir())                      # no token is ever created
    assert "Questions" not in r.stderr and "Print the command" not in r.stderr    # non-interactive asks nothing


def test_setup_sets_no_politics_and_changes_no_setting(ready, senv, tmp_path):
    home = tmp_path / "h"
    assert cli(ready, senv, home, "--non-interactive", "--instance", "paper").returncode == 0
    shown = subprocess.run([str(ready / ".venv/bin/analysts"), "--home", str(home), "--instance", "paper", "settings", "show"],
                           env={"PATH": "/usr/bin:/bin", **senv}, capture_output=True, text=True).stdout
    assert all(v in (None, {}) for v in json.loads(shown).values())          # no default adopted
    st = subprocess.run([str(ready / ".venv/bin/analysts"), "--home", str(home), "--instance", "paper", "waker", "status"],
                        env={"PATH": "/usr/bin:/bin", **senv}, capture_output=True, text=True).stdout
    s = json.loads(st)
    assert s["rules"] == 0 and s["launcher_set"] is False and s["lens_set"] is False and s["running"] is False


def test_setup_prints_the_politics_and_token_commands(ready, senv, tmp_path):
    home = tmp_path / "h"
    r = cli(ready, senv, home, "--non-interactive", "--instance", "paper")
    out = r.stdout
    for part in ("settings set debounce_seconds", "max_wakes_per_hour", "max_wakes_per_day", "wake_cost_cents", "max_daily_cost_usd",
                 "max_counsel_rounds", "waker rules add", "waker launcher set --", "waker lens set", "NOTHING WAKES",
                 f"eventhub --instance local tokens create waker --scopes read,ack --ttl 30d --file {home}/secrets/waker.token",
                 f"eventhub --instance local tokens create analysts --scopes read --ttl 30d --file {home}/secrets/eventhub.token",
                 f"eventhub --instance local tokens create eventhub-manual --scopes publish --source manual --ttl 30d --file {home}/secrets/eventhub-manual.token",
                 f"datafeeder tokens create analysts --ttl 30d --file {home}/secrets/datafeeder.token",
                 f"newsfeeder tokens create analysts --ttl 30d --file {home}/secrets/newsfeeder.token",
                 f"--home {home} --instance paper waker run --token-file {home}/secrets/waker.token", "waker scan"):
        assert part in out, part
    assert out.count("[missing]") == 5
    assert not (home / "secrets" / "waker.token").exists()             # printed, never created


def test_setup_never_reads_prints_or_overwrites_a_token_file(ready, senv, tmp_path):
    home = tmp_path / "h"
    (home / "secrets").mkdir(parents=True)
    for n in ("waker", "eventhub", "datafeeder", "newsfeeder", "eventhub-manual"):
        (home / "secrets" / f"{n}.token").write_text(TOKEN + n)
        (home / "secrets" / f"{n}.token").chmod(0o600)
    r = cli(ready, senv, home, "--non-interactive", "--register-mcp")
    assert r.returncode == 0 and TOKEN not in r.stdout + r.stderr
    assert r.stdout.count("[present]") == 5 and "[missing]" not in r.stdout
    assert (home / "secrets" / "waker.token").read_text() == TOKEN + "waker"
    assert mode(home / "secrets" / "waker.token") == 0o600


def test_setup_keeps_an_existing_home_and_is_rerunnable(ready, senv, tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    home.chmod(0o755)
    (home / "notes").mkdir()
    (home / "notes" / "idea.md").write_text("mine")
    r = cli(ready, senv, home, "--non-interactive")
    assert r.returncode == 0 and "has mode 755" in r.stdout and mode(home) == 0o755       # warned, not changed
    assert (home / "notes" / "idea.md").read_text() == "mine"
    a = subprocess.run([str(ready / ".venv/bin/analysts"), "--home", str(home), "settings", "set", "min_sample_n", "30"],
                       env={"PATH": "/usr/bin:/bin", **senv}, capture_output=True, text=True)
    assert a.returncode == 0
    assert cli(ready, senv, home, "--non-interactive").returncode == 0                      # a re-run keeps the person's setting
    shown = subprocess.run([str(ready / ".venv/bin/analysts"), "--home", str(home), "settings", "show"],
                           env={"PATH": "/usr/bin:/bin", **senv}, capture_output=True, text=True).stdout
    assert json.loads(shown)["min_sample_n"] == 30


def test_setup_home_follows_the_environment(ready, senv, tmp_path):
    base = tmp_path / "base"
    r = sh(["setup.sh", "--non-interactive"], ready, {**senv, "ANALYSTS_HOME": str(base)})
    assert r.returncode == 0 and (base / "instances" / "default" / "analysts.db").exists()
    r = sh(["setup.sh", "--non-interactive"], ready, senv)
    assert (Path(senv["HOME"]) / ".analysts" / "notes").is_dir()


@pytest.mark.parametrize("args", [["--instance", "Bad Name"], ["--instance", "9x"], ["--instance", "a" * 21]])
def test_setup_rejects_bad_input_without_any_change(ready, senv, tmp_path, args):
    home = tmp_path / "h"
    r = cli(ready, senv, home, "--non-interactive", *args)
    assert r.returncode == 2 and "--instance" in r.stderr and "nothing was changed" in r.stderr
    assert not home.exists()


def test_setup_refuses_a_home_that_is_a_file(ready, senv, tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    r = cli(ready, senv, f, "--non-interactive")
    assert r.returncode == 2 and "not a directory" in r.stderr


def test_setup_register_mcp_prints_command(ready, senv, tmp_path):
    home = tmp_path / "h"
    r = cli(ready, senv, home, "--non-interactive", "--instance", "paper", "--register-mcp")
    assert r.returncode == 0, r.stderr
    line = next(x for x in r.stdout.splitlines() if x.startswith("command: claude mcp add analysts --"))
    assert line == f"command: claude mcp add analysts -- {ready}/.venv/bin/analysts --home {home} --instance paper mcp"
    assert "--token-file" not in line                                   # tokens default to <home>/secrets/<service>.token


def test_setup_register_mcp_runs_claude_only_when_asked(ready, senv, tmp_path):
    home = tmp_path / "h"
    fake = tmp_path / "bin"
    fake.mkdir()
    claude_log = tmp_path / "claude.log"
    (fake / "claude").write_text(f'#!/bin/sh\necho "$@" >> {claude_log}\n')
    (fake / "claude").chmod(0o755)
    env = {**senv, "PATH": f"{fake}:/usr/bin:/bin"}
    r = cli(ready, env, home, "--non-interactive", "--register-mcp")
    assert r.returncode == 0 and not claude_log.exists()               # --register-mcp only prints
    r = cli(ready, env, home, "--non-interactive", "--register-mcp-run")
    assert r.returncode == 0, r.stderr
    assert claude_log.read_text().strip() == f"mcp add analysts -- {ready}/.venv/bin/analysts --home {home} mcp"
    r = cli(ready, senv, home, "--non-interactive", "--register-mcp-run")
    assert "claude is not on PATH" in r.stdout and r.returncode == 0


def test_setup_interactive_offers_mcp_registration(ready, senv, tmp_path):
    home = tmp_path / "h"
    r = sh(["setup.sh", "--home", home], ready, senv, stdin="y\nn\n")
    assert r.returncode == 0 and "command: claude mcp add analysts --" in r.stdout
    r = sh(["setup.sh", "--home", home], ready, senv, stdin="\n")
    assert "command: claude mcp add" not in r.stdout
    assert sh(["setup.sh", "--home", home], ready, senv, stdin="").returncode == 0      # EOF counts as no


def test_setup_only_calls_the_analysts_cli():
    text = (REPO / "setup.sh").read_text()
    for banned in ("datafeeder tokens create", "eventhub tokens create", "eventhub --instance local tokens create", "newsfeeder tokens create"):
        for line in text.splitlines():
            if banned in line:
                assert line.lstrip().startswith("echo"), line         # service CLIs are printed, never run
