"""Exercise the Codex Monitor MCP App without a host, SDK bundle, or GPU hardware."""

import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
from unittest import mock

if __package__:
    from ._support import ROOT, TempDirTestCase
    from .test_monitor_http import NODE_MONITOR, item, line
else:
    from _support import ROOT, TempDirTestCase
    from test_monitor_http import NODE_MONITOR, item, line

from sidecars.codex_monitor.backend import MonitorBackend
from sidecars.codex_monitor.mcp_server import APP_URI, MonitorMcpServer


SIDECAR = ROOT / "sidecars" / "codex_monitor"
RUN_ID = "a" * 32


class MonitorMcpTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.temp / "data"
        self.registry = self.data / "live_runs" / "v1"
        self.cluster = self.temp / "clusters.json"
        self.launcher = mock.Mock()
        self.backend = MonitorBackend(self.registry, secret=b"mcp-test-secret",
                                      cluster_path=self.cluster, probe_launcher=self.launcher)
        self.addCleanup(self.backend.shutdown_probe)
        self.server = MonitorMcpServer(self.backend)

    def rpc(self, method, params=None):
        request = {"jsonrpc": "2.0", "id": "request", "method": method}
        if params is not None:
            request["params"] = params
        response = self.server.handle(request)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], "request")
        return response

    def tool(self, name, arguments=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.rpc("tools/call", params)["result"]

    def api(self, path, status=200, **arguments):
        result = self.tool("monitor_api", {"path": path, **arguments})
        self.assertNotIn("isError", result)
        self.assertEqual(result["content"], [{"type": "text", "text": f"HTTP {status} {path}"}])
        payload = result["structuredContent"]
        self.assertEqual(payload["status"], status)
        return payload

    def make_data(self):
        attempt = self.temp / "attempt"
        attempt.mkdir(mode=0o700)
        identity = attempt.stat()
        self.registry.mkdir(mode=0o700, parents=True)
        (self.registry / f"{RUN_ID}.json").write_text(json.dumps({
            "v": 1, "run_id": RUN_ID, "attempt_dir": str(attempt),
            "attempt_dev": str(identity.st_dev), "attempt_ino": str(identity.st_ino),
        }))
        (attempt / "live.json").write_text(json.dumps({
            "v": 1, "run_id": RUN_ID, "attempt_num": 1, "revision": 1, "phase": "running",
            "started_at": "2025-01-01T00:00:00.000Z", "mode": "implement",
            "context": {"conversation_id": "test-conversation"}, "workspace_dir": str(self.temp),
        }))
        (attempt / "events.jsonl").write_text('{"type":"thread.started"}\n')
        dispatch_run = self.temp / "dispatch"
        dispatch_run.mkdir()
        (self.data / "dispatch_runs.json").write_text(json.dumps({"runs": {"job": {
            "run_id": "job", "run_dir": str(dispatch_run), "terminal": False,
            "conversation_id": "test-conversation", "workspace_root": str(self.temp),
        }}}))
        self.cluster.write_text(json.dumps({"version": "1", "hosts": {
            "compute": {"ssh_target": "auto", "work_root": "/compute", "tags": ["a100"]},
        }}))

    def test_plugin_configuration(self):
        self.assertEqual(json.loads((ROOT / "mcp_config.json").read_text()), {"mcpServers": {
            "codex_monitor": {"command": "python3", "args": [
                "-I", "-B", "${PLUGIN_ROOT}/sidecars/codex_monitor/mcp_server.py", "--data-dir", "${PLUGIN_DATA}",
            ]},
        }})
        self.assertEqual(json.loads((ROOT / "plugin.json").read_text())["logo"], "assets/logo.svg")
        self.assertTrue((ROOT / "assets" / "logo.svg").is_file())

    def test_protocol_and_discovery(self):
        expected = {
            "protocolVersion": "example-client-version",
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {"name": "codex-monitor", "version": "4.5.0"},
        }
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "example-client-version"})["result"], expected)
        for params in ({}, {"protocolVersion": ""}, {"protocolVersion": False}):
            self.assertEqual(self.rpc("initialize", params)["result"], {**expected, "protocolVersion": "2025-06-18"})
        for method in ("notifications/initialized", "notifications/cancelled", "example", "tools/call"):
            self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": method}))
        self.assertEqual(self.rpc("ping")["result"], {})
        self.assertEqual(self.rpc("missing/method")["error"], {"code": -32601, "message": "Method not found"})
        open_tool, api_tool = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual((open_tool["name"], open_tool["title"]), ("open_codex_monitor", "Codex Monitor"))
        self.assertEqual(open_tool["_meta"], {
            "ui": {"resourceUri": "ui://codex-monitor/app.html"},
            "com.google.antigravity/ui": {"entrypoints": [{"type": "global", "title": "Codex Monitor"}]},
        })
        self.assertEqual(open_tool["annotations"], {
            "readOnlyHint": True, "idempotentHint": True, "openWorldHint": False,
        })
        self.assertEqual(api_tool["name"], "monitor_api")
        self.assertEqual(api_tool["_meta"], {"ui": {"visibility": ["app"]}})
        self.assertEqual(api_tool["inputSchema"]["required"], ["path"])
        self.assertEqual(self.rpc("resources/list")["result"], {"resources": [{
            "uri": APP_URI, "name": "Codex Monitor", "mimeType": "text/html;profile=mcp-app",
            "_meta": {"ui": {"prefersBorder": False}},
        }]})
        self.assertEqual(self.rpc("resources/templates/list")["result"], {"resourceTemplates": []})
        self.assertEqual(self.rpc("resources/read", {"uri": "ui://missing"})["error"]["code"], -32002)

    def test_open_summary_with_and_without_data(self):
        empty = self.tool("open_codex_monitor")["structuredContent"]
        self.assertEqual(empty, {
            "mode": "mcp_app", "surface": "global", "defaultScope": "all",
            "summary": {"liveCodexRuns": 0, "activeDispatchRuns": 0, "gpuHosts": 0},
        })
        self.make_data()
        result = self.tool("open_codex_monitor")
        self.assertEqual(result["structuredContent"]["summary"], {
            "liveCodexRuns": 1, "activeDispatchRuns": 1, "gpuHosts": 1,
        })
        self.assertEqual(result["content"], [{
            "type": "text", "text": "Live Codex runs: 1. Active Dispatch runs: 1. GPU hosts: 1.",
        }])
        self.assertTrue(self.tool("open_codex_monitor", {"extra": True})["isError"])

    def test_app_resource_inlines_sources_in_execution_order(self):
        app_dir = self.temp / "mcp_app"
        app_dir.mkdir()
        static_dir = self.temp / "static"
        shutil.copytree(SIDECAR / "static", static_dir)
        shutil.copyfile(SIDECAR / "mcp_app/mcp_bridge.js", app_dir / "mcp_bridge.js")
        self.server = MonitorMcpServer(self.backend, mcp_app_dir=app_dir, static_dir=static_dir)
        missing = self.rpc("resources/read", {"uri": APP_URI})["error"]
        self.assertEqual(missing["code"], -32603)
        self.assertIn("mcp_app_sdk.js", missing["message"])
        (app_dir / "mcp_app_sdk.js").write_text('window.fixtureSdk = "</ScRiPt>";\n')
        with (static_dir / "style.css").open("a") as css:
            css.write('/* </StYlE> */\n')
        content, = self.rpc("resources/read", {"uri": APP_URI})["result"]["contents"]
        self.assertEqual(content["uri"], APP_URI)
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(content["_meta"], {"ui": {"prefersBorder": False}})
        html = content["text"]
        self.assertLess(len(html.encode()), 10 * 1024 * 1024)
        self.assertNotRegex(html, r'<(?:script|link)\b[^>]*(?:href|src)="/static/')
        self.assertIn(r"<\/StYlE>", html)
        self.assertEqual(len(re.findall(r"</style", html, re.I)), 1)
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S | re.I)
        self.assertEqual(len(scripts), 4)
        self.assertIn(r'window.fixtureSdk = "<\/ScRiPt>";', scripts[0])
        self.assertIn('surface: "global"', scripts[1])
        self.assertIn("window.CodexMonitorRender =", scripts[2])
        self.assertIn("const transport = object(", scripts[3])
        self.assertGreater(html.index("<script>"), html.index('id="status"'))
        self.assertIn('const detailStorageKey = "codexMonitor.detailCollapsed";', scripts[3])
        self.assertEqual(html.count('id="detail-toggle"'), 1)
        self.assertRegex(html, r'id="palette-toggle"[^>]+title="配色主题：Rosé Pine 暮色"')

    def test_api_routes_and_conditional_reads(self):
        self.make_data()
        query = {"scope": "all"}
        events = f"/api/runs/{RUN_ID}/events"
        artifacts = f"/api/runs/{RUN_ID}/artifacts"
        runs = self.api("/api/runs", query=query)["body"]["runs"]
        self.assertEqual([run["run_id"] for run in runs], [RUN_ID])
        self.assertEqual(self.api("/api/runs")["body"]["runs"], [])
        self.assertEqual(self.api("/api/runs", query={
            "scope": ["current"], "conversationId": "test-conversation",
            "workspaceUri": ["file:///first", "file:///second"],
        })["body"]["runs"][0]["run_id"], RUN_ID)
        self.assertEqual(self.api("/api/dispatch", query=query)["body"]["active_count"], 1)
        host, = self.api("/api/gpu")["body"]["hosts"]
        self.assertEqual(host["host_id"], "compute")
        page = self.api(events, query=query)["body"]
        self.assertGreater(page["next_offset"], 0)
        self.assertEqual(self.api(artifacts, query=query)["body"]["run_id"], RUN_ID)
        for path in ("/api/runs", "/api/dispatch", "/api/gpu", artifacts):
            with self.subTest(path=path):
                tag = self.api(path, query=query)["headers"]["etag"]
                self.assertEqual(self.api(path, 304, query=query, headers={"iF-nOnE-mAtCh": tag}), {
                    "status": 304, "headers": {"etag": tag}, "body": None,
                })
        self.assertEqual(self.api(events, 409, query={**query, "generation": "stale"})["body"],
                         {"error": "reset_required"})
        self.assertEqual(self.api("/api/unknown", 404)["body"], {"error": "not_found"})
        self.assertEqual(self.api("/api/gpu/probe", 405)["headers"], {"allow": "POST"})

    def test_api_argument_and_backend_validation(self):
        for args in ([], {}, {"path": 42}, {"path": "/api/gpu", "method": "get"},
                     {"path": "/api/gpu", "query": {"scope": False}},
                     {"path": "/api/gpu", "query": {"scope": ["all", 1]}},
                     {"path": "/api/gpu", "headers": []}, {"path": "/api/gpu", "body": None},
                     {"path": "/api/gpu", "extra": "unexpected"}):
            with self.subTest(args=args):
                self.assertTrue(self.tool("monitor_api", args)["isError"])
        for path, query, error in (
            ("/api/runs", {"scope": "other"}, "invalid_scope"),
            ("/api/runs", {"limit": "101"}, "invalid_limit"),
            ("/api/runs", {"cursor": "!"}, "invalid_cursor"),
            ("/api/runs/invalid/artifacts", {"scope": "all"}, "invalid_run_id"),
            (f"/api/runs/{RUN_ID}/events", {"offset": "-1"}, "invalid_offset"),
        ):
            with self.subTest(error=error):
                self.assertEqual(self.api(path, 400, query=query)["body"], {"error": error})

    def test_command_output_api_applies_scope_and_validates_the_event(self):
        self.make_data()
        output = "字" * 1600 + "\n--token mcp-canary"
        with (self.temp / "attempt" / "events.jsonl").open("ab") as events:
            events.write(line(item("item.completed", "command_execution", id="cmd", aggregated_output=output)))
        path = f"/api/runs/{RUN_ID}/output"
        page = self.api(f"/api/runs/{RUN_ID}/events", query={"scope": "all"})["body"]
        command = page["events"][1]
        query = {key: str(command[key]) for key in ("start_offset", "end_offset", "item_id")}
        query["generation"] = page["generation"]
        for scope in ({"scope": "all"}, {"conversationId": "test-conversation"},
                      {"workspaceUri": [self.temp.as_uri()]}):
            with self.subTest(scope=scope):
                body = self.api(path, query={**query, **scope})["body"]
                self.assert_fields(body, run_id=RUN_ID, item_id="cmd", generation=page["generation"],
                                   output="字" * 1600 + "\n--token [REDACTED]", truncated=False)
        for scope in ({}, {"conversationId": "other"}, {"workspaceUri": [(self.temp / "other").as_uri()]}):
            with self.subTest(scope=scope):
                self.assertEqual(self.api(path, 404, query={**query, **scope})["body"], {"error": "not_found"})
        for overrides, status, error in (
            ({"start_offset": [""]}, 400, "invalid_offset"),
            ({"item_id": "wrong"}, 404, "not_found"),
            ({"generation": "stale"}, 409, "reset_required"),
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.api(path, status, query={**query, "scope": "all", **overrides})["body"],
                                 {"error": error})
        self.assertEqual(self.api(path, 405, method="POST")["headers"], {"allow": "GET"})

    def test_gpu_probe_validation_and_coalescing(self):
        self.make_data()
        path = "/api/gpu/probe"
        for body, error in (({"hosts": ["unknown"]}, "invalid_host"), ({"reason": "other"}, "invalid_reason"),
                            ({"extra": "rejected"}, "invalid_body")):
            self.assertEqual(self.api(path, 400, method="POST", body=body)["body"], {"error": error})
        self.launcher.assert_not_called()
        self.assertFalse(self.api(path, 202, method="POST", body={"hosts": []})["body"]["started"])
        done = threading.Event()
        self.launcher.return_value.poll.side_effect = lambda: 0 if done.is_set() else None
        body = {"hosts": ["compute"], "reason": "manual"}
        try:
            self.assertEqual(self.api(path, 202, method="POST", body=body)["body"], {
                "accepted": True, "in_flight": True, "started": True,
            })
            self.assertEqual(self.api(path, 202, method="POST", body=body)["body"], {
                "accepted": True, "in_flight": True, "started": False,
            })
            self.assertTrue(self.api("/api/gpu")["body"]["probe_in_flight"])
            self.launcher.assert_called_once()
        finally:
            thread = self.backend._probe_thread
            done.set()
            if thread is not None:
                thread.join(2)
        self.assertFalse(self.api("/api/gpu")["body"]["probe_in_flight"])

    def test_stdio_live_exchange_eof_and_signal_shutdown(self):
        self.make_data()
        command = ["python3", "-I", "-B", str(SIDECAR / "mcp_server.py")]
        for stop in (None, signal.SIGTERM, signal.SIGINT):
            with self.subTest(stop=stop):
                data_arg = str(self.data) if stop is None else "${PLUGIN_DATA}"
                environment = dict(os.environ, CODEX_ORCH_PLUGIN_DATA=str(self.data))
                with subprocess.Popen([*command, "--data-dir", data_arg, "--cluster-path", str(self.cluster)],
                                      cwd=self.temp, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0) as child:
                    try:
                        child.stdin.write(
                            b'\r\n{"jsonrpc":"2.0","method":"notifications/initialized"}\r\n'
                            b'{"jsonrpc":"2.0","id":7,"method":"initialize"}\r\n'
                        )
                        self.assertTrue(select.select([child.stdout], [], [], 5)[0], "No initialize response")
                        response = json.loads(child.stdout.readline())
                        self.assertEqual(response["id"], 7)
                        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
                        child.stdin.write(
                            b'{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"open_codex_monitor"}}\n'
                        )
                        self.assertTrue(select.select([child.stdout], [], [], 5)[0], "No tools/call response")
                        response = json.loads(child.stdout.readline())
                        self.assertEqual(response["id"], 8)
                        self.assertEqual(response["result"]["structuredContent"]["summary"], {
                            "liveCodexRuns": 1, "activeDispatchRuns": 1, "gpuHosts": 1,
                        })
                        if stop is None:
                            child.stdin.close()
                        else:
                            child.send_signal(stop)
                        self.assertEqual(child.wait(timeout=5), 0)
                        self.assertEqual(child.stdout.read(), b"")
                        self.assertEqual(child.stderr.read(), b"")
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait()

    def test_bridge_with_monitor_dom(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        bridge = (SIDECAR / "mcp_app/mcp_bridge.js").read_text()
        self.assertNotRegex(bridge, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|eval|cssText)\b|"
                            r"\bdocument\s*\.\s*write\b|\bnew\s+Function\b|\bdocumentElement\.style\b|"
                            r"""\bsetAttribute\(\s*['"](?:style|on\w+)['"]""")
        renderer = (SIDECAR / "static/render.js").read_text()
        scripts = self.temp / "bridge-and-render.js"
        scripts.write_text(NODE_SDK + "\n" + bridge + "\n" + renderer)
        self.make_data()
        output = "\n".join(f"{index:02d} " + "x" * 300 for index in range(18))
        with (self.temp / "attempt" / "events.jsonl").open("ab") as events:
            events.write(line(item("item.completed", "command_execution", id="cmd", output=output)))
        run_path = f"/api/runs/{RUN_ID}"
        query = {"scope": "all"}
        responses = {path: self.api(path, query=query)["body"]
                     for path in ("/api/runs", f"{run_path}/events", f"{run_path}/artifacts")}
        events_page = responses[f"{run_path}/events"]
        event = events_page["events"][1]
        output_query = {**query, "generation": events_page["generation"],
                        **{key: str(event[key]) for key in ("start_offset", "end_offset", "item_id")}}
        output_path = f"{run_path}/output"
        responses[output_path] = self.api(output_path, query=output_query)["body"]
        fixture = {"responses": responses, "outputPath": output_path, "outputQuery": output_query, "output": output}
        completed = subprocess.run(
            [node, "-e", NODE_MONITOR + "\nconst fixture = " + json.dumps(fixture) + ";\n" + NODE_SCENARIO,
             str(SIDECAR / "static/app.js"),
             str(SIDECAR / "static/index.html"), "unused", str(scripts)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=12,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stdout, b"MCP browser assertions completed\n")


NODE_SDK = r"""
(() => {
  const mock = { calls: [], holds: new Map(), responses: new Map(), themeCalls: [], variableCalls: [], active: 0, peak: 0 };
  mock.connection = new Promise((resolve, reject) => {
    mock.connect = resolve;
    mock.failConnection = reject;
  });
  const context = { theme: "dark", styles: { variables: {
    "--color-background-primary": "#181818", "--color-background-secondary": "#222",
    "--color-text-primary": "#fff", "--color-text-secondary": "#bbb", "--color-border-primary": "#777",
    "--color-ring-primary": "#04c", "--color-text-danger": "#a00", "--font-sans": "Test Sans",
  } } };
  window.location.href = "an unparseable URL";
  document.styleSheets = [
    { href: null, get cssRules() { throw new Error("Inaccessible stylesheet"); } },
    { ...document.styleSheets[0], href: null },
  ];
  window.testMcp = mock;
  window.CodexMonitorMcpSdk = {
    App: class {
      constructor(info, capabilities, options) {
        Object.assign(mock, { info, capabilities, options, app: this });
      }
      connect() {
        mock.registered = [this.ontoolinput, this.ontoolresult, this.onhostcontextchanged]
          .every((handler) => typeof handler === "function");
        return mock.connection;
      }
      getHostContext() { return context; }
      async callServerTool(call, options) {
        const { path, headers } = call.arguments;
        mock.calls.push({ ...call, options });
        mock.active++;
        mock.peak = Math.max(mock.peak, mock.active);
        try {
          const etag = "\"mcp\"";
          let status = 200;
          let body = {
            "/api/runs": { runs: [], next_cursor: null },
            "/api/dispatch": { runs: [], leases: {}, active_count: 0 },
            "/api/gpu": { hosts: [], summary: {}, probe_in_flight: false },
            "/api/gpu/probe": { accepted: true, in_flight: true, started: true },
          }[path];
          if (mock.responses.has(path)) {
            body = mock.responses.get(path);
          } else if (path.startsWith("/held/")) {
            await new Promise((resolve) => mock.holds.set(path, resolve));
            body = { path };
          } else if (headers["If-None-Match"] === etag) {
            status = 304;
            body = null;
          } else if (path === "/api/gpu/probe") {
            status = 202;
          }
          return { structuredContent: { status, headers: { etag }, body } };
        } finally {
          mock.active--;
        }
      }
    },
    applyDocumentTheme(theme) { mock.themeCalls.push(theme); },
    applyHostStyleVariables(variables) { mock.variableCalls.push(variables); },
  };
})();
"""


NODE_SCENARIO = r"""
run(async () => {
  const preferences = new Map();
  const storage = { getItem: (key) => preferences.get(key) ?? null,
    setItem: (key, value) => preferences.set(key, value) };
  const detailKey = "codexMonitor.detailCollapsed";
  const page = boot(monitorUrl(), null, undefined, (variables) =>
    variables.get("--background") === "#181818" ? "rgb(24, 24, 24)" : "rgb(250, 250, 250)", storage);
  const { window, ids, document, themeVariables } = page;
  const transport = window.CodexMonitorTransport;
  const mock = window.testMcp;
  const requests = (path) => mock.calls.filter((call) => call.arguments.path === path);
  const normalize = (value) => JSON.parse(JSON.stringify(value));
  await settle();
  assert.deepEqual(normalize(mock.info), { name: "Codex Monitor", version: "4.5.0" });
  assert.deepEqual(normalize(mock.options), { autoResize: false });
  assert.deepEqual(normalize(mock.capabilities), {});
  assert.equal(mock.registered, true);
  assert.equal(mock.calls.length, 0);
  assert.equal(document.documentElement.dataset.palette, "rosepine");
  assert.equal(ids.get("workspace").dataset.detailCollapsed, "false");
  ids.get("detail-toggle").click();
  assert.equal(ids.get("workspace").dataset.detailCollapsed, "true");
  assert.equal(ids.get("sidebar-toggle").disabled, true);
  assert.equal(preferences.get(detailKey), "true");
  ids.get("refresh").click();
  await settle();
  assert.equal(mock.calls.length, 0);
  assert.equal(transport.surface, "global");
  assert.equal(transport.defaultScope, "all");
  assert.equal(ids.get("scopes").hidden, true);
  assert.equal(button(page, "scopes", "scope", "all").getAttribute("aria-pressed"), "true");
  assert.equal(button(page, "scopes", "scope", "current").getAttribute("aria-pressed"), "false");

  mock.connect();
  await transport.ready;
  await settle();
  assert.deepEqual(normalize(requests("/api/runs")[0].arguments.query), { scope: "all" });
  assert.deepEqual(normalize(requests("/api/dispatch")[0].arguments.query), { scope: "all" });
  assert.equal(ids.get("status").dataset.state, "live");
  assert.equal(document.documentElement.dataset.theme, "dark");
  assert.deepEqual(Object.fromEntries(themeVariables), {
    "--background": "#181818", "--card": "#222", "--foreground": "#fff", "--muted-foreground": "#bbb",
    "--border": "#777", "--primary": "#04c", "--error": "#a00", "--font-family": "Test Sans",
  });
  assert.deepEqual(normalize(mock.themeCalls), ["dark"]);
  assert.equal(mock.variableCalls[0]["--color-background-primary"], "#181818");
  mock.app.onhostcontextchanged({ theme: "light", styles: { variables: { "--color-background-primary": "#fafafa" } } });
  assert.equal(themeVariables.get("--background"), "#fafafa");
  assert.equal(document.documentElement.dataset.theme, "light");
  assert.equal(document.documentElement.dataset.palette, "rosepine");
  assert.equal(transport.getInitialTheme().cssVariables["--background"], "#fafafa");

  await page.poll();
  await settle();
  for (const path of ["/api/runs", "/api/gpu", "/api/dispatch"]) {
    assert.equal(requests(path).at(-1).arguments.headers["If-None-Match"], "\"mcp\"");
  }
  assert.equal(ids.get("status").dataset.state, "live");
  const unchanged = await transport.request({ path: "/api/runs", headers: { "If-None-Match": "\"mcp\"" },
    query: new URLSearchParams([["scope", "all"], ["workspaceUri", "a"], ["workspaceUri", "b"]]) });
  assert.equal(unchanged.status, 304);
  assert.equal(unchanged.ok, false);
  assert.equal(unchanged.headers.get("ETag"), "\"mcp\"");
  assert.equal(unchanged.headers.get("missing"), null);
  assert.equal(await unchanged.json(), null);
  assert.deepEqual(normalize(requests("/api/runs").at(-1).arguments.query), { scope: "all", workspaceUri: ["a", "b"] });

  ids.get("gpu-probe-btn").click();
  await settle();
  const [probe] = requests("/api/gpu/probe");
  assert.equal(probe.name, "monitor_api");
  assert.equal(probe.arguments.method, "POST");
  assert.deepEqual(normalize(probe.arguments.body), { reason: "manual" });

  const inFlight = new AbortController();
  const queued = new AbortController();
  const hold = (id, signal) => transport.request({ path: "/held/" + id, signal });
  const first = hold(1, inFlight.signal);
  const second = hold(2);
  const third = hold(3);
  const cancelled = hold(4, queued.signal);
  const fifth = hold(5);
  const sixth = hold(6);
  const queuedRejection = assert.rejects(cancelled, { name: "AbortError", message: "Aborted" });
  const activeRejection = assert.rejects(first, { name: "AbortError", message: "Aborted" });
  await settle();
  assert.equal(mock.active, 3);
  assert.equal(mock.holds.size, 3);
  assert.equal(requests("/held/1")[0].options.signal, inFlight.signal);
  queued.abort();
  await queuedRejection;
  inFlight.abort();
  await activeRejection;
  assert.equal(mock.active, 3);

  mock.holds.get("/held/1")();
  await settle();
  assert.equal(mock.active, 3);
  assert.equal(requests("/held/4").length, 0);
  assert.equal(mock.holds.has("/held/5"), true);
  mock.holds.get("/held/2")();
  await settle();
  assert.equal(mock.holds.has("/held/6"), true);
  for (const id of [3, 5, 6]) mock.holds.get("/held/" + id)();
  await Promise.all([second, third, fifth, sixth]);
  assert.equal(mock.active, 0);
  assert.equal(mock.peak, 3);

  mock.responses = new Map(Object.entries(fixture.responses));
  await page.poll();
  await settle();
  assert.equal(ids.get("workspace").dataset.detailCollapsed, "true");
  assert.equal(preferences.get(detailKey), "true");
  const [runRow] = ids.get("runs").querySelectorAll("button");
  assert.equal(runRow.getAttribute("aria-pressed"), "true");
  runRow.click();
  assert.equal(ids.get("workspace").dataset.detailCollapsed, "false");
  assert.equal(ids.get("sidebar-toggle").disabled, false);
  assert.equal(preferences.get(detailKey), "false");
  const outputBlock = ids.get("timeline").querySelectorAll("div")
    .find((node) => node.classList.contains("command-output-block"));
  const [heading, viewport] = outputBlock.children;
  const [, expand, copy] = heading.children;
  assert.equal(viewport.dataset.expanded, "false");
  assert.equal(requests(fixture.outputPath).length, 0);
  await expand.click();
  assert.equal(viewport.dataset.expanded, "true");
  assert.equal(requests(fixture.outputPath)[0].name, "monitor_api");
  assert.deepEqual(normalize(requests(fixture.outputPath)[0].arguments.query), fixture.outputQuery);
  await copy.click();
  assert.equal(page.clipboard.at(-1), fixture.output);
  await expand.click();
  await expand.click();
  assert.equal(requests(fixture.outputPath).length, 1);

  const disconnected = boot(monitorUrl(), null);
  disconnected.window.testMcp.failConnection(new Error("Host unreachable"));
  await settle();
  assert.equal(disconnected.ids.get("status").dataset.state, "error");
  assert.equal(disconnected.ids.get("status").textContent, "连接失败");
  assert.equal(disconnected.window.testMcp.calls.length, 0);
  process.stdout.write("MCP browser assertions completed\n");
});
"""
