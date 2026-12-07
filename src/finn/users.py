"""`finn user add|revoke|list` (owner-side, Server shell): the eight tokens of one user (design 4.7, 4.13 item 14, docs/multiuser.md section 5).

It drives each service's OWN local token CLI (found on PATH, run as an argv list, never a shell) and writes nothing but the token files those CLIs create:
`<service> tokens create <user>.<service> [--scopes S] --ttl D --file PATH`. A token value is written by the service straight into a mode-600 file; finn never
receives it (the services' stdout is not shown, only a redacted last stderr line on failure), never puts it in argv, the environment or a database, and
only reads the first characters of the file to check its prefix. `--ttl` is required (D19) and max 90 days (E1). No network call is made.

Not built (each needs an owner answer, see QUESTIONS in the build report): `rotate` (the services' `rotate` has no `--file`) and `audit` (no `--json`/`--user`
on the services' audit). They refuse and say so.
Exit codes (multiuser.md 5.1): 0 done or nothing to do; 2 usage or validation (nothing changed); 3 refused because of existing state or a missing service CLI
(nothing changed); 4 a service failed and rollback ran; 5 a service failed and rollback was incomplete.
"""
import json
import os
import re
import shutil
import stat
import subprocess
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

from finn.errors import FinnError

# service = the name suffix of the token `<user>.<service>`; glob = flags before the verb; group = `tokens` or `token`; scopes None = the service fixes it (no flag)
Svc = namedtuple("Svc", "name binary glob group scopes prefix file reusable")
SERVICES = (
    Svc("datafeeder", "datafeeder", (), "tokens", "read", "df", "datafeeder.token", True),
    Svc("newsfeeder", "newsfeeder", (), "tokens", "read:untrusted", "nf", "newsfeeder.token", True),
    Svc("screener", "screener", (), "tokens", "read,request", "sc", "screener.token", True),
    Svc("registrar", "registrar", ("--plane", "hub"), "token", None, "rg", "registrar.token", True),      # Registrar-Hub; `read` is fixed by the service
    Svc("desk", "desk", (), "tokens", None, "ds", "desk.token", False),                                    # `submit` is fixed; names are unique forever (revoked ones too)
    Svc("predictor", "predictor", (), "tokens", None, "pd", "predictor.token", True),                      # `read` is fixed by the service
    Svc("eventhub-waker", "eventhub", (), "tokens", "read,ack", "eh", "eventhub-server-waker.token", True),
    Svc("eventhub-alerts", "eventhub", (), "tokens", "read,ack", "eh", "eventhub-server-alerts.token", True),
)
BY_NAME = {s.name: s for s in SERVICES}
USER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,28}\Z")
RESERVED = frozenset({"analysts", "waker", "eventhub-manual", "mcp", "owner", "admin", "finn", "test",
                      "desk", "registrar", "screener", "datafeeder", "newsfeeder", "eventhub-waker", "eventhub-alerts"})
MAX_NAME = 40                                            # the services' own limit on a whole token name (multiuser.md section 2)
MAX_TTL = timedelta(days=90)                             # E1
TTL_RE = re.compile(r"^([1-9][0-9]*)([dhm])\Z")
STATUSES = ("active", "expired", "revoked")
ANY_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9_-]+)+\Z")
REDACT = re.compile(r"\b(?:df|nf|sc|eh|ds|rg|pd)_[A-Za-z0-9_\-]{16,}")
Row = namedtuple("Row", "name status expires calls")


class UserError(FinnError):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def check_user(name):
    if not isinstance(name, str) or not USER_RE.match(name):
        raise UserError("the user name must be 1 to 29 characters of a-z, 0-9 and '-', starting with a letter or digit (no '.', no '_')", 2)
    if name in RESERVED:
        raise UserError(f"the user name {name!r} is reserved", 2)
    return name


def check_lengths(user):
    worst = max(SERVICES, key=lambda s: len(f"{user}.{s.name}"))
    full = f"{user}.{worst.name}"
    if len(full) > MAX_NAME:
        raise UserError(f"the token name {full} is {len(full)} characters; the services accept at most {MAX_NAME} ({worst.name} is the shortest failing name)", 2)


def check_ttl(ttl):
    m = TTL_RE.match(ttl or "")
    if not m:
        raise UserError("--ttl is required and has no default (for example 30d, 12h, 90m; at most 90d)", 2)
    delta = timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: int(m.group(1))})
    if delta > MAX_TTL:
        raise UserError("--ttl is at most 90d", 2)
    return ttl


def _redact(text):
    return REDACT.sub("[redacted]", text or "")


class _Run:
    def __init__(self, env, out, err):
        self.env = {k: v for k, v in env.items() if k != "FINN_AGENT_ROLE"}
        self.out, self.err = out, err
        self.bins = {}

    def locate(self, services):
        missing = [s.binary for s in services if shutil.which(s.binary, path=self.env.get("PATH", "")) is None]
        if missing:
            raise UserError("service CLI not found on PATH: " + ", ".join(sorted(set(missing))) + " (nothing was changed)", 3)
        self.bins = {s.binary: shutil.which(s.binary, path=self.env.get("PATH", "")) for s in services}

    def call(self, svc, *args):
        argv = [self.bins[svc.binary], *svc.glob, svc.group, *args]
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env, check=False)
        return p.returncode, p.stdout, p.stderr

    def reason(self, stderr):
        lines = [l.strip() for l in _redact(stderr).splitlines() if l.strip()]
        return lines[-1][:200] if lines else "no error text"

    def list_rows(self, svc):
        code, stdout, stderr = self.call(svc, "list")
        if code != 0:
            raise UserError(f"{svc.name}: `tokens list` failed: {self.reason(stderr)} (nothing was changed)", 3)
        return parse_list(stdout)


def parse_list(stdout):
    """Rows of a service's `tokens list`: text lines (a `<user>.<service>` field, a status word, `expires=DATE`, `calls=N`) or the Desk's JSON list."""
    text = stdout.strip()
    rows = []
    if text.startswith("["):
        try:
            data = json.loads(text)
        except ValueError:
            data = []
        now = datetime.now(timezone.utc)
        for r in data if isinstance(data, list) else []:
            name, exp = r.get("name"), str(r.get("expires_at") or "")
            if not isinstance(name, str):
                continue
            status = "revoked" if r.get("revoked_at") else "active"
            try:
                if status == "active" and datetime.fromisoformat(exp) <= now:
                    status = "expired"
            except ValueError:
                status = None
            rows.append(Row(name, status, exp[:10] or None, r.get("call_count")))
        return rows
    for line in text.splitlines():
        fields = line.split()
        name = next((f for f in fields if ANY_NAME.match(f)), None)
        if name is None:
            continue
        status = next((f for f in fields if f in STATUSES), None)
        exp = re.search(r"expires[= ](\d{4}-\d{2}-\d{2})", line)
        calls = re.search(r"calls=(\d+)", line)
        rows.append(Row(name, status, exp.group(1) if exp else None, int(calls.group(1)) if calls else None))
    return rows


def _home(env):
    raw = env.get("FINN_HOME")
    return (Path(raw).expanduser() if raw else Path.home() / ".finn").absolute()


def _user_dir(env, user, out_dir):
    base = Path(out_dir).expanduser().absolute() if out_dir else _home(env) / "users"
    return base / user / "secrets"


def _file_ok(path, prefix):
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size < 8:
            return False
        with open(path, "rb") as f:
            return f.read(len(prefix) + 1) == (prefix + "_").encode()
    except OSError:
        return False


def _rmdirs(dirs):
    for d in dirs:
        try:
            d.rmdir()
        except OSError:
            pass


def _mkdirs(target):
    """Create the missing parents of `target` with mode 0700 and return them (deepest first)."""
    made, p = [], target
    while not p.exists():
        made.append(p)
        p = p.parent
    for d in reversed(made):
        d.mkdir(mode=0o700)
        d.chmod(0o700)
    return made


def run(args, env, out, err):
    action = args.sub
    if action in ("rotate", "audit"):
        if action == "rotate":
            raise FinnError("`finn user rotate` is not built: the services' `tokens rotate` has no --file, so the new token would have to cross a pipe into finn "
                            "(multiuser.md 5.5 fallback, against E1); it needs the owner's answer (QUESTION)")
        raise FinnError("`finn user audit` is not built: the services' `tokens audit` has no --json or --user and their text formats differ; it needs the owner's answer (QUESTION)")
    r = _Run(env, out, err)
    if action == "list":
        return _list(r, args)
    user = check_user(args.name)
    if action == "add":
        check_lengths(user)
        check_ttl(args.ttl)
        return _add(r, env, user, args)
    return _revoke(r, env, user, args)


def _target_files(env, user, args):
    d = _user_dir(env, user, getattr(args, "out", None))
    return d, {s.name: d / s.file for s in SERVICES}


def _add(r, env, user, args):
    d, files = _target_files(env, user, args)
    r.locate(SERVICES)
    active, blocked, have_files = {}, [], [s.name for s in SERVICES if os.path.lexists(files[s.name])]
    for s in SERVICES:
        name = f"{user}.{s.name}"
        rows = [x for x in r.list_rows(s) if x.name == name]
        if any(x.status is None for x in rows):
            raise UserError(f"{s.name}: cannot read the status of {name} from `tokens list` (nothing was changed)", 3)
        active[s.name] = any(x.status == "active" for x in rows)
        if rows and not s.reusable and not active[s.name]:
            blocked.append(s.name)
    if blocked:
        raise UserError(f"{', '.join(blocked)}: {user}.{blocked[0]} exists (revoked or expired) and that service never reuses a token name; pick another user name (nothing was changed)", 3)
    if all(active.values()) and len(have_files) == len(SERVICES):
        r.out.write(f"user {user}: already present (eight active tokens, eight files in {d}); nothing changed\n")
        return 0
    if any(active.values()) or have_files:
        raise UserError(f"partial state for {user}: active tokens in [{', '.join(k for k, v in active.items() if v)}], files present [{', '.join(have_files)}]; "
                        f"nothing was changed and finn never repairs silently: run `finn user revoke {user}`, then add again", 3)
    if args.dry_run:
        r.out.write(f"plan for user {user} (nothing is changed), ttl {args.ttl}, directory {d} (mode 700):\n")
        for s in SERVICES:
            r.out.write(f"  {s.name}: {s.binary} {' '.join(s.glob + (s.group,))} create {user}.{s.name}"
                        f"{' --scopes ' + s.scopes if s.scopes else ''} --ttl {args.ttl} --file {files[s.name]}\n")
        return 0
    made = _mkdirs(d)
    done = []
    for s in SERVICES:
        name = f"{user}.{s.name}"
        argv = ["create", name, *(["--scopes", s.scopes] if s.scopes else []), "--ttl", args.ttl, "--file", str(files[s.name])]
        code, _stdout, stderr = r.call(s, *argv)
        if code == 0 and _file_ok(files[s.name], s.prefix):
            r.out.write(f"{s.name} create ok\n")
            done.append(s)
            continue
        reason = r.reason(stderr) if code else "the token file is missing, not a regular file, not mode 600 or has the wrong prefix"
        r.out.write(f"{s.name} create FAILED {reason}\n")
        return _rollback(r, user, done, s, files, made)
    r.out.write(f"user {user}: eight tokens created, files in {d} (mode 600, never shown)\n")
    final = {s.name: {x.name: x for x in r.list_rows(s)}.get(f"{user}.{s.name}") for s in SERVICES}
    for s in SERVICES:
        row = final[s.name]
        r.out.write(f"  {user}.{s.name}  {row.status if row else 'unknown'}  expires {row.expires if row and row.expires else '-'}  file {files[s.name]}\n")
    return 0


def _rollback(r, user, done, failing, files, made):
    stuck = []
    for s in reversed(done):
        code, _o, stderr = r.call(s, "revoke", f"{user}.{s.name}")
        if code == 0:
            r.out.write(f"{s.name} revoke ok\n")
            _unlink(files[s.name])
        else:
            r.out.write(f"{s.name} revoke FAILED {r.reason(stderr)}\n")
            stuck.append(s)
    # the failing service: revoke is a no-op error when create never happened; whether a token stays active is checked by listing
    name = f"{user}.{failing.name}"
    r.call(failing, "revoke", name)
    try:
        still = any(x.name == name and x.status == "active" for x in r.list_rows(failing))
    except UserError:
        still = True
    if still:
        stuck.append(failing)
    else:
        _unlink(files[failing.name])
    if not stuck:
        _rmdirs(made)
        r.out.write(f"user {user}: rolled back; nothing is left active\n")
        return 4
    r.err.write("rollback incomplete; still ACTIVE (the owner must act): " + ", ".join(f"{user}.{s.name}" for s in stuck)
                + f"\nrun `finn user revoke {user}` and then add again\n")
    return 5


def _unlink(path):
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def _revoke(r, env, user, args):
    d, files = _target_files(env, user, args)
    r.locate(SERVICES)
    failed = 0
    for s in SERVICES:
        name = f"{user}.{s.name}"
        try:
            rows = [x for x in r.list_rows(s) if x.name == name]
        except UserError as e:
            r.out.write(f"{s.name} revoke FAILED {e}\n")
            failed += 1
            continue
        if not any(x.status == "active" for x in rows):
            r.out.write(f"{s.name} revoke skipped none active\n")
            continue
        if args.dry_run:
            r.out.write(f"{s.name} revoke would run: {s.binary} {' '.join(s.glob + (s.group,))} revoke {name}\n")
            continue
        code, _o, stderr = r.call(s, "revoke", name)
        if code != 0:
            r.out.write(f"{s.name} revoke FAILED {r.reason(stderr)}\n")
            failed += 1
            continue
        r.out.write(f"{s.name} revoke ok\n")
        if not args.keep_files:
            _unlink(files[s.name])
    if not args.dry_run and not args.keep_files:
        _rmdirs([d, d.parent])
    if failed:
        r.err.write(f"{failed} service(s) failed; the others were revoked; run the command again to finish\n")
        return 4
    return 0


def _list(r, args):
    r.locate(SERVICES)
    users = {}
    for s in SERVICES:
        for row in r.list_rows(s):
            u, _, suffix = row.name.partition(".")
            if suffix != s.name or not USER_RE.match(u):
                continue
            if args.name and u != args.name:
                continue
            if row.status == "revoked" and not args.all:
                continue
            users.setdefault(u, {})[s.name] = {"status": row.status or "unknown", "expires": row.expires, "calls": row.calls}
    for u in users:
        for s in SERVICES:
            users[u].setdefault(s.name, {"status": "none", "expires": None, "calls": None})
    users = {u: {s.name: users[u][s.name] for s in SERVICES} for u in sorted(users)}
    if args.json:
        r.out.write(json.dumps(users, sort_keys=True) + "\n")
        return 0
    for u, per in users.items():
        for s in SERVICES:
            v = per[s.name]
            r.out.write(f"{u}  {s.name}  {v['status']}  expires {v['expires'] or '-'}  calls {v['calls'] if v['calls'] is not None else '-'}\n")
    return 0
