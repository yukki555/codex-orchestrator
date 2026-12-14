"""Verify the Antigravity plugin contract and repository hygiene."""

import ast
import asyncio
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import MappingProxyType
from unittest import mock

if __package__:
    from ._support import ROOT, PROFILES, SKILLS, CORE_SKILL, REFERENCES, SCRIPTS, TempDirTestCase, run_cli
else:
    from _support import ROOT, PROFILES, SKILLS, CORE_SKILL, REFERENCES, SCRIPTS, TempDirTestCase, run_cli

from codex_orch import context_telemetry, read_guard, schema_check, single_runner
from codex_orch.host_adapter import evaluate_guard_payload, run_guard_cli
from codex_orch.read_guard import evaluate_read_guard


GUARD = SCRIPTS / "hook_delegate_guard.py"
CONTEXT_GUARD = SCRIPTS / "hook_context_guard.py"
HANDOFF_SH = SCRIPTS / "handoff.sh"
READ_GUARD = SCRIPTS / "hook_read_guard.py"
COMMAND_GUARD = SCRIPTS / "hook_command_guard.py"
RULES = ROOT / "rules" / "AGENTS.md"
AGENT = ROOT / "agents" / "codex-worker.md"
REMOTE_RUNNER = ROOT / "agents" / "remote-runner.md"
SKILL_NAMES = ("codex-orchestrator", "impl", "review", "dag", "research", "debate", "analyze", "handoff", "dispatch")


class AntigravityPluginTests(TempDirTestCase):
    def _frontmatter(self, path):
        """Read the flat YAML subset used by the bundled Markdown files."""
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[:1], ["---"], path)
        self.assertIn("---", lines[1:], path)
        header = iter(lines[1:lines.index("---", 1)])
        fields = {}
        line = next(header, None)
        while line is not None:
            if not line.strip() or line.lstrip().startswith("#"):
                line = next(header, None)
                continue
            entry = re.fullmatch(r"([A-Za-z][\w-]*):(?:[ \t]+(.*))?", line)
            self.assertIsNotNone(entry, f"{path}: invalid frontmatter entry {line!r}")
            key, raw_value = entry.groups()
            self.assertNotIn(key, fields, path)
            value = (raw_value or "").strip()
            line = next(header, None)
            if re.fullmatch(r"[>|][+-]?", value):
                block = []
                indent = None
                while line is not None and (line.startswith(" ") or not line.strip()):
                    if line.strip():
                        spaces = len(line) - len(line.lstrip(" "))
                        if indent is None:
                            indent = spaces
                        self.assertGreaterEqual(spaces, indent, path)
                        block.append(line.strip())
                    line = next(header, None)
                value = " ".join(block)
            elif value in ("true", "false"):
                value = value == "true"
            elif value.startswith("["):
                self.assertRegex(value, r"^\[\s*(?:[\w-]+(?:\s*,\s*[\w-]+)*\s*,?)?\s*\]$")
                value = [item.strip() for item in value[1:-1].split(",") if item.strip()]
            else:
                self.assertNotRegex(value, r"^[][{},&*!|>'\"%@`#]|:(?:\s|$)|\s#")
            fields[key] = value
        return fields

    def _run(self, command, **kwargs):
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30, **kwargs
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{command!r}\nstdout: {result.stdout}\nstderr: {result.stderr}",
        )
        return result.stdout

    def test_plugin_and_hooks(self):
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertIsInstance(plugin, dict)
        self.assertEqual(plugin["name"], "codex-orchestrator")
        self.assertEqual(plugin["displayName"], "Codex Orchestrator")
        self.assertEqual(plugin["version"], "4.6.0")
        self.assertEqual(json.loads(PROFILES.read_text(encoding="utf-8"))["version"], plugin["version"])
        self.assertEqual(plugin["logo"], "assets/logo.svg")
        self.assertTrue((ROOT / plugin["logo"]).is_file())
        self.assertIsInstance(plugin["suggestedPrompts"], list)
        self.assertLessEqual(len(plugin["suggestedPrompts"]), 3)
        self.assertTrue((ROOT / "SPEC.md").read_text(encoding="utf-8").strip())

        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        pre_tool_use = hooks["codex-delegate-guard"]["PreToolUse"]
        self.assertIsInstance(pre_tool_use, list)
        self.assertTrue(pre_tool_use)
        guard_path = "./" + GUARD.relative_to(ROOT).as_posix()
        for tool in ("write_file", "edit_file"):
            with self.subTest(tool=tool):
                matches = [entry for entry in pre_tool_use
                           if entry["matcher"].strip() and re.search(entry["matcher"], tool)]
                self.assertTrue(any(guard_path in hook["command"].split()
                                    for entry in matches for hook in entry["hooks"]))
        self.assertEqual(hooks["codex-read-guard"], {
            "PreToolUse": [{
                "matcher": "^read_file$|^view_file$",
                "hooks": [{
                    "type": "command", "command": "python3 -I -B ./" + READ_GUARD.relative_to(ROOT).as_posix(),
                    "timeout": 5,
                }],
            }],
        })
        context_hooks = hooks["codex-context-handoff"]
        self.assertEqual(set(context_hooks), {"PreInvocation", "Stop"})
        context_guard_path = "./" + CONTEXT_GUARD.relative_to(ROOT).as_posix()
        for event, entries in context_hooks.items():
            with self.subTest(event=event):
                self.assertTrue(any(
                    hook["type"] == "command" and context_guard_path in hook["command"].split()
                    for hook in entries
                ))
        for shim in (
            GUARD, CONTEXT_GUARD, READ_GUARD, COMMAND_GUARD, HANDOFF_SH,
            SCRIPTS / "run_codex.sh", SCRIPTS / "run_codex_parallel.sh", SCRIPTS / "remote_dispatch.sh",
        ):
            self.assertEqual(stat.S_IMODE(shim.stat().st_mode), 0o755, shim)

    def test_dispatch_remote_telemetry_and_schema_preflight(self):
        self.assertFalse(context_telemetry._is_remote_tool_call(
            "run_command",
            {"CommandLine": f'"{SCRIPTS / "remote_dispatch.sh"}" status --run-dir /tmp/r1'},
        ))
        self.assertTrue(context_telemetry._is_remote_tool_call(
            "run_command",
            {"CommandLine": f'"{SCRIPTS / "remote_dispatch.sh"}" logs --run-dir /tmp/r1'},
        ))
        for filename in ("cluster-inventory-schema.json", "dispatch-manifest-schema.json"):
            with self.subTest(schema=filename):
                schema, error = schema_check.preflight_schema(REFERENCES / filename)
                self.assertIsNone(error)
                self.assertIsInstance(schema, dict)

    def test_all_output_schemas_are_strict(self):
        required_by_schema = {
            "review": {"verdict", "summary", "findings", "verification", "unverified_areas"},
            "codex": {
                "verdict", "summary", "root_cause_or_design", "changes",
                "evidence", "verification", "risks_and_decisions",
            },
            "research": {
                "verdict", "summary", "claims", "comparison_matrix", "counter_evidence",
                "knowledge_gaps", "recommended_next_checks",
            },
            "critique": {
                "verdict", "summary", "strengths", "challenges", "missing_alternatives",
                "unverified_assumptions", "decision_matrix",
            },
            "analysis": {
                "verdict", "summary", "key_metrics", "consistency_checks",
                "anomalies_and_root_causes", "verification", "next_experiments",
            },
        }

        verification = {"command", "exit_code", "key_output"}
        nested_required = {
            "review.findings": {"severity", "category", "location", "issue", "impact", "suggested_fix"},
            "review.verification": verification,
            "codex.changes": {"file", "symbol", "what_changed", "why"},
            "codex.evidence": {"claim", "location", "detail"},
            "codex.verification": verification,
            "research.claims": {"statement", "confidence", "source_ids", "quote_or_location"},
            "research.comparison_matrix": {"dimension", "entries"},
            "research.comparison_matrix.entries": {"option", "assessment", "source_ids"},
            "research.counter_evidence": {"point", "condition_or_scope", "source_ids"},
            "critique.challenges": {"severity", "target_claim", "flaw_type", "counter_argument",
                                    "evidence_or_location", "suggested_fix"},
            "critique.decision_matrix": {"option", "pros", "cons", "risk_level"},
            "analysis.key_metrics": {"metric", "value", "source_location", "notes"},
            "analysis.consistency_checks": {"dimension", "status", "expected", "observed", "evidence_location"},
            "analysis.anomalies_and_root_causes": {"finding", "severity", "evidence_location", "explanation"},
            "analysis.verification": verification,
        }
        objects, enums = {}, {}

        def check_node(node, location):
            if node["type"] == "object":
                self.assertIs(node["additionalProperties"], False, location)
                self.assertEqual(set(node["required"]), set(node["properties"]), location)
                objects[location] = set(node["required"])
                for key, child in node["properties"].items():
                    check_node(child, f"{location}.{key}")
            elif node["type"] == "array":
                check_node(node["items"], location)
            elif "enum" in node:
                enums[location] = node["enum"]
            elif node["type"] == "string":
                self.assertTrue(node.get("description", "").strip(), location)

        for name in required_by_schema:
            path = REFERENCES / f"{name}-output-schema.json"
            with self.subTest(schema=path.name):
                schema, error = schema_check.preflight_schema(path)
                self.assertIsNone(error)
                self.assertEqual(schema["type"], "object")
                self.assertTrue(schema.get("description", "").strip())
                check_node(schema, name)
                if "verification" in schema["properties"]:
                    command = schema["properties"]["verification"]["items"]["properties"]["command"]
                    gaps = {"analysis": "next_experiments", "review": "unverified_areas", "codex": "risks_and_decisions"}
                    self.assertIn(gaps[name], command["description"])
        self.assertEqual(objects, {**required_by_schema, **nested_required})
        severity = ["P0", "P1", "P2", "P3"]
        self.assertEqual(enums, {
            "review.verdict": ["approved", "needs_revision", "blocked"],
            "review.findings.severity": severity,
            "codex.verdict": ["completed", "needs_review", "blocked", "analysis_ready"],
            "research.verdict": ["analysis_ready", "needs_more_evidence", "blocked"],
            "research.claims.confidence": ["verified", "inferred", "uncertain"],
            "critique.verdict": ["sound", "needs_revision", "flawed", "blocked"],
            "critique.challenges.severity": severity,
            "critique.decision_matrix.risk_level": ["low", "medium", "high"],
            "analysis.verdict": ["consistent", "discrepancy_found", "inconclusive", "blocked"],
            "analysis.consistency_checks.status": ["match", "mismatch", "unverified"],
            "analysis.anomalies_and_root_causes.severity": severity,
        })

    def test_rules_and_agent_frontmatter(self):
        self.assertTrue(RULES.is_file(), RULES)
        rules = RULES.read_text(encoding="utf-8")
        self.assertTrue(rules.strip(), RULES)
        self.assertLessEqual(len(rules.splitlines()), 30)
        self.assertIn("remote-runner", rules)
        self.assertIn("research", rules)

        for path, tools, forbidden in (
            (AGENT, ("run_command",), ("edit_file", "replace")),
            (REMOTE_RUNNER, ("run_command", "read_file", "manage_task"), ("edit_file", "write_file", "replace", "schedule")),
        ):
            with self.subTest(agent=path.stem):
                agent = self._frontmatter(path)
                self.assertEqual(agent["name"], path.stem)
                for key, expected in (("subagent", True), ("mainAgent", False),
                                      ("inheritMcp", False), ("inheritCustomizations", True)):
                    self.assertIs(agent[key], expected)
                self.assertIsInstance(agent["tools"], list)
                for tool in tools:
                    self.assertIn(tool, agent["tools"])
                for tool in forbidden:
                    self.assertNotIn(tool, agent["tools"])

    def test_nine_skills_valid_and_no_stale_templates(self):
        skill_files = [SKILLS / name / "SKILL.md" for name in SKILL_NAMES]
        for path in skill_files:
            with self.subTest(frontmatter=path.relative_to(ROOT)):
                self.assertTrue(path.is_file(), path)
                skill = self._frontmatter(path)
                self.assertEqual(skill["name"], path.parent.name)
                self.assertIsInstance(skill["description"], str)
                self.assertTrue(skill["description"].strip(), path)

        for path in [
            *skill_files, RULES, AGENT, REMOTE_RUNNER, ROOT / "README.md",
            REFERENCES / "user-brief-template.md",
            REFERENCES / "research-spec-template.md",
            REFERENCES / "handoff-packet-template.md",
        ]:
            with self.subTest(stale_syntax=path.relative_to(ROOT)):
                content = path.read_text(encoding="utf-8")
                for marker in ("{{args}}", "!{", "~/.gemini/extensions/"):
                    self.assertNotIn(marker, content, f"{path} contains {marker!r}")

    def test_context_hygiene_doc_budgets_and_reference(self):
        for path, lines, size in (
            (CORE_SKILL / "SKILL.md", 50, 5200),
            (SKILLS / "handoff" / "SKILL.md", 34, 3400),
        ):
            with self.subTest(path=path):
                content = path.read_bytes()
                self.assertLessEqual(len(content.splitlines()), lines)
                self.assertLessEqual(len(content), size)
        dispatch = SKILLS / "dispatch" / "SKILL.md"
        self.assertLessEqual(len(dispatch.read_bytes().splitlines()), 45, dispatch)
        reference = (REFERENCES / "cli-reference.md").read_text(encoding="utf-8")
        for marker in ("{{args}}", "!{", "~/.gemini/extensions/", "Template A", "Template B"):
            self.assertNotIn(marker, reference)

    def _child_transcript(self):
        transcript = self.temp / "transcript.jsonl"
        record = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "stepIndex": 0,
                  "content": "[Message] timestamp=2026-01-01T00:00:00Z sender=root-conversation"}
        transcript.write_text("\n" + json.dumps(record) + "\ninvalid later row\n", encoding="utf-8")
        return transcript

    def test_read_guard_denial_prioritizes_targeted_extraction(self):
        path = self.temp / "large-source.py"
        path.write_bytes(b"source line\n" * 3000)
        result = evaluate_read_guard({"toolCall": {"name": "read_file", "args": {"Path": str(path)}}}, environ={})
        self.assertEqual(set(result), {"decision", "reason"})
        self.assertEqual(result["decision"], "deny")
        for fragment in (
            "通常 <= 200 行", "护栏硬上限为 <= 450 行且 <= 32,768 字节",
            "StartLine/EndLine", "CODEX_READ_GUARD=off", "全文读取", "定向 rg 或 ag-peek",
            "仅在确需跨多个文件广泛查证时委派 research 子代理", "范围和停止条件",
        ):
            self.assertIn(fragment, result["reason"])
        self.assertLess(result["reason"].index("StartLine/EndLine"), result["reason"].index("定向 rg 或 ag-peek"))
        self.assertLess(result["reason"].index("定向 rg 或 ag-peek"), result["reason"].index(read_guard.RESEARCH_ROUTING))

    def test_read_guard_scope_bounds_exemptions_and_fail_open(self):
        root = self.temp
        small = root / "small.txt"
        small.write_bytes(b"x" * 20480)
        large = root / "large.txt"
        large.write_bytes(b"x\n" * 11000)
        pdf = root / "artifact.PDF"
        pdf.write_bytes(large.read_bytes())
        packet = root / "handoff" / "handoff-hop-01.md"
        packet.parent.mkdir()
        packet.write_bytes(large.read_bytes())
        brain_artifact = root / "app" / "brain" / "artifact.txt"
        brain_artifact.parent.mkdir(parents=True)
        brain_artifact.write_bytes(large.read_bytes())
        child_transcript = {"transcriptPath": str(self._child_transcript())}

        def payload(path=large, *, args=None, **fields):
            return {"toolCall": {"name": "read_file", "args": {"Path": str(path), **(args or {})}}, **fields}

        cases = [
            ("threshold", payload(small), {}, "allow"),
            ("unbounded", payload(), {}, "deny"),
            ("start-only", payload(args={"StartLine": 2}), {}, "deny"),
            ("bounded", payload(args={"StartLine": 2, "EndLine": 451}), {}, "allow"),
            ("too many lines", payload(args={"StartLine": 1, "EndLine": 1000}), {}, "deny"),
            ("byte offset", payload(args={"ByteOffset": 1}), {}, "allow"),
            ("zero byte offset", payload(args={"ByteOffset": 0}), {}, "deny"),
            ("PDF", payload(pdf), {}, "allow"),
            ("handoff packet", payload(packet), {}, "allow"),
            ("child marker", payload(metadata={"parentSessionId": "parent"}), {}, "deny"),
            ("child transcript", payload(**child_transcript), {}, "deny"),
            ("child bounded", payload(args={"StartLine": 2, "EndLine": 451}, **child_transcript), {}, "allow"),
            ("child brain artifact", payload(brain_artifact, **child_transcript),
             {"ANTIGRAVITY_APP_DATA_DIR": str(root / "app")}, "allow"),
            ("child opt-out", payload(lastUserInput="请全文读取", **child_transcript), {}, "allow"),
            ("opt-out", payload(lastUserInput="请全文读取"), {}, "allow"),
            ("off", payload(), {"CODEX_READ_GUARD": "OfF"}, "allow"),
            ("size override", payload(), {"CODEX_READ_GUARD_MAX_BYTES": "22000"}, "allow"),
            ("invalid size override", payload(), {"CODEX_READ_GUARD_MAX_BYTES": "-1"}, "deny"),
            ("span override", payload(args={"EndLine": 451}), {"CODEX_READ_GUARD_MAX_SPAN_LINES": "451"}, "allow"),
            ("limit", {"tool_name": "VIEW_FILE", "tool_input": {"file_path": str(large), "limit": 450}},
             {}, "allow"),
            ("Gemini CLI unbounded", {"tool_name": "view_file", "tool_input": {"file_path": str(large)}},
             {}, "deny"),
            ("Gemini CLI opt-out", {"tool_name": "view_file", "tool_input": {"file_path": str(large)},
                                    "last_user_input": "Read Full"}, {}, "allow"),
            ("unrelated tool", {"tool_name": "edit_file", "tool_input": {"path": str(large)}}, {}, "allow"),
            ("missing path", payload(root / "missing.txt"), {}, "allow"),
            ("directory", payload(root), {}, "allow"),
        ]
        for name, row, overrides, decision in cases:
            with self.subTest(case=name):
                with mock.patch.object(read_guard, "is_child_payload", wraps=read_guard.is_child_payload) as classify:
                    output = evaluate_read_guard(row, environ=overrides)
                if decision == "allow":
                    self.assertEqual(output, {"decision": "allow"})
                    classify.assert_not_called()
                else:
                    self.assertEqual(output["decision"], "deny")
                    classify.assert_called_once_with(row)
                    reason = output["reason"]
                    for fragment in ("large.txt", "21.5 KB", "11,000 行", "StartLine/EndLine", "<= 450",
                                     "rg", "ag-peek", "CODEX_READ_GUARD=off", "全文读取"):
                        self.assertIn(fragment, reason)
                    if name in ("child marker", "child transcript"):
                        self.assertIn("ag-peek outline/symbol", reason)
                        self.assertIn("python3", reason)
                        self.assertNotIn("invoke_subagent", reason)
                        self.assertNotIn(read_guard.RESEARCH_ROUTING, reason)
                    else:
                        self.assertIn(read_guard.RESEARCH_ROUTING, reason)

    def test_communication_charter_consistency(self):
        charter = REFERENCES / "user-brief-template.md"
        required_markers = {
            charter: (
                "沟通宪章 v3.2",
                "合成防火墙",
                "客观产物优先",
                "反静默跳过核查",
                "表达与保真五条铁律",
                "按任务量级动态路由",
                "consult",
                "轻量代码改动",
                "重量级工程交付",
                "深度调研 / 红队辩论 / 实验核查",
            ),
            RULES: ("Communication Charter v3.2", "Dynamic Structure Routing", charter.name),
            ROOT / "README.md": ("v4.6.0", "Communication Charter v3.2", charter.name),
            SKILLS / "codex-orchestrator" / "SKILL.md": ("Communication Charter v3.2", charter.name),
            SKILLS / "impl" / "SKILL.md": ("Communication Charter v3.2", "lightweight route", charter.name),
            SKILLS / "review" / "SKILL.md": ("Communication Charter v3.2", "review", charter.name),
            SKILLS / "dag" / "SKILL.md": ("Communication Charter v3.2", "heavyweight", charter.name),
            SKILLS / "research" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "debate" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "analyze" / "SKILL.md": ("Communication Charter v3.2", "deep research", charter.name),
            SKILLS / "handoff" / "SKILL.md": ("Communication Charter v3.2", charter.name),
        }
        for template in (REFERENCES / "task-spec-template.md", REFERENCES / "research-spec-template.md"):
            content = template.read_text(encoding="utf-8")
            self.assertNotIn("## Execution Budget", content)
            self.assertIn("OUTPUT_CLARITY_FOOTER", content)
            self.assertIn("bundled schemas", content)
            self.assertNotIn("Write complete, self-contained sentences", content)
            self.assertNotIn("Do not read `~/.codex/skills/*`", content)
        self.assertNotIn("review-output-schema.json", (REFERENCES / "research-spec-template.md").read_text())
        self.assertIn("主表优先使用规范中文概念名", charter.read_text(encoding="utf-8"))

        paths = list(required_markers)
        for path in paths:
            content = path.read_text(encoding="utf-8")
            for marker in required_markers.get(path, ()):
                with self.subTest(path=path.relative_to(ROOT), required=marker):
                    self.assertIn(marker, content)
            for marker in ("Template A", "Template B"):
                with self.subTest(path=path.relative_to(ROOT), stale=marker):
                    self.assertNotIn(marker, content)

    def test_short_entrypoint_resolves_relative_and_absolute_symlinks(self):
        entrypoint = ROOT / "bin/codex-orch"
        self.assertEqual(stat.S_IMODE(entrypoint.stat().st_mode), 0o755)
        (self.temp / "target").symlink_to(entrypoint)
        link = self.temp / "co"
        link.symlink_to("target")
        routes = {
            "run": "run_codex.sh", "parallel": "run_codex_parallel.sh", "dispatch": "remote_dispatch.sh",
            "handoff": "handoff.sh", "analytics": "analytics.sh", "doctor": "doctor.sh",
        }
        commands = "|".join(routes)
        self.assertIn("{" + commands + "}", self._run([str(link), "--help"]))
        self.assertEqual(self._run([str(link), "--version"]).strip(), "codex-orch 4.6.0")
        self.assertEqual(self._run([str(link), "run", "--help"]), run_cli(single_runner.main, ["--help"]).stdout)

        # Observe the shell dispatch target and forwarded argv for every subcommand.
        probe = '''
            exec() { printf "%s\\n" "$@"; }
            link="$1"
            shift
            for command in "$@"; do
                (source "$link" "$command" --help)
            done
        '''
        output = self._run(["bash", "-c", probe, "dispatch-check", str(link), *routes])
        expected = [item for script in routes.values() for item in (str(SCRIPTS / script), "--help")]
        self.assertEqual(output.splitlines(), expected)

    def test_hook_commands_ignore_hostile_pythonpath_and_write_no_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            shadow = Path(directory)
            (shadow / "codex_orch.py").write_text("raise RuntimeError('shadow module imported')\n")
            (shadow / "sitecustomize.py").write_text("raise SystemExit('hostile sitecustomize imported')\n")
            hooks = json.loads((ROOT / "hooks.json").read_text())
            commands = [entry["command"] for hook in hooks.values() for items in hook.values()
                        for item in items for entry in item.get("hooks", [item])]
            self.assertEqual(len(commands), 5)
            self.assertEqual(set(commands), {
                "python3 -I -B ./" + script.relative_to(ROOT).as_posix()
                for script in (GUARD, READ_GUARD, COMMAND_GUARD, CONTEXT_GUARD)
            })
            environ = {**os.environ, "PYTHONPATH": str(shadow), "HOME": directory}
            environ.pop("PYTHONDONTWRITEBYTECODE", None)
            for command in dict.fromkeys(commands):
                with self.subTest(command=command):
                    argv = shlex.split(command)
                    response = self._run(argv, env=environ, input="{}")
                    expected = {} if Path(argv[-1]).name == CONTEXT_GUARD.name else {"decision": "allow"}
                    self.assertEqual(json.loads(response), expected)
            self.assertEqual(list(shadow.rglob("__pycache__")), [])
            self.assertEqual(list(SCRIPTS.rglob("__pycache__")), [])

    def test_agent_headings_and_handoff_resume_threshold(self):
        worker = ROOT / "agents/codex-worker.md"
        runner = ROOT / "agents/remote-runner.md"
        for path, heading in ((worker, "# Codex Worker Subagent"), (runner, "# Remote Runner Subagent")):
            headings = [line for line in path.read_text().splitlines() if line.startswith("# ")]
            self.assertEqual(headings, [heading])
        for path in (worker, REFERENCES / "handoff-packet-template.md"):
            content = path.read_text()
            self.assertIn("tokens.uncached_input < 500,000", content)
            self.assertNotIn("1,000,000", content)

    def test_workflow_schemas_runner_and_malformed_output(self):
        for name, schema_refs, config in (
            ("research_parallel", {"RESEARCH_SCHEMA": "research", "CRITIQUE_SCHEMA": "critique"},
             {"corpus_dir": "/tmp/corpus", "slices": [{"name": "first", "question": "What is known?"}],
              "run_critique": True}),
            ("debate_multi_critic", {"CRITIC_SCHEMA": "critique"},
             {"proposal_path": "/tmp/proposal", "target_dir": "/tmp/corpus"}),
        ):
            with self.subTest(workflow=name):
                path = CORE_SKILL / "workflows" / f"{name}.py"
                code = compile(path.read_bytes(), str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                prompts, results = [], []

                async def agent(*, prompt, schema, role, type_name):
                    prompts.append(prompt)
                    return ["malformed"] if len(prompts) == 1 else {
                        "verdict": "sound", "status": "ok", "summary": "Malformed list field.",
                        "challenges": None,
                    }

                async def parallel(items, worker):
                    return [await worker(item) for item in items]

                context = {
                    "__file__": str(path), "args": {**config, "out_dir": "/tmp/workflow artifacts"},
                    "agent": agent, "parallel": parallel, "phase": lambda _: None,
                    "log": lambda message: results.append(json.loads(message)),
                }
                for timeout in (None, 0, 1200, 45):
                    with self.subTest(timeout=timeout):
                        prompts.clear()
                        results.clear()
                        if timeout is not None:
                            context["args"]["timeout"] = timeout
                        asyncio.run(eval(code, context))
                        for prompt in prompts:
                            self.assertNotIn("## Output Clarity Contract", prompt)
                            command = next(shlex.split(line) for line in prompt.splitlines()
                                           if " --out-dir " in line)
                            self.assertEqual(Path(command[0]), SCRIPTS / "run_codex.sh")
                            if timeout is None:
                                self.assertNotIn("--timeout", command)
                            else:
                                self.assertEqual(command[command.index("--timeout") + 1], str(timeout))
                for symbol, ref in schema_refs.items():
                    reference = json.loads((REFERENCES / f"{ref}-output-schema.json").read_text())
                    schema = context[symbol]
                    self.assertEqual(set(schema["required"]),
                                     {*reference["required"], "status", "summary_json", "last_message"})
                    for key, field in reference["properties"].items():
                        self.assertEqual(schema["properties"][key], field)
                output, = results
                if name == "research_parallel":
                    self.assertEqual(output["slices"][0]["result"]["verdict"], "blocked")
                    self.assertEqual(output["critique"]["verdict"], "blocked")
                else:
                    self.assertEqual(output["prioritized_challenges"], [])
                    self.assertTrue(all(item["result"]["verdict"] == "blocked" for item in output["critics"]))

    def test_workflows_preserve_evidence_and_prioritize_only_valid_successful_challenges(self):
        pointers = {"status": "ok", "summary_json": "/out/summary.json", "last_message": "/out/last_message.md"}
        challenge = {"severity": "P1", "target_claim": "Always fast", "counter_argument": "Slow on disk",
                     "flaw_type": "scope", "evidence_or_location": "source:7", "suggested_fix": "Qualify it"}
        critique = {
            **pointers, "verdict": "needs_revision", "summary": "Review disk costs.",
            "strengths": ["Reproducible"], "challenges": [challenge], "missing_alternatives": ["Caching"],
            "unverified_assumptions": ["Memory budget"], "decision_matrix": [
                {"option": "Cache", "pros": "Faster", "cons": "Storage", "risk_level": "low"}],
        }
        research = {
            **pointers, "verdict": "analysis_ready", "summary": "Disk latency matters.",
            "claims": [{"statement": "Latency varies", "confidence": "verified",
                        "source_ids": ["A"], "quote_or_location": "A:7"}],
            "comparison_matrix": [{"dimension": "latency", "entries": [
                {"option": "disk", "assessment": "slow", "source_ids": ["A"]}]}],
            "counter_evidence": [{"point": "Cached", "condition_or_scope": "warm", "source_ids": ["B"]}],
            "knowledge_gaps": ["Size unknown"], "recommended_next_checks": ["Measure the cache"],
        }

        def execute(name, options, responses):
            path = CORE_SKILL / "workflows" / f"{name}.py"
            code = compile(path.read_bytes(), str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            prompts, output = [], []

            async def agent(*, prompt, **kwargs):
                prompts.append(prompt)
                return responses[len(prompts) - 1]

            async def parallel(items, worker):
                return [await worker(item) for item in items]

            asyncio.run(eval(code, {
                "__file__": str(path), "agent": agent, "parallel": parallel, "phase": lambda _: None,
                "log": lambda message: output.append(json.loads(message)),
                "args": {**options, "out_dir": "/out", "restrictions": {"network": False},
                         "constraints": ["Inspect only."]},
            }))
            for prompt in prompts:
                self.assertIn("## Parent Restrictions\nnetwork: False\nInspect only.\n\n", prompt)
                self.assertNotIn("## Output Clarity Contract", prompt)
            return output[0], prompts

        options = {"corpus_dir": "/corpus", "slices": [{"name": "disk", "question": "What is fast?"}],
                   "run_critique": True}
        output, prompts = execute("research_parallel", options, [research, critique])
        stage_one = {"slices": [{"name": "disk", "result": research}]}
        self.assertEqual(output, {**stage_one, "critique": critique})
        findings = prompts[1].split("## Stage 1 research findings\n", 1)[1].splitlines()[0]
        self.assertEqual(json.loads(findings), stage_one)
        self.assertIn("What is fast?", prompts[1])
        self.assertIn("/corpus", prompts[1])
        malformed = {**critique, "challenges": [{**challenge, "target_claim": "  "}]}
        output, _ = execute("research_parallel", options, [research, malformed])
        self.assertEqual(output["critique"]["status"], "error")
        self.assertEqual(output["critique"]["summary_json"], pointers["summary_json"])

        options["slices"].extend([{"name": "malformed", "question": "Unsupported?"},
                                  {"name": "failed", "question": "Skipped?"}])
        output, prompts = execute("research_parallel", options, [
            research, {**research, "claims": [1], "summary": "bad claim"},
            {**research, "status": "error", "summary": "failed worker"}, critique,
        ])
        self.assertEqual([item["result"]["status"] for item in output["slices"]], ["ok", "error", "error"])
        self.assertEqual(output["slices"][2]["result"]["summary"], "failed worker")
        findings = prompts[-1].split("## Stage 1 research findings\n", 1)[1].splitlines()[0]
        self.assertEqual(json.loads(findings), stage_one)
        self.assertIn("Stage 2 synthesis critique", prompts[-1])
        for excluded in ("Unsupported?", "Skipped?", "bad claim", "failed worker"):
            self.assertNotIn(excluded, prompts[-1])

        perspectives = ["valid", "error", "empty", "invalid", "missing", "alternate", "complete"]
        alternate = {"severity": "P0", "claim_or_assumption": "Fast", "objection": "No measurements"}
        complete = {**alternate, "flaw_type": "scope", "evidence_or_location": "source:9",
                    "suggested_fix": "Measure it"}
        output, _ = execute("debate_multi_critic", {
            "proposal_path": "/proposal", "target_dir": "/corpus", "perspectives": perspectives,
        }, [critique, {**critique, "status": "error"}, malformed, {**critique, "challenges": ["P1"]},
            {**critique, "challenges": [{"severity": "P1"}]}, {**critique, "challenges": [alternate]},
            {**critique, "challenges": [complete]}])
        self.assertEqual(output["critics"][0]["result"], critique)
        self.assertEqual(output["critics"][2]["result"]["last_message"], pointers["last_message"])
        self.assertEqual(output["prioritized_challenges"], [
            {**challenge, "severity": "P0", "target_claim": "Fast", "counter_argument": "No measurements",
             "evidence_or_location": "source:9", "suggested_fix": "Measure it", "perspective": "complete"},
            {**challenge, "perspective": "valid"},
        ])

    def test_research_workflow_carries_parent_restrictions_into_every_brief(self):
        path = CORE_SKILL / "workflows" / "research_parallel.py"
        code = compile(path.read_bytes(), str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        prompts = []

        async def agent(*, prompt, schema, role, type_name):
            prompts.append(prompt)
            return None

        async def parallel(items, worker):
            return [await worker(item) for item in items]

        for extra, expected in (
            ({}, ""),
            ({"restrictions": "Exclude host host-a."}, "Exclude host host-a."),
            ({"constraints": ["Keep the corpus read-only.", "Keep networking disabled."]},
             "Keep the corpus read-only.\nKeep networking disabled."),
            ({"restrictions": ["Exclude host host-a."], "constraints": "Protect /tmp/corpus."},
             "Exclude host host-a.\nProtect /tmp/corpus."),
            ({"constraints": {"exclude_hosts": ["host-a"], "protected_paths": ["/tmp/corpus"]}},
             "exclude_hosts: ['host-a']\nprotected_paths: ['/tmp/corpus']"),
            ({"restrictions": MappingProxyType({"network": {"allowed": False}}),
              "constraints": ["Read only.", "", "  ", None, 0, Path("/tmp/corpus"), {"exclude": "host-b"}]},
             "network: {'allowed': False}\nRead only.\n0\n/tmp/corpus\n{'exclude': 'host-b'}"),
            ({"restrictions": "   ", "constraints": ("\n", "Keep networking disabled.")},
             "Keep networking disabled."),
        ):
            with self.subTest(args=extra):
                prompts.clear()
                asyncio.run(eval(code, {
                    "__file__": str(path),
                    "args": {"corpus_dir": "/tmp/corpus", "out_dir": "/tmp/output", "run_critique": True,
                             "slices": [{"name": "first", "question": "What is known?"}], **extra},
                    "agent": agent, "parallel": parallel, "phase": lambda _: None, "log": lambda _: None,
                }))
                self.assertEqual(len(prompts), 2)
                for prompt in prompts:
                    if expected:
                        self.assertIn(f"## Parent Restrictions\n{expected}\n\n", prompt)
                        self.assertLess(prompt.index(expected), prompt.index("Use the installed codex-orchestrator"))
                    else:
                        self.assertNotIn("## Parent Restrictions", prompt)

    def test_scripts_syntax_and_no_personal_paths(self):
        for script in ("run_codex.sh", "run_codex_parallel.sh", HANDOFF_SH.name, "analytics.sh", "doctor.sh"):
            with self.subTest(script=script):
                self._run(["bash", "-n", str(SCRIPTS / script)])
        modules = sorted((SCRIPTS / "codex_orch").glob("*.py"))
        self.assertTrue(modules)
        for path in (GUARD, CONTEXT_GUARD, READ_GUARD, *modules):
            compile(path.read_bytes(), path.name, "exec")
        for name in ("research_parallel.py", "debate_multi_critic.py"):
            path = CORE_SKILL / "workflows" / name
            compile(path.read_bytes(), path.name, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

        personal_path = re.compile(rb"/Users/[A-Za-z0-9][A-Za-z0-9_.-]*(?:/|\b)")
        offending_paths = []
        bytecode_dirs = []

        def raise_walk_error(error):
            raise error

        for directory, subdirectories, filenames in os.walk(ROOT, onerror=raise_walk_error):
            if "__pycache__" in subdirectories:
                bytecode_dirs.append((Path(directory) / "__pycache__").relative_to(ROOT).as_posix())
            # Generated bytecode can contain the absolute source path.
            for excluded in (".git", "__pycache__"):
                if excluded in subdirectories:
                    subdirectories.remove(excluded)
            for filename in filenames:
                if filename == ".git":
                    continue
                path = Path(directory) / filename
                if path.is_file() and personal_path.search(path.read_bytes()):
                    offending_paths.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(sorted(offending_paths), [], "Files containing a personal path")
        self.assertEqual(sorted(bytecode_dirs), [], "Generated bytecode directories")

    def test_pre_tool_use_hook_guard_behavior(self):
        def tool_call(name, path, **args):
            return {"toolCall": {"name": name, "args": {"Path": path, **args}}}

        source = "/workspace/src/app.py"
        lines = [f"value_{index} = {index}" for index in range(40)]
        original = "\n".join(lines)

        def edit(changed, user_input=""):
            replacement = lines.copy()
            for index in range(changed):
                replacement[index] = f"updated_{index} = {index}"
            return {
                **tool_call("edit_file", source, Target=original, Replacement="\n".join(replacement)),
                "lastUserInput": user_input,
            }

        new_code = tool_call("write_file", source)
        scattered = lines.copy()
        scattered[5] = "value_5 = 100"
        scattered[18] = "value_18 = 200"
        cases = [
            ("new source file", new_code, "deny"),
            ("10 changed lines", edit(10), "allow"),
            ("11 changed lines", edit(11), "allow"),
            ("30 changed lines", edit(30), "allow"),
            ("31 changed lines", edit(31), "deny"),
            ("/impl override", edit(11, "/impl Fix the file"), "deny"),
            ("/dag override", edit(11, "/dag Fix the file"), "deny"),
            ("scattered edits", tool_call("edit_file", source, Target=original,
                                          Replacement="\n".join(scattered)), "allow"),
            *((path, tool_call("write_file", path), expected) for path, expected in (
                ("/tmp/codex-orchestrator/test/helper.py", "allow"),
                ("/tmp/outside.py", "allow"),
                ("/var/folders/xx/outside.py", "deny"),
                ("/workspace/.gemini/evil.py", "deny"),
                ("/workspace/.gemini/config/plugin.json", "allow"),
                ("/workspace/docs/README.md", "allow"),
                ("/tmp/codex-orchestrator/topic/corpus/sources_index.json", "allow"),
                ("/workspace/research/notes.md", "allow"),
                ("/workspace/research/sources_index.json", "allow"),
            )),
            (
                "explicit opt-out",
                {**tool_call("write_file", source), "lastUserInput": "不用codex，你直接改"},
                "allow",
            ),
        ]
        inputs = [(None, label, payload, decision) for label, payload, decision in cases]
        for profile, label, payload, decision in (
            ("strict", "10 changed lines", edit(10), "allow"),
            ("strict", "11 changed lines", edit(11), "deny"),
            (" ", "30 changed lines", edit(30), "allow"),
            (" ", "31 changed lines", edit(31), "deny"),
            ("pragmatic", "25 changed lines", edit(25), "allow"),
            ("pragmatic", "30 changed lines", edit(30), "allow"),
            ("pragmatic", "31 changed lines", edit(31), "deny"),
            ("pragmatic", "new source file", new_code, "deny"),
            ("pragmatic", "/impl override", edit(11, "/impl Fix the file"), "deny"),
            ("pragmatic", "/dag override", edit(11, "/dag Fix the file"), "deny"),
            ("weird", "11 changed lines", edit(11), "deny"),
        ):
            inputs.append((profile, label, payload, decision))
        for profile, label, payload, decision in inputs:
            with self.subTest(profile=profile, case=label):
                env = {"CODEX_GUARD_PROFILE": profile} if profile else {}
                response = evaluate_guard_payload(payload, environ=env)
                self.assertEqual(response["decision"], decision)
                if decision == "deny":
                    self.assertIn("run_codex.sh implement", response["reason"])
                    self.assertNotIn("codex-worker", response["reason"])

    def test_read_guard_bounds_bytes_and_exempts_only_configured_roots(self):
        def decision(path, env=None, **args):
            payload = {"toolCall": {"name": "read_file", "args": {"Path": str(path), **args}}}
            return evaluate_read_guard(payload, environ=env or {})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chinese = root / "notes.md"
            chinese.write_text(("中" * 63 + "\n") * 150, encoding="utf-8")
            self.assertEqual(chinese.stat().st_size, 28500)
            self.assertEqual(decision(chinese)["decision"], "allow")

            jsonl = root / "data.jsonl"
            jsonl.write_bytes((b'{"text":"' + b"x" * 1988 + b'"}\n') * 20)
            self.assertEqual(jsonl.stat().st_size, 40000)
            self.assertEqual(decision(jsonl)["decision"], "deny")
            bounded = decision(jsonl, StartLine=1, EndLine=20)
            self.assertEqual(bounded["decision"], "deny")
            self.assertIn("请缩小行范围至 32,768 字节以内，或用定向 rg 或 ag-peek", bounded["reason"])
            self.assertIn(read_guard.RESEARCH_ROUTING, bounded["reason"])
            self.assertNotIn("<= 450 行", bounded["reason"])
            self.assertEqual(decision(jsonl, StartLine=5, EndLine=10)["decision"], "allow")
            self.assertEqual(decision(jsonl, {"CODEX_READ_GUARD_MAX_SLICE_BYTES": "41000"},
                                      limit=20)["decision"], "allow")

            huge = root / "huge.txt"
            with huge.open("wb") as stream:
                stream.truncate(2 * 1024 * 1024 + 1)
            with mock.patch("codex_orch.read_guard.open", create=True) as open_guard:
                self.assertEqual(decision(huge)["decision"], "deny")
                open_guard.assert_not_called()
            self.assertEqual(decision(huge, StartLine=1, EndLine=20)["decision"], "deny")
            huge.write_bytes((b"x" * 99 + b"\n") * 55_000)
            self.assertEqual(decision(huge, StartLine=1, EndLine=50)["decision"], "allow")
            self.assertEqual(decision(huge, StartLine=50_001, EndLine=50_050)["decision"], "allow")
            self.assertEqual(decision(huge, StartLine=1, EndLine=328)["decision"], "deny")
            self.assertEqual(decision(huge, StartLine=1_000_000, EndLine=1_000_050)["decision"], "deny")
            self.assertEqual(decision(huge, ByteOffset=10**20)["decision"], "deny")
            self.assertEqual(decision(huge)["decision"], "deny")
            unverifiable = decision(huge, StartLine=10**20, EndLine=10**20)
            self.assertEqual(unverifiable["decision"], "deny")
            self.assertIn("无法确认所选片段不超过 32,768 字节。请直接用定向 rg 或 ag-peek", unverifiable["reason"])
            self.assertIn(read_guard.RESEARCH_ROUTING, unverifiable["reason"])
            self.assertNotIn("StartLine/EndLine", unverifiable["reason"])

            env = {"HOME": str(root), "ANTIGRAVITY_APP_DATA_DIR": str(root / "app")}
            for parent, expected in (
                (root / "app" / "brain", "allow"),
                (root / "app" / "brain-other", "deny"),
                (root / ".gemini" / "antigravity-cli" / "brain", "allow"),
                (root / ".gemini" / "antigravity-cli" / "brain-other", "deny"),
            ):
                with self.subTest(parent=parent):
                    parent.mkdir(parents=True)
                    target = parent / "data.jsonl"
                    target.write_bytes(jsonl.read_bytes())
                    self.assertEqual(decision(target, env)["decision"], expected)

            orchestrator = root.resolve() / "codex-orchestrator"
            orchestrator.mkdir()
            target = orchestrator / "last_message.md"
            target.write_bytes(chinese.read_bytes())
            alias = root / "alias"
            alias.symlink_to(target)
            realpath = os.path.realpath

            def resolve(path, *, strict=False):
                if path in ("/tmp/codex-orchestrator", "/private/tmp/codex-orchestrator"):
                    return str(orchestrator)
                return realpath(path, strict=strict)

            with mock.patch.object(read_guard.os.path, "realpath", side_effect=resolve), \
                 mock.patch.object(read_guard, "open", create=True) as open_guard:
                for spelling in (target, alias):
                    self.assertEqual(decision(spelling, {"CODEX_GUARD_STRICT_PAYLOAD": "1"})["decision"], "allow")
                open_guard.assert_not_called()

    def test_read_guard_exempts_only_run_artifacts_in_custom_output_directories(self):
        def decision(path):
            return evaluate_read_guard({"tool_name": "read_file", "tool_input": {"path": str(path)}},
                                       environ={})["decision"]

        run = self.temp / "custom-output"
        attempt = run / "attempts" / "attempt-001"
        attempt.mkdir(parents=True)
        message = run / "last_message.md"
        message.write_bytes(b"x" * 50_000)
        self.assertEqual(decision(message), "deny")
        marker = run / "summary.json"
        marker.write_text("{}")
        self.assertFalse(read_guard._is_exempt_path(marker, {}))
        self.assertEqual(decision(message), "deny")
        for unrelated in ({"dataset": {"invocation_id": "unrelated"}}, {"mode": "implement", "status": "ok"},
                          {"mode": "implement", "status": "ok", "out_dir": "/elsewhere"}):
            marker.write_text(json.dumps({**unrelated, "data": "x" * 50000}))
            self.assertEqual(decision(marker), "deny")
            self.assertEqual(decision(message), "deny")
        marker.write_text(json.dumps({"mode": "implement", "codex_exit_code": 0, "out_dir": str(run)}))
        self.assertEqual(decision(message), "allow")
        marker.write_text(json.dumps({"data": "x" * 50000, "invocation_id": "too-late"}))
        self.assertEqual(decision(message), "deny")
        marker.write_text(json.dumps({"invocation_id": "fixture", "data": "x" * 50000}))
        self.assertEqual(decision(marker), "allow")
        self.assertEqual(decision(message), "allow")
        for name in ("last_message.md", "changes.patch", "verification.json", "stderr.log", "other.log"):
            with self.subTest(name=name):
                path = attempt / name
                path.write_bytes(message.read_bytes())
                self.assertEqual(decision(path), "deny" if name == "other.log" else "allow")
        parallel = marker.rename(run / "parallel-summary.json")
        self.assertEqual(decision(message), "deny")
        for key in ("merge_check", "merge_checks"):
            parallel.write_text(json.dumps({key: [], "tasks": ["x" * 50000]}))
            self.assertEqual(decision(message), "allow")
        (run / "stderr.log").symlink_to(attempt / "other.log")
        self.assertEqual(decision(run / "stderr.log"), "deny")

    def test_delegate_guard_child_aliases_and_temp_override(self):
        def decision(payload, env=None, host="antigravity"):
            return evaluate_guard_payload(payload, environ=env or {}, host=host)["decision"]

        def write(path, **fields):
            return {"toolCall": {"name": "write_file", "args": {"AbsolutePath": path}}, **fields}

        disabled = {"CODEX_GUARD_ALLOW_TMP_SCRIPTS": " 0 "}
        self.assertEqual(decision(write("/tmp/run_test.sh")), "allow")
        self.assertEqual(decision(write("/tmp/run_test.sh"), disabled), "deny")
        self.assertEqual(decision(write("/tmp/codex-orchestrator/run_test.sh"), disabled), "allow")
        self.assertEqual(decision(write("/var/folders/xx/run_test.sh")), "deny")
        self.assertEqual(decision(write("/project/run_test.sh", lastUserInput="/swarm",
                                        metadata={"isSubagent": True})), "allow")
        self.assertEqual(decision(write("/project/run_test.sh", last_user_input="skip codex")), "allow")

        transcript = str(self._child_transcript())
        self.assertEqual(decision(write("/project/run_test.sh", transcript_path=transcript)), "allow")

        env = {**disabled, "ANTIGRAVITY_APP_DATA_DIR": "/tmp/app-config"}
        self.assertEqual(decision(write("/tmp/app-config/brain/run_test.sh"), env), "allow")
        self.assertEqual(decision(write("/tmp/app-config/brain-other/run_test.sh"), env), "deny")
        lines = "\n".join(f"line {index}" for index in range(31))
        for host in ("antigravity", "gemini-cli"):
            for name, args, expected in (
                ("replace", {"old_string": lines, "new_string": lines}, "allow"),
                ("replace", {"old_string": lines, "new_string": "replacement"}, "deny"),
                ("write_file", {"Append": True, "content": lines}, "deny"),
            ):
                with self.subTest(host=host, name=name, expected=expected):
                    args = {"file_path": "/project/run_test.sh", **args}
                    self.assertEqual(decision({"tool_name": name, "tool_input": args}, host=host), expected)
                    self.assertEqual(decision({"toolCall": {"name": name, "args": args}}, host=host), expected)

    def test_cross_host_guard_adapter(self):
        target = "/project/app.py"
        for tool, args, gemini_tool, gemini_args, decision in (
            ("write_file", {"Content": "print(1)"}, "write_file", {"content": "print(1)"}, "deny"),
            ("edit_file", {"Target": "old", "Replacement": "new"},
             "replace", {"old_string": "old", "new_string": "new"}, "allow"),
            ("edit_file", {"Replacement": "new\n" * 31},
             "replace", {"new_string": "new\n" * 31}, "deny"),
        ):
            antigravity = {"toolCall": {"name": tool, "args": {"Path": target, **args}}}
            gemini = {"tool_name": gemini_tool, "tool_input": {"file_path": target, **gemini_args}}
            with self.subTest(tool=gemini_tool, decision=decision):
                expected = evaluate_guard_payload(antigravity, host="antigravity", environ={})
                self.assertEqual(expected["decision"], decision)
                self.assertEqual(evaluate_guard_payload(gemini, host="gemini-cli", environ={}), expected)

    def test_guards_normalize_envelopes_and_report_malformed_payloads(self):
        strict = {"CODEX_GUARD_STRICT_PAYLOAD": " YeS "}
        secret = "fixture-secret-never-log"
        quoted = {"toolCall": {"name": " WRITE_FILE ", "arguments": {"Path": json.dumps("/project/app.py")}}}
        self.assertEqual(evaluate_guard_payload(quoted, environ=strict)["decision"], "deny")
        for guard, name, script in (
            (evaluate_guard_payload, "write_file", GUARD),
            (evaluate_read_guard, "read_file", READ_GUARD),
        ):
            unrelated = {"tool_name": " List_Files ", "tool_input": {"opaque": secret}}
            with redirect_stderr(StringIO()) as warning:
                self.assertEqual(guard(unrelated, environ=strict), {"decision": "allow"})
            self.assertEqual(warning.getvalue(), "")
            for bad in ([secret], {"toolCall": secret, **unrelated},
                        {"toolCall": {"name": name, "arguments": [secret]}},
                        {"tool_name": name, "tool_input": secret},
                        {"tool_name": name, "tool_input": {"Path": [secret]}}):
                for env, expected in (({}, "allow"), (strict, "deny")):
                    with self.subTest(name=name, bad=bad, expected=expected):
                        with redirect_stderr(StringIO()) as warning:
                            result = guard(bad, environ=env)
                        self.assertEqual(result["decision"], expected)
                        if expected == "allow":
                            self.assertEqual(result, {"decision": "allow"})
                        self.assertEqual(len(warning.getvalue().splitlines()), 1)
                        self.assertIn("malformed tool payload", warning.getvalue())
                        self.assertNotIn(secret, warning.getvalue())
            cli = read_guard.main if script == READ_GUARD else run_guard_cli
            malformed = '{"secret": "' + secret + '"'
            for flag, expected in (("0", "allow"), ("ON", "deny")):
                with mock.patch.dict(os.environ, {"CODEX_GUARD_STRICT_PAYLOAD": flag}, clear=True), \
                     mock.patch.object(sys, "stdin", StringIO(malformed)), \
                     redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(cli(), 0)
                self.assertEqual(json.loads(stdout.getvalue())["decision"], expected)
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                self.assertNotIn(secret, stderr.getvalue())

        for guard, module in ((evaluate_guard_payload, "host_adapter"), (evaluate_read_guard, "read_guard")):
            with mock.patch(f"codex_orch.{module}.normalize_tool_payload", side_effect=RuntimeError(secret)):
                with redirect_stderr(StringIO()) as warning:
                    self.assertEqual(guard({}, environ=strict)["decision"], "deny")
                self.assertEqual(len(warning.getvalue().splitlines()), 1)
                self.assertIn("internal error", warning.getvalue())
                self.assertNotIn(secret, warning.getvalue())

    def test_read_guard_bounds_positive_byte_offsets_from_the_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.txt"
            long_line = b"x" * 40_000 + b"\n"
            content = long_line + b"short\n" + long_line
            path.write_bytes(content)

            def decision(**args):
                payload = {"toolCall": {"name": " View_File ", "arguments": {"Path": str(path), **args}}}
                return evaluate_read_guard(payload, environ={})["decision"]

            self.assertEqual(decision(ByteOffset=1), "deny")
            self.assertEqual(decision(ByteOffset=1, StartLine=1, EndLine=1), "deny")
            self.assertEqual(decision(ByteOffset=len(long_line), StartLine=1, EndLine=1), "allow")
            self.assertEqual(decision(ByteOffset=len(long_line), StartLine=1, EndLine=2), "deny")
            self.assertEqual(decision(ByteOffset=len(content) - 32_768), "allow")
            self.assertEqual(decision(ByteOffset=len(content) - 32_769), "deny")

    def test_read_guard_distinguishes_offset_slice_overflow_from_scan_budget(self):
        path = self.temp / "offset.txt"
        path.write_bytes(b"x" * (8 * 1024 * 1024 + 1) + b"\nshort\n")
        for line, guidance in (
            (1, "所选片段超过 32,768 字节。请缩小行范围至 32,768 字节以内，或"),
            (2, "无法确认所选片段不超过 32,768 字节。请直接"),
        ):
            for child in (False, True):
                with self.subTest(line=line, child=child):
                    result = evaluate_read_guard({"isSubagent": child, "toolCall": {"name": "read_file", "args": {
                        "Path": str(path), "ByteOffset": 1, "StartLine": line, "EndLine": line,
                    }}}, environ={})
                    self.assertEqual(result["decision"], "deny")
                    extraction = "用 ag-peek outline/symbol、rg" if child else "用定向 rg 或 ag-peek"
                    self.assertIn(guidance + extraction, result["reason"])
                    self.assertNotIn("StartLine/EndLine", result["reason"])
