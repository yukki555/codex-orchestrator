"""Data queries and GPU probe lifecycle shared by both monitor transports."""

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from threading import Event, Lock, Thread
from pathlib import Path
from urllib.parse import unquote

scripts_dir = str(Path(__file__).resolve().parents[2] / "skills" / "codex-orchestrator" / "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

from codex_orch import dispatch_view, env, gpu_inventory, live_events, live_state


_PROBE_TIMEOUT_S = 30
_PROBE_TERM_GRACE_S = 0.25
_PROBE_ENTRY = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from codex_orch.gpu_inventory import main; sys.exit(main(sys.argv[2:]))"
)
_ETAG_FIELDS = ("run_id", "revision", "phase", "liveness", "result", "events_size", "events_mtime", "title")


def resolve_registry_dir(environ=None):
    variables = os.environ if environ is None else environ
    plugin_data = variables.get("PLUGIN_DATA", "").strip()
    if not (variables.get("CODEX_ORCH_PLUGIN_DATA", "").strip()
            or (plugin_data and Path(plugin_data).expanduser().name == "codex-orchestrator")
            or variables.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()):
        executable_data = variables.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
        if executable_data:
            for ancestor in Path(executable_data).expanduser().parents:
                if ancestor.name == "sidecar_data":
                    return ancestor.parent / "plugin_data" / "codex-orchestrator" / "live_runs" / "v1"
    return env.plugin_data_dir(environ) / "live_runs" / "v1"


def _first(params, key, default=None):
    values = params.get(key)
    return values[0] if values else default


def _decimal(value):
    if not value.isascii() or not value.isdecimal():
        raise ValueError("Expected an unsigned decimal integer")
    return int(value)


def _etag(filters, limit, cursor, page):
    key = [filters["scope"], filters["conversation_id"], sorted(filters["workspace_uris"]),
           limit, cursor, page["next_cursor"], [[run[field] for field in _ETAG_FIELDS] for run in page["runs"]]]
    return _etag_for_key(key)


def _etag_for_key(key):
    digest = hashlib.sha256(json.dumps(key, sort_keys=True, separators=(",", ":")).encode("ascii"))
    return f'"{digest.hexdigest()[:32]}"'


def _route(path):
    """Return the supported method and optional raw run ID for an exact path."""
    if path in {"/api/gpu", "/api/dispatch", "/api/runs"}:
        return "GET", None
    if path == "/api/gpu/probe":
        return "POST", None
    parts = path.split("/")
    if len(parts) == 5 and parts[:3] == ["", "api", "runs"] and parts[4] in {"events", "artifacts", "output"}:
        segment = unquote(parts[3])
        if segment not in {"", ".", ".."} and not any(char in segment for char in "/\\\0"):
            return "GET", parts[3]
    return None, None


def _conditional_json(payload, tag, headers):
    supplied = next((value for name, value in headers.items() if name.lower() == "if-none-match"), None)
    if supplied == tag:
        return 304, {"ETag": tag}, None
    return 200, {"ETag": tag}, payload


class MonitorBackend:
    probe_timeout = _PROBE_TIMEOUT_S
    probe_term_grace = _PROBE_TERM_GRACE_S

    def __init__(self, registry_dir, *, secret: bytes, cluster_path=None, probe_launcher=None):
        self.registry_dir = Path(registry_dir)
        self.cluster_path = cluster_path
        self.secret = secret
        self.probe_launcher = subprocess.Popen if probe_launcher is None else probe_launcher
        self.liveness_cache = {}
        self.continuation_cache = {}
        self._probe_lock = Lock()
        self._probe_stop = Event()
        self._probe_thread = None

    def is_probe_running(self):
        with self._probe_lock:
            return self._probe_thread is not None

    def trigger_gpu_probe(self, *, host_ids, reason):
        with self._probe_lock:
            if self._probe_thread is not None:
                return False, True
            if self._probe_stop.is_set() or host_ids == []:
                return False, False
            command = [sys.executable, "-I", "-B", "-c", _PROBE_ENTRY, scripts_dir,
                       "--plugin-data", str(self.registry_dir.parents[1]), "--reason", reason]
            if self.cluster_path is not None:
                command.extend(("--cluster", str(self.cluster_path)))
            for host_id in host_ids or ():
                command.append(f"--host={host_id}")
            proc = self.probe_launcher(
                command, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._probe_thread = Thread(target=self._reap_probe, args=(proc,), daemon=True)
            self._probe_thread.start()
            return True, True

    def _reap_probe(self, proc):
        try:
            deadline = time.monotonic() + self.probe_timeout
            while not self._probe_stop.is_set() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    return
                self._probe_stop.wait(min(0.1, max(0, deadline - time.monotonic())))
            self._terminate_probe(proc)
        finally:
            with self._probe_lock:
                self._probe_thread = None

    def _terminate_probe(self, proc):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        else:
            # Keep the leader unreaped during the grace period so its group ID remains reserved.
            time.sleep(self.probe_term_grace)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()

    def shutdown_probe(self):
        with self._probe_lock:
            self._probe_stop.set()
            thread = self._probe_thread
        if thread is not None:
            thread.join()

    def handle_request(self, method, path, *, query=None, headers=None, body=None):
        allowed, run_id = _route(path)
        if allowed is None:
            return 404, {}, {"error": "not_found"}
        if method != allowed:
            return 405, {"Allow": allowed}, {"error": "method_not_allowed"}
        if method == "POST":
            return self._probe({} if body is None else body)

        headers = {} if headers is None else headers
        if path == "/api/gpu":
            payload = self._gpu()
            return _conditional_json(payload, _etag_for_key(payload), headers)

        params = {} if query is None else query
        scope = _first(params, "scope", "current")
        if scope not in {"current", "all"}:
            return 400, {}, {"error": "invalid_scope"}
        filters = {"scope": scope, "conversation_id": _first(params, "conversationId"),
                   "workspace_uris": params.get("workspaceUri", ())}
        if path == "/api/dispatch":
            payload = self._dispatch(filters)
            return _conditional_json(payload, _etag_for_key(payload), headers)
        if run_id is None:
            return self._runs(params, filters, headers)
        if path.endswith("/events"):
            return self._events(run_id, params, filters)
        if path.endswith("/output"):
            return self._command_output(run_id, params, filters)
        return self._artifacts(run_id, filters, headers)

    def summary(self):
        runs = live_state.list_runs(self.registry_dir, scope="all", limit=sys.maxsize,
                                    liveness_cache=self.liveness_cache)["runs"]
        return {
            "liveCodexRuns": sum(run["phase"] != "done" and run.get("recovered") is not True
                                 and run["liveness"] != "interrupted" for run in runs),
            "activeDispatchRuns": self._dispatch({"scope": "all", "conversation_id": None,
                                                  "workspace_uris": ()})["active_count"],
            "gpuHosts": len(self._gpu()["hosts"]),
        }

    def _gpu(self):
        return gpu_inventory.build_inventory(
            self.registry_dir.parents[1], cluster_path=self.cluster_path,
            probe_in_flight=self.is_probe_running(), secret=self.secret.decode("utf-8"),
        )

    def _probe(self, payload):
        if not isinstance(payload, dict) or payload.keys() - {"hosts", "reason"}:
            return 400, {}, {"error": "invalid_body"}
        reason = payload.get("reason", "manual")
        if reason not in ("manual", "auto"):
            return 400, {}, {"error": "invalid_reason"}
        hosts = payload.get("hosts")
        if "hosts" in payload:
            configured = gpu_inventory.configured_hosts(self.cluster_path)
            if not isinstance(hosts, list) or any(not isinstance(host, str) or host not in configured for host in hosts):
                return 400, {}, {"error": "invalid_host"}
        try:
            started, in_flight = self.trigger_gpu_probe(host_ids=hosts, reason=reason)
        except OSError:
            return 503, {}, {"error": "probe_unavailable"}
        return 202, {}, {"accepted": True, "in_flight": in_flight, "started": started}

    def _dispatch(self, filters):
        directory = self.registry_dir.parents[1]
        token = self.secret.decode("utf-8")
        runs, paths = [], set()
        for path, entry in dispatch_view.registry_entries(directory):
            summary = dispatch_view.read_object(path / "summary.json")
            workspaces = (entry.get("workspace_root"), entry.get("workspace_dir"), summary.get("workspace_root"))
            if not any(live_state.matches_scope(
                {"context": {"conversation_id": entry.get("conversation_id")}, "workspace_dir": workspace},
                **filters,
            ) for workspace in workspaces):
                continue
            paths.add(str(path))
            runs.append(dispatch_view.run_details(path, entry, summary, secret=token))
        runs.sort(key=lambda run: (run["terminal"], -run["updated_at"], run["run_id"], run["run_dir"]))
        leases = dispatch_view.read_object(directory / "dispatch_leases.json")
        payload = {
            "runs": runs,
            "leases": {"hosts": dispatch_view.lease_details(
                leases.get("hosts"), paths if filters["scope"] == "current" else None, secret=token)},
            "active_count": sum(not run["terminal"] and not run.get("stale_controller") for run in runs),
        }
        return payload

    def _runs(self, params, filters, headers):
        try:
            limit = _decimal(_first(params, "limit", "100"))
            if not 1 <= limit <= 100:
                raise ValueError("Invalid limit")
        except ValueError:
            return 400, {}, {"error": "invalid_limit"}
        cursor = _first(params, "cursor")
        try:
            # Stage 1 decodes the cursor content. Require canonical URL-safe base64 on the wire.
            if cursor is not None and base64.urlsafe_b64encode(base64.urlsafe_b64decode(cursor)).decode() != cursor:
                raise ValueError("Invalid cursor encoding")
            page = live_state.list_runs(self.registry_dir, **filters, limit=limit, cursor=cursor,
                                        liveness_cache=self.liveness_cache)
        except ValueError:
            return 400, {}, {"error": "invalid_cursor"}
        return _conditional_json(page, _etag(filters, limit, cursor, page), headers)

    def _artifacts(self, raw_run_id, filters, headers):
        try:
            index, live = live_state.resolve_run_for_read(self.registry_dir, raw_run_id, **filters)
        except live_state.RunInvalidIdError:
            return 400, {}, {"error": "invalid_run_id"}
        except live_state.RunNotFoundError:
            return 404, {}, {"error": "not_found"}
        payload, fingerprint = live_events.read_run_artifacts(index, run_id=live["run_id"])
        tag = _etag_for_key([live["run_id"], live.get("revision"), live["phase"], fingerprint])
        return _conditional_json(payload, tag, headers)

    def _events(self, run_id, params, filters):
        try:
            offset = _decimal(_first(params, "offset", "0"))
            index, live = live_state.resolve_run_for_read(self.registry_dir, run_id, **filters)
        except live_state.RunInvalidIdError:
            return 400, {}, {"error": "invalid_run_id"}
        except live_state.RunNotFoundError:
            return 404, {}, {"error": "not_found"}
        except ValueError:
            return 400, {}, {"error": "invalid_offset"}

        try:
            fd = live_state.open_attempt_file(index, "events.jsonl")
        except FileNotFoundError:
            return 200, {}, {
                "v": 1, "run_id": run_id, "offset": 0, "next_offset": 0, "has_more": False,
                "incomplete_tail": False, "events": [], "generation": f"{run_id}:0:0",
                "idle_s": None, "as_of": live_state.utc_timestamp(),
            }
        except OSError:
            return 404, {}, {"error": "not_found"}

        try:
            options = {"run_id": run_id, "offset": offset, "expected_generation": _first(params, "generation"),
                       "continuation_cache": self.continuation_cache,
                       "terminal": live.get("phase") == "done" or live.get("recovered") is True}
            page = live_events.read_events_page(fd, **options)
            if page["has_more"] and page["next_offset"] == offset:
                # JSON escaping can make one bounded event larger than Stage 1's default page.
                page = live_events.read_events_page(fd, **options, max_events=1, max_response_bytes=2 * 1024 * 1024)
        except live_events.InvalidOffsetError:
            return 400, {}, {"error": "invalid_offset"}
        except live_events.ResetRequiredError:
            return 409, {}, {"error": "reset_required"}
        except OSError:
            return 404, {}, {"error": "not_found"}
        else:
            return 200, {}, page
        finally:
            os.close(fd)

    def _command_output(self, run_id, params, filters):
        try:
            index, _ = live_state.resolve_run_for_read(self.registry_dir, run_id, **filters)
        except live_state.RunInvalidIdError:
            return 400, {}, {"error": "invalid_run_id"}
        except live_state.RunNotFoundError:
            return 404, {}, {"error": "not_found"}

        try:
            start_offset = _decimal(_first(params, "start_offset", ""))
            end_offset = _decimal(_first(params, "end_offset", ""))
        except ValueError:
            return 400, {}, {"error": "invalid_offset"}

        try:
            fd = live_state.open_attempt_file(index, "events.jsonl")
            try:
                payload = live_events.read_command_output(
                    fd, run_id=run_id, start_offset=start_offset, end_offset=end_offset,
                    item_id=_first(params, "item_id"), expected_generation=_first(params, "generation"),
                )
            finally:
                os.close(fd)
        except live_events.InvalidOffsetError:
            return 400, {}, {"error": "invalid_offset"}
        except live_events.ResetRequiredError:
            return 409, {}, {"error": "reset_required"}
        except (live_events.CommandOutputNotFoundError, OSError):
            return 404, {}, {"error": "not_found"}
        return 200, {}, payload
