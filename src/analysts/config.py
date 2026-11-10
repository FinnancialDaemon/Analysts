"""Where Analysts keeps its files and where the services it reads listen.

    ANALYSTS_HOME (default ~/.analysts)         --home DIR overrides it
      secrets/                    one read token per service: datafeeder.token, newsfeeder.token, eventhub.token
                                  (mode 600, created by each service's own CLI, outside any repo)
      instances/<name>/           analysts.db (working copy: drafts, plans, Counsel verdicts, reports, settings, the filing outbox; mode 600)
      notes/                      the person's note files NAME.md (long ideas or requests; an event carries only the name); agents read, never write

Ports are the siblings' (DataFeeder 8703, NewsFeeder 8701, EventHub 8704; +100 for an instance named `live`); the
service's own PORT variable overrides. Every URL is loopback: tokens never leave this machine.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path

from analysts.errors import ConfigError

DEFAULT_INSTANCE = "default"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
SERVICE_PORTS = {"newsfeeder": 8701, "datafeeder": 8703, "eventhub": 8704}
SERVICE_ENV = {"newsfeeder": "NEWSFEEDER_PORT", "datafeeder": "DATAFEEDER_PORT", "eventhub": "EVENTHUB_PORT"}


def analysts_home() -> Path:
    raw = os.environ.get("ANALYSTS_HOME")
    return (Path(raw).expanduser() if raw else Path.home() / ".analysts").absolute()


@dataclass(frozen=True)
class Instance:
    name: str
    home: Path

    @property
    def root(self) -> Path: return self.home / "instances" / self.name
    @property
    def db_path(self) -> Path: return self.root / "analysts.db"
    @property
    def notes_dir(self) -> Path: return self.home / "notes"      # the person's own note files (ideas, long requests); read-only to agents
    @property
    def run_dir(self) -> Path: return self.root / "run"
    @property
    def logs_dir(self) -> Path: return self.root / "logs"
    @property
    def pidfile(self) -> Path: return self.run_dir / "waker.pid"
    @property
    def logfile(self) -> Path: return self.logs_dir / "waker.log"
    @property
    def secrets_dir(self) -> Path: return self.home / "secrets"

    def token_file(self, service: str) -> Path:
        if service not in SERVICE_PORTS:
            raise ConfigError(f"unknown service {service!r}")
        return self.secrets_dir / f"{service}.token"

    def service_url(self, service: str) -> str:
        if service not in SERVICE_PORTS:
            raise ConfigError(f"{service} has no API yet")
        env = os.environ.get(SERVICE_ENV[service], "").strip()
        if env:
            if not env.isdigit() or not 0 < int(env) <= 65535:
                raise ConfigError(f"{SERVICE_ENV[service]} must be a port number")
            port = int(env)
        else:
            port = SERVICE_PORTS[service] + (100 if self.name == "live" else 0)
        return f"http://127.0.0.1:{port}"


def get_instance(name: str | None = None, home: Path | str | None = None) -> Instance:
    name = name or os.environ.get("ANALYSTS_INSTANCE") or DEFAULT_INSTANCE
    if not NAME_RE.fullmatch(name):
        raise ConfigError(f"bad instance name {name!r}")
    return Instance(name, Path(home).expanduser().absolute() if home else analysts_home())
