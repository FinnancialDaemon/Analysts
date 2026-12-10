"""`finn user` (design 4.7, 4.13 item 14, docs/multiuser.md section 5, E1): eight tokens per user through each service's own local token CLI.
Only fake service CLIs (executables in a temp dir) are run; a real token command is never run."""
import io
import json
import re
import shutil
import stat
import sys

import pytest

from finn import cli, roles, users
from fake_services import install

pytestmark = pytest.mark.unit
SERVICES = ["datafeeder", "newsfeeder", "screener", "registrar", "predictor", "eventhub-waker", "eventhub-alerts", "desk"]
FILES = {"datafeeder": "datafeeder.token", "newsfeeder": "newsfeeder.token", "screener": "screener.token", "registrar": "registrar.token", "desk": "desk.token",
         "predictor": "predictor.token", "eventhub-waker": "eventhub-server-waker.token", "eventhub-alerts": "eventhub-server-alerts.token"}
SECRET = re.compile(r"\b(df|nf|sc|eh|ds|rg|pd)_[0-9a-f]{16}_[0-9a-f]{64}\b")


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.bin = tmp_path / "bin"
        install(self.bin)
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.home = tmp_path / "finnhome"
        self.fail = {}
        self.role = "owner"
        self.path = f"{self.bin}"

    def run(self, *argv, role=None, extra=None):
        out, err = io.StringIO(), io.StringIO()
        env = {"PATH": self.path, "FAKE_STATE": str(self.state), "FAKE_FAIL": json.dumps(self.fail), "FINN_HOME": str(self.home),
               "FINN_AGENT_ROLE": role or self.role, **(extra or {})}
        code = cli.main(list(argv), stdin=io.StringIO(""), out=out, err=err, env=env)
        return code, out.getvalue(), err.getvalue()

    def tokens(self, binary):
        p = self.state / f"{binary}.json"
        return json.loads(p.read_text())["tokens"] if p.exists() else []

    def active(self, binary, name):
        return [t for t in self.tokens(binary) if t["name"] == name and not t["revoked"]]

    @property
    def sdir(self):
        return self.home / "users" / "ana" / "secrets"

    def argv_log(self):
        p = self.state / "argv.log"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def E(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def binary_of(s):
    return "eventhub" if s.startswith("eventhub") else s


def add_ok(E, *extra):
    r = E.run("user", "add", "ana", "--ttl", "30d", *extra)
    assert r[0] == 0, r
    return r


# ---- names and arguments
@pytest.mark.parametrize("name", ["ana", "a", "a" * 24, "a-b"])
def test_valid_names(name):
    assert users.check_user(name) == name


@pytest.mark.parametrize("name", ["", "Ana", "a.b", "a_b", "-a", "a" * 30, "owner", "admin", "finn", "desk", "registrar", "eventhub-waker", "waker", "analysts", "mcp", "test", "predictor", "proxy", "hub", "a" * 25, "0ana", "9", "1-a"])
def test_invalid_and_reserved_names(name):
    with pytest.raises(users.UserError):
        users.check_user(name)


def test_combined_length_names_the_shortest_failing_service(E):
    code, out, err = E.run("user", "add", "a" * 25, "--ttl", "30d")
    assert code == 2 and E.tokens("datafeeder") == []                                     # 25 characters is over the limit
    with pytest.raises(users.UserError, match="eventhub-alerts"):
        users.check_lengths("a" * 26)                                                       # 26 + len(".eventhub-alerts") > 40
    assert E.run("user", "add", "a" * 24, "--ttl", "30d", "--dry-run")[0] == 0


def test_ttl_is_required_with_no_default(E):
    code, out, err = E.run("user", "add", "ana")
    assert code == 2 and "--ttl" in err and E.tokens("datafeeder") == []
    for bad in ("0d", "91d", "abc", "30", "-1d", "1.5d"):
        assert E.run("user", "add", "ana", "--ttl", bad)[0] == 2
    assert E.tokens("datafeeder") == []


def test_owner_role_only(E):
    for role in ("reader", "operator", "scheduler", "person", None):
        env_role = role or "nonsense"
        code, out, err = E.run("user", "list", role=env_role)
        assert code == 1 and "role" in err
    assert E.run("user", "list", role="owner")[0] == 0
    assert all(f"user {c}" in roles.COMMANDS for c in ("add", "revoke", "rotate", "list", "audit"))
    for r in ("reader", "operator", "scheduler", "person"):
        assert not any(c.startswith("user ") for c in roles.GROUPS[r])


# ---- add
def test_add_happy_path_eight_files_mode_600(E):
    code, out, err = add_ok(E)
    assert sorted(p.name for p in E.sdir.iterdir()) == sorted(FILES.values())
    for s, fn in FILES.items():
        p = E.sdir / fn
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert len(p.read_text().strip().split()) == 1
        assert E.active(binary_of(s), f"ana.{s}")
    assert stat.S_IMODE(E.sdir.stat().st_mode) == 0o700
    assert stat.S_IMODE(E.sdir.parent.stat().st_mode) == 0o700
    for text in (out, err, E.argv_log()):
        assert not SECRET.search(text)
    for p in E.sdir.iterdir():                                  # no token value anywhere but the files
        assert p.read_text().strip() not in out + err + E.argv_log()
    assert all(f"ana.{s}" in out for s in SERVICES) and str(E.sdir) in out and "2027-02-01" in out


def test_add_passes_the_documented_forms_and_the_ttl_to_every_service(E):
    add_ok(E)
    log = E.argv_log().splitlines()
    creates = {l.split()[0] + ":" + l.split("create")[1].split()[0]: l for l in log if " create " in l}
    assert "registrar --plane hub token create ana.registrar --ttl 30d --file" in creates["registrar:ana.registrar"]
    assert "predictor tokens create ana.predictor --ttl 30d --file" in creates["predictor:ana.predictor"]
    assert "--scopes read,request" in creates["screener:ana.screener"]
    assert "--scopes read:untrusted" in creates["newsfeeder:ana.newsfeeder"]
    assert "--scopes read,ack" in creates["eventhub:ana.eventhub-waker"] and "--scopes read,ack" in creates["eventhub:ana.eventhub-alerts"]
    assert "--scopes" not in creates["desk:ana.desk"] and "--scopes" not in creates["predictor:ana.predictor"] and "--scopes" not in creates["registrar:ana.registrar"]
    assert all(l.count("--ttl 30d") == 1 and "--file " + str(E.sdir) in l for l in creates.values()) and len(creates) == 8
    assert all("publish" not in l for l in log)


def test_dry_run_changes_nothing(E):
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d", "--dry-run")
    assert code == 0 and "ana.datafeeder" in out and "30d" in out and str(E.sdir) in out
    assert not E.home.exists() and all(E.tokens(binary_of(s)) == [] for s in SERVICES)
    assert " create " not in E.argv_log()


@pytest.mark.parametrize("failing", SERVICES)
def test_failure_rolls_back_earlier_tokens_and_only_our_files(E, failing):
    E.fail = {f"{failing}:create": "exit"}
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 4
    for s in SERVICES:
        assert E.active(binary_of(s), f"ana.{s}") == []
    assert not E.sdir.exists() or list(E.sdir.iterdir()) == []
    assert not SECRET.search(out + err) and "simulated failure" in out + err


def test_a_file_missing_after_create_is_a_failure(E):
    E.fail = {"screener:create": "nofile"}
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 4
    assert all(E.active(binary_of(s), f"ana.{s}") == [] for s in SERVICES)


def test_a_file_with_the_wrong_mode_is_a_failure_and_is_removed(E):
    E.fail = {"desk:create": "badmode"}
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 4
    assert all(E.active(binary_of(s), f"ana.{s}") == [] for s in SERVICES)
    assert not any(E.sdir.glob("*.token"))


def test_a_failed_revoke_is_exit_5_and_names_the_active_token(E):
    E.fail = {"desk:create": "exit", "datafeeder:revoke": "exit"}
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 5 and "ana.datafeeder" in out + err
    assert E.active("datafeeder", "ana.datafeeder")
    assert (E.sdir / "datafeeder.token").exists()                   # the file is deleted only after a successful revoke
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 3      # partial state is refused, never repaired silently


def test_existing_file_or_active_token_or_partial_state_refuses_with_exit_3(E):
    E.sdir.mkdir(parents=True)
    E.sdir.chmod(0o700)
    (E.sdir / "desk.token").write_text("x\n")
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 3 and all(E.tokens(binary_of(s)) == [] for s in SERVICES) and (E.sdir / "desk.token").read_text() == "x\n"
    (E.sdir / "desk.token").unlink()
    (E.state / "newsfeeder.json").write_text(json.dumps({"tokens": [{"name": "ana.newsfeeder", "id": "abcd", "revoked": False, "scopes": "read:untrusted"}]}))
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 3
    assert E.tokens("datafeeder") == [] and not any(E.sdir.glob("*.token"))


def test_complete_state_is_a_no_op_exit_0(E):
    add_ok(E)
    before = {p.name: p.read_text() for p in E.sdir.iterdir()}
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 0 and "already present" in out
    assert {p.name: p.read_text() for p in E.sdir.iterdir()} == before and len(E.tokens("datafeeder")) == 1


def test_desk_names_are_never_reusable_so_a_revoked_desk_name_refuses(E):
    (E.state / "desk.json").write_text(json.dumps({"tokens": [{"name": "ana.desk", "id": "abcd", "revoked": True, "scopes": "submit"}]}))
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 3 and "desk" in err and all(E.tokens(binary_of(s)) == [] for s in SERVICES if s != "desk")


def test_missing_service_binary_refuses_before_anything_is_created(E):
    (E.bin / "predictor").unlink()
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 3 and "predictor" in err and all(E.tokens(binary_of(s)) == [] for s in SERVICES if s != "predictor")


def test_out_dir_overrides_the_base(E, tmp_path):
    E.run("user", "add", "ana", "--ttl", "30d", "--out", str(tmp_path / "stage"))
    assert (tmp_path / "stage" / "ana" / "secrets" / "desk.token").exists() and not E.home.exists()


# ---- revoke
def test_revoke_all_removes_files_and_is_idempotent(E):
    add_ok(E)
    code, out, err = E.run("user", "revoke", "ana")
    assert code == 0 and all(E.active(binary_of(s), f"ana.{s}") == [] for s in SERVICES)
    assert not E.sdir.exists()
    code, out, err = E.run("user", "revoke", "ana")
    assert code == 0 and out.count("none active") == 8


def test_revoke_keep_files(E):
    add_ok(E)
    assert E.run("user", "revoke", "ana", "--keep-files")[0] == 0
    assert len(list(E.sdir.glob("*.token"))) == 8


def test_revoke_continues_past_a_failing_service(E):
    add_ok(E)
    E.fail = {"newsfeeder:revoke": "exit"}
    code, out, err = E.run("user", "revoke", "ana")
    assert code == 4 and "newsfeeder" in out + err
    assert E.active("newsfeeder", "ana.newsfeeder") and all(E.active(binary_of(s), f"ana.{s}") == [] for s in SERVICES if s != "newsfeeder")
    assert (E.sdir / "newsfeeder.token").exists() and not (E.sdir / "desk.token").exists()
    E.fail = {}
    assert E.run("user", "revoke", "ana")[0] == 0 and not E.sdir.exists()


def test_revoke_dry_run(E):
    add_ok(E)
    assert E.run("user", "revoke", "ana", "--dry-run")[0] == 0
    assert all(E.active(binary_of(s), f"ana.{s}") for s in SERVICES) and len(list(E.sdir.glob("*.token"))) == 8


# ---- list
def test_list_groups_by_user_and_shows_partial_state(E):
    add_ok(E)
    (E.state / "datafeeder.json").write_text(json.dumps({"tokens": [
        {"name": "ana.datafeeder", "id": "a1", "revoked": False, "scopes": "read"}, {"name": "bob.datafeeder", "id": "b1", "revoked": False, "scopes": "read"},
        {"name": "analysts", "id": "c1", "revoked": False, "scopes": "read"}, {"name": "ana.old", "id": "d1", "revoked": False, "scopes": "read"}]}))
    code, out, err = E.run("user", "list", "--json")
    data = json.loads(out)
    assert code == 0 and set(data) == {"ana", "bob"} and data["bob"]["newsfeeder"]["status"] == "none"
    assert data["ana"]["desk"]["status"] == "active" and data["ana"]["desk"]["expires"] == "2027-02-01" and data["ana"]["desk"]["calls"] == 3
    assert "analysts" not in out and not SECRET.search(out)
    code, out, err = E.run("user", "list", "bob")
    assert "ana" not in out and "bob" in out


def test_list_hides_revoked_unless_all(E):
    add_ok(E)
    E.run("user", "revoke", "ana", "--keep-files")
    assert json.loads(E.run("user", "list", "--json")[1]) == {}
    assert json.loads(E.run("user", "list", "--json", "--all")[1])["ana"]["desk"]["status"] == "revoked"


# ---- bullet 2: revoke --out deletes only finn's own files
def test_revoke_out_deletes_only_the_eight_files_and_prints_each(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    (d / "notes.txt").write_text("mine\n")
    code, out, err = E.run("user", "revoke", "ana", "--out", str(out_dir))
    assert code == 0 and all(E.active(binary_of(s), f"ana.{s}") == [] for s in SERVICES)
    assert [p.name for p in d.iterdir()] == ["notes.txt"]
    for fn in FILES.values():
        assert f"deleted {d / fn}" in out
    assert d.is_dir() and out.count("deleted ") == 8


def test_revoke_out_refuses_symlinks_and_foreign_content(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    (d / "desk.token").unlink()
    target = tmp_path / "precious"
    target.write_text("keep\n")
    (d / "desk.token").symlink_to(target)
    (d / "screener.token").write_text("not a token at all\n")
    (d / "screener.token").chmod(0o600)
    code, out, err = E.run("user", "revoke", "ana", "--out", str(out_dir))
    assert target.read_text() == "keep\n" and (d / "desk.token").is_symlink()
    assert (d / "screener.token").read_text() == "not a token at all\n"
    assert "deleted " + str(d / "desk.token") not in out and "deleted " + str(d / "screener.token") not in out
    assert out.count("deleted ") == 6 and "kept" in out


def test_revoke_out_keep_files_and_dry_run_touch_nothing(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    E.run("user", "revoke", "ana", "--out", str(out_dir), "--dry-run")
    assert len(list(d.glob("*.token"))) == 8
    E.run("user", "revoke", "ana", "--out", str(out_dir), "--keep-files")
    assert len(list(d.glob("*.token"))) == 8


def test_revoke_out_keeps_files_of_services_with_no_active_token_and_loose_modes(E, tmp_path, monkeypatch):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    st = json.loads((E.state / "datafeeder.json").read_text())
    st["tokens"][0]["revoked"] = True
    (E.state / "datafeeder.json").write_text(json.dumps(st))
    (d / "newsfeeder.token").chmod(0o644)
    real = users.os.unlink

    def flaky(path, *a, **k):
        if str(path).endswith("screener.token"):
            raise OSError(1, "Operation not permitted")
        return real(path, *a, **k)
    monkeypatch.setattr(users.os, "unlink", flaky)
    code, out, err = E.run("user", "revoke", "ana", "--out", str(out_dir))
    assert code == 0 and all(E.active(binary_of(s_), f"ana.{s_}") == [] for s_ in SERVICES)       # the failing unlink did not abort the revokes
    left = sorted(p.name for p in d.iterdir())
    assert left == sorted(["datafeeder.token", "newsfeeder.token", "screener.token"])
    assert "kept" in out and "Operation not permitted" in out and out.count("deleted ") == 5


def test_revoke_out_symlinked_directory_is_refused_up_front(E, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "stage" / "ana").mkdir(parents=True)
    (tmp_path / "stage" / "ana" / "secrets").symlink_to(real)
    add_ok(E)
    code, out, err = E.run("user", "revoke", "ana", "--out", str(tmp_path / "stage"))
    assert code == 2 and E.active("datafeeder", "ana.datafeeder")


# ---- bullet 3: --timeout
def test_timeout_flag_validation(E):
    for bad in ("0", "-1", "abc", "nan", "inf"):
        assert E.run("user", "add", "ana", "--ttl", "30d", "--timeout", bad)[0] == 2
    assert E.tokens("datafeeder") == []


def test_timeout_during_add_rolls_back_and_names_the_service(E):
    E.fail = {"screener:create": "sleep"}
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d", "--timeout", "1")
    assert code == 4 and "screener" in out + err and "timed out" in out + err
    assert E.active("datafeeder", "ana.datafeeder") == [] and E.active("newsfeeder", "ana.newsfeeder") == []
    assert not any(E.sdir.glob("*.token")) if E.sdir.exists() else True


def test_timeout_in_the_preflight_changes_nothing(E):
    E.fail = {"desk:list": "sleep"}
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d", "--timeout", "1")
    assert code == 3 and "desk" in err and "timed out" in err and E.tokens("datafeeder") == []


def test_timeout_unset_means_no_timeout_and_a_generous_one_is_harmless(E):
    assert E.run("user", "add", "ana", "--ttl", "30d", "--timeout", "60")[0] == 0
    assert "--timeout" not in E.argv_log()


def test_timeout_on_revoke_stops_and_names_the_service(E):
    add_ok(E)
    E.fail = {"newsfeeder:revoke": "sleep"}
    code, out, err = E.run("user", "revoke", "ana", "--timeout", "1")
    assert code == 4 and "newsfeeder" in out + err and "timed out" in out + err
    assert E.active("newsfeeder", "ana.newsfeeder") and E.active("screener", "ana.screener")     # stopped: later services untouched


# ---- bullet 4: the config block
def test_add_prints_the_eight_line_config_block_without_a_secret(E):
    code, out, err = add_ok(E)
    ports = {"datafeeder": 8703, "newsfeeder": 8701, "screener": 8705, "registrar": 8707, "predictor": 8708, "eventhub-waker": 8704, "eventhub-alerts": 8704, "desk": 8706}
    lines = [l for l in out.splitlines() if re.match(r"^(%s)\s+http://" % "|".join(SERVICES), l)]
    assert len(lines) == 8 and [l.split()[0] for l in lines] == SERVICES
    for l in lines:
        name, url, path = l.split()
        assert url == f"http://127.0.0.1:{ports[name]}" and "/v1" not in url and path == str(E.sdir / FILES[name])
    assert len({l.index("http://") for l in lines}) == 1 and len({l.index("/", l.index("http://") + 8 + 14) for l in lines}) >= 1
    assert out.splitlines()[-8:] == lines and not SECRET.search(out)


# ---- bullet 5: rotate and audit
def snapshot(d):
    return {p.name: p.read_text() for p in d.iterdir()}


def test_rotate_replaces_all_eight_files_only_after_all_services_rotated(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    before = snapshot(d)
    code, out, err = E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir))
    assert code == 0, (out, err)
    after = snapshot(d)
    assert sorted(after) == sorted(FILES.values())
    assert all(after[k] != before[k] for k in before)
    for p in d.iterdir():
        assert stat.S_IMODE(p.stat().st_mode) == 0o600 and p.read_text().strip() not in out + err + E.argv_log()
    assert not SECRET.search(out + err + E.argv_log())
    log = [l for l in E.argv_log().splitlines() if " rotate " in l]
    assert len(log) == 8 and all("--grace 1h --file " + str(d) in l for l in log)
    assert any(l.startswith("registrar --plane hub token rotate ana.registrar --grace 1h --file") for l in log)
    assert any(l.startswith("eventhub tokens rotate ana.eventhub-alerts ") for l in log)


def test_rotate_failure_installs_the_services_already_rotated_and_reports(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    before = snapshot(d)
    E.fail = {"predictor:rotate": "exit"}
    code, out, err = E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir))
    assert code == 4 and "predictor" in out + err
    after = snapshot(d)
    assert sorted(after) == sorted(FILES.values())                       # no .new left anywhere
    for s_ in ("datafeeder", "newsfeeder", "screener", "registrar"):     # rotated before the failure: only the new token is valid after grace
        assert after[FILES[s_]] != before[FILES[s_]]
    for s_ in ("predictor", "eventhub-waker", "eventhub-alerts", "desk"):
        assert after[FILES[s_]] == before[FILES[s_]]
    msg = out + err
    assert "NEW token" in msg and "OLD token" in msg and "finn user rotate" in msg and "datafeeder" in msg and "desk" in msg
    assert not SECRET.search(msg)


def test_rotate_install_failure_is_per_service_and_never_silent(E, tmp_path, monkeypatch):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    before = snapshot(d)
    real = users.os.replace

    def flaky(src, dst):
        if str(dst).endswith("screener.token"):
            raise OSError(13, "Permission denied")
        return real(src, dst)
    monkeypatch.setattr(users.os, "replace", flaky)
    code, out, err = E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir))
    assert code == 4 and "screener" in out + err and "screener.token.new" in out + err
    after = snapshot(d)
    assert after["screener.token"] == before["screener.token"] and "screener.token.new" in after
    assert all(after[FILES[s_]] != before[FILES[s_]] for s_ in SERVICES if s_ != "screener")


def test_a_swapped_directory_is_refused(tmp_path):
    d = tmp_path / "secrets"
    d.mkdir()
    pin = users._Pin(d)
    pin.check()
    d.rename(tmp_path / "moved")
    d.mkdir()
    with pytest.raises(users.UserError):
        pin.check()
    pin.close()


def test_rotate_unrecognized_arguments_refuses_and_names_the_service(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    before = snapshot(d)
    E.fail = {"datafeeder:rotate": "unrec"}
    code, out, err = E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir))
    assert code == 3 and "datafeeder" in err and "unrecognized" in err
    assert snapshot(d) == before and sorted(p.name for p in d.iterdir()) == sorted(FILES.values())


def test_rotate_timeout_names_the_service_and_cleans_up(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    d = out_dir / "ana" / "secrets"
    before = snapshot(d)
    E.fail = {"screener:rotate": "sleep"}
    code, out, err = E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir), "--timeout", "1")
    after = snapshot(d)
    assert code == 4 and "screener" in out + err and "timed out" in out + err and sorted(after) == sorted(FILES.values())
    assert after["datafeeder.token"] != before["datafeeder.token"] and after["screener.token"] == before["screener.token"]


def test_rotate_validates_grace_and_state(E, tmp_path):
    out_dir = tmp_path / "stage"
    add_ok(E, "--out", str(out_dir))
    for bad in (None, "0d", "2d", "25h", "abc"):
        args = ["user", "rotate", "ana", "--out", str(out_dir)] + (["--grace", bad] if bad else [])
        assert E.run(*args)[0] == 2
    assert " rotate " not in E.argv_log()
    code, out, err = E.run("user", "rotate", "bob", "--grace", "1h", "--out", str(out_dir))
    assert code == 3 and " rotate " not in E.argv_log()                                   # no files, no tokens: nothing to rotate
    d = out_dir / "ana" / "secrets"
    (d / "desk.token.new").write_text("x\n")
    assert E.run("user", "rotate", "ana", "--grace", "1h", "--out", str(out_dir))[0] == 3  # a stale temp file is never overwritten
    assert " rotate " not in E.argv_log()


def test_rotate_default_dir_is_the_finn_home_like_add(E):
    add_ok(E)
    assert E.run("user", "rotate", "ana", "--grace", "1h")[0] == 0


def test_audit_normalises_the_services_keys(E):
    add_ok(E)
    code, out, err = E.run("user", "audit", "ana", "--json")
    data = json.loads(out)
    assert code == 0 and list(data) == SERVICES
    for s in SERVICES:
        (row,) = data[s]
        assert set(row) == {"name", "status", "expires", "calls", "last_used"} and row["name"] == f"ana.{s}"
        assert row["status"] == "active" and row["expires"].startswith("2027-02-01") and row["calls"] == 3
        assert row["last_used"] is None if s == "predictor" else row["last_used"].startswith("2026-12-01")
    assert "audit --user ana --json" in E.argv_log() and not SECRET.search(out)
    code, out, err = E.run("user", "audit", "ana")
    assert code == 0 and "ana.desk" in out and "last_used" in out and not out.lstrip().startswith("{")


def test_audit_tolerates_missing_keys_and_odd_shapes(E):
    add_ok(E)
    p = E.bin / "newsfeeder"
    p.write_text("#!" + sys.executable + "\nimport json\nprint(json.dumps({'tokens': [{'name': 'ana.newsfeeder', 'revoked_at': '2026-01-01'}, 'junk', {'nope': 1}]}))\n")
    data = json.loads(E.run("user", "audit", "ana", "--json")[1])
    assert data["newsfeeder"] == [{"name": "ana.newsfeeder", "status": "revoked", "expires": None, "calls": None, "last_used": None}]


def test_audit_failures_unrecognized_and_timeout(E):
    add_ok(E)
    E.fail = {"desk:audit": "exit"}
    code, out, err = E.run("user", "audit", "ana", "--json")
    assert code == 4 and "desk" in out + err and "newsfeeder" in out
    E.fail = {"screener:audit": "unrec"}
    code, out, err = E.run("user", "audit", "ana")
    assert code == 3 and "screener" in err and "unrecognized" in err
    E.fail = {"newsfeeder:audit": "sleep"}
    code, out, err = E.run("user", "audit", "ana", "--timeout", "1")
    assert code == 4 and "newsfeeder" in out + err and "timed out" in out + err and "screener" not in out


# ---- guards
def test_finn_user_writes_only_inside_the_users_directory(E, tmp_path):
    before = {p for p in tmp_path.rglob("*") if p.is_file() and "state" not in p.parts and "bin" not in p.parts}
    add_ok(E)
    new = {p for p in tmp_path.rglob("*") if p.is_file() and "state" not in p.parts and "bin" not in p.parts} - before
    assert new and all(E.sdir in p.parents for p in new)


def test_no_shell_no_env_secrets_no_network_in_source():
    src = (users.__file__ and open(users.__file__).read())
    assert "shell=True" not in src and "os.system" not in src and "urllib" not in src and "socket" not in src and "http" not in src.replace("--plane hub", "").replace("http://127.0.0.1:", "")


def test_error_text_from_a_service_is_redacted(E, tmp_path):
    p = E.bin / "desk"
    p.write_text("#!" + sys.executable + "\nimport sys\nprint('boom ds_' + '0123456789abcdef_' + 'a'*64, file=sys.stderr)\nsys.exit(1)\n")
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d", "--dry-run")
    assert not SECRET.search(out + err) and "ds_0123456789abcdef" not in out + err


# ---- review fixes (agy review of ba07487..c655f88)
def test_desk_is_created_last_so_a_rollback_never_burns_its_name(E):
    assert SERVICES[-1] == "desk" and [s.name for s in users.SERVICES][-1] == "desk"
    E.fail = {"eventhub-alerts:create": "exit"}
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 4
    assert E.tokens("desk") == []
    E.fail = {}
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 0


@pytest.mark.parametrize("bad", ["", "/tmp/x/..", "rel/../x"])
def test_out_is_validated(E, tmp_path, bad):
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d", "--out", bad)
    assert code == 2 and E.tokens("datafeeder") == [] and not E.home.exists()


def test_out_refuses_a_symlinked_or_loose_directory(E, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "stage" / "ana").mkdir(parents=True)
    (tmp_path / "stage" / "ana" / "secrets").symlink_to(real)
    assert E.run("user", "add", "ana", "--ttl", "30d", "--out", str(tmp_path / "stage"))[0] == 2
    assert list(real.iterdir()) == [] and E.tokens("datafeeder") == []
    (tmp_path / "stage" / "ana" / "secrets").unlink()
    (tmp_path / "stage" / "ana" / "secrets").mkdir(mode=0o755)
    (tmp_path / "stage" / "ana" / "secrets").chmod(0o755)
    assert E.run("user", "add", "ana", "--ttl", "30d", "--out", str(tmp_path / "stage"))[0] == 2 and E.tokens("datafeeder") == []


def test_already_present_requires_valid_files(E):
    add_ok(E)
    (E.sdir / "desk.token").chmod(0o644)
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 3


def test_revoke_removes_files_of_services_with_no_active_token(E):
    add_ok(E)
    for b in ("datafeeder",):
        st = json.loads((E.state / f"{b}.json").read_text())
        st["tokens"][0]["revoked"] = True
        (E.state / f"{b}.json").write_text(json.dumps(st))
    assert E.run("user", "revoke", "ana")[0] == 0 and not E.sdir.exists()
    assert E.run("user", "add", "ana", "--ttl", "30d")[0] == 3       # Desk never reuses its name, the others are free: refused by Desk only
    # a stale file with no token at all is removed too
    E.sdir.mkdir(parents=True)
    (E.sdir / "predictor.token").write_text("x\n")
    (E.sdir / "predictor.token").chmod(0o600)
    assert E.run("user", "revoke", "ana")[0] == 0 and not (E.sdir / "predictor.token").exists()


def test_unreadable_status_fails_closed_in_revoke_and_rollback(E):
    add_ok(E)
    p = E.bin / "newsfeeder"
    p.write_text("#!" + sys.executable + "\nprint('ana.newsfeeder abcd STATUS=active')\n")
    code, out, err = E.run("user", "revoke", "ana")
    assert code == 4 and "newsfeeder" in out + err


def test_corrupt_json_list_is_an_error_not_an_empty_list():
    with pytest.raises(users.UserError):
        users.parse_list("[WARN] something\n")
    rows = users.parse_list(json.dumps([{"name": "a.desk", "expires_at": "2099-01-01T00:00:00", "revoked_at": None}]))
    assert rows[0].status == "active"


def test_huge_ttl_is_a_usage_error(E):
    assert E.run("user", "add", "ana", "--ttl", "9" * 30 + "d")[0] == 2


@pytest.mark.parametrize("text", ["token_df_0123456789abcdef01", "x ds_0123456789ab", "pd_abc+def/ghi=jklmnopq.rs", "A" * 60])
def test_redaction_covers_odd_shapes(text):
    assert users._redact(text).count("[redacted]") >= 1 and "0123456789ab" not in users._redact(text)


def test_post_create_list_failure_keeps_exit_0_and_says_tokens_exist(E):
    p = E.bin / "desk"
    orig = p.read_text()
    p.write_text(orig.replace('if verb == "list":', 'if verb == "list" and (Path(os.environ["FAKE_STATE"]) / "desk.json").exists():\n    print("error: boom", file=sys.stderr); sys.exit(1)\nif verb == "list":'))
    code, out, err = E.run("user", "add", "ana", "--ttl", "30d")
    assert code == 0 and "list failed" in out + err and len(E.active("desk", "ana.desk")) == 1 and len(list(E.sdir.glob("*.token"))) == 8


@pytest.mark.parametrize("action", ["add", "rotate", "revoke", "audit"])
def test_digit_first_name_is_refused_by_every_action_with_a_one_line_error(E, action):
    extra = {"add": ["--ttl", "30d"], "rotate": ["--grace", "1h"]}.get(action, [])
    code, out, err = E.run("user", action, "0ana", *extra)
    assert code == 2 and "starting with a letter" in err and len(err.strip().splitlines()) == 1
    assert all(E.tokens(binary_of(s)) == [] for s in SERVICES) and not (E.home / "users").exists()
