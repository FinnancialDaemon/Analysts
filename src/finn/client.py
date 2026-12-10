"""The Server client of W13: GET for reads, two reviewed POSTs (IF-B4 and IF-B7), nothing else (WR3, docs/proxy.md sections 5 and 7).

Verified TLS (system store), no redirect following, no proxy variables, a token sent only to the base configured for that service.
`urllib` only. The write guard runs before any socket opens.
"""
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlencode

from finn.errors import FinnError

TIMEOUT = 10.0
MAX_POST_BYTES = 256
# IF-B4 (submission) and IF-B7 (ticker request). IF-B3 (the cursor) is the Waker's: finn never moves a cursor.
WRITE_ROUTES = frozenset({("desk", "/v1/submissions"), ("screener", "/v1/ticker-requests")})
PATH_RE = re.compile(r"^/v1/[A-Za-z0-9._~%:^=\-/]*\Z")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class Server:
    def __init__(self, config):
        self.config = config

    def _call(self, method, service, path, query=None, body=None):
        url = self.config.base(service) + path + (("?" + urlencode(query)) if query else "")
        headers = {"Authorization": f"Bearer {self.config.token(service)}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _opener().open(req, timeout=TIMEOUT) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:         # 3xx without a handler, 4xx, 5xx: the status is the answer
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise FinnError(f"{service} unreachable ({e.__class__.__name__})") from None
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        return status, payload if isinstance(payload, dict) else {"reason": f"unexpected reply (HTTP {status})"}

    def get(self, service, path, query=None):
        if not PATH_RE.match(path) or ".." in path or "?" in path:
            raise FinnError("refused: not a /v1 route path")
        return self._call("GET", service, path, {k: v for k, v in (query or {}).items() if v is not None} or None)

    def get_status(self, path, query=None, service="datafeeder"):
        """(status, payload) in the shape `analysts.levels.run_with` wants for a get."""
        return self.get(service, path, query)

    def post(self, service, path, body: bytes):
        if (service, path) not in WRITE_ROUTES:
            raise FinnError(f"refused: POST {service}{path} is not a reviewed write route (WR3)")
        if not isinstance(body, bytes) or len(body) > MAX_POST_BYTES:
            raise FinnError(f"refused: the body is at most {MAX_POST_BYTES} bytes")
        return self._call("POST", service, path, None, body)
