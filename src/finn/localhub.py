"""The Workstation's PRIVATE hub (W6, 8714): the only place finn publishes anything (IF-W19). Loopback only; the Server hub's ports are refused (WR3, D10)."""
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from finn.client import _opener
from finn.config import LOOPBACK, SERVER_HUB_PORTS
from finn.errors import FinnError


class LocalHub:
    def __init__(self, config):
        self.config = config

    def _target(self):
        url = self.config.base("localhub")
        p = urlsplit(url)
        if p.hostname not in LOOPBACK or p.scheme != "http" or p.port in SERVER_HUB_PORTS:
            raise FinnError("the private hub must be http on loopback and never the Server's hub (private events never go to the Server)")
        return url

    def publish(self, fact):
        url = self._target()
        req = urllib.request.Request(url + "/v1/events", data=json.dumps(fact).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {self.config.token('localhub-publish')}", "Content-Type": "application/json"})
        try:
            with _opener().open(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            raise FinnError(f"the private hub refused the event (HTTP {e.code})") from None
        except (urllib.error.URLError, OSError):
            raise FinnError("the private hub is not reachable") from None
