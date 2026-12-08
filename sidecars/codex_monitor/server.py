"""Serve the Antigravity Codex Monitor on loopback."""

import hmac
import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# Retain the existing module exports for callers of the HTTP sidecar.
from sidecars.codex_monitor.backend import (
    Event, Lock, MonitorBackend, Thread, _ETAG_FIELDS, _PROBE_ENTRY, _PROBE_TERM_GRACE_S,
    _PROBE_TIMEOUT_S, _decimal, _etag, _etag_for_key, _first, _route, base64, dispatch_view,
    env, gpu_inventory, hashlib, live_events, live_state, resolve_registry_dir, scripts_dir,
    subprocess, time,
)


_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/render.js": ("render.js", "application/javascript; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'")
_MAX_PROBE_BODY = 16 * 1024


class _HTTPMonitorBackend(MonitorBackend):
    @property
    def probe_timeout(self):
        return _PROBE_TIMEOUT_S

    @property
    def probe_term_grace(self):
        return _PROBE_TERM_GRACE_S


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        self.backend = _HTTPMonitorBackend(Path("."), secret=b"")
        super().__init__(*args, **kwargs)

    @property
    def registry_dir(self):
        return self.backend.registry_dir

    @registry_dir.setter
    def registry_dir(self, value):
        self.backend.registry_dir = value

    @property
    def cluster_path(self):
        return self.backend.cluster_path

    @cluster_path.setter
    def cluster_path(self, value):
        self.backend.cluster_path = value

    @property
    def ui_token(self):
        return self.backend.secret

    @ui_token.setter
    def ui_token(self, value):
        self.backend.secret = value

    @property
    def liveness_cache(self):
        return self.backend.liveness_cache

    @liveness_cache.setter
    def liveness_cache(self, value):
        self.backend.liveness_cache = value

    @property
    def continuation_cache(self):
        return self.backend.continuation_cache

    @continuation_cache.setter
    def continuation_cache(self, value):
        self.backend.continuation_cache = value

    @property
    def _probe_launcher(self):
        return self.backend.probe_launcher

    @_probe_launcher.setter
    def _probe_launcher(self, value):
        self.backend.probe_launcher = value

    @property
    def _probe_thread(self):
        return self.backend._probe_thread

    def is_probe_running(self):
        return self.backend.is_probe_running()

    def trigger_gpu_probe(self, *, host_ids, reason):
        return self.backend.trigger_gpu_probe(host_ids=host_ids, reason=reason)

    def shutdown_probe(self):
        self.backend.shutdown_probe()

    def server_close(self):
        self.shutdown_probe()
        super().server_close()

    def handle_error(self, request, client_address):
        # The default traceback may include request-derived data or registry paths.
        pass


class MonitorHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.command not in {"GET", "POST"}:
            self._json(405, {"error": "method_not_allowed"}, (("Allow", "GET"),))
            return False
        # BaseHTTPRequestHandler collapses leading slashes. Match the original target.
        self.path = self.requestline.split()[1]
        return True

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": "invalid_request"})

    def _respond(self, status, body=None, mime=None, headers=()):
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if body is not None:
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body is not None and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload, headers=()):
        self._respond(status, json.dumps(payload, allow_nan=False).encode("ascii"),
                      "application/json; charset=utf-8", headers)

    def _api_response(self, status, headers, payload):
        if payload is None:
            self._respond(status, headers=headers.items())
        else:
            self._json(status, payload, headers.items())

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in _STATIC:
            filename, mime = _STATIC[path]
            try:
                body = (self.server.static_dir / filename).read_bytes()
            except OSError:
                self._json(404, {"error": "not_found"})
                return
            headers = (("Content-Security-Policy", _CSP),) if path == "/" else ()
            self._respond(200, body, mime, headers)
            return

        if _route(path)[0] != "GET":
            self._json(404, {"error": "not_found"})
            return

        params = parse_qs(query, keep_blank_values=True)
        supplied = self.headers.get("X-Sidecar-Token", _first(params, "token", ""))
        if not hmac.compare_digest(supplied.encode("utf-8"), self.server.ui_token):
            self._json(401, {"error": "unauthorized"})
            return

        self._api_response(*self.server.backend.handle_request("GET", path, query=params, headers=self.headers))

    def do_POST(self):
        path = self.path.partition("?")[0]
        if _route(path)[0] != "POST":
            self._json(404, {"error": "not_found"})
            return
        supplied = self.headers.get("X-Sidecar-Token", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), self.server.ui_token):
            self._json(401, {"error": "unauthorized"})
            return

        try:
            length = _decimal(self.headers.get("Content-Length", "0"))
            if length > _MAX_PROBE_BODY or self.headers.get("Transfer-Encoding") is not None:
                raise ValueError("Invalid probe body length")
            if length:
                self.connection.settimeout(5)
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("Incomplete probe body")
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError("Invalid probe request")
            else:
                payload = {}
        except (OSError, ValueError, RecursionError):
            self._json(400, {"error": "invalid_body"})
            return
        self._api_response(*self.server.backend.handle_request("POST", path, body=payload))


def create_server(registry_dir, *, token, port=0, static_dir=None, cluster_path=None, probe_launcher=None):
    if not isinstance(token, str) or not token.strip():
        raise ValueError("A UI token is required")
    ui_token = token.encode("utf-8")
    server = MonitorServer(("127.0.0.1", port), MonitorHandler)
    server.registry_dir = Path(registry_dir)
    server.ui_token = ui_token
    server.cluster_path = cluster_path
    if probe_launcher is not None:
        server._probe_launcher = probe_launcher
    server.static_dir = Path(static_dir) if static_dir is not None else Path(__file__).resolve().parent / "static"
    return server


def main():
    try:
        port = _decimal(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", ""))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid TCP port")
    except ValueError:
        print("[sidecar] ANTIGRAVITY_SIDECAR_WEB_PORT must be a TCP port in 1–65535", file=sys.stderr)
        return 1
    token = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
    if not token.strip():
        print("[sidecar] ANTIGRAVITY_SIDECAR_UI_TOKEN is required", file=sys.stderr)
        return 1
    try:
        server = create_server(resolve_registry_dir(), token=token, port=port)
    except (OSError, ValueError, RuntimeError):
        print("[sidecar] could not initialize the loopback listener", file=sys.stderr)
        return 1

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    with server:
        server.timeout = 0.25
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        print(f"[sidecar] listening on 127.0.0.1:{port}", flush=True)
        while not stopping:
            server.handle_request()
    return 0


if __name__ == "__main__":
    sys.exit(main())
