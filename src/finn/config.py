"""Where finn keeps its files and which Server addresses it may call (docs/proxy.md section 2).

    FINN_HOME (default ~/.finn)
      config.json            {"bases": {"datafeeder": "https://hub.example/datafeeder", ...}}   one base per service, WITHOUT `/v1`
                             (Mode R: the Proxy prefix; Mode L: http://127.0.0.1:<port>). The owner's file; no command writes it.
      secrets/<service>.token   one token per service (mode 600); the Desk's is `desk.token`, scope `submit`; the Predictor's is `predictor.token` (`pd_`, scope `read`)
      w7.db                  STAND-IN for the personal Registrar (W7): approvals, consents, submissions, requests (append-only)
      portfolios/NAME.json   STAND-IN for W9: the owner's portfolio definition and cash (owner numbers, never defaulted)
No command accepts a token path, a DSN or a URL (operator-tools.md section 3): all of that comes from here.
"""
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from finn.errors import FinnError

SERVICES = ("datafeeder", "newsfeeder", "screener", "eventhub", "desk", "registrar", "predictor", "localhub")
SERVER_HUB_PORTS = frozenset({8704, 8804})        # the Server's public EventHub: never a target of a finn write (WR3, D10)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}\Z")


def finn_home() -> Path:
    raw = os.environ.get("FINN_HOME")
    return (Path(raw).expanduser() if raw else Path.home() / ".finn").absolute()


class Config:
    def __init__(self, home=None):
        self.home = Path(home).absolute() if home else finn_home()

    @property
    def w7_path(self): return self.home / "w7.db"
    @property
    def portfolios_dir(self): return self.home / "portfolios"

    def _load(self):
        try:
            data = json.loads((self.home / "config.json").read_text())
        except (OSError, ValueError):
            raise FinnError("finn is not configured: the owner's config.json is missing or unreadable") from None
        return data if isinstance(data, dict) else {}

    def base(self, service):
        if service not in SERVICES:
            raise FinnError(f"unknown service {service!r}")
        url = (self._load().get("bases") or {}).get(service)
        if not isinstance(url, str) or not url:
            raise FinnError(f"no base URL for {service} in config.json")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise FinnError(f"the {service} base URL must be http(s) with a host, no credentials, no query")
        if parts.scheme == "http" and parts.hostname not in LOOPBACK:
            raise FinnError(f"the {service} base URL must be https unless it is loopback (a token never travels in the clear)")
        if parts.path.rstrip("/").endswith("/v1"):
            raise FinnError(f"the {service} base URL must not end in /v1 (finn adds it)")
        return url.rstrip("/")

    def token(self, service):
        path = self.home / "secrets" / f"{service}.token"
        try:
            if path.stat().st_mode & 0o077:
                raise FinnError(f"the {service} token file must be mode 600")
            token = path.read_text().strip()
        except OSError:
            raise FinnError(f"cannot read the {service} token file") from None
        if not token or len(token.split()) != 1:
            raise FinnError(f"the {service} token file must hold exactly one token")
        return token
