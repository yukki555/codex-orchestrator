"""Serve the Codex Monitor MCP App over newline-delimited JSON-RPC."""

import argparse
import json
import math
import os
import re
import secrets
import signal
import sys
from pathlib import Path

if __package__:
    from .backend import MonitorBackend, resolve_registry_dir
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from backend import MonitorBackend, resolve_registry_dir


VERSION = "4.5.0"
APP_URI = "ui://codex-monitor/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
_APP_META = {"ui": {"prefersBorder": False}}
_HERE = Path(__file__).resolve().parent
_TOOLS = [
    {
        "name": "open_codex_monitor",
        "title": "Codex Monitor",
        "description": "Open the Codex Monitor full-page dashboard showing live Codex runs, Dispatch cluster jobs, and GPU capacity.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {"entrypoints": [{"type": "global", "title": "Codex Monitor"}]},
        },
    },
    {
        "name": "monitor_api",
        "title": "Codex Monitor API",
        "description": "App-only data and GPU probe bridge for the Codex Monitor MCP App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "path": {"type": "string"},
                "query": {"type": "object"},
                "headers": {"type": "object"},
                "body": {"type": "object"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]
_API_ARGUMENTS = _TOOLS[1]["inputSchema"]["properties"].keys()


class _RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _content(text):
    return [{"type": "text", "text": text}]


def _tool_error(message):
    return {"content": _content(message), "isError": True}


def _escape_end_tag(source, tag):
    return re.sub(rf"</{tag}", lambda match: r"<\/" + match[0][2:], source, flags=re.IGNORECASE)


class MonitorMcpServer:
    def __init__(self, backend, *, mcp_app_dir=None, static_dir=None):
        self.backend = backend
        self.mcp_app_dir = _HERE / "mcp_app" if mcp_app_dir is None else Path(mcp_app_dir)
        self.static_dir = _HERE / "static" if static_dir is None else Path(static_dir)

    def handle(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            return _error(None, -32600, "Invalid Request")
        if "id" not in request or request["method"] in {"notifications/initialized", "notifications/cancelled"}:
            return None
        request_id = request["id"]
        if type(request_id) not in (str, int, float, type(None)):
            return _error(None, -32600, "Invalid Request")
        if type(request_id) is float and not math.isfinite(request_id):
            return _error(None, -32600, "Invalid Request")
        try:
            result = self._dispatch(request["method"], request.get("params", {}))
        except _RpcError as error:
            return _error(request_id, error.code, str(error))
        except (OSError, ValueError, RecursionError):
            return _error(request_id, -32603, "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method, params):
        if method == "initialize":
            if not isinstance(params, dict):
                raise _RpcError(-32602, "Invalid params")
            version = params.get("protocolVersion")
            return {
                "protocolVersion": version if isinstance(version, str) and version else "2025-06-18",
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "codex-monitor", "version": VERSION},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": _TOOLS}
        if method == "tools/call":
            if not isinstance(params, dict):
                raise _RpcError(-32602, "Invalid params")
            arguments = params.get("arguments", {})
            if params.get("name") == "open_codex_monitor":
                if not isinstance(arguments, dict) or arguments:
                    return _tool_error("open_codex_monitor takes no arguments")
                summary = self.backend.summary()
                return {
                    "content": _content(
                        f"Live Codex runs: {summary['liveCodexRuns']}. "
                        f"Active Dispatch runs: {summary['activeDispatchRuns']}. "
                        f"GPU hosts: {summary['gpuHosts']}."
                    ),
                    "structuredContent": {
                        "mode": "mcp_app", "surface": "global", "defaultScope": "all", "summary": summary,
                    },
                }
            if params.get("name") == "monitor_api":
                return self._monitor_api(arguments)
            raise _RpcError(-32602, "Unknown tool")
        if method == "resources/list":
            return {"resources": [{
                "uri": APP_URI, "name": "Codex Monitor", "mimeType": APP_MIME_TYPE, "_meta": _APP_META,
            }]}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read":
            if not isinstance(params, dict) or params.get("uri") != APP_URI:
                raise _RpcError(-32002, "Resource not found")
            return {"contents": [{
                "uri": APP_URI, "mimeType": APP_MIME_TYPE, "text": self._app_html(), "_meta": _APP_META,
            }]}
        raise _RpcError(-32601, "Method not found")

    def _monitor_api(self, arguments):
        if not isinstance(arguments, dict) or arguments.keys() - _API_ARGUMENTS:
            return _tool_error("Invalid monitor_api arguments")
        path = arguments.get("path")
        method = arguments.get("method", "GET")
        if (not isinstance(path, str) or method not in ("GET", "POST")
                or any(key in arguments and not isinstance(arguments[key], dict)
                       for key in ("query", "headers", "body"))):
            return _tool_error("Expected a path, a GET or POST method, and object-valued query, headers and body")
        query = {}
        for key, value in arguments.get("query", {}).items():
            if isinstance(value, str):
                query[key] = [value]
            elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                query[key] = value
            else:
                return _tool_error("Query values must be strings or arrays of strings")
        status, headers, body = self.backend.handle_request(
            method, path, query=query, headers=arguments.get("headers"), body=arguments.get("body"),
        )
        return {
            "content": _content(f"HTTP {status} {path}"),
            "structuredContent": {
                "status": status, "headers": {key.lower(): value for key, value in headers.items()}, "body": body,
            },
        }

    def _app_html(self):
        sdk_path = self.mcp_app_dir / "mcp_app_sdk.js"
        try:
            sdk = sdk_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise _RpcError(-32603, "Codex Monitor MCP App SDK is missing (mcp_app/mcp_app_sdk.js)") from None
        markup = (self.static_dir / "index.html").read_text(encoding="utf-8")
        css = (self.static_dir / "style.css").read_text(encoding="utf-8")
        scripts = [sdk, (self.mcp_app_dir / "mcp_bridge.js").read_text(encoding="utf-8")]
        for name in ("render.js", "app.js"):
            markup = markup.replace(f'  <script src="/static/{name}" defer></script>\n', "", 1)
            scripts.append((self.static_dir / name).read_text(encoding="utf-8"))
        # Inline scripts run after the dashboard DOM exists, as the deferred scripts do in HTTP mode.
        inline = "\n".join(f"<script>\n{_escape_end_tag(source, 'script')}\n</script>" for source in scripts)
        markup = markup.replace("</body>", inline + "\n</body>", 1)
        return markup.replace('<link rel="stylesheet" href="/static/style.css">',
                              f"<style>\n{_escape_end_tag(css, 'style')}\n</style>", 1)


def _invalid_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir")
    parser.add_argument("--cluster-path", type=Path)
    args = parser.parse_args()
    data_dir = (args.data_dir or "").strip()
    registry = (Path(data_dir).expanduser() / "live_runs" / "v1"
                if data_dir and not re.fullmatch(r"\$\{[^{}]*\}", data_dir) else resolve_registry_dir(os.environ))
    backend = MonitorBackend(
        registry, secret=secrets.token_hex(32).encode("utf-8"),
        cluster_path=args.cluster_path.expanduser() if args.cluster_path is not None else None,
    )
    server = MonitorMcpServer(backend)
    stopping = False
    interruptible = False

    def stop(signum, frame):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        # Let requests finish starting any probe before the finally block reaps it.
        if interruptible:
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while True:
            interruptible = True
            if stopping:
                break
            line = sys.stdin.buffer.readline()
            interruptible = False
            if not line or stopping:
                break
            if not line.strip():
                continue
            try:
                request = json.loads(line, parse_constant=_invalid_json_constant)
            except (ValueError, RecursionError):
                response = _error(None, -32700, "Parse error")
            else:
                response = server.handle(request)
            if response is not None:
                interruptible = True
                if stopping:
                    break
                print(json.dumps(response, allow_nan=False), flush=True)
    finally:
        interruptible = False
        backend.shutdown_probe()
    return 0


if __name__ == "__main__":
    sys.exit(main())
