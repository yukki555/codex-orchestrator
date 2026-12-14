"""Test profiles, runner preflight, summaries, and stdout policies in process."""

import errno
import json
import os
import stat
from pathlib import Path
from unittest import mock

if __package__:
    from ._support import ROOT, SKILLS, PROFILES, REFERENCES, SCRIPTS, CodexTestCase
else:
    from _support import ROOT, SKILLS, PROFILES, REFERENCES, SCRIPTS, CodexTestCase

from codex_orch import compact_stdout, profiles, single_runner


class ProfilesAndStdoutTests(CodexTestCase):
    def test_wrapper_argument_provenance_resolves_each_field_independently(self):
        routed = "routed_flag"
        config = "user_config_override"
        inherited = "profile_inherited"
        canary = "private-provenance-canary"
        for args, model, effort in (
            ((), (routed, "gpt-6.3-astra"), (routed, "high")),
            (("--profile", "example"), (inherited, None), (inherited, None)),
            (("--model", "inherit", "--effort", "inherit"), ("cli_inherited", None), ("cli_inherited", None)),
            (("--model", "gpt-6.2-astra", "-c", "model=unknown", "-c", " 'model' = 'gpt-6.2-sol' ",
              "-c", ' "model_reasoning_effort" = "medium" ', "-c", "model.nested=unknown"),
             (config, "gpt-6.2-sol"), (config, "medium")),
            (("--profile", "example", "-c", "model='gpt-6.2-sol'", "-c", f'model="{canary}"'),
             (config, None), (inherited, None)),
            (("-c", "model_reasoning_effort=high", "-c", 'model_reasoning_effort=["high"]'),
             (routed, "gpt-6.3-astra"), (config, None)),
        ):
            with self.subTest(args=args):
                result = self._consult_in_process(*args)
                receipt = (self.out / "summary.json").read_text(encoding="utf-8")
                summary = json.loads(receipt)
                self.assertEqual(summary["provenance"], {
                    "scope": "wrapper_arguments", "model": dict(zip(("source", "value"), model)),
                    "reasoning_effort": dict(zip(("source", "value"), effort)),
                })
                self.assertNotIn(canary, receipt + result.stdout + result.stderr)
                if "--model" in args and model[0] == config:
                    argv = self._read_json(self.out / "codex-argv.json")
                    self.assertEqual(argv[argv.index("-m") + 1], summary["model"])
                    self.assertLess(argv.index("-m"), argv.index("model=unknown"))

    def test_run_codex_routes_defaults_and_cli_speed_overrides(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.3-astra"
        for name, args, model, effort, speed in (
            ("implement", ("implement",), astra, "high", "fast"),
            ("fast-preset", ("implement", "--fast"), astra, "medium", "fast"),
            ("sol-explicit-default", ("implement", "--model", sol, "--effort", "max", "--speed", "default"),
             sol, "max", "default"),
            ("sol-high-override", ("implement", "--model", sol, "--effort", "high", "--speed", "fast"),
             sol, "high", "fast"),
            ("sol-fast-override", ("implement", "--model", sol, "--effort", "max", "--speed", "fast"),
             sol, "max", "fast"),
            ("implement-explicit-astra", ("implement", "--model", astra), astra, "high", "fast"),
            ("consult", ("consult",), astra, "high", "fast"),
            ("review", ("review",), astra, "high", "fast"),
            ("critique", ("critique",), astra, "xhigh", "fast"),
            ("research", ("research",), astra, "xhigh", "fast"),
            ("analyze", ("analyze",), astra, "xhigh", "fast"),
            ("astra-downgrade", ("research", "--speed", "ultrafast"), astra, "xhigh", "fast"),
            *((f"{mode}-{effort}", (mode, "--effort", effort), model, effort, speed)
              for mode, model, speed in (("implement", astra, "fast"), ("research", astra, "fast"))
              for effort in ("xhigh", "ultra", "max", "persistent")),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                result = self._run_single(
                    *args, "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                )
                argv = self._read_json(self.out / "codex-argv.json")
                tiers = [value for flag, value in zip(argv, argv[1:])
                         if flag == "-c" and value.startswith("service_tier=")]
                expected_tiers = [] if speed == "default" and "--speed" not in args else [f'service_tier="{speed}"']
                self.assertEqual(tiers, expected_tiers)

                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, model=model, effort=effort, speed=speed)
                self.assertIs(summary["fast"], speed in ("fast", "ultrafast"))
                if name == "astra-downgrade":
                    self.assertIn("gpt-6.3-astra does not support ultrafast", result.stderr)

    def test_bundled_profile_defaults_for_every_mode(self):
        config = profiles.load_profiles(PROFILES)
        sol, astra = "gpt-6.2-sol", "gpt-6.3-astra"
        for mode, prior, model, effort, speed, verbosity, stdout_mode, timeout, stall_timeout, commands in (
            ("implement", None, astra, "high", "fast", "low", "facts", 0, 600, 0),
            ("consult", None, astra, "high", "fast", "medium", "auto", 0, 300, 0),
            ("review", None, astra, "high", "fast", "high", "compact", 0, 600, 0),
            ("critique", None, astra, "xhigh", "fast", "high", "compact", 0, 600, 0),
            ("research", None, astra, "xhigh", "fast", "high", "compact", 0, 600, 0),
            ("analyze", None, astra, "xhigh", "fast", "high", "compact", 0, 600, 0),
            ("resume", None, astra, "high", "fast", "medium", "compact", 0, 600, 0),
            ("resume", sol, sol, "high", "fast", "medium", "compact", 0, 600, 0),
            ("resume", astra, astra, "high", "fast", "medium", "compact", 0, 600, 0),
        ):
            with self.subTest(mode=mode, prior=prior):
                self.assertEqual(profiles.resolve_execution_profile(config, mode=mode, prior_model=prior),
                                 (model, effort, speed, []))
                self.assertEqual(profiles.resolve_verbosity(config, mode=mode, model=model), (verbosity, []))
                self.assertEqual(profiles.default_stdout_mode(config, mode=mode), stdout_mode)
                self.assertEqual(profiles.default_timeout(config, mode=mode), timeout)
                self.assertEqual(profiles.default_stall_timeout(config, mode=mode), stall_timeout)
                self.assertEqual(profiles.default_max_cmds(config, mode=mode), commands)
        self.assertEqual(profiles.resolve_execution_profile(config, mode="implement", fast_mode=True),
                         (astra, "medium", "fast", []))
        self.assertEqual(profiles.default_max_cmds(config, mode="review", review_engine="native-review"), 0)
        for model, prior_effort, overrides, expected in (
            (astra, "max", {}, (astra, "max", "fast", [])),
            (sol, "high", {}, (sol, "high", "fast", [])),
            (sol, "max", {}, (sol, "max", "default", [])),
            (sol, "medium", {}, (sol, "medium", "fast", [])),
            (sol, "max", {"effort": "high"}, (sol, "high", "fast", [])),
            (astra, "max", {"model": astra}, (astra, "max", "fast", [])),
            (astra, "max", {"model": "gpt-5"}, ("gpt-5", "high", "fast", [])),
            (astra, "max", {"model": sol}, (sol, "high", "fast", [])),
            (astra, "max", {"model": sol, "effort": "max"}, (sol, "max", "default", [])),
            (astra, "max", {"fast_mode": True}, (astra, "medium", "fast", [])),
            (astra, "max", {"profile_name": "custom"}, ("inherit", "inherit", "inherit", [])),
            *((sol, prior_effort, {}, (sol, "high", "fast", []))
              for prior_effort in (None, "", "inherit", "invalid")),
        ):
            with self.subTest(prior_model=model, prior_effort=prior_effort, overrides=overrides):
                self.assertEqual(profiles.resolve_execution_profile(
                    config, mode="resume", prior_model=model, prior_effort=prior_effort, **overrides,
                ), expected)

    def test_spec_and_profile_handoff_contract(self):
        config = profiles.load_profiles(PROFILES)
        self.assertEqual(profiles.DEFAULT_CONTEXT_HANDOFF, config["context_handoff"])
        for key, expected in (("soft_cap_tokens", 240000), ("hard_cap_tokens", 340000),
                              ("soft_ratio", 0.45), ("hard_ratio", 0.65),
                              ("large_window_min_tokens", 500000),
                              ("large_window_soft_ratio", 0.57), ("large_window_soft_cap_tokens", 290000),
                              ("large_window_hard_ratio", 0.73), ("large_window_hard_cap_tokens", 370000),
                              ("max_hops", 12)):
            self.assertEqual(config["context_handoff"][key], expected)
        for path in (ROOT / "SPEC.md", ROOT / "README.md", REFERENCES / "cli-reference.md"):
            content = path.read_text(encoding="utf-8")
            for token in ("240K", "340K", "290K", "370K", "12 hops"):
                self.assertIn(token, content)

    def test_routing_defaults_match_documentation_and_cli_help(self):
        config = profiles.load_profiles(PROFILES)
        for path in (ROOT / "SPEC.md", ROOT / "README.md", REFERENCES / "cli-reference.md"):
            with self.subTest(path=path.relative_to(ROOT)):
                content = path.read_text(encoding="utf-8")
                self.assertIn("| Wall timeout | Stall timeout | Command budget |", content)
                for mode in config["valid_modes"]:
                    model, effort, speed, _ = profiles.resolve_execution_profile(config, mode=mode)
                    verbosity, _ = profiles.resolve_verbosity(config, mode=mode, model=model)
                    wall = profiles.default_timeout(config, mode=mode)
                    stall = profiles.default_stall_timeout(config, mode=mode)
                    budget = profiles.default_max_cmds(config, mode=mode)
                    self.assertIn(
                        f"| `{mode}` | `{model}` | `{effort}` | `{speed}` | `{verbosity}` | "
                        f"{wall} s | {stall} s | {budget} |", content.splitlines(),
                    )
                self.assertIn("`persistent`", content)
                self.assertIn(
                    "`facts` for `implement`, `compact` for `review`, `critique`, `research`, "
                    "`analyze`, and `resume`, and `auto` for `consult` and the default",
                    content,
                )

        self.assertIn("|".join(config["valid_efforts"]), single_runner.USAGE)
        self.assertNotIn("others to auto", single_runner.USAGE)
        for default in ("implement defaults to facts", "review/critique/research/analyze/resume default to compact",
                        "consult and the default use auto"):
            self.assertIn(default, single_runner.USAGE)

        for skill in ("research", "analyze", "debate"):
            with self.subTest(skill=skill):
                content = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("`consult` defaults", content)
                self.assertEqual(content.count("Synthesis Firewall"), 1)

    def test_profile_rejects_malformed_optional_routing(self):
        path = self.temp / "profiles.json"
        for key, value in (
            ("effort_by_mode", []), ("effort_by_mode", {"typo": "high"}),
            ("effort_by_mode", {"review": "invalid"}),
            ("speed_by_mode", None), ("speed_by_mode", {"resume": "auto"}),
            ("speed_by_mode", {"default": "fast"}),
            ("timeout_by_mode", []), ("timeout_by_mode", {"typo": 0}),
            ("timeout_by_mode", {"default": -1}), ("timeout_by_mode", {"review": True}),
            ("timeout_by_mode", {"review": "600"}),
            ("max_speed", "auto"), ("max_speed", None),
        ):
            with self.subTest(key=key, value=value):
                config = self._read_json(PROFILES)
                section = "fallback_model_capabilities" if key == "max_speed" else "defaults"
                config[section][key] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, key):
                    profiles.load_profiles(path)

    def test_default_reasoning_summary_uses_exact_model_capabilities(self):
        path = self.temp / "profiles.json"
        config = self._read_json(PROFILES)
        model = "gpt-6.2-sol"
        for capability in config["models"].values():
            capability.pop("default_reasoning_summary")
        path.write_text(json.dumps(config), encoding="utf-8")
        loaded = profiles.load_profiles(path)
        self.assertIsNone(profiles.default_reasoning_summary(loaded, model=model))

        config["fallback_model_capabilities"]["default_reasoning_summary"] = "detailed"
        for value in ("none", "auto", "concise", "detailed"):
            with self.subTest(value=value):
                config["models"][model]["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                loaded = profiles.load_profiles(path)
                self.assertEqual(profiles.default_reasoning_summary(loaded, model=model), value)
                self.assertIsNone(profiles.default_reasoning_summary(loaded, model="unknown-model"))

        for value in ("verbose", "", None, False, 1, [], {}):
            with self.subTest(invalid=value):
                config["models"][model]["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, r"invalid profiles file .*default_reasoning_summary"):
                    profiles.load_profiles(path)

    def test_wall_timeout_defaults_and_legacy_profile(self):
        config = self._read_json(PROFILES)
        self.assertEqual(config["defaults"]["timeout_by_mode"], {
            "consult": 0, "implement": 0, "review": 0, "resume": 0,
            "research": 0, "critique": 0, "analyze": 0, "default": 0,
        })
        self.assertEqual(config["defaults"]["stall_timeout_by_mode"], {
            "consult": 300, "implement": 600, "review": 600, "resume": 600,
            "research": 600, "critique": 600, "analyze": 600, "default": 600,
        })
        custom = self.temp / "custom-timeout-profiles.json"
        config["defaults"]["timeout_by_mode"].update(research=713, critique=719, analyze=727)
        custom.write_text(json.dumps(config), encoding="utf-8")
        for mode, timeout in (("research", 713), ("critique", 719), ("analyze", 727)):
            with self.subTest(mode=mode):
                self.out = self.temp / f"custom-{mode}"
                self._run_single(mode, "--dir", self.corpus, "--prompt", "Inspect this.",
                                  "--profiles-file", custom)
                self.assertEqual(self._read_json(self.out / "summary.json")["timeout_s"], timeout)
        for key in ("effort_by_mode", "speed_by_mode", "timeout_by_mode", "stall_timeout_by_mode"):
            del config["defaults"][key]
        for capability in (*config["models"].values(), config["fallback_model_capabilities"]):
            del capability["max_speed"]
        config["version"] = "4.2.0"
        config["defaults"]["effort"] = "medium"
        legacy = self.temp / "legacy-profiles.json"
        legacy.write_text(json.dumps(config), encoding="utf-8")
        for name, flags, timeout, stall_timeout, effort, speed in (
            ("default", (), 0, 300, "high", "fast"),
            ("disabled", ("--timeout", "0", "--stall-timeout", "0"), 0, 0, "high", "fast"),
            ("override", ("--timeout", "30", "--stall-timeout", "45"), 30, 45, "high", "fast"),
            ("legacy", ("--profiles-file", legacy), 0, 0, "medium", "fast"),
            ("legacy-max", ("--profiles-file", legacy, "--effort", "max"), 0, 0, "max", "default"),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                self._consult_in_process(*flags)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, effort=effort, speed=speed, timeout_s=timeout, stall_timeout_s=stall_timeout)

    def test_stall_timeout_uses_resolved_effort_unless_explicit(self):
        for effort, explicit, expected in (
            ("persistent", None, 0), ("max", None, 1200), ("ultra", None, 1200),
            ("persistent", 12, 12), ("max", 0, 0), ("ultra", 5, 5),
        ):
            with self.subTest(effort=effort, explicit=explicit):
                flags = () if explicit is None else ("--stall-timeout", explicit)
                self._consult_in_process("--effort", effort, *flags)
                self.assertEqual(self._read_json(self.out / "summary.json")["stall_timeout_s"], expected)
        config = self._read_json(PROFILES)
        config["defaults"]["effort_by_mode"]["consult"] = "ultra"
        config["defaults"]["stall_timeout_by_mode"]["consult"] = 1500
        custom = self.temp / "profiles.json"
        custom.write_text(json.dumps(config))
        self._consult_in_process("--profiles-file", custom)
        self.assert_fields(self._read_json(self.out / "summary.json"), effort="ultra", stall_timeout_s=1500)

    def test_raw_effort_override_does_not_change_routed_stall_timeout(self):
        for routed, override, stall in (("high", "persistent", 300), ("persistent", "high", 0)):
            self._consult_in_process("--effort", routed, "-c", f'model_reasoning_effort="{override}"')
            summary = self._read_json(self.out / "summary.json")
            self.assert_fields(summary, effort=routed, stall_timeout_s=stall)
            self.assertEqual(summary["provenance"]["reasoning_effort"]["value"], override)

    def test_run_codex_verbosity_routing_and_override(self):
        config = self._read_json(PROFILES)
        config["models"]["gpt-6.3-astra"]["supports_verbosity"] = False
        unsupported = self.corpus / "unsupported.json"
        unsupported.write_text(json.dumps(config), encoding="utf-8")
        del config["valid_verbosities"], config["valid_stdout_modes"]
        del config["defaults"]["verbosity_by_mode"], config["defaults"]["stdout_mode_by_mode"]
        for capabilities in (*config["models"].values(), config["fallback_model_capabilities"]):
            del capabilities["supports_verbosity"]
        legacy = self.corpus / "legacy.json"
        legacy.write_text(json.dumps(config), encoding="utf-8")

        for name, mode, flags, expected, config_values in (
            ("implement", "implement", (), "low", ["low"]),
            ("consult", "consult", (), "medium", ["medium"]),
            ("research", "research", (), "high", ["high"]),
            ("override", "consult", ("--verbosity", "high"), "high", ["high"]),
            ("config", "consult", ("-c", 'model_verbosity="high"'), "medium", ["medium", "high"]),
            ("inherit", "implement", ("--verbosity", "inherit"), "inherit", []),
            ("profile", "consult", ("--profile", "example"), "inherit", []),
            ("profile-override", "consult", ("--profile", "example", "--verbosity", "low"), "low", ["low"]),
            ("unsupported", "implement", ("--profiles-file", unsupported), "inherit", []),
            ("legacy", "implement", ("--profiles-file", legacy), "inherit", []),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                result = self._run_single(mode, "--dir", self.corpus,
                                           "--prompt", "Inspect the corpus.", *flags)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(
                    [value for flag, value in zip(argv, argv[1:])
                     if flag == "-c" and value.startswith("model_verbosity=")],
                    [f'model_verbosity="{value}"' for value in config_values],
                )
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["verbosity"], expected)
                self.assertIn(f"verbosity: {expected}\n", result.stdout)
                if name == "unsupported":
                    self.assertIn("does not support model verbosity", result.stderr)
                if name == "legacy":
                    self.assertEqual(summary["stdout_mode"], "auto")

    def test_run_codex_clarity_footer_and_no_concise_trigger(self):
        spec = self.corpus / "spec.md"
        spec.write_text("Inspect the corpus.\n", encoding="utf-8")
        for name, flags, budget, clarity, guidance in (
            ("default", (), 0, True, True),
            ("explicit", ("--max-cmds", 15), 15, True, False),
            ("no-budget", ("--max-cmds", 0), 0, True, False),
            ("no-clarity", ("--no-clarity-footer",), 0, False, True),
            ("sandbox-only", ("--max-cmds", 0, "--no-clarity-footer"), 0, False, False),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self._run_single("consult", "--dir", self.corpus, "--spec", spec, *flags)
                summary = self._read_json(self.out / "summary.json")
                prompt = Path(summary["attempt_dir"]) / "effective_prompt.md"
                body = prompt.read_text(encoding="utf-8")
                self.assertEqual(summary["max_cmds"], budget)
                self.assertEqual("## Execution Guidance" in body, guidance)
                self.assertEqual("## Execution Budget" in body, budget > 0)
                if budget:
                    self.assertIn("~15 commands as a soft guideline", body)
                else:
                    self.assertNotRegex(body, r"~\d+")
                self.assertIn("offline sandbox (network_access=false)", body)
                for removed in ("Never run broad repo scans", "Treat verified inline snapshots",
                                "Stop once required findings"):
                    self.assertNotIn(removed, body)
                self.assertNotIn("under 20 KB", body)
                self.assertEqual("## Output Clarity Contract" in body, clarity)
                self.assertNotIn("concise", body)
                self.assertIs(summary["clarity_footer"], clarity)
                if budget and clarity:
                    self.assertLess(body.index("## Execution Budget"), body.index("## Output Clarity Contract"))
        self.out = self.temp / "implement-default-discipline"
        self._run_single("implement", "--dir", self.corpus, "--spec", spec)
        impl_summary = self._read_json(self.out / "summary.json")
        impl_body = (Path(impl_summary["attempt_dir"]) / "effective_prompt.md").read_text(encoding="utf-8")
        self.assertEqual(impl_summary["max_cmds"], 0)
        self.assertFalse(impl_summary["budget_exceeded"])
        self.assertIsNone(impl_summary["budget_utilization"])
        self.assertIn("## Execution Guidance", impl_body)
        self.assertIn("callers, dependencies, tests, or counterexamples", impl_body)
        self.assertIn("unresolved evidence gaps", impl_body)
        self.assertNotIn("## Execution Budget", impl_body)
        self.assertNotIn("under 20 KB", impl_body)

    def test_schema_diagnostics_bound_and_redact_untrusted_properties_and_enums(self):
        from codex_orch import schema_check

        path = self.temp / "custom.json"
        key = "Cookie: session=SYNTHVALUE"
        for schema, value, reason in (
            ({"additionalProperties": False}, {key: True}, "unexpected additional property"),
            ({"additionalProperties": False}, {"x" * 90000: True}, "unexpected additional property"),
            ({"enum": [key, "x" * 90000]}, "other", "enum mismatch"),
            ({"enum": ["x" * 90000]}, "other", "enum mismatch"),
        ):
            path.write_text(json.dumps(schema))
            valid, error, _ = schema_check.validate_last_message(json.dumps(value).encode(), path)
            self.assertFalse(valid)
            self.assertIn(reason, error)
            self.assertNotIn("SYNTHVALUE", error)
            self.assertLess(len(error), 300)

    def test_run_codex_structured_validates_last_message(self):
        complete = {
            "verdict": "completed",
            "summary": "Stub response",
            "root_cause_or_design": [],
            "changes": [],
            "evidence": [],
            "verification": [{"command": "stub", "exit_code": 0, "key_output": "ok"}],
            "risks_and_decisions": [],
        }
        mismatch = "last message does not match the JSON Schema at $"
        for name, message, warning in (
            ("complete", json.dumps(complete), None),
            ("missing-fields", "{}", mismatch + ".verdict: missing required key"),
            ("invalid-verdict", json.dumps({**complete, "verdict": "ok"}), mismatch + ".verdict: enum mismatch"),
            ("nested-boolean", json.dumps({**complete, "verification": [
                {**complete["verification"][0], "exit_code": True},
            ]}), mismatch + ".verification[0].exit_code: expected integer, got boolean"),
            ("nested-null", json.dumps({**complete, "verification": [
                {**complete["verification"][0], "exit_code": None},
            ]}), mismatch + ".verification[0].exit_code: expected integer, got null"),
            ("extra-field", json.dumps({**complete, "extra.key": None}),
             mismatch + '["extra.key"]: unexpected additional property'),
            ("invalid-json", "{", "invalid JSON last message"),
        ):
            with self.subTest(name=name):
                self.out = self.temp / name
                self.env["TEST_CODEX_LAST_MESSAGE"] = message
                exit_code = 3 if warning else 0
                result = self._consult_in_process("--structured", exit_code=exit_code)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["status"], "schema_error" if warning else "ok")
                self.assertEqual(summary["exit_code"], exit_code)
                self.assertEqual(summary["codex_exit_code"], 0)
                self.assertIs(summary["structured_valid"], warning is None)
                if warning:
                    self.assertIn(warning, result.stderr)
                    self.assertNotIn("model_verdict", summary)
                else:
                    self.assertEqual(summary["model_verdict"], "completed")
                    self.assertIn("model_verdict: completed", result.stdout)

    def test_bundled_schemas_omit_only_the_clarity_footer(self):
        bundled = REFERENCES / "codex-output-schema.json"
        custom = self.temp / bundled.name
        custom.write_bytes(bundled.read_bytes())
        spec = self.corpus / "spec.md"
        spec.write_text("Inspect the corpus. Keep networking disabled.\n", encoding="utf-8")
        for name, args, clarity in (
            ("structured", ("--structured",), False),
            ("bundled-path", ("--schema", bundled), False),
            ("custom-path", ("--schema", custom), True),
            ("plain", (), True),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self._run_single("implement", "--dir", self.corpus, "--spec", spec,
                                 "--protected-path", "locked.py", *args)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, clarity_footer=clarity, structured_valid=True if args else None)
                body = (Path(summary["attempt_dir"]) / "effective_prompt.md").read_text(encoding="utf-8")
                self.assertEqual(single_runner.OUTPUT_CLARITY_FOOTER in body, clarity)
                self.assertTrue(body.startswith(spec.read_text(encoding="utf-8")))
                self.assertIn('## Protected Paths\n\nDo not change paths matching these patterns:\n- "locked.py"', body)
                self.assertIn(single_runner.DISCIPLINE_FOOTER, body)

    def test_ensure_private_dir_rejects_unsafe_directories(self):
        from codex_orch.env import ensure_private_dir

        directory = self.temp / "private"
        directory.mkdir(mode=0o700)
        directory.chmod(0o750)
        alias = self.temp / "symlink"
        for target in (directory, self.temp / "missing"):
            with self.subTest(symlink_target=target.name):
                alias.symlink_to(target, target_is_directory=True)
                with self.assertRaises(PermissionError):
                    ensure_private_dir(alias)
                alias.unlink()
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o750)

        with mock.patch.object(os, "geteuid", return_value=directory.stat().st_uid + 1):
            with self.assertRaises(PermissionError):
                ensure_private_dir(directory)
            with mock.patch.object(Path, "chmod", side_effect=PermissionError(errno.EPERM, "fixture")):
                with self.assertRaises(PermissionError):
                    ensure_private_dir(directory)

        with mock.patch.object(Path, "chmod", side_effect=OSError(errno.ENOTSUP, "fixture")):
            self.assertEqual(ensure_private_dir(directory), directory)
        directory.chmod(0o750)
        with mock.patch.object(Path, "chmod", side_effect=OSError(errno.ENOTSUP, "fixture")):
            with self.assertRaises(PermissionError):
                ensure_private_dir(directory)

    def test_run_codex_redacts_failure_telemetry_and_preserves_child_code(self):
        ghp = "ghp_fixtureToken1234"
        bearer = "Bearer fixtureBearer1234"
        sk = "sk-fixtureOpenAIToken1234"
        self.env.update(
            TEST_CODEX_EXIT="17",
            TEST_CODEX_STDERR=f"stderr fixture {sk}",
            TEST_CODEX_EVENTS=json.dumps([
                {"type": "item.completed", "item": {
                    "type": "command_execution", "command": f"git command {ghp}",
                    "aggregated_output": f"failure with {bearer} and {sk}", "exit_code": 7,
                }},
                {"type": "error", "message": f"event fixture {ghp} {bearer} {sk}"},
                {"type": "turn.failed", "error": {"message": f"turn fixture {sk}"}},
            ]),
        )
        result = self._consult_in_process(exit_code=17)
        summary_path = self.out / "summary.json"
        summary = self._read_json(summary_path)
        self.assertEqual((summary["status"], summary["exit_code"], summary["codex_exit_code"]), ("error", 17, 17))
        self.assertEqual(summary["partial_progress"]["failed_commands"], [{
            "command": "git command [REDACTED]",
            "output_tail": "failure with [REDACTED] and [REDACTED]",
            "exit_code": 7,
        }])
        self.assertIn("--- event_errors ---\nerror: event fixture [REDACTED] [REDACTED] [REDACTED]", result.stdout)
        self.assertIn("turn.failed: turn fixture [REDACTED]", result.stdout)
        self.assertIn("stderr fixture [REDACTED]", result.stdout)
        for secret in (ghp, bearer, sk):
            self.assertNotIn(secret, result.stdout + result.stderr + summary_path.read_text(encoding="utf-8"))

    def test_auto_failure_diagnostics_bound_lines_and_excerpts_without_changing_full_mode(self):
        secret = "sk-fixtureOpenAIToken1234"
        oversized = "界" * 1500 + " end-of-oversized-line"
        final_error = "RuntimeError: final stderr line"
        self.env.update(
            TEST_CODEX_EXIT="17",
            TEST_CODEX_STDERR="\n".join([*(f"stderr {i} {secret} {oversized}" for i in range(8)), final_error]),
            TEST_CODEX_EVENTS=json.dumps([
                {"type": "error", "message": f"event {i} {secret} {oversized}"} for i in range(8)
            ]),
        )
        for mode in ("auto", "full"):
            with self.subTest(mode=mode):
                self.out = self.temp / mode
                result = self._consult_in_process("--stdout-mode", mode, exit_code=17)
                event_excerpt, stderr_excerpt = result.stdout.split("--- event_errors ---\n")[1].split(
                    "--- stderr (tail) ---\n")
                attempt_dir = Path(self._read_json(self.out / "summary.json")["attempt_dir"])
                self.assertIn(f"{final_error}\n", stderr_excerpt)
                for excerpt, artifact, prefix in ((event_excerpt, "events.jsonl", "error: event"),
                                                  (stderr_excerpt, "stderr.log", "stderr")):
                    self.assertNotIn(secret, excerpt)
                    path = attempt_dir / artifact
                    contents = path.read_text(encoding="utf-8")
                    self.assertIn(secret, contents)
                    self.assertIn("end-of-oversized-line", contents)
                    if mode == "auto":
                        body, pointer = excerpt.rsplit("Full diagnostics: ", 1)
                        self.assertEqual(pointer, f"{path}\n")
                        self.assertNotIn("end-of-oversized-line", body)
                        self.assertLessEqual(len(body.encode("utf-8")), 1024)
                        self.assertTrue(all(len(line.encode("utf-8")) <= 256
                                            for line in body.splitlines(keepends=True)))
                        if artifact == "stderr.log":
                            self.assertEqual([line.split(" [REDACTED]")[0] for line in body.splitlines()],
                                             ["stderr 5", "stderr 6", "stderr 7", final_error])
                        else:
                            self.assertTrue(body.startswith("error: event 0 [REDACTED]"))
                    else:
                        self.assertIn(f"{prefix} 0 [REDACTED]", excerpt)
                        self.assertEqual(excerpt.count(oversized), 8)
                if mode == "auto":
                    with mock.patch.dict(self.env, TEST_CODEX_STDERR="retry stderr", TEST_CODEX_EVENTS="[]"):
                        self._consult_in_process("--stdout-mode", mode, exit_code=17)
                    for artifact in ("events.jsonl", "stderr.log"):
                        self.assertIn(secret, (attempt_dir / artifact).read_text(encoding="utf-8"))
                        self.assertNotIn(secret, (self.out / artifact).read_text(encoding="utf-8"))

    def test_run_codex_classifies_quota_errors_from_either_stream(self):
        self._stub_action('''\
            with (artifacts / "run_count").open("a", encoding="utf-8") as log:
                print("attempt", file=log)
        ''')
        error = {"type": "error", "message": "usage_limit_reached"}
        failed = {"type": "turn.failed", "error": {"message": "HTTP 429"}}
        worker_output = [
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "rate_limit_exceeded"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "rate_limit_exceeded"}},
            "malformed stdout mentioning rate_limit_exceeded",
        ]
        for source, events, stderr, child_exit, status in (
            ("stderr", [], "rate_limit_exceeded", 1, "paused_quota"),
            ("error", [error], "", 75, "paused_quota"),
            ("turn-failed", [failed], "", 21, "paused_quota"),
            ("successful-output", worker_output, "", 0, "ok"),
            ("failed-output", worker_output, "", 22, "error"),
            ("successful-error-marker", [error], "rate_limit_exceeded", 0, "ok"),
        ):
            with self.subTest(source=source):
                self.out = self.temp / source
                self.env.update(TEST_CODEX_EXIT=str(child_exit), TEST_CODEX_STDERR=stderr,
                                TEST_CODEX_EVENTS=json.dumps(events))
                result = self._run_single(
                    "implement", "--dir", self.corpus, "--prompt", "Update the corpus.",
                    exit_code=child_exit,
                )
                self.assertEqual(self._read_json(self.out / "summary.json")["provenance"]["model"],
                                 {"source": "routed_flag", "value": "gpt-6.3-astra"})
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((self.out / "run_count").read_text(encoding="utf-8"), "attempt\n")
                self.assertEqual(summary["status"], status)
                self.assertIs(summary["paused_quota"], status == "paused_quota")
                self.assert_fields(summary, codex_exit_code=child_exit, exit_code=child_exit, timed_out=False)
                if status == "paused_quota":
                    self.assertEqual(summary["failure_category"], "quota_exceeded")
                    line = f"Codex exited with code {child_exit} due to quota or rate limit."
                    self.assertTrue(summary["failure_summary"].startswith(line))
                    self.assertIn("failure_summary: " + summary["failure_summary"] + "\n", result.stdout)
                elif status == "ok":
                    self.assertNotIn("failure_category", summary)
                    self.assertNotIn("failure_summary", summary)
                    self.assertNotIn("failure_summary:", result.stdout)

    def test_resume_id_preserves_valid_effort_and_handles_legacy_summaries(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.3-astra"
        for name, model, effort_field, flags, effort, speed in (
            ("astra-max", astra, {"effort": "max"}, (), "max", "fast"),
            ("override", astra, {"effort": "max"}, ("--effort", "high"), "high", "fast"),
            ("sol-max", sol, {"effort": "max"}, (), "max", "default"),
            ("missing", sol, {}, (), "high", "fast"),
            ("empty", sol, {"effort": ""}, (), "high", "fast"),
            ("inherit", sol, {"effort": "inherit"}, (), "high", "fast"),
            ("invalid", sol, {"effort": "unknown"}, (), "high", "fast"),
            ("non-string", sol, {"effort": 5}, (), "high", "fast"),
            ("nul", sol, {"effort": "max\0"}, (), "high", "fast"),
        ):
            with self.subTest(case=name):
                thread_id = f"prior-{name}"
                prior = self.temp / thread_id / "summary.json"
                prior.parent.mkdir()
                prior.write_text(json.dumps({
                    "thread_id": thread_id, "model": model, **effort_field,
                }), encoding="utf-8")
                self.out = self.temp / name
                self._run_single("resume", "--id", thread_id,
                                  "--dir", self.corpus, "--prompt", "Continue.", *flags)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((summary["model"], summary["effort"], summary["speed"]),
                                 (model, effort, speed))
                self.assertEqual(summary["prior_session"], {
                    "summary_json": str(prior), "status": "", "input_tokens": 0,
                })
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-m") + 1], model)
                settings = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                self.assertIn(f'model_reasoning_effort="{effort}"', settings)
                tiers = [value for value in settings if value.startswith("service_tier=")]
                self.assertEqual(tiers, [] if speed == "default" else [f'service_tier="{speed}"'])

    def test_prior_session_rejects_excluded_and_symlinked_output_paths(self):
        external = self.temp / "external"
        actual = external / "actual"
        for directory in (actual, self.temp / "attempts" / "old", self.temp / "_worktrees" / "old"):
            directory.mkdir(parents=True)
            (directory / "summary.json").write_text(json.dumps({
                "thread_id": "test-thread", "model": "gpt-6.2-sol", "add_dirs": [str(self.corpus)],
            }), encoding="utf-8")
        symlink = self.temp / "alias-location" / "linked"
        symlink.parent.mkdir()
        symlink.symlink_to(actual, target_is_directory=True)
        symlink_parent = self.temp / "linked-parent"
        symlink_parent.symlink_to(external, target_is_directory=True)

        with mock.patch.object(single_runner, "RUNS_DIR", self.temp / "runs"):
            for directory in (self.temp / "attempts" / "old", self.temp / "_worktrees" / "old",
                              symlink, symlink_parent / "actual", symlink_parent / "sibling"):
                with self.subTest(directory=directory):
                    self.assertIsNone(single_runner.prior_session(
                        "test-thread", inherit_dirs=True, out_dir=directory,
                    ))

    def test_prior_session_validates_attempt_summary_path(self):
        summary = self.out / "summary.json"
        attempt_dir = self.out / "attempts" / "attempt-001"
        attempt_dir.mkdir(parents=True)
        immutable = attempt_dir / "summary.json"
        immutable.touch()
        outside = self.temp / "outside.json"
        outside.touch()
        symlink = attempt_dir / "symlink.json"
        symlink.symlink_to(immutable)

        with mock.patch.object(single_runner, "RUNS_DIR", self.temp / "runs"):
            for fields, expected in (
                ({"attempt_dir": str(attempt_dir)}, immutable),
                ({"attempt_artifacts": {"summary_json": str(symlink)}}, summary),
                ({"attempt_artifacts": {"summary_json": str(outside)}}, summary),
            ):
                with self.subTest(fields=fields):
                    summary.write_text(json.dumps({"thread_id": "test-thread", **fields}), encoding="utf-8")
                    prior = single_runner.prior_session("test-thread", inherit_dirs=False, out_dir=self.out)
                    self.assertEqual(prior.summary_path, str(expected))

    def test_resume_bloat_warning_is_advisory(self):
        for status, tokens, reasons in (
            ("ok", 1_000_000, ["prior uncached input tokens (1,000,000) >= 500,000"]),
            ("ok", 1_250_000, ["prior uncached input tokens (1,250,000) >= 500,000"]),
            ("stall_timeout", 0, ["prior session ended with status 'stall_timeout'"]),
            ("timeout", 0, ["prior session ended with status 'timeout'"]),
            ("timeout", 1_000_000, ["prior uncached input tokens (1,000,000) >= 500,000",
                                    "prior session ended with status 'timeout'"]),
            ("ok", 499_999, []),
            ("ok", 500_000, ["prior uncached input tokens (500,000) >= 500,000"]),
        ):
            with self.subTest(status=status, tokens=tokens):
                parent = self.temp / f"{status}-{tokens}"
                self.out = parent / "round2"
                prior = parent / "round1" / "summary.json"
                prior.parent.mkdir(parents=True)
                thread_id = f"test-thread-{status}-{tokens}"
                prior.write_text(json.dumps({
                    "thread_id": thread_id, "status": status, "tokens": {"input": tokens},
                }), encoding="utf-8")

                result = self._run_single("resume", "--id", thread_id, "--dir", self.corpus,
                                           "--prompt", "Continue.")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["exit_code"], 0)
                self.assertIs(summary["resume_bloat_warning"], bool(reasons))
                self.assertEqual(summary["prior_session"], {
                    "summary_json": str(prior), "status": status, "input_tokens": tokens,
                })
                if reasons:
                    self.assertEqual(summary["resume_bloat_reasons"], reasons)
                    joined = ", ".join(reasons)
                    self.assertIn(f"warning: resuming thread {thread_id} despite {joined};", result.stderr)
                    self.assertIn(f"tip: resume bloat warning ({joined})", result.stdout)
                else:
                    self.assertNotIn("resume_bloat_reasons", summary)
                    self.assertNotIn("warning: resuming", result.stderr)
                    self.assertNotIn("tip: resume bloat warning", result.stdout)

    def test_resume_with_partial_usage_warns_only_for_cumulative_input(self):
        for tokens, reasons in (
            (500_000, []),
            (1_500_000, ["prior cumulative input tokens (1,500,000) >= 1,500,000"]),
        ):
            with self.subTest(tokens=tokens):
                parent = self.temp / str(tokens)
                self.out = parent / "resume"
                prior = parent / "prior" / "summary.json"
                prior.parent.mkdir(parents=True)
                prior.write_text(json.dumps({
                    "thread_id": "partial-usage", "status": "ok", "usage_reported": True,
                    "tokens": {"input": tokens, "cached": 25, "uncached_input": None},
                }), encoding="utf-8")
                result = self._run_single("resume", "--id", "partial-usage", "--dir", self.corpus,
                                          "--prompt", "Continue.")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["prior_session"]["input_tokens"], tokens)
                self.assertIs(summary["resume_bloat_warning"], bool(reasons))
                self.assertEqual(summary.get("resume_bloat_reasons", []), reasons)
                self.assertNotIn("prior uncached input tokens", result.stderr)

    def test_run_codex_stdout_byte_threshold_and_modes(self):
        multibyte_key = "字段" * 720
        oversized_message = json.dumps({multibyte_key: "报告", "challenges": [{"severity": ["custom"]}]},
                                       ensure_ascii=False)
        schema = self.corpus / "preview-schema.json"
        schema.write_text(json.dumps({
            "type": "object", "required": [multibyte_key, "challenges"], "additionalProperties": False,
            "properties": {multibyte_key: {"type": "string"}, "challenges": {"type": "array"}},
        }), encoding="utf-8")
        self.assertLess(len(oversized_message), 4096)
        self.assertGreater(len(oversized_message.encode("utf-8")), 4096)
        for name, mode, message, flags, stdout_mode, truncated in (
            ("short", "consult", "Short raw response", (), "auto", False),
            ("at-limit", "consult", "a" * 4096, (), "auto", False),
            ("over-limit", "consult", "b" * 4097, (), "auto", True),
            ("custom-schema", "consult", oversized_message, ("--schema", schema), "auto", True),
            ("full", "consult", oversized_message, ("--schema", schema, "--stdout-mode", "full"), "full", False),
            ("compact", "consult", "Short raw response", ("--stdout-mode", "compact"), "compact", True),
            ("review-full", "review", "Short raw response", ("--stdout-mode", "full"), "full", False),
            ("implement-default", "implement", "Short raw response", (), "facts", True),
            *((mode, mode, "Short raw response", (), "compact", True)
              for mode in ("review", "critique", "research", "analyze")),
            ("resume", "resume", "Short raw response", ("--id", "stdout-test-thread"), "compact", True),
        ):
            with self.subTest(mode=name):
                self.out = self.temp / name
                self.env["TEST_CODEX_LAST_MESSAGE"] = message
                result = self._run_single(mode, "--dir", self.corpus, "--prompt", "Inspect.", *flags)
                summary_path = self.out / "summary.json"
                full_path = self.out / "last_message.md"
                summary = self._read_json(summary_path)
                self.assertEqual(summary["stdout_mode"], stdout_mode)
                self.assertIs(summary["stdout_truncated"], truncated)
                self.assertIs(summary["structured_valid"], True if "--schema" in flags else None)
                self.assertEqual(summary["last_message_bytes"], len(message.encode("utf-8")))
                self.assertEqual(full_path.read_text(encoding="utf-8"), message)
                header, separator, preview = result.stdout.partition("--- last_message ---\n")
                self.assertTrue(separator, header)
                if truncated:
                    self.assertLessEqual(len(preview.removesuffix("\n").encode("utf-8")), 2048)
                    self.assertIn(str(full_path), preview)
                    self.assertIn(str(summary_path), preview)
                    self.assertNotIn("\ufffd", preview)
                    if stdout_mode == "compact":
                        self.assertIn("[compact preview:", preview)
                    if name == "custom-schema":
                        self.assertIn('keys=["字段', preview)
                else:
                    self.assertEqual(preview, message + "\n")

    def test_analysis_previews_count_anomalies_by_severity(self):
        message = json.dumps({"anomalies_and_root_causes": [
            {"severity": level} for level in ("P3", "P0", "P2", "P0", "P1")
        ]}).encode()
        for mode in ("facts", "compact"):
            with self.subTest(mode=mode):
                preview, _ = compact_stdout.format_last_message_preview(message, mode=mode)
                self.assertIn("anomalies_and_root_causes=5 (P0=2, P1=1, P2=1, P3=1)", preview)

    def test_run_codex_stdout_facts_mode_quarantines_prose_and_commentary(self):
        commentary = "S1-A mid-flight commentary."
        final_prose = "W23 final free-text report."
        diagnostic = "Worker stopped unexpectedly."
        stderr_lines = [f"stderr-{index:02d}" for index in range(20)]
        raw = {
            "verdict": "needs_revision", "summary": final_prose,
            "findings": [{"severity": "P1", "issue": final_prose}, {"severity": "P3"}],
            "challenges": [{"severity": "P0"}],
            "verification": [{"exit_code": 0, "key_output": final_prose}, {"exit_code": 2}],
            "consistency_checks": [{"status": status} for status in ("match", "mismatch", "unverified")],
            "evidence": {"example": final_prose},
            "unverified_areas": [final_prose],
        }
        agent_message = {"type": "item.completed", "item": {"type": "agent_message", "text": commentary}}
        failed_command = {"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 2, "command": "python3 -B check.py",
            "aggregated_output": commentary,
        }}
        for name, message, structural in (
            ("object", json.dumps(raw), True),
            ("non-json", final_prose, False),
            ("scalar-fields", json.dumps({"summary": final_prose, "verdict": final_prose}), True),
        ):
            with self.subTest(case=name):
                self.out = self.temp / name
                self.env.update(
                    TEST_CODEX_EXIT="17", TEST_CODEX_LAST_MESSAGE=message, TEST_CODEX_STDERR="\n".join(stderr_lines),
                    TEST_CODEX_EVENTS=json.dumps([
                        agent_message,
                        *([failed_command, {"type": "error", "message": diagnostic}] if name == "object" else []),
                    ]),
                )
                result = self._consult_in_process("--stdout-mode", "facts", exit_code=17)
                summary = self._read_json(self.out / "summary.json")
                self.assertIs(summary["stdout_truncated"], True)
                self.assertEqual(summary["partial_progress"]["last_agent_messages"], [commentary])
                self.assertEqual((self.out / "last_message.md").read_text(encoding="utf-8"), message)
                self.assertNotIn(commentary, result.stdout)
                self.assertNotIn(final_prose, result.stdout)
                self.assertNotIn("--- stderr (tail) ---", result.stdout)
                self.assertNotIn(stderr_lines[-2], result.stdout)
                self.assertNotIn("--- event_errors ---", result.stdout)
                excerpt = f"error: {diagnostic}" if name == "object" else stderr_lines[-1]
                self.assertIn(f"error_excerpt: {excerpt}\n", result.stdout)
                self.assertIn(f"[facts preview: {len(message.encode('utf-8'))} bytes", result.stdout)
                self.assertIn(str(self.out / "last_message.md"), result.stdout)
                self.assertIn(str(self.out / "summary.json"), result.stdout)
                self.assertEqual("format: non-json" in result.stdout, not structural)
                if name == "object":
                    for expected in (
                        "verdict: needs_revision", "findings=2 (P1=1, P3=1)", "challenges=1 (P0=1)",
                        "verification=2 (passed=1, failed=1)", "evidence=1", "unverified_areas=1",
                        "consistency_checks=3 (match=1, mismatch=1, unverified=1)",
                        'failed_commands: [{"exit_code": 2, "command": "python3 -B check.py"}]',
                    ):
                        self.assertIn(expected, result.stdout)
                else:
                    self.assertNotIn("--- partial_progress ---", result.stdout)
                if name == "scalar-fields":
                    self.assertIn('keys=["summary", "verdict"]', result.stdout)

        self.out = self.temp / "full-failure"
        result = self._consult_in_process("--stdout-mode", "full", exit_code=17)
        self.assertNotIn("--- partial_progress ---", result.stdout)
        self.assertNotIn("last_agent_messages:", result.stdout)

        self.out = self.temp / "facts-success"
        self.env.update(TEST_CODEX_EXIT="0", TEST_CODEX_EVENTS=json.dumps([{"type": "error", "message": diagnostic}]))
        result = self._consult_in_process("--stdout-mode", "facts")
        for text in ("--- event_errors ---", "--- stderr (tail) ---", diagnostic, stderr_lines[-1]):
            self.assertNotIn(text, result.stdout)

    def test_bounded_failure_summary_uses_only_trusted_metadata(self):
        secret = "sk-secret-1234567890abcdef"
        prose = "Child-controlled diagnostic"
        self.env.update(
            TEST_CODEX_EXIT="17",
            TEST_CODEX_LAST_MESSAGE=json.dumps({"summary": "界" * 3000}),
            TEST_CODEX_STDERR=(f"{secret} {prose}\n" * 25),
            TEST_CODEX_EVENTS=json.dumps([
                "{malformed", {"type": "unknown", "message": prose},
                {"type": "error", "message": "previous error"},
                {"type": "error", "message": f"{prose} {secret}\n--password private-value " + "界" * 300},
            ]),
        )
        for mode in ("facts", "compact"):
            with self.subTest(mode=mode):
                self.out = self.temp / mode
                result = self._consult_in_process("--stdout-mode", mode, exit_code=17)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["failure_category"], "nonzero_exit")
                self.assertEqual(summary["malformed_event_lines"], 1)
                line = summary["failure_summary"]
                self.assertEqual(line, "Codex exited with code 17. Inspect stderr.log and events.jsonl.")
                failure_line = f"failure_summary: {line}\n"
                self.assertIn(failure_line, result.stdout)
                excerpt, = [line for line in result.stdout.splitlines(True) if line.startswith("error_excerpt:")]
                self.assertTrue(excerpt.startswith(f"error_excerpt: error: {prose} [REDACTED] --password [REDACTED] 界"))
                self.assertLessEqual(len(excerpt.encode()), 300)
                for hidden in (secret, "private-value", "previous error", "\ufffd"):
                    self.assertNotIn(hidden, result.stdout)
                for untrusted in (secret, prose):
                    self.assertNotIn(untrusted, line)
                    self.assertIn(untrusted, (self.out / "stderr.log").read_text())
                    self.assertIn(untrusted, (self.out / "events.jsonl").read_text())
                preview = result.stdout.split("--- last_message ---\n", 1)[1].removesuffix("\n")
                self.assertLessEqual(len((failure_line + excerpt + preview).encode("utf-8")), 2048)

    def test_failure_excerpt_prefers_last_stderr_error_over_cleanup_output(self):
        self.env.update(TEST_CODEX_EXIT="2", TEST_CODEX_STDERR=(
            "error: previous error\nRuntimeError: crash --token='private value'\ncleaning up"
        ))
        for mode in ("facts", "compact"):
            with self.subTest(mode=mode):
                result = self._consult_in_process("--stdout-mode", mode, exit_code=2)
                self.assertIn("error_excerpt: RuntimeError: crash --token=[REDACTED]\n", result.stdout)
                for hidden in ("previous error", "private value", "cleaning up"):
                    self.assertNotIn(hidden, result.stdout)

    def test_failure_excerpts_redact_prefixed_headers_and_credentials_in_both_streams(self):
        self.env["TEST_CODEX_EXIT"] = "2"
        for source in ("stderr", "events"):
            for mode in ("facts", "compact"):
                for diagnostic in ("error: Cookie: session=SYNTHVALUE", "ERROR request rejected X-Auth-Token: SYNTHVALUE",
                                   "error: tool --auth Basic SYNTHVALUE", "tool --auth Bearer SYNTHVALUE",
                                   'tool --password "SYNTHVALUE"', "tool --token='SYNTHVALUE'",
                                   "tool --api-key SYNTHVALUE", "API_KEY=SYNTHVALUE",
                                   "Authorization: Basic\n  SYNTHVALUE", "Authorization: Bearer\r\n  SYNTHVALUE",
                                   'curl -H "Authorization: Bearer SYNTHVALUE"'):
                    with self.subTest(source=source, mode=mode, diagnostic=diagnostic):
                        self.env["TEST_CODEX_STDERR"] = diagnostic if source == "stderr" else ""
                        self.env["TEST_CODEX_EVENTS"] = json.dumps(
                            [{"type": "error", "message": diagnostic}] if source == "events" else [])
                        result = self._consult_in_process("--stdout-mode", mode, exit_code=2)
                        self.assertIn("error_excerpt:", result.stdout)
                        self.assertIn("[REDACTED]", result.stdout)
                        self.assertNotIn("SYNTHVALUE", result.stdout + result.stderr)

    def test_failure_excerpt_redacts_raw_header_before_adding_event_label(self):
        self.env.update(TEST_CODEX_EXIT="2", TEST_CODEX_EVENTS=json.dumps([
            {"type": "error", "message": "Cookie: session=private-value"},
        ]))
        result = self._consult_in_process("--stdout-mode", "facts", exit_code=2)
        self.assertIn("error_excerpt: error: Cookie: [REDACTED]", result.stdout)
        self.assertNotIn("private-value", result.stdout)

    def test_non_git_executable_changes_affect_digest_and_patch(self):
        from codex_orch.non_git import diff_snapshots, snapshot

        for name, mode in (("make.sh", 0o644), ("remove.sh", 0o755), ("binary.dat", 0o644)):
            path = self.corpus / name
            path.write_bytes(b"\0binary" if name == "binary.dat" else b"echo fixture\n")
            path.chmod(mode)
        (self.corpus / "link").symlink_to("make.sh")
        before = snapshot(self.corpus, self.out)
        self.assertEqual(before["link"].mode, "120000")
        self.assertFalse(before["link"].executable)
        (self.corpus / "make.sh").chmod(0o755)
        after_chmod = snapshot(self.corpus, self.out)
        before_digest, _ = diff_snapshots(before, before)
        chmod_diff, chmod_patch = diff_snapshots(before, after_chmod)
        self.assertNotEqual(before_digest["snapshot_digest"], chmod_diff["snapshot_digest"])
        self.assertEqual(chmod_diff["modified"], ["make.sh"])
        self.assertEqual(chmod_patch, b"diff --git a/make.sh b/make.sh\nold mode 100644\nnew mode 100755\n")

        (self.corpus / "make.sh").chmod(0o644)
        (self.corpus / "remove.sh").unlink()
        new_file = self.corpus / "new.sh"
        new_file.write_text("echo fixture")
        new_file.chmod(0o755)
        (self.corpus / "binary.dat").chmod(0o755)
        diff, patch_bytes = diff_snapshots(after_chmod, snapshot(self.corpus, self.out))
        patch = patch_bytes.decode("utf-8")
        self.assertEqual(diff["mode_changed"], ["binary.dat", "make.sh"])
        self.assertEqual(diff["text_diff_omitted"], ["binary.dat"])
        self.assertIn("diff --git a/make.sh b/make.sh\nold mode 100755\nnew mode 100644\n", patch)
        self.assertIn("diff --git a/new.sh b/new.sh\nnew file mode 100755\n", patch)
        self.assertIn("diff --git a/remove.sh b/remove.sh\ndeleted file mode 100755\n", patch)
        self.assertNotIn("binary.dat", patch)

    def test_run_codex_stdout_facts_mode_classifies_non_object_json(self):
        for name, message, expected in (
            ("empty-array", "[]", "format: json-array, items=0"),
            ("nonempty-array", '["secret prose"]', "format: json-array, items=1"),
            ("null", "null", "format: json-null"),
            ("boolean", "true", "format: json-boolean"),
            ("integer", "42", "format: json-number"),
            ("float", "1.5", "format: json-number"),
            ("string", '"secret prose"', "format: json-string"),
            ("invalid", "{broken", "format: non-json"),
        ):
            with self.subTest(case=name):
                preview, truncated = compact_stdout.format_last_message_preview(message.encode(), mode="facts")
                self.assertTrue(truncated)
                self.assertEqual(preview.splitlines()[0], expected)
                self.assertNotIn("secret prose", preview)
                self.assertNotIn("{broken", preview)

    def test_single_preflight_errors_create_no_artifacts(self):
        consult = ("consult", "--dir", self.corpus, "--prompt", "Inspect.")
        profiles_file = self.temp / "invalid-profile.json"
        profiles_file.write_text("{broken")
        cases = [
            ((*consult, "--unknown-option"), "unknown option"),
            ((*consult, "--schema", "."), "schema file is missing or unreadable: ."),
            ((*consult, "--verbosity", "verbose"), "invalid --verbosity"),
            ((*consult, "--profiles-file", profiles_file), "invalid profiles file"),
            (("consult", "--mode=implement"), "conflicting modes"),
            (("--mode", "bad"), "unknown mode 'bad'"),
            (("research", "--dir", self.corpus, "--prompt", "Inspect.", "--add-dir", self.temp),
             "--add-dir requires implement or resume with --sandbox workspace-write"),
            (("review", "--dir", self.corpus, "--base", "main"), "require a Git repository"),
            (("implement", "--dir", self.corpus, "--prompt", "Implement.", "--verify-preset", "unit"),
             "requires an explicit --contract"),
        ]
        for target, flags in (
            (ROOT, ()), (SCRIPTS / "codex_orch", ()), (self.corpus, ("--add-dir", ROOT)),
            (ROOT, ("--worktree", "--add-dir", SCRIPTS / "codex_orch")),
        ):
            cases.append((("implement", "--dir", target, "--prompt", "Inspect.", *flags),
                          "overlaps the running orchestrator scripts"))
        for flag in (("--uncommitted",), ("--base", "main"), ("--commit", "HEAD"), ("--tree",)):
            cases.append(((*consult, *flag), "require review"))
            if flag != ("--tree",):
                for order in ((*flag, "--tree"), ("--tree", *flag)):
                    cases.append((("review", "--dir", self.corpus, *order), "mutually exclusive"))
        for args, error in cases:
            with self.subTest(args=args):
                self._run_single(*args, exit_code=2, error=error)
        schema = self.corpus / "unsupported.json"
        for keyword, value in (("oneOf", [{"type": "object"}]), ("minItems", 1), ("$ref", "#")):
            with self.subTest(keyword=keyword):
                schema.write_text(json.dumps({"type": "object", keyword: value}), encoding="utf-8")
                self._run_single(*consult, "--schema", schema, exit_code=2,
                                 error=f"unsupported JSON Schema keyword {keyword!r}")

    def test_parallel_preflight_errors_create_no_artifacts(self):
        unsupported = self.corpus / "unsupported.json"
        unsupported.write_text('{"oneOf": [{"type": "object"}]}')
        invalid_profile = self.temp / "invalid-profile.json"
        invalid_profile.write_text("{broken")
        schema = self._custom_schema()
        conflict = "task 'conflict': --structured and --schema are mutually exclusive"
        bad_keyword = "unsupported JSON Schema keyword 'oneOf'"
        for entries, flags, error in (
            ([{"name": "task"}], ("--schema", unsupported), bad_keyword),
            ([{"name": "task", "schema": unsupported.name}], (), bad_keyword),
            ([{"name": "task"}], ("--profiles-file", invalid_profile), "invalid profiles file"),
            ([{"name": "conflict", "schema": schema.name}], ("--structured",), conflict),
            ([{"name": "conflict", "schema": schema.name, "structured": True}], (), conflict),
            ([{"name": name, "mode": "implement"} for name in ("one", "two")],
             ("--max-parallel", "2"), "--allow-shared-non-git"),
        ):
            with self.subTest(entries=entries, flags=flags):
                self._run_parallel_preflight("--dir", self.corpus, "--manifest", self._manifest(entries),
                                             *flags, error=error)

    def test_mode_aliases(self):
        for index, mode in enumerate((("--mode", "implement"), ("--mode=implement",),
                                      ("implement", "--mode=implement"))):
            with self.subTest(mode=mode):
                self.out = self.temp / f"mode-{index}"
                self._run_single(*mode, "--dir", self.corpus, "--prompt", "Implement.")
                self.assertEqual(self._read_json(self.out / "summary.json")["mode"], "implement")
