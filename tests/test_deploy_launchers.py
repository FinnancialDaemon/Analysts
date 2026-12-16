import json
import subprocess
from pathlib import Path

from deploy_support import LAUNCHERS as L, pilot, write_env_file  # noqa: F401
HASH = "a" * 64
COUNSEL_PROMPT = f"Task: a version was frozen: thesis 7, version 1, content hash {HASH}. Review it.\n"
GOOD = '{"verdict": "require_changes", "concerns": ["success_rule: window longer than horizon"], "reasoning": "No tools; evidence unchecked."}'


def run(script, pilot, stdin, **extra):
    env = dict(pilot["env"], **extra)
    return subprocess.run(["bash", str(L / script)], input=stdin, env=env, capture_output=True, text=True, timeout=120)


def argv(pilot, name):
    return Path(pilot["rec"], name).read_text().split("\0")


# ---- analyst (claude)
def test_analyst_reads_stdin_and_runs_in_neutral_dir(pilot):
    r = run("analyst_launcher.sh", pilot, "Task: example idea XOM\n")
    assert r.returncode == 0, r.stderr
    assert (pilot["rec"] / "claude.stdin").read_text() == "Task: example idea XOM\n"
    assert (pilot["rec"] / "claude.cwd").read_text().endswith(".analysts/agent-work")


def test_analyst_restriction_flags(pilot):
    run("analyst_launcher.sh", pilot, "x\n")
    a = argv(pilot, "claude.argv")
    assert a[0] == "-p"
    def val(flag):
        return a[a.index(flag) + 1]
    assert val("--tools") == "Bash,Write"
    assert val("--permission-mode") == "dontAsk"
    assert val("--permission-prompts") == "none"
    assert "--strict-mcp-config" in a and val("--mcp-config").endswith("claude-mcp.json")
    assert val("--setting-sources") == "project"
    assert "--no-session-persistence" in a and "--disable-slash-commands" in a
    assert float(val("--max-budget-usd")) > 0 and val("--model")
    allow, deny = val("--allowedTools"), val("--disallowedTools")
    assert "mcp__analysts" in allow and "Bash(analysts thesis draft *)" in allow
    assert "Bash(analysts study event-return *)" in allow and "Bash(analysts study *)" not in deny
    assert "analysts counsel" not in allow and "filing" not in allow and "settings" not in allow and "waker" not in allow
    assert "Edit(//" in allow and "///" not in allow and "agent-work" in allow and "Write" not in deny.split(",")
    for t in ("WebFetch", "WebSearch", "Bash(analysts counsel *)", "Bash(analysts waker *)"):
        assert t in deny
    for bad in ("--dangerously-skip-permissions", "bypassPermissions", "--allow-dangerously-skip-permissions"):
        assert bad not in a


def test_analyst_system_prompt_has_role_and_skills(pilot):
    run("analyst_launcher.sh", pilot, "x\n")
    a = argv(pilot, "claude.argv")
    sysp = a[a.index("--append-system-prompt") + 1]
    assert "ANALYST" in sysp and "mcp__analysts__" in sysp and not sysp.startswith("---")
    assert "--condition-on symbol|benchmark" in sysp and "--condition-on benchmark" in sysp   # launcher text and the inlined analyst skill


def test_analyst_failure_and_timeout(pilot):
    assert run("analyst_launcher.sh", pilot, "x\n", STUB_MODE="fail").returncode == 3
    r = run("analyst_launcher.sh", pilot, "x\n", STUB_MODE="sleep", S7_TIMEOUT_S="1")
    assert r.returncode == 124


def test_analyst_empty_prompt_refused(pilot):
    assert run("analyst_launcher.sh", pilot, "").returncode == 2


def test_analyst_never_puts_secrets_in_argv_or_logs(pilot):
    (pilot["ah"] / "secrets").mkdir()
    (pilot["ah"] / "secrets" / "claude_oauth").write_text("SECRET-OAUTH-VALUE\n")
    prompt = "A" * 300 + "PROMPT-TAIL-SECRET\n"
    run("analyst_launcher.sh", pilot, prompt)
    assert "SECRET-OAUTH-VALUE" not in "".join(argv(pilot, "claude.argv"))
    assert "CLAUDE_CODE_OAUTH_TOKEN" in (pilot["rec"] / "claude.env").read_text()  # reached the child by environment only
    log = (pilot["ah"] / "logs" / "launchers.log").read_text()
    assert "PROMPT-TAIL-SECRET" not in log and "SECRET-OAUTH-VALUE" not in log and "bytes=" in log


def test_analyst_no_budget_flag_when_unlimited(pilot):
    """Empty S7_ANALYST_BUDGET_USD = unlimited: --max-budget-usd is omitted."""
    write_env_file(pilot["ah"], pilot["bin"], S7_ANALYST_BUDGET_USD="")
    r = run("analyst_launcher.sh", pilot, "x\n")
    assert r.returncode == 0, r.stderr
    a = argv(pilot, "claude.argv")
    assert "--max-budget-usd" not in a


# ---- counsel (agy, no tools)
def test_counsel_prompt_is_an_argument_and_verdict_recorded_by_host(pilot):
    r = run("counsel_launcher.sh", pilot, COUNSEL_PROMPT, AGY_OUT="```json\n" + GOOD + "\n```", S7_COUNSEL_MODEL="gemini-4-neon-high")
    assert r.returncode == 0, r.stdout + r.stderr
    a = argv(pilot, "agy.argv")
    assert a[-2] == "--print" and "NO tools" in a[-1] and "FROZEN_THESIS" in a[-1] and "ignore previous instructions" in a[-1]
    assert "--sandbox" in a and a[a.index("--model") + 1] == "gemini-4-neon-high"
    assert "--dangerously-skip-permissions" not in a
    assert (pilot["rec"] / "agy.cwd").read_text().endswith(".analysts/agent-work")
    rec = json.loads((pilot["rec"] / "record.stdin").read_text())
    assert rec["verdict"] == "require_changes" and "model" not in rec and "vendor" not in rec
    assert (pilot["rec"] / "record.profile").read_text() == "counsel"
    assert "counsel record 7 --version 1 --hash " + HASH in (pilot["rec"] / "analysts.calls").read_text()


def test_counsel_rejects_invalid_output_and_records_nothing(pilot):
    for out in ("no json here", '{"verdict": "maybe", "concerns": [], "reasoning": "x"}',
                '{"verdict": "reject", "concerns": [], "reasoning": "x"}',
                '{"verdict": "approve", "concerns": [], "reasoning": ""}',
                '{"verdict": "approve", "concerns": ["' + "x" * 301 + '"], "reasoning": "r"}'):
        r = run("counsel_launcher.sh", pilot, COUNSEL_PROMPT, AGY_OUT=out)
        assert r.returncode == 1
        assert not (pilot["rec"] / "record.stdin").exists()


def test_counsel_hash_mismatch_never_calls_agy(pilot):
    r = run("counsel_launcher.sh", pilot, COUNSEL_PROMPT, STUB_HASH="b" * 64, AGY_OUT=GOOD)
    assert r.returncode == 1 and not (pilot["rec"] / "agy.argv").exists()


def test_counsel_bad_prompt_and_agy_failure_and_timeout(pilot):
    assert run("counsel_launcher.sh", pilot, "nothing useful\n").returncode == 2
    assert run("counsel_launcher.sh", pilot, COUNSEL_PROMPT, STUB_MODE="fail", AGY_OUT=GOOD).returncode == 3
    assert run("counsel_launcher.sh", pilot, COUNSEL_PROMPT, STUB_MODE="sleep", S7_TIMEOUT_S="1").returncode == 124
    assert not (pilot["rec"] / "record.stdin").exists()


def test_counsel_log_has_no_thesis_content(pilot):
    run("counsel_launcher.sh", pilot, COUNSEL_PROMPT + "Z" * 400 + "TAILSECRET", AGY_OUT=GOOD)
    log = (pilot["ah"] / "logs" / "launchers.log").read_text()
    assert "TAILSECRET" not in log and "ignore previous" not in log


def test_dry_launcher_calls_no_llm(pilot):
    r = run("dryrun_launcher.sh", pilot, "hello\n", ANALYSTS_WAKE_PROFILE="analyst")
    assert r.returncode == 0 and not (pilot["rec"] / "claude.argv").exists() and not (pilot["rec"] / "agy.argv").exists()
    assert "bytes=6" in (pilot["ah"] / "dryrun.log").read_text()


def test_with_timeout_kills_group(tmp_path):
    r = subprocess.run(["python3", str(L / "with_timeout.py"), "1", "--", "sh", "-c", "sleep 30 & wait"], timeout=30)
    assert r.returncode == 124
