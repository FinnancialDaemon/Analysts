"""Fake service CLIs for the `finn user` tests: executables in a temp dir that emulate each service's local token CLI (state in a JSON file).
No real token command is ever run. Behaviour is switched by FAKE_FAIL (a JSON object: "<service>:<verb>" -> "exit" | "nofile" | "badmode")."""
import os
import stat
import sys

PREFIX = {"datafeeder": "df", "newsfeeder": "nf", "screener": "sc", "registrar": "rg", "desk": "ds", "predictor": "pd", "eventhub-waker": "eh", "eventhub-alerts": "eh"}
BINARY = {"datafeeder": "datafeeder", "newsfeeder": "newsfeeder", "screener": "screener", "registrar": "registrar", "desk": "desk", "predictor": "predictor",
          "eventhub-waker": "eventhub", "eventhub-alerts": "eventhub"}

SCRIPT = r'''#!{py}
import json, os, secrets, sys
from pathlib import Path
binary = {binary!r}
state_path = Path(os.environ["FAKE_STATE"]) / (binary + ".json")
state = json.loads(state_path.read_text()) if state_path.exists() else {{"tokens": []}}
fail = json.loads(os.environ.get("FAKE_FAIL", "{{}}"))
argv = sys.argv[1:]
with open(Path(os.environ["FAKE_STATE"]) / "argv.log", "a") as log:
    log.write(binary + " " + " ".join(argv) + "\n")
verbs = {{"tokens", "token"}}
i = next(k for k, a in enumerate(argv) if a in verbs)
glob, rest = argv[:i], argv[i + 1:]
verb = rest[0]
def save(): state_path.write_text(json.dumps(state))
def opt(name):
    return rest[rest.index(name) + 1] if name in rest else None
name = rest[1] if len(rest) > 1 else None
key = (name.split(".", 1)[1] if name and "." in name else "") + ":" + verb
def failing(mode):
    return fail.get(key) == mode or fail.get(binary + ":" + verb) == mode
if failing("sleep"):
    import time; time.sleep(30)
if failing("unrec"):
    print("error: unrecognized arguments: --file", file=sys.stderr); sys.exit(2)
if verb == "list":
    for t in state["tokens"]:
        status = "revoked" if t["revoked"] else "active"
        print(f"{{t['name']:20}} {{t['id']}} {{status:8}} scopes={{t['scopes']}} expires=2027-02-01 calls=3")
elif verb == "create":
    if failing("exit"):
        print("error: simulated failure", file=sys.stderr); sys.exit(1)
    ttl, f = opt("--ttl"), opt("--file")
    if not ttl or not f:
        print("error: --ttl and --file are required", file=sys.stderr); sys.exit(2)
    if any(t["name"] == name and not t["revoked"] for t in state["tokens"]):
        print("error: a token with that name exists", file=sys.stderr); sys.exit(1)
    secret = {prefix!r} + "_" + secrets.token_hex(8) + "_" + secrets.token_hex(32)
    state["tokens"].append({{"name": name, "id": secrets.token_hex(8), "revoked": False, "scopes": opt("--scopes") or "fixed", "ttl": ttl, "glob": glob}})
    save()
    if not failing("nofile"):
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if not failing("badmode") else 0o644)
        os.fchmod(fd, 0o600 if not failing("badmode") else 0o644)
        os.write(fd, (secret + "\n").encode()); os.close(fd)
    print(f"token {{name}} written to {{f}} (mode 600); it is not shown")
elif verb == "revoke":
    if failing("exit"):
        print("error: simulated revoke failure", file=sys.stderr); sys.exit(1)
    hit = [t for t in state["tokens"] if t["name"] == name and not t["revoked"]]
    if not hit:
        print("error: no active token with that name", file=sys.stderr); sys.exit(1)
    hit[0]["revoked"] = True; save(); print("revoked " + hit[0]["id"])
elif verb == "rotate":
    if failing("exit"):
        print("error: simulated rotate failure", file=sys.stderr); sys.exit(1)
    grace, f = opt("--grace"), opt("--file")
    if not grace or not f:
        print("error: --grace and --file are required", file=sys.stderr); sys.exit(2)
    hit = [t for t in state["tokens"] if t["name"] == name and not t["revoked"]]
    if not hit:
        print("error: no active token with that name", file=sys.stderr); sys.exit(1)
    secret = {prefix!r} + "_" + secrets.token_hex(8) + "_" + secrets.token_hex(32)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, (secret + "\n").encode()); os.close(fd)
    state["tokens"].append({{"name": name, "id": secrets.token_hex(8), "revoked": False, "scopes": hit[0]["scopes"], "grace": grace, "glob": glob}})
    save(); print(f)
elif verb == "audit":
    user = opt("--user")
    if failing("exit"):
        print("error: simulated audit failure", file=sys.stderr); sys.exit(1)
    desk = binary == "desk"
    rows = []
    for t in state["tokens"]:
        if t["name"].startswith(user + "."):
            rows.append({{"name": t["name"], "status": "revoked" if t["revoked"] else "active", ("expires_at" if desk else "expires"): "2027-02-01T00:00:00Z",
                          ("call_count" if desk else "calls"): 3, **({{}} if binary == "predictor" else {{("last_used_at" if desk else "last_used"): "2026-12-01T10:00:00Z"}})}})
    print(json.dumps(rows))
else:
    print("error: unsupported in fake", file=sys.stderr); sys.exit(2)
'''


def install(bindir, py=sys.executable):
    bindir.mkdir(parents=True, exist_ok=True)
    for binary in sorted(set(BINARY.values())):
        p = bindir / binary
        p.write_text(SCRIPT.format(py=py, binary=binary, prefix=_prefix_for(binary)))
        p.chmod(p.stat().st_mode | stat.S_IXUSR)


def _prefix_for(binary):
    # one fake per binary: eventhub makes eh_, the rest their own; the prefix is chosen from the token name suffix at create time in real services
    return {"datafeeder": "df", "newsfeeder": "nf", "screener": "sc", "registrar": "rg", "desk": "ds", "predictor": "pd", "eventhub": "eh"}[binary]
