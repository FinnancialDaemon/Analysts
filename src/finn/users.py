"""`finn user add|revoke|list` (owner-side, Server shell): the eight tokens of one user (design 4.7, 4.13 item 14, docs/multiuser.md section 5).

It drives each service's OWN local token CLI (found on PATH, run as an argv list, never a shell) and writes nothing but the token files those CLIs create:
`<service> tokens create <user>.<service> [--scopes S] --ttl D --file PATH`. A token value is written by the service straight into a mode-600 file; finn never
receives it (the services' stdout is not shown, only a redacted last stderr line on failure), never puts it in argv, the environment or a database, and
only reads the first characters of the file to check its prefix. `--ttl` is required (D19) and max 90 days (E1). No network call is made.

`rotate USER --grace D [--out DIR]` runs `<service> tokens|token rotate NAME --grace D --file TEMP` (TEMP next to the target, created by the service) on all eight and
renames the temp files over the final ones only after every service rotated; `audit USER [--json]` runs `<service> tokens|token audit --user NAME --json` and
normalises the keys. A service that answers "unrecognized arguments" is refused by name. `--timeout S` (opt-in, per service call) stops, rolls back and names the
service that hung. `revoke --out DIR` deletes only finn's own files in DIR (known names, token prefix, no symlinks) and prints each.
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
    Svc("predictor", "predictor", (), "tokens", None, "pd", "predictor.token", True),                      # `read` is fixed by the service
    Svc("eventhub-waker", "eventhub", (), "tokens", "read,ack", "eh", "eventhub-server-waker.token", True),
    Svc("eventhub-alerts", "eventhub", (), "tokens", "read,ack", "eh", "eventhub-server-alerts.token", True),
    # LAST on purpose: the Desk never reuses a token name (revoked ones included), so a rollback after its create would burn the user name.
    Svc("desk", "desk", (), "tokens", None, "ds", "desk.token", False),                                    # `submit` is fixed; names are unique forever (revoked ones too)
)
BY_NAME = {s.name: s for s in SERVICES}
USER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}\Z")
RESERVED = frozenset({"analysts", "waker", "eventhub-manual", "mcp", "owner", "admin", "finn", "test",
                      "desk", "registrar", "screener", "datafeeder", "newsfeeder", "eventhub-waker", "eventhub-alerts",
                      "predictor", "proxy", "hub"})
MAX_NAME = 40                                            # the services' own limit on a whole token name (multiuser.md section 2)
MAX_TTL = timedelta(days=90)                             # E1
TTL_RE = re.compile(r"^([1-9][0-9]*)([dhm])\Z")
STATUSES = ("active", "expired", "revoked")
ANY_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9_-]+)+\Z")
REDACT = re.compile(r"(?:df|nf|sc|eh|ds|rg|pd)_[A-Za-z0-9_\-+/=.]{8,}|[A-Za-z0-9_\-+/=]{40,}")
Row = namedtuple("Row", "name status expires calls")
PORTS = {"datafeeder": 8703, "newsfeeder": 8701, "screener": 8705, "registrar": 8707, "predictor": 8708, "eventhub-waker": 8704, "eventhub-alerts": 8704, "desk": 8706}
GRACE_RE = re.compile(r"^([1-9][0-9]*)([dhm])\Z")
MAX_GRACE = timedelta(days=1)
HUNG = 124                                               # the exit code r.call reports for a service call that hit --timeout


class UserError(FinnError):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def check_user(name):
    if not isinstance(name, str) or not USER_RE.match(name) or not name[0].isalpha():   # the services need a letter first
        raise UserError("the user name must be 1 to 24 characters of a-z, 0-9 and '-', starting with a letter (no '.', no '_')", 2)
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
    try:
        delta = timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: int(m.group(1))})
    except OverflowError:
        delta = MAX_TTL + timedelta(1)
    if delta > MAX_TTL:
        raise UserError("--ttl is at most 90d", 2)
    return ttl


def _redact(text):
    return REDACT.sub("[redacted]", text or "")


class _Run:
    def __init__(self, env, out, err, timeout=None):
        self.env = {k: v for k, v in env.items() if k != "FINN_AGENT_ROLE"}
        self.out, self.err = out, err
        self.bins = {}
        self.timeout = timeout
        self.hung = None                                     # the service whose call hit --timeout

    def locate(self, services):
        missing = [s.binary for s in services if shutil.which(s.binary, path=self.env.get("PATH", "")) is None]
        if missing:
            raise UserError("service CLI not found on PATH: " + ", ".join(sorted(set(missing))) + " (nothing was changed)", 3)
        self.bins = {s.binary: shutil.which(s.binary, path=self.env.get("PATH", "")) for s in services}

    def call(self, svc, *args):
        argv = [self.bins[svc.binary], *svc.glob, svc.group, *args]
        try:
            p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=self.env, check=False, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.hung = svc.name
            return HUNG, "", f"{svc.name} timed out after {self.timeout:g} s (the service did not answer; --timeout)"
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
            raise UserError("a service's `tokens list` printed unreadable JSON (nothing was changed)", 3) from None
        now = datetime.now(timezone.utc)
        for r in data if isinstance(data, list) else []:
            name, exp = r.get("name"), str(r.get("expires_at") or "")
            if not isinstance(name, str):
                continue
            status = "revoked" if r.get("revoked_at") else "active"
            try:
                when = datetime.fromisoformat(exp)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if status == "active" and when <= now:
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
    if out_dir is not None:
        if not out_dir.strip() or ".." in Path(out_dir).parts:
            raise UserError("--out must be a non-empty directory path without '..'", 2)
        base = Path(out_dir).expanduser().absolute()
    else:
        base = _home(env) / "users"
    return base / user / "secrets"


def _check_dir(d):
    """An existing staging directory must be a real directory (no symlink on the user/secrets part), mode 0700 and ours."""
    for p in (d, d.parent):
        if p.is_symlink():
            raise UserError(f"{p} is a symlink; refusing to write tokens through it (nothing was changed)", 2)
    if d.exists():
        st = d.stat()
        if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o700 or st.st_uid != os.getuid():
            raise UserError(f"{d} exists but is not a directory of mode 700 owned by you (nothing was changed)", 2)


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


def check_timeout(value):
    if value is None:
        return None
    if not isinstance(value, float) or not 0 < value < float("inf"):
        raise UserError("--timeout must be a positive number of seconds", 2)
    return value


def check_grace(grace):
    m = GRACE_RE.match(grace or "")
    if not m:
        raise UserError("--grace is required (for example 1h, 30m, 1d; at most 1d)", 2)
    delta = timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: min(int(m.group(1)), 10**6)})
    if delta > MAX_GRACE:
        raise UserError("--grace is at most 1d", 2)
    return grace


def run(args, env, out, err):
    action = args.sub
    r = _Run(env, out, err, check_timeout(getattr(args, "timeout", None)))
    if action == "list":
        return _list(r, args)
    user = check_user(args.name)
    if action == "rotate":
        check_grace(args.grace)
        return _rotate(r, env, user, args)
    if action == "audit":
        return _audit(r, user, args)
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
    _check_dir(d)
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
    if all(active.values()) and all(_file_ok(files[s.name], s.prefix) for s in SERVICES):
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
    final = {}
    for s in SERVICES:
        try:
            final[s.name] = _best([x for x in r.list_rows(s) if x.name == f"{user}.{s.name}"])
        except UserError:
            final[s.name] = None
            r.out.write(f"{s.name} list failed after create; the token exists (status unknown here)\n")
    for s in SERVICES:
        row = final[s.name]
        r.out.write(f"  {user}.{s.name}  {row.status if row else 'unknown'}  expires {row.expires if row and row.expires else '-'}  file {files[s.name]}\n")
    w1 = max(len(s.name) for s in SERVICES)
    urls = {s.name: f"http://127.0.0.1:{PORTS[s.name]}" for s in SERVICES}
    w2 = max(len(u) for u in urls.values())
    for s in SERVICES:                                       # for the owner to copy by hand; never a token value
        r.out.write(f"{s.name:<{w1}}  {urls[s.name]:<{w2}}  {files[s.name]}\n")
    return 0


def _best(rows):
    """The row that counts when a name has several: an active one first, then expired, then revoked."""
    for st in ("active", "expired", "revoked"):
        for x in rows:
            if x.status == st:
                return x
    return rows[0] if rows else None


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
        still = any(x.name == name and x.status != "revoked" and x.status != "expired" for x in r.list_rows(failing))   # unreadable status counts as active
    except UserError:
        still = True
    if still:
        stuck.append(failing)
        try:
            if stat.S_ISREG(os.lstat(files[failing.name]).st_mode):
                os.chmod(files[failing.name], 0o600)             # a live token must never sit in a loose file
        except OSError:
            pass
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
        if not stat.S_ISDIR(os.lstat(path).st_mode):             # files, symlinks (the link itself) and special files; never a directory
            os.unlink(path)
    except OSError:
        pass


class _Pin:
    """Pins a staging directory: opened once with O_DIRECTORY|O_NOFOLLOW; `check()` refuses if the path now names a different directory (swapped or replaced)."""
    def __init__(self, d):
        self.d = d
        try:
            self.fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as e:
            raise UserError(f"{d}: cannot open as a plain directory ({e.strerror}); nothing was changed", 2) from None
        st = os.fstat(self.fd)
        self.key = (st.st_dev, st.st_ino)

    def check(self):
        try:
            st = os.lstat(self.d)
        except OSError:
            st = None
        if st is None or (st.st_dev, st.st_ino) != self.key or not stat.S_ISDIR(st.st_mode):
            raise UserError(f"{self.d} changed while finn was working (not the directory it started with); refusing to touch files in it", 2)

    def close(self):
        os.close(self.fd)


def _delete_ours(r, svc, path):
    """`revoke --out`: delete one of finn's own files and print it; kept (and said so) unless it is a regular file, mode 600, with the token prefix; never follows a symlink."""
    def kept(why):
        r.out.write(f"{svc.name} kept {path} ({why})\n")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    except OSError as e:
        return kept("symlink or unreadable: " + (e.strerror or "error"))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return kept("not a regular file")
        if stat.S_IMODE(st.st_mode) != 0o600:
            return kept("mode is not 600")
        if os.read(fd, len(svc.prefix) + 1) != (svc.prefix + "_").encode():
            return kept(f"not a {svc.prefix}_ token file")
    except OSError as e:
        return kept(e.strerror or "error")
    finally:
        os.close(fd)
    try:
        os.unlink(path)
    except OSError as e:
        return kept(e.strerror or "error")
    r.out.write(f"{svc.name} deleted {path}\n")


def _revoke(r, env, user, args):
    d, files = _target_files(env, user, args)
    strict = getattr(args, "out", None) is not None
    pin = None
    if strict:
        _check_dir(d)
        pin = _Pin(d) if d.exists() else None

    def drop(s, active=False):
        if args.keep_files or args.dry_run:
            return
        if not strict:
            return _unlink(files[s.name])
        if active and pin is not None:                       # only a file of a token revoked in THIS run
            pin.check()
            _delete_ours(r, s, files[s.name])
    r.locate(SERVICES)
    failed = 0
    for s in SERVICES:
        if r.hung:
            break
        name = f"{user}.{s.name}"
        try:
            rows = [x for x in r.list_rows(s) if x.name == name]
        except UserError as e:
            r.out.write(f"{s.name} revoke FAILED {e}\n")
            failed += 1
            continue
        if any(x.status is None for x in rows):
            r.out.write(f"{s.name} revoke FAILED cannot read the status of {name} from `tokens list`\n")
            failed += 1
            continue
        if not any(x.status == "active" for x in rows):
            r.out.write(f"{s.name} revoke skipped none active\n")
            drop(s)                                              # (legacy mode only) a file of a dead or absent token is useless and would block a new add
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
        try:
            drop(s, True)
        except UserError as e:
            r.err.write(f"{e}\n")
            failed += 1
            break
    if pin is not None:
        pin.close()
    if not args.dry_run and not args.keep_files and not strict:
        _rmdirs([d, d.parent])
    if r.hung:
        r.err.write(f"stopped: {r.hung} timed out (--timeout); the services after it were not touched; run the command again to finish\n")
        return 4
    if failed:
        r.err.write(f"{failed} service(s) failed; the others were revoked; run the command again to finish\n")
        return 4
    return 0


def _list(r, args):
    r.locate(SERVICES)
    users = {}
    for s in SERVICES:
        per = {}
        for row in r.list_rows(s):
            u, _, suffix = row.name.partition(".")
            if suffix != s.name or not USER_RE.match(u) or (args.name and u != args.name):
                continue
            if row.status == "revoked" and not args.all:
                continue
            per.setdefault(u, []).append(row)
        for u, rows in per.items():
            row = _best(rows)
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


def _normalise(row):
    """One token row of a service's `audit --json`, with the services' slightly different key names mapped to name, status, expires, calls, last_used."""
    def pick(*keys):
        for k in keys:
            if row.get(k) is not None:
                return row[k]
        return None
    status = row.get("status")
    if not isinstance(status, str):
        status = "revoked" if pick("revoked_at", "revoked") else "active"
    return {"name": row["name"], "status": status, "expires": pick("expires", "expires_at"), "calls": pick("calls", "call_count"),
            "last_used": pick("last_used", "last_used_at")}


def _audit_rows(r, svc, user):
    code, stdout, stderr = r.call(svc, "audit", "--user", user, "--json")
    if code == HUNG:
        raise UserError(f"{svc.name}: {r.reason(stderr)}", 4)
    if code != 0:
        if "unrecognized arguments" in stderr:
            raise UserError(f"{svc.name}: its CLI has no `audit --user --json` yet (unrecognized arguments); finn refuses and changes nothing", 3)
        raise UserError(f"{svc.name}: `audit` failed: {r.reason(stderr)}", 4)
    try:
        data = json.loads(stdout)
    except ValueError:
        raise UserError(f"{svc.name}: `audit --json` printed unreadable JSON", 4) from None
    if isinstance(data, dict):
        data = data.get("tokens", data.get("rows", []))
    return [_normalise(x) for x in data if isinstance(x, dict) and x.get("name") == f"{user}.{svc.name}"] if isinstance(data, list) else []


def _audit(r, user, args):
    r.locate(SERVICES)
    result, failed = {}, 0
    for s in SERVICES:
        try:
            result[s.name] = _audit_rows(r, s, user)
        except UserError as e:
            if e.code == 3 or r.hung:
                raise
            r.err.write(f"{e}\n")
            result[s.name] = None
            failed += 1
    if args.json:
        r.out.write(json.dumps(result, sort_keys=False) + "\n")
    else:
        for s in SERVICES:
            rows = result[s.name]
            if rows is None:
                r.out.write(f"{user}.{s.name}  audit FAILED\n")
            for x in rows or []:
                r.out.write(f"{x['name']}  {x['status']}  expires {x['expires'] or '-'}  calls {x['calls'] if x['calls'] is not None else '-'}  "
                            f"last_used {x['last_used'] or '-'}\n")
    return 4 if failed else 0


def _rotate(r, env, user, args):
    d, files = _target_files(env, user, args)
    _check_dir(d)
    r.locate(SERVICES)
    tmp = {s.name: d / (s.file + ".new") for s in SERVICES}
    stale = [str(p) for p in tmp.values() if os.path.lexists(p)]
    if stale:
        raise UserError(f"temporary file(s) already exist: {', '.join(stale)}; finn never overwrites them (nothing was changed)", 3)
    missing = [s.name for s in SERVICES if not _file_ok(files[s.name], s.prefix)]
    if missing:
        raise UserError(f"no valid token file in {d} for: {', '.join(missing)} (run `finn user add` first; nothing was changed)", 3)
    for s in SERVICES:
        rows = [x for x in r.list_rows(s) if x.name == f"{user}.{s.name}"]
        if not any(x.status == "active" for x in rows):
            raise UserError(f"{s.name}: {user}.{s.name} has no active token (nothing was changed)", 3)
    pin = _Pin(d)
    try:
        return _rotate_run(r, user, args, d, files, tmp, pin)
    finally:
        pin.close()


def _install(r, d, files, tmp, rotated, pin):
    """Rename the `.new` file of every service in `rotated` over its final name; one failure never stops the rest and is always reported. Returns the failed names."""
    bad = []
    try:
        pin.check()
    except UserError as e:
        r.err.write(f"{e}\n")
        return [s.name for s in rotated]
    for s in rotated:
        try:
            os.replace(tmp[s.name], files[s.name])
        except OSError as e:
            bad.append(s.name)
            r.err.write(f"{s.name}: could not install the new token file ({e.strerror}); the NEW token is in {tmp[s.name]} (not removed), the old file {files[s.name]} is unchanged\n")
    return bad


def _rotate_run(r, user, args, d, files, tmp, pin):
    done = []
    for s in SERVICES:
        code, _o, stderr = r.call(s, "rotate", f"{user}.{s.name}", "--grace", args.grace, "--file", str(tmp[s.name]))
        if code == 0 and _file_ok(tmp[s.name], s.prefix):
            r.out.write(f"{s.name} rotate ok\n")
            done.append(s)
            continue
        refused = code not in (0, HUNG) and "unrecognized arguments" in stderr
        reason = r.reason(stderr) if code else "the new token file is missing, not a regular file, not mode 600 or has the wrong prefix"
        r.out.write(f"{s.name} rotate FAILED {reason}\n")
        _unlink(tmp[s.name])                                 # this call created it (none existed before); the service did not rotate, so the old token stays
        if refused:
            r.err.write(f"{s.name}: its CLI has no `rotate --grace --file` yet (unrecognized arguments); finn refuses\n")
        if not done:
            r.err.write(f"{s.name} was the first service; nothing was rotated\n")
            return 3 if refused else 4
        bad = _install(r, d, files, tmp, done, pin)
        on_new = [x.name for x in done if x.name not in bad]
        old = [x.name for x in SERVICES if x.name not in on_new]
        r.err.write(f"rotation stopped at {s.name}. Now on the NEW token (file replaced; the old token dies when the grace {args.grace} ends): {', '.join(on_new) or 'none'}. "
                    f"Still on the OLD token: {', '.join(old)}. Run `finn user rotate {user}` again to rotate the rest "
                    f"(the services already rotated will get yet another token, which is harmless)\n")
        return 4
    bad = _install(r, d, files, tmp, done, pin)
    if bad:
        r.err.write(f"rotation finished at the services but {', '.join(bad)} could not be installed (see above); run `finn user rotate {user}` again after fixing it\n")
        return 4
    r.out.write(f"user {user}: eight tokens rotated, files in {d} replaced (mode 600, never shown); the old tokens stay valid for {args.grace}\n")
    return 0
