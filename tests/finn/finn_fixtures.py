"""Fake Server for finn tests: a loopback HTTP server that records every request (method, path, query, body, auth) and answers from a table."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class FakeServer:
    def __init__(self):
        self.requests = []
        self.routes = {}            # (method, path) -> (status, obj) or callable(request) -> (status, obj)
        self.on_request = None      # hook run before answering (the socket-capture tests)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _go(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                path, _, query = self.path.partition("?")
                req = {"method": method, "path": path, "query": query, "body": body, "auth": self.headers.get("Authorization"), "raw": self.path}
                outer.requests.append(req)
                if outer.on_request:
                    outer.on_request(req)
                hit = outer.routes.get((method, path))
                status, obj = (hit(req) if callable(hit) else hit) if hit is not None else (404, {"code": "not_found", "reason": "no such route"})
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self): self._go("GET")
            def do_POST(self): self._go("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


@pytest.fixture
def fhome(tmp_path, server, monkeypatch):
    """A finn home with every service pointed at the fake server (one path prefix each, like the Proxy) and tokens in mode 600."""
    home = tmp_path / "finn_home"
    (home / "secrets").mkdir(parents=True)
    bases = {s: f"{server.url}/{s}" for s in ("datafeeder", "newsfeeder", "screener", "eventhub", "desk", "registrar", "predictor")}
    (home / "config.json").write_text(json.dumps({"bases": bases}))
    for s in bases:
        p = home / "secrets" / f"{s}.token"
        p.write_text(f"tok_{s}_secretvalue\n")
        p.chmod(0o600)
    monkeypatch.setenv("FINN_HOME", str(home))
    for v in ("FINN_AGENT_ROLE", "FINN_AGENT_HOST", "FINN_SESSION"):
        monkeypatch.delenv(v, raising=False)
    return home
