"""Exercise the real single-run launcher and its artifact boundary."""

import json
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __package__:
    from ._support import ROOT, PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli
else:
    from _support import ROOT, PROFILES, REFERENCES, SCRIPTS, CodexTestCase, CodexGitTestCase, run_cli

from codex_orch import analytics, live_state, single_runner


class TransportTests(CodexTestCase):
    def setUp(self):
        super().setUp()
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                    "NO_PROXY", "no_proxy", "CODEX_ORCH_TRANSPORT", "CODEX_HOME"):
            self.env.pop(key, None)

    def assert_transport(self, provider):
        argv = self._read_json(self.out / "codex-argv.json")
        configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        provider_configs = [config for config in configs if config.startswith(
            ('model_provider="openai_http"', "model_providers.openai_http.")
        )]
        self.assertEqual(provider_configs, [
            'model_provider="openai_http"',
            'model_providers.openai_http.name="OpenAI HTTPS"',
            'model_providers.openai_http.wire_api="responses"',
            "model_providers.openai_http.requires_openai_auth=true",
            "model_providers.openai_http.supports_websockets=false",
        ] if provider else [])
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["model_provider"], provider)
        historical = self._read_json(Path(summary["attempt_dir"]) / "summary.json")
        self.assertEqual(historical["model_provider"], provider)
        return configs

    def test_auto_transport_uses_effective_loopback_proxy(self):
        for environment, enabled in (
            ({"HTTPS_PROXY": "http://127.0.0.1:50947"}, True),
            ({"HTTPS_PROXY": "http://localhost:8080"}, True),
            ({"HTTPS_PROXY": "http://[::1]:50947"}, True),
            ({"https_proxy": "127.0.0.1:50947"}, True),
            ({"HTTP_PROXY": "[::1]:50947"}, True),
            ({"http_proxy": "localhost:8080", "CODEX_ORCH_TRANSPORT": "  "}, True),
            ({"ALL_PROXY": "http://localhost:8080", "NO_PROXY": "chatgpt.com"}, True),
            ({"all_proxy": "http://localhost:8080", "no_proxy": ".openai.com"}, True),
            ({}, False),
            ({"HTTPS_PROXY": "http://proxy.corp.example:8080", "HTTP_PROXY": "localhost:8080"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "NO_PROXY": "*"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "NO_PROXY": "chatgpt.com,api.openai.com"}, False),
            ({"HTTPS_PROXY": "http://127.0.0.1:50947", "no_proxy": ".CHATGPT.com,.openai.com"}, False),
        ):
            with self.subTest(environment=environment), mock.patch.dict(self.env, environment):
                user_config = 'mcp_servers.example.command="fixture"'
                self._consult_in_process("-c", user_config)
                configs = self.assert_transport("openai_http" if enabled else None)
                self.assertEqual(configs[-1], user_config)

    def test_transport_policy_forces_https_or_leaves_default(self):
        with mock.patch.dict(self.env, {"CODEX_ORCH_TRANSPORT": "  HtTpS  "}):
            self._consult_in_process()
        self.assert_transport("openai_http")

        for policy in ("default", "websocket", "websockets", "off"):
            with self.subTest(policy=policy), mock.patch.dict(self.env, {
                "CODEX_ORCH_TRANSPORT": policy, "HTTPS_PROXY": "http://127.0.0.1:50947",
            }):
                self._consult_in_process()
                self.assert_transport(None)

    def test_explicit_cli_and_user_config_providers_take_precedence(self):
        self.env.update(CODEX_ORCH_TRANSPORT="https", CODEX_HOME=str(self.temp / "codex-home"))
        config = Path(self.env["CODEX_HOME"]) / "config.toml"
        config.parent.mkdir()
        config.write_text('model_provider = "custom"\n', encoding="utf-8")
        for args in (
            ("-c", 'model_provider="custom"'), ("-c", ' "model_provider" = "custom" '),
            ("--profile", "example"), ("--use-user-config",), ("--with-mcp",),
        ):
            with self.subTest(args=args):
                self._consult_in_process(*args)
                self.assert_transport(None)
        self._consult_in_process()
        self.assert_transport("openai_http")

        for config_content in (
            'notes = """\nmodel_provider = "in a string"\n"""\n[profiles.example]\nmodel_provider = "nested"\n',
            '# model_provider = "commented"\n[model_providers.custom]\nname = "Custom"\n',
        ):
            config.write_text(config_content, encoding="utf-8")
            with self.subTest(config=config_content):
                self._consult_in_process("--use-user-config", "-c", 'profiles.example.model_provider="custom"')
                self.assert_transport("openai_http")

    def test_user_config_detection_without_tomllib(self):
        self.env["CODEX_ORCH_TRANSPORT"] = "https"
        config = Path(self.env["HOME"]) / ".codex" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        prefix = 'array = [\n    [1, 2]\n]\nnotes = """\n[not_a_table]\nmodel_provider = "inside a string"\n"""\n'
        with mock.patch.object(single_runner, "tomllib", None):
            for suffix, provider in (
                ('[profiles.example]\nmodel_provider = "nested"\n', "openai_http"),
                ('"model_provider" = "custom"\n', None),
            ):
                with self.subTest(suffix=suffix):
                    config.write_text(prefix + suffix, encoding="utf-8")
                    self._consult_in_process("--use-user-config")
                    self.assert_transport(provider)

    def test_resume_preserves_provider_from_prior_summary(self):
        self.out.mkdir()
        for fields, resume_selector, policy, overrides, expected in (
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {"CODEX_ORCH_TRANSPORT": "off"}, (),
             "openai_http"),
            ({"model_provider": "openai_http"}, ("--last",), {}, (), "openai_http"),
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {}, ("--profile", "example"), None),
            ({"model_provider": "openai_http"}, ("--id", "test-thread"), {},
             ("-c", 'model_provider="custom"'), None),
            ({}, ("--id", "test-thread"), {"HTTPS_PROXY": "http://127.0.0.1:50947"}, (), None),
            ({"model_provider": "openai"}, ("--id", "test-thread"),
             {"HTTPS_PROXY": "http://127.0.0.1:50947"}, (), None),
        ):
            with self.subTest(fields=fields, selector=resume_selector, policy=policy, overrides=overrides):
                (self.out / "summary.json").write_text(json.dumps({
                    "thread_id": "test-thread", "dir": str(self.corpus), "status": "ok", **fields,
                }), encoding="utf-8")
                with mock.patch.dict(self.env, policy):
                    self._run_single("resume", *resume_selector, "--dir", self.corpus, "--prompt", "Continue.",
                                     *overrides)
                self.assert_transport(expected)

    def test_resume_looks_up_external_id_in_rollout_metadata(self):
        self.env.update(CODEX_ORCH_TRANSPORT="https", CODEX_HOME=str(self.temp / "codex-home"))
        sessions = Path(self.env["CODEX_HOME"]) / "sessions" / "2026" / "12" / "04"
        sessions.mkdir(parents=True)
        for thread_id, provider in (
            ("external-https", "openai_http"), ("external-default", "openai"),
            ("external-corrupt", None), ("external-missing", None),
        ):
            with self.subTest(thread_id=thread_id):
                if thread_id != "external-missing":
                    rollout = sessions / f"rollout-2026-12-04T12-00-00-{thread_id}.jsonl"
                    first_line = json.dumps({"type": "session_meta", "payload": {"model_provider": provider}})
                    rollout.write_bytes((first_line if provider else "invalid JSON").encode("utf-8") + b"\n\xff\n")
                self._run_single("resume", "--id", thread_id, "--dir", self.corpus, "--prompt", "Continue.")
                self.assert_transport("openai_http" if provider == "openai_http" else None)

    def test_resume_uses_rollout_when_prior_provider_is_missing_or_empty(self):
        self.out.mkdir()
        with mock.patch.object(single_runner, "_rollout_model_provider", return_value="openai_http") as lookup:
            for selector, fields in ((("--id", "test-thread"), {}), (("--last",), {"model_provider": ""})):
                with self.subTest(selector=selector):
                    lookup.reset_mock()
                    (self.out / "summary.json").write_text(json.dumps({
                        "thread_id": "test-thread", "dir": str(self.corpus), "status": "ok", **fields,
                    }), encoding="utf-8")
                    self._run_single("resume", *selector, "--dir", self.corpus, "--prompt", "Continue.")
                    lookup.assert_called_once_with("test-thread")
                    self.assert_transport("openai_http")

    def test_resume_last_with_no_prior_summary_keeps_default(self):
        self.env["CODEX_ORCH_TRANSPORT"] = "https"
        self._run_single("resume", "--last", "--dir", self.corpus, "--prompt", "Continue.")
        self.assert_transport(None)


class SingleRunnerTests(CodexTestCase):
    def test_directory_aliases_match_dir(self):
        directory = str(self.corpus)
        expected = single_runner.parse_args(["consult", "--dir", directory])
        self.assertEqual(expected.dir, directory)
        for alias in ("--cwd", "--cd"):
            with self.subTest(alias=alias):
                self.assertEqual(single_runner.parse_args(["consult", alias, directory]), expected)

    def test_durable_terminal_receipts_survive_temporary_run_cleanup(self):
        temporary_runs = self.temp / "temporary-runs"
        self.out = temporary_runs / "output"
        self._stub_action("""
            attempt = artifacts / "attempts" / "attempt-001"
            (attempt / "verification.json").write_text('{"passed":true}')
        """)
        self._consult_in_process()
        attempt = self.out / "attempts/attempt-001"
        plugin_data = Path(self.env["CODEX_ORCH_PLUGIN_DATA"])
        durable = plugin_data / "runs/output/attempts/attempt-001"
        registry = plugin_data / "live_runs/v1"
        names = ("summary.json", "verification.json", "live.json", "events.jsonl", "stderr.log")
        artifacts = {name: (attempt / name).read_bytes() for name in names}
        for name, original in artifacts.items():
            self.assertEqual((durable / name).read_bytes(), original)
            self.assertFalse((durable / name).is_symlink())
        self.assertEqual({path.name for path in durable.iterdir()}, set(names))

        def report():
            result = run_cli(analytics.main, ["--format", "json"])
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(analytics, "RUNS_DIR", temporary_runs):
            before = report()
            self.assertEqual(before["total_attempts"], 1)
            shutil.rmtree(temporary_runs)
            self.assertEqual(report(), before)
            public, = live_state.list_runs(registry, scope="all")["runs"]
            self.assert_fields(public, run_id=json.loads(artifacts["live.json"])["run_id"], phase="done",
                               result={"status": "ok", "exit_code": 0}, has_events=True)
            index, _ = live_state.resolve_run_for_read(registry, public["run_id"], scope="all")
            self.assertEqual(Path(index["durable_dir"]), durable)
            for name in ("live.json", "events.jsonl", "summary.json"):
                with os.fdopen(live_state.open_attempt_file(index, name), "rb") as stream:
                    self.assertEqual(stream.read(), artifacts[name])
            self._consult_in_process()
            self.assertEqual(report()["total_attempts"], 2)

    def test_durable_retention_removes_oldest_completed_runs_without_following_symlinks(self):
        runs = Path(self.env["CODEX_ORCH_PLUGIN_DATA"]) / "runs"
        outside = self.temp / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("untouched")

        def receipt(name, age):
            run = runs / name
            attempt = run / "attempts/attempt-001"
            attempt.mkdir(parents=True, mode=0o700)
            (attempt / "summary.json").write_text("{}")
            (run / "symlink").symlink_to(outside, target_is_directory=True)
            stamp = time.time() - age
            os.utime(run, (stamp, stamp))
            return run

        expired = receipt("expired", 15 * 86400)
        oldest = receipt("oldest", 3000)
        newer = receipt("newer", 2000)
        incomplete = runs / "incomplete"
        incomplete.mkdir()
        (runs / "external").symlink_to(outside, target_is_directory=True)
        self._consult_in_process()
        self.assertFalse(expired.exists())
        self.assertTrue(oldest.exists())
        with single_runner._receipt_directory(runs) as fd:
            total, _ = single_runner._durable_usage(fd)
            with mock.patch.object(single_runner, "DURABLE_RUNS_MAX_BYTES", total - 1):
                single_runner._prune_durable_runs(fd)
        self.assertFalse(oldest.exists())
        self.assertTrue(newer.is_dir())
        self.assertTrue(incomplete.is_dir())
        self.assertTrue((runs / "external").is_symlink())
        self.assertEqual(sentinel.read_text(), "untouched")

    def test_durable_receipts_skip_unusable_metadata_and_fail_open(self):
        plugin_data = Path(self.env["CODEX_ORCH_PLUGIN_DATA"])
        outside = self.temp / "outside"
        outside.mkdir()
        plugin_data.symlink_to(outside, target_is_directory=True)
        self._consult_in_process()
        self.assertTrue((self.out / "summary.json").is_file())
        self.assertEqual(list(outside.iterdir()), [])
        plugin_data.unlink()

        attempt = single_runner.Attempt(1, self.out / "attempts/attempt-001")
        run = SimpleNamespace(out=self.out)
        with mock.patch.dict(os.environ, self.env, clear=True):
            summary = attempt.file("summary.json")
            original = summary.read_bytes()
            with summary.open("wb") as stream:
                stream.truncate(single_runner.MAX_DURABLE_SUMMARY_BYTES + 1)
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertFalse(plugin_data.exists())
            summary.write_bytes(original)

            candidate = outside / "verification.json"
            candidate.write_text("{}")
            verification = attempt.file("verification.json")
            verification.symlink_to(candidate)
            durable = plugin_data / "runs/output/attempts/attempt-001"
            durable.mkdir(parents=True)
            (durable / "verification.json").write_text("interrupted publication")
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertEqual((durable / "summary.json").read_bytes(), original)
            self.assertFalse((durable / "verification.json").exists())
            (durable / "summary.json").unlink()
            verification.unlink()
            with verification.open("wb") as stream:
                stream.truncate(single_runner.MAX_DURABLE_VERIFICATION_BYTES + 1)
            single_runner._mirror_terminal_receipt(run, attempt)
            self.assertEqual((durable / "summary.json").read_bytes(), original)
            self.assertFalse((durable / "verification.json").exists())

    def test_wrapper_provenance_uses_only_arguments_and_supplied_allowlists(self):
        run = SimpleNamespace(model="routed", effort="medium",
                              options=SimpleNamespace(config=["model=custom-model", "model_reasoning_effort=high"],
                                                      profile="example"))
        with mock.patch("pathlib.Path.home", side_effect=AssertionError("Unexpected home lookup")), \
                mock.patch("builtins.open", side_effect=AssertionError("Unexpected file read")), \
                mock.patch("io.open", side_effect=AssertionError("Unexpected file read")), \
                mock.patch("os.open", side_effect=AssertionError("Unexpected file read")):
            actual = live_state.extract_wrapper_provenance(
                run, {"models": {"custom-model": {}}, "valid_efforts": ["medium"]},
            )
        self.assertEqual(actual, {
            "scope": "wrapper_arguments", "model": {"source": "user_config_override", "value": "custom-model"},
            "reasoning_effort": {"source": "user_config_override", "value": None},
        })

    def test_wrapper_provenance_applies_allowlists_after_toml_decoding(self):
        run = SimpleNamespace(model="inherit", effort="inherit",
                              options=SimpleNamespace(profile=None, config=[]))
        profiles = {"models": {"gpt-6.2-sol": {}}, "valid_efforts": ["high"]}
        for scalar, expected in (
            (r'"h\u0069gh"', "high"), (r'"h\U00000069gh"', "high"),
            ('"high" # per-run choice', "high"), ("'high' # literal", "high"),
            (r"'h\u0069gh'", None), ("high # bare comment", "high"),
            ('"""\nhi\\\n  gh""" # multiline', "high"), ('"high" extra', None),
            (r'"bad\q"', None), (r'"\uD800"', None), (r'"high\t"', None),
            ('"custom-effort"', None),
        ):
            with self.subTest(scalar=scalar):
                run.options.config = ['model="gpt-6.2-sol" # comment', f"model_reasoning_effort={scalar}"]
                actual = live_state.extract_wrapper_provenance(run, profiles)
                self.assertEqual(actual["model"], {"source": "user_config_override", "value": "gpt-6.2-sol"})
                self.assertEqual(actual["reasoning_effort"], {"source": "user_config_override", "value": expected})

    def test_parse_config_scalar_decodes_toml_strings_and_rejects_extra_tokens(self):
        for scalar, expected in (
            (r'"\"\\\b\t\n\f\r\u0069\U0001F642#inside" # outside', '"\\\b\t\n\f\ri🙂#inside'),
            (r"'line\n#inside' # outside", r"line\n#inside"),
            ('"""\r\nfirst \\ \t\r\n \r\n second\t""" # outside', "first second\t"),
            ('"""a"""""', 'a""'),
            ("'''\nline\\n\nkeep # this\n''' # outside", "line\\n\nkeep # this\n"),
            ("  gpt-6.2-sol \t# outside", "gpt-6.2-sol"), ("provider/model:alias", "provider/model:alias"),
            ('"raw\tallowed"', "raw\tallowed"),
            ('"raw\nnewline"', None), ("'raw\x7fcontrol'", None), ('"""raw\x00control"""', None),
            (r'"\U00110000"', None), (r'"\uDFFF"', None), (r'"\u00x9"', None),
            (r'"\u006"', None), (r'"bad\/"', None), ('"""unterminated', None),
            ("'high' extra", None), ('"high" # comment\nextra', None), ("high extra", None),
            ("[high]", None), ("{val=high}", None), ("high,low", None), (r"bad\bare", None),
        ):
            with self.subTest(scalar=scalar):
                self.assertEqual(live_state._parse_config_scalar(scalar), expected)

    def test_reasoning_summary_defaults_are_adjacent_to_effort_for_known_models(self):
        for args, expected_model in (((), "gpt-6.3-astra"), (("--model", "gpt-6.2-sol"), "gpt-6.2-sol"),
                                     (("--model", "gpt-6.2-astra"), "gpt-6.2-astra")):
            with self.subTest(model=expected_model):
                self._consult_in_process(*args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-m") + 1], expected_model)
                configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                effort = next(i for i, value in enumerate(configs) if value.startswith("model_reasoning_effort="))
                self.assertEqual(configs[effort + 1], 'model_reasoning_summary="detailed"')
                self.assertEqual(configs.count('model_reasoning_summary="detailed"'), 1)

    def test_reasoning_summary_respects_config_ownership_and_model_overrides(self):
        for args in (
            ("--model", "inherit"), ("--model", "custom-model"),
            ("--use-user-config",), ("--profile", "example"), ("--with-mcp",),
            ("-c", 'model_provider="custom"'), ("-c", 'model="other"'),
            ("-c", ' "model_provider" = "custom" # provider'),
            ("-c", "'model' = 'other' # model"),
        ):
            with self.subTest(args=args):
                self._consult_in_process(*args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertNotIn('model_reasoning_summary="detailed"', argv)
                if args[0] == "-c":
                    self.assertIn(args[1], argv)

        for override in (
            'model_reasoning_summary="none"', " 'model_reasoning_summary' = 'concise' # literal key",
            ' "model_reasoning_summary" = "auto" # quoted key', 'model_reasoning_summary="detailed"',
            r'"model_reasoning_\u0073ummary" = "none"',
        ):
            with self.subTest(override=override):
                self._consult_in_process("-c", override)
                argv = self._read_json(self.out / "codex-argv.json")
                configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
                self.assertEqual(configs[-1], override)
                self.assertEqual(configs[:-1].count('model_reasoning_summary="detailed"'), 0)

        for decoy in ('profiles.example.model_reasoning_summary="none"',
                      'notes="model_provider=custom" # model_reasoning_summary=none'):
            with self.subTest(decoy=decoy):
                self._consult_in_process("-c", decoy)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)

    def test_reasoning_summary_custom_profile_can_disable_or_change_the_default(self):
        path = self.temp / "profiles.json"
        config = self._read_json(PROFILES)
        capability = config["models"]["gpt-6.3-astra"]
        for value in (None, "none", "auto", "concise"):
            with self.subTest(value=value):
                if value is None:
                    capability.pop("default_reasoning_summary")
                else:
                    capability["default_reasoning_summary"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                self._consult_in_process("--profiles-file", path)
                argv = self._read_json(self.out / "codex-argv.json")
                summaries = [entry for entry in argv if entry.startswith("model_reasoning_summary=")]
                self.assertEqual(summaries, [f'model_reasoning_summary="{value}"'] if value in ("auto", "concise") else [])

    def test_reasoning_summary_resume_requires_a_prior_or_explicit_model(self):
        for index, (prior_fields, args, expected) in enumerate((
            ({"model": "gpt-6.3-astra"}, (), True),
            (None, ("--model", "gpt-6.3-astra"), True),
            (None, (), False),
            ({}, (), False),
            ({"model": "custom-model"}, (), False),
            ({"model": "gpt-6.3-astra"}, ("--fast",), False),
        )):
            with self.subTest(prior=prior_fields, args=args):
                thread_id = f"resume-thread-{index}"
                self.out = self.temp / thread_id
                if prior_fields is not None:
                    self.out.mkdir()
                    (self.out / "summary.json").write_text(json.dumps({
                        "thread_id": thread_id, "status": "ok", **prior_fields,
                    }), encoding="utf-8")
                self._run_single("resume", "--id", thread_id, "--dir", self.corpus, "--prompt", "Continue.", *args)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), int(expected))

    def test_run_codex_read_only_structured_modes(self):
        image = self._image()
        for mode, schema_name in (
            ("research", "research"),
            ("critique", "critique"),
            ("analyze", "analysis"),
        ):
            with self.subTest(mode=mode):
                self.out = self.temp / mode
                schema = (REFERENCES / f"{schema_name}-output-schema.json").resolve()
                search = mode == "research"
                extra_args = ["--web-search", "--image", image] if search else []
                self._run_single(
                    mode, "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                    "--structured", *extra_args,
                )
                self._assert_exec_argv(
                    self.out, schema=schema, search=search, image=image.resolve() if search else None
                )
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, status="ok", mode=mode, thread_id="test-thread")
                self.assertEqual(summary["schema_file"], str(schema))
                self.assertEqual(summary["max_cmds"], 0)
                prompt = (self.out / "effective_prompt.md").read_text()
                self.assertNotIn("## Execution Budget", prompt)
                self.assertIn("network_access=false", prompt)
                if search:
                    self.assertIn("Native web_search is enabled", prompt)
                    self.assertIn("Cite exact URLs", prompt)
                    self.assertIn("Do not bind localhost ports", prompt)
                    self.assertIn("GUI browsers", prompt)
                    self.assertNotIn("host verification", prompt)
                    self.assertNotIn("offline sandbox", prompt)
                else:
                    self.assertIn("offline sandbox", prompt)
                self.assertIs(summary["structured_valid"], True)
                self.assertIs(summary["web_search"], search)
                self.assertEqual(summary["images"], [str(image.resolve())] if search else [])

    def test_uncached_input_in_worker_facts_and_resume(self):
        for cached, uncached in ((1_000_000, 250_000), (2_000_000, None)):
            with self.subTest(cached=cached):
                self.out = self.temp / str(cached)
                self.env["TEST_CODEX_INPUT_TOKENS"] = "1250000"
                self.env["TEST_CODEX_CACHED_INPUT_TOKENS"] = str(cached)
                result = self._consult_in_process("--stdout-mode", "facts")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["tokens"]["uncached_input"], uncached)
                display = uncached if uncached is not None else "unknown"
                self.assertIn(f"tokens: in=1250000 cached={cached} uncached={display} out=1 reason=0",
                              result.stdout)
                self._run_single("resume", "--id", "test-thread", "--dir", self.corpus,
                                  "--prompt", "Continue the inspection.")
                resumed = self._read_json(self.out / "summary.json")
                self.assertFalse(resumed["resume_bloat_warning"])
                self.assertEqual(resumed["prior_session"]["input_tokens"], 1_250_000)

    def test_usage_receipt_distinguishes_missing_and_genuine_zero(self):
        self._stub_action('''\
            import json
            import os
            import sys

            print(json.dumps({"type": "thread.started", "thread_id": f"usage-{artifacts.name}"}))
            print(json.dumps({"type": "turn.started"}))
            for event in json.loads(os.environ["TEST_CODEX_EVENTS"]):
                print(json.dumps(event))
            sys.exit(int(os.environ["TEST_CODEX_EXIT"]))
        ''')
        runs = self.temp / "usage-runs"
        unknown = dict.fromkeys(("input", "cached", "cache_write", "uncached_input", "output", "reasoning"))
        completed = {"type": "turn.completed", "usage": {
            "input_tokens": 0, "cached_input_tokens": 0, "cache_write_input_tokens": 3,
        }}
        for name, events, exit_code, expected, stdout_tokens, malformed in (
            ("failed", [{"type": "turn.failed", "error": {"message": "fixture error"}}], 1, unknown,
             "in=unknown cached=unknown uncached=unknown out=unknown reason=unknown", 0),
            ("empty", [{"type": "turn.completed", "usage": {}},
                       {"type": "turn.completed", "usage": {"input_tokens": False}}], 0, unknown,
             "in=unknown cached=unknown uncached=unknown out=unknown reason=unknown", 1),
            ("zero", [completed, {"type": "turn.completed", "usage": {}}], 0,
             {**unknown, "input": 0, "cached": 0, "uncached_input": 0, "cache_write": 3},
             "in=0 cached=0 uncached=0 out=unknown reason=unknown cache_write=3", 0),
        ):
            with self.subTest(case=name):
                self.out = runs / name
                self.env.update(TEST_CODEX_EVENTS=json.dumps(events), TEST_CODEX_EXIT=str(exit_code))
                result = self._consult_in_process("--stdout-mode", "facts", exit_code=exit_code)
                self.assertIn(f"tokens: {stdout_tokens}\n", result.stdout)
                summary = self._read_json(self.out / "summary.json")
                _, telemetry, _, _ = single_runner.event_telemetry(Path(summary["events"]))
                for record in (telemetry, summary):
                    self.assert_fields(record, usage_reported=name == "zero", tokens=expected,
                                       malformed_event_lines=malformed)
        report = analytics._report(runs)
        self.assertEqual(report["total_attempts"], 3)
        self.assert_fields(report["overall"], uncached_input_samples=1, avg_uncached_input_tokens=0)
        self.out = runs / "failed"
        self.env.update(TEST_CODEX_EVENTS="[]", TEST_CODEX_EXIT="0")
        self._run_single("resume", "--id", "usage-failed", "--dir", self.corpus, "--prompt", "Continue.")
        resumed = self._read_json(self.out / "summary.json")
        self.assertIsNone(resumed["prior_session"]["input_tokens"])
        self.assertIs(resumed["resume_bloat_warning"], False)

    def test_event_telemetry_accumulates_partial_usage_across_completed_turns(self):
        events = self.temp / "events.jsonl"
        events.write_text("\n".join(json.dumps({"type": "turn.completed", "usage": usage}) for usage in (
            {"input_tokens": 100, "cached_input_tokens": 25, "output_tokens": 5, "cache_write_input_tokens": 0},
            {"input_tokens": 40, "output_tokens": 3, "cached_input_tokens": None},
        )) + "\n", encoding="utf-8")
        _, telemetry, _, _ = single_runner.event_telemetry(events)
        self.assert_fields(telemetry, usage_reported=True, malformed_event_lines=0, tokens={
            "input": 140, "cached": 25, "cache_write": 0, "uncached_input": None, "output": 8, "reasoning": None,
        })

    def test_uncached_input_needs_valid_cache_counts_on_each_input_turn(self):
        events = self.temp / "events.jsonl"
        for usage, expected in (
            ({"input_tokens": 40}, None), ({"input_tokens": 0}, None),
            ({"input_tokens": 40, "cached_input_tokens": 41}, None),
            ({"input_tokens": 40, "cached_input_tokens": -1}, None),
            ({"input_tokens": 40, "cached_input_tokens": 10}, 105),
            ({"output_tokens": 5}, 75), ({"cached_input_tokens": 8}, 75),
        ):
            with self.subTest(usage=usage):
                events.write_text("".join(json.dumps({"type": "turn.completed", "usage": row}) + "\n"
                                          for row in (usage, {"input_tokens": 100, "cached_input_tokens": 25})))
                _, telemetry, _, _ = single_runner.event_telemetry(events)
                self.assertEqual(telemetry["tokens"]["uncached_input"], expected)

    def test_output_fallback_counts_bytes_and_redacts_failure_tail(self):
        events = self.temp / "events.jsonl"
        output = ("界" * 1024 + " error: Cookie: session=" + "hidden" * 100
                  + "\nAPI_KEY=hidden\n --password hidden")
        events.write_text(json.dumps({"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 1, "aggregated_output": "", "output": output,
        }}))
        _, telemetry, progress, _ = single_runner.event_telemetry(events)
        self.assertEqual(telemetry["cmd_output_kb"], round(len(output.encode()) / 1024, 2))
        tail = progress["failed_commands"][0]["output_tail"]
        self.assertTrue(tail.endswith(" --password [REDACTED]"))
        self.assertNotIn("hidden", tail)

    def test_terminal_turn_failure_overrides_zero_exit_until_a_completed_turn(self):
        self._stub_action('''\
            import json
            import os
            for event in json.loads(os.environ["TEST_CODEX_EVENTS"]):
                print(json.dumps(event))
            raise SystemExit(0)
        ''')
        failed = {"type": "turn.failed", "error": {"message": "worker failed"}}
        completed = {"type": "turn.completed"}
        for events, expected in (([completed, failed], 1), ([failed, completed], 0), ([{"type": "turn.failed"}], 1)):
            with self.subTest(events=events):
                self.env["TEST_CODEX_EVENTS"] = json.dumps(events)
                result = self._consult_in_process("--stdout-mode", "facts", exit_code=expected)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, status="error" if expected else "ok", exit_code=expected,
                                   codex_exit_code=0, terminal_turn_failed=bool(expected))
                self.assertEqual("failure_summary:" in result.stdout, bool(expected))
                if events[-1] == failed:
                    self.assertIn("error_excerpt: turn.failed: worker failed", result.stdout)

    def test_resume_advises_at_cumulative_input_threshold_even_with_cache_hits(self):
        self.env["TEST_CODEX_CACHED_INPUT_TOKENS"] = "1500000"
        for tokens in (1_499_999, 1_500_000):
            with self.subTest(tokens=tokens):
                self.out = self.temp / str(tokens)
                self.env["TEST_CODEX_INPUT_TOKENS"] = str(tokens)
                self._consult_in_process()
                result = self._run_single("resume", "--id", "test-thread", "--dir", self.corpus, "--prompt", "Continue.")
                summary = self._read_json(self.out / "summary.json")
                if tokens == 1_500_000:
                    self.assertTrue(summary["resume_bloat_warning"])
                    self.assertIn("prior cumulative input tokens (1,500,000) >= 1,500,000", result.stderr)
                    self.assertIn("cumulative billed usage", result.stderr)
                    self.assertIn("cumulative billed usage", result.stdout)
                    self.assertIn("start a fresh implement from compact facts if progress stalls", result.stderr)
                else:
                    self.assertFalse(summary["resume_bloat_warning"])
                self.assertNotIn("prior uncached input tokens", result.stderr)

    def test_implement_defaults_to_offline_workspace_write(self):
        self._run_single("implement", "--dir", self.corpus, "--prompt", "Update the UI.")
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
        self.assertEqual(self._read_json(self.out / "summary.json")["sandbox"], "workspace-write")
        prompt = (self.out / "effective_prompt.md").read_text()
        self.assertIn("## Execution Guidance", prompt)
        self.assertIn("~/.agents/skills/*", prompt)
        self.assertIn("network_access=false", prompt)
        self.assertIn("127.0.0.1", prompt)
        self.assertNotIn("task.finish()", prompt)

    def test_implement_full_access_enables_local_visual_verification(self):
        for flags in ((), ("--max-cmds", "0", "--no-clarity-footer"), ("--web-search", "--max-cmds", "0")):
            with self.subTest(flags=flags):
                self._run_single("implement", "--dir", self.corpus, "--prompt", "Update the UI.",
                                 "--sandbox", "danger-full-access", *flags)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-s") + 1], "danger-full-access")
                self.assertEqual(self._read_json(self.out / "summary.json")["sandbox"], "danger-full-access")
                prompt = (self.out / "effective_prompt.md").read_text()
                self.assertIn("ego-browser", prompt)
                self.assertIn("temporary localhost ports", prompt)
                self.assertIn("Stop temporary servers and close TaskSpaces with task.finish() before exiting.", prompt)
                self.assertIn("Stay strictly within the Spec scope. Never touch remote clusters or unrelated files.", prompt)
                self.assertNotIn("## Execution Budget", prompt)
                self.assertEqual("## Execution Guidance" in prompt, "--max-cmds" not in flags)
                self.assertNotIn("network_access=false", prompt)

    def test_invalid_sandbox_choices_fail_preflight(self):
        for mode, sandbox, error in (
            ("implement", "read-only", "implement --sandbox must be 'workspace-write' or 'danger-full-access'"),
            ("consult", "danger-full-access", "mode 'consult' does not support --sandbox 'danger-full-access'"),
            ("resume", "invalid", "--sandbox must be 'read-only', 'workspace-write', or 'danger-full-access'"),
        ):
            with self.subTest(mode=mode, sandbox=sandbox):
                args = ("--last",) if mode == "resume" else ()
                self._run_single(mode, "--dir", self.corpus, "--prompt", "Check the UI.", *args,
                                 "--sandbox", sandbox, exit_code=2, error=error)

    def test_run_codex_offline_default_precedes_extra_config(self):
        self._run_single(
            "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
            "--use-user-config", "-c", 'approval_policy="on-request"',
            "-c", 'web_search="live"', "-c", "features.apps=true",
        )
        self._assert_exec_argv(self.out, isolated=False)
        argv = self._read_json(self.out / "codex-argv.json")
        configs = [value for flag, value in zip(argv, argv[1:]) if flag == "-c"]
        self.assertEqual(
            [value for value in configs if value.startswith("approval_policy=")],
            ['approval_policy="never"', 'approval_policy="on-request"'],
        )
        self.assertEqual(
            [value for value in configs if value.startswith("web_search=")],
            ['web_search="disabled"', 'web_search="live"'],
        )
        self.assertEqual(
            [value for value in configs if value.startswith("features.apps=")],
            ["features.apps=true"],
        )
        self.assertEqual(self._read_json(self.out / "summary.json")["review_target"], "")

    def test_apps_config_is_independent_of_web_search(self):
        for search in ((), ("--web-search",)):
            for args, expected in (
                ((), ["features.apps=false"]),
                (("-c", "features.apps=true"), ["features.apps=true"]),
                (("-c", "features.apps=false"), ["features.apps=false"]),
                (("-c", "features.apps = true"), ["features.apps = true"]),
                (("-c", "profiles.example.features.apps=true"), ["features.apps=false"]),
                (("--profile", "example"), []),
                (("--with-mcp",), []),
                (("--use-user-config",), []),
            ):
                with self.subTest(search=search, args=args):
                    self._consult_in_process(*search, *args)
                    argv = self._read_json(self.out / "codex-argv.json")
                    self.assertEqual([v for v in argv if v.startswith("features.apps")], expected)
                    self.assertEqual('web_search="disabled"' in argv, not search)

    def test_run_codex_rejects_unreadable_explicit_config_and_rules(self):
        script = "run_codex.sh"
        options = {}
        if os.geteuid() == 0:
            # The unprivileged child needs its own accessible launcher and dependencies.
            script = self.temp / script
            shutil.copy2(SCRIPTS / script.name, script)
            shutil.copytree(SCRIPTS / "codex_orch", self.temp / "codex_orch")
            profiles = self.temp / PROFILES.name
            shutil.copy2(PROFILES, profiles)
            self.env["CODEX_ORCH_PROFILES_FILE"] = str(profiles)
            self.temp.chmod(0o755)
            options["user"] = pwd.getpwnam("nobody").pw_uid
        user_config = Path(self.env["HOME"]) / ".codex"
        user_config.mkdir()
        for flag, name in (("--use-user-config", "config.toml"), ("--use-rules", "rules")):
            with self.subTest(flag=flag):
                unreadable = user_config / name
                if name == "rules":
                    unreadable.mkdir()
                else:
                    unreadable.touch()
                unreadable.chmod(0)
                self.addCleanup(unreadable.chmod, 0o700)
                self._run_wrapper(
                    script, "consult", "--dir", self.corpus, "--prompt", "Inspect the corpus.",
                    flag, exit_code=2, error=f"{flag} requires read access", **options,
                )
                self.assertFalse((self.out / "summary.json").exists())

    def test_config_and_rules_read_checks_use_codex_home(self):
        self.env["CODEX_HOME"] = str(self.corpus)
        access = os.access
        for flag, filename in (("--use-user-config", "config.toml"), ("--use-rules", "rules")):
            path = self.corpus / filename
            path.touch()
            with mock.patch.object(os, "access", side_effect=lambda p, mode: p != path and access(p, mode)):
                self._consult_in_process(flag, exit_code=2, error=f"requires read access to {path}")

    def test_launcher_forwards_service_tier_and_reports_astra_downgrade(self):
        result = self._run_wrapper("run_codex.sh", "research", "--dir", self.corpus, "--prompt", "Inspect.",
                                   "--speed", "ultrafast")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(tuple(summary[key] for key in ("model", "effort", "speed")),
                         ("gpt-6.3-astra", "xhigh", "fast"))
        self.assertIs(summary["fast"], True)
        self.assertIn('service_tier="fast"', self._read_json(self.out / "codex-argv.json"))
        self.assertIn("gpt-6.3-astra does not support ultrafast", result.stderr)

    def test_run_codex_isolates_child_environment_and_artifacts(self):
        forbidden = dict.fromkeys((
            "SSH_AUTH_SOCK", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTIGRAVITY_CSRF_TOKEN",
        ), "fixture-secret")
        preserved = {
            "OPENAI_API_KEY": "fixture-openai-key",
            "OPENAI_BASE_URL": "https://example.invalid",
            "HTTP_PROXY": "http://127.0.0.1:50947",
            "HTTPS_PROXY": "http://127.0.0.1:50947",
            "NO_PROXY": "localhost",
            "SSL_CERT_FILE": str(self.temp / "fixture.pem"),
            "CODEX_TEST_FLAG": "codex-flag",
            "TEST_CODEX_PROBE": "test-flag",
            "PATH": self.env["PATH"],
            "HOME": self.env["HOME"],
        }
        self.env.update(forbidden, **preserved, TEST_CODEX_ENV_KEYS=" ".join(forbidden | preserved))
        self.out.mkdir(mode=0o755)
        self._consult()
        self.assertEqual(self._read_json(self.out / "codex-env.json"), preserved)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)

    def test_runners_import_only_trusted_plugin_modules(self):
        marker = self.temp / "untrusted-import"
        payload = f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError('shadow import')\n"
        shadow = self.temp / "codex_orch"
        shadow.mkdir()
        (shadow / "__init__.py").write_text(payload, encoding="utf-8")
        pythonpath = self.temp / "pythonpath"
        pythonpath.mkdir()
        (pythonpath / "uuid.py").write_text(payload, encoding="utf-8")
        self.env["PYTHONPATH"] = str(pythonpath)

        self._consult("--structured")
        self.assertIs(self._read_json(self.out / "summary.json")["structured_valid"], True)
        self.assertFalse(marker.exists())

        self.out = self.temp / "parallel"
        self._run_wrapper(
            "run_codex_parallel.sh", "--dir", self.corpus, "--structured",
            "--manifest", self._manifest([{"name": "isolated"}]),
        )
        self.assertIs(self._read_json(self.out / "isolated" / "summary.json")["structured_valid"], True)
        self.assertFalse(marker.exists())

    def test_run_codex_command_budget_and_malformed_event_telemetry(self):
        commands = [
            {"type": "item.completed", "item": {
                "type": "command_execution", "id": str(index), "exit_code": 0,
            }} for index in range(3)
        ]
        for changed in ([], ["a.py", "b.py"]):
            with self.subTest(modified_files=changed):
                self.out = self.temp / ("changed" if changed else "unchanged")
                events = [*commands, "{bad json", "[]"]
                if changed:
                    events.append({"type": "item.completed", "item": {
                        "type": "file_change", "changes": [{"path": path} for path in [*changed, changed[0]]],
                    }})
                self.env["TEST_CODEX_EVENTS"] = json.dumps(events)
                self._consult_in_process("--max-cmds", 2)
                summary = self._read_json(self.out / "summary.json")
                self.assert_fields(summary, commands=3, modified_files=changed, budget_exceeded=True,
                                            budget_utilization=1.5, malformed_event_lines=2)
                if changed:
                    self.assertIsInstance(summary["cmd_per_modified_file"], float)
                    self.assertEqual(summary["cmd_per_modified_file"], 1.5)
                else:
                    self.assertIsNone(summary["cmd_per_modified_file"])

    def test_attempt_history_preserves_prior_artifacts(self):
        attempts = self.out / "attempts"
        first, second = (attempts / f"attempt-{number:03}" for number in (1, 2))
        names = ("events.jsonl", "last_message.md", "summary.json")
        self.env.update(TEST_CODEX_LAST_MESSAGE="first response",
                        TEST_CODEX_EVENTS=json.dumps([{"type": "heartbeat", "index": 1}]))
        self._consult()
        self.assertEqual(self._read_json(self.out / "summary.json")["attempt_dir"], str(first))
        original = {name: ((first / name).read_bytes(), (first / name).stat().st_mtime_ns) for name in names}

        self.env.update(TEST_CODEX_LAST_MESSAGE="second response",
                        TEST_CODEX_EVENTS=json.dumps([{"type": "heartbeat", "index": 2}]))
        self._consult()
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["attempt_num"], summary["attempt_dir"]), (2, str(second)))
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertEqual(Path(argv[argv.index("-o") + 1]), second / "last_message.md")
        for name, (content, timestamp) in original.items():
            self.assertEqual((first / name).read_bytes(), content)
            self.assertEqual((first / name).stat().st_mtime_ns, timestamp)
            self.assertNotEqual((second / name).read_bytes(), content)
        for key, name in (("events", "events.jsonl"), ("last_message", "last_message.md")):
            self.assertEqual(Path(summary["attempt_artifacts"][key]), second / name)
            self.assertEqual((self.out / name).read_bytes(), (second / name).read_bytes())
        self.assertEqual(sorted(path.name for path in attempts.glob("attempt-*")), [first.name, second.name])

    def test_resume_inherits_model_and_dirs_from_deep_and_external_summaries(self):
        runs = self.temp / "runs"
        writable = self.temp / "extra writable dir"
        writable.mkdir()
        for name, prior_dir, resume_dir in (
            ("deep", runs / "job" / "out with space" / "worker" / "round1", runs / "resume"),
            ("external", self.temp / "nested_job" / "round1", self.temp / "nested_job" / "round2"),
        ):
            with self.subTest(location=name):
                thread_id = f"test-thread-{name}"
                prior = prior_dir / "summary.json"
                prior.parent.mkdir(parents=True)
                data = {"thread_id": thread_id, "model": "gpt-6.2-sol", "add_dirs": [str(writable)]}
                prior.write_text(json.dumps(data), encoding="utf-8")
                os.utime(prior, (1, 1))
                nested = prior_dir / "attempts" / "attempt-001" / "summary.json"
                nested.parent.mkdir(parents=True)
                nested.write_text(json.dumps({**data, "model": "gpt-6.2-astra", "add_dirs": []}),
                                  encoding="utf-8")
                self.assertGreater(nested.stat().st_mtime, prior.stat().st_mtime)

                self.out = resume_dir
                args = ("resume", "--id", thread_id, "--dir", str(self.corpus), "--sandbox", "workspace-write",
                        "--speed", "fast", "--prompt", "Continue.")
                result = (self._run_single(*args, runs_dir=runs) if name == "deep"
                          else self._run_wrapper("run_codex.sh", *args))
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual((summary["model"], summary["speed"], summary["add_dirs"]),
                                 ("gpt-6.2-sol", "fast", [str(writable)]))
                self.assertEqual(summary["provenance"]["model"], {"source": "routed_flag", "value": "gpt-6.2-sol"})
                self.assertEqual(summary["prior_session"]["summary_json"], str(prior))
                self.assertNotIn("downgrading speed", result.stderr)
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertIn(thread_id, argv)
                self.assertIn('service_tier="fast"', argv)
                self.assertIn(f"sandbox_workspace_write.writable_roots={json.dumps([str(self.corpus), str(writable)])}",
                              argv)

    def test_writable_resume_checks_target_and_inherited_roots_for_self_edit(self):
        prior = self.temp / "runs" / "prior" / "summary.json"
        prior.parent.mkdir(parents=True)
        prior.write_text(json.dumps({"thread_id": "previous", "add_dirs": [str(SCRIPTS)]}))
        for target, sandbox in ((ROOT, "workspace-write"), (ROOT, "danger-full-access"),
                                (self.corpus, "workspace-write")):
            with self.subTest(target=target, sandbox=sandbox):
                self._run_single("resume", "--dir", target, "--id", "previous", "--prompt", "Continue.",
                                 "--sandbox", sandbox, exit_code=2, error="overlaps the running orchestrator")

    def test_structured_resume_inherits_schema_and_effort_from_prior_mode(self):
        prior = self.temp / "runs" / "prior" / "summary.json"
        prior.parent.mkdir(parents=True)
        for mode, schema in (("review", "review"), ("research", "research"), ("critique", "critique"),
                             ("analyze", "analysis"), ("implement", "codex"), ("unknown", "codex")):
            with self.subTest(mode=mode):
                prior.write_text(json.dumps({"thread_id": "previous", "mode": mode,
                                             "model": "gpt-6.3-astra", "effort": "persistent"}))
                for thread in ("previous", "test-thread"):
                    self._run_single("resume", "--dir", self.corpus, "--id", thread, "--prompt", "Continue.",
                                     "--structured")
                    self.assert_fields(self._read_json(self.out / "summary.json"), structured_valid=True,
                                       mode="resume", schema_mode=mode if mode != "unknown" else "resume",
                                       schema_file=str(REFERENCES / f"{schema}-output-schema.json"), stall_timeout_s=0)

    def test_facts_omits_free_text_custom_verdict_and_budgets_identifiers(self):
        schema = self.temp / "verdict.json"
        schema.write_text(json.dumps({"type": "object", "properties": {"verdict": {"type": "string"}}}))
        for verdict in ("Free text message, Cookie: session=SYNTHVALUE", "v" * 4000):
            self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps({"verdict": verdict})
            result = self._consult_in_process("--schema", schema, "--stdout-mode", "facts")
            self.assertEqual(self._read_json(self.out / "summary.json")["model_verdict"], verdict)
            self.assertNotIn("Free text", result.stdout)
            self.assertNotIn("SYNTHVALUE", result.stdout)
            fields = [line for line in result.stdout.splitlines(keepends=True) if line.startswith("model_verdict:")]
            self.assertEqual(bool(fields), verdict.startswith("v"))
            preview = result.stdout.partition("--- last_message ---\n")[2].removesuffix("\n")
            self.assertLessEqual(len(("".join(fields) + preview).encode()), 2048)

    def test_implement_warns_on_incomplete_structured_verdict(self):
        for verdict in ("blocked", "needs_review"):
            self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps({
                "verdict": verdict, "summary": "Pending", "changes": [], "root_cause_or_design": [],
                "evidence": [], "verification": [], "risks_and_decisions": [],
            })
            result = self._run_single("implement", "--dir", self.corpus, "--prompt", "Edit.", "--structured")
            self.assert_fields(self._read_json(self.out / "summary.json"), model_verdict=verdict,
                               status="ok", exit_code=0, structured_valid=True)
            self.assertIn(f"model_verdict: {verdict}\n", result.stdout)
            self.assertIn("warning: implementation is incomplete", result.stderr)

    def test_resume_does_not_inherit_full_access_or_extra_roots(self):
        prior = self.temp / "runs" / "prior" / "summary.json"
        prior.parent.mkdir(parents=True)
        prior.write_text(json.dumps({"thread_id": "prior-thread", "sandbox": "danger-full-access",
                                     "add_dirs": [str(self.temp)]}))
        for args, expected in (((), "read-only"), (("--sandbox", "danger-full-access"), "danger-full-access")):
            with self.subTest(sandbox=expected):
                self.out = self.temp / expected
                self._run_single("resume", "--id", "prior-thread", "--dir", self.corpus, "--prompt", "Continue.", *args)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["prior_session"]["summary_json"], str(prior))
                self.assertEqual(summary["add_dirs"], [])
                argv = self._read_json(self.out / "codex-argv.json")
                self.assertEqual(argv[argv.index("-s") + 1], expected)

    def test_resume_reusing_output_links_prior_immutable_summary(self):
        self.env.update(TEST_CODEX_EXIT="17", TEST_CODEX_INPUT_TOKENS="123")
        self._consult(exit_code=17)
        first = self.out / "attempts" / "attempt-001" / "summary.json"
        original = first.read_bytes()

        self.env.update(TEST_CODEX_EXIT="0", TEST_CODEX_INPUT_TOKENS="456")
        self._run_wrapper("run_codex.sh", "resume", "--id", "test-thread", "--dir", self.corpus,
                          "--prompt", "Continue.")
        latest = self._read_json(self.out / "summary.json")
        self.assertEqual((latest["attempt_num"], latest["status"], latest["tokens"]["input"]), (2, "ok", 456))
        self.assertEqual(latest["prior_session"], {
            "summary_json": str(first), "status": "error", "input_tokens": 123,
        })
        self.assertEqual(first.read_bytes(), original)
        prior = self._read_json(Path(latest["prior_session"]["summary_json"]))
        self.assertEqual((prior["attempt_num"], prior["status"], prior["tokens"]["input"]), (1, "error", 123))

    def test_non_git_implement_snapshots_and_verifies_workspace(self):
        (self.corpus / "keep.txt").write_text("before\n")
        (self.corpus / "remove.txt").write_text("remove\n")
        (self.corpus / "binary.dat").write_bytes(b"\0before")
        (self.corpus / ".codex-orchestrator.json").write_text("Untrusted and deliberately invalid.")
        self.out = self.corpus / "artifacts"
        self._stub_action(r"""
            (target / 'keep.txt').write_text('after\n')
            (target / 'remove.txt').unlink()
            (target / 'new.txt').write_text('new')
            (target / 'binary.dat').write_bytes(b'\0after')
            (target / 'ignored.npy').write_bytes(b'ignored')
        """)
        argv = [sys.executable, "-B", "-c",
                r"from pathlib import Path; assert Path('keep.txt').read_text() == 'after\n'"]
        self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.corpus, "--prompt", "Update these files.",
            "--protected-path", ".codex-orchestrator.json", "--verify-cmd", json.dumps(argv),
            "--verify-timeout", "10", "--verify-isolate-home",
            "--no-clarity-footer", "--max-cmds", "0",
        )
        summary = self._read_json(self.out / "summary.json")
        prompt = (self.out / "effective_prompt.md").read_text()
        self.assertIn('## Protected Paths\n\nDo not change paths matching these patterns:\n- ".codex-orchestrator.json"\n', prompt)
        self.assertNotIn("## Protected Test Paths", prompt)
        diff = self._read_json(self.out / "non_git_diff.json")
        verification = self._read_json(self.out / "verification.json")
        self.assertEqual(verification["trust_mode"], "local_host_user_isolated_home")
        self.assertIs(verification["home_isolated"], True)
        self.assertIs(summary["worktree"], False)
        self.assertTrue(summary["path_policy"]["ok"])
        self.assert_fields(diff, added=["new.txt"], modified=["binary.dat", "keep.txt"], deleted=["remove.txt"],
                                 changed_files=["binary.dat", "keep.txt", "new.txt", "remove.txt"],
                                 text_diff_omitted=["binary.dat"])
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("-before\n+after\n", patch)
        self.assertIn("--- /dev/null\n+++ b/new.txt", patch)
        self.assertIn("--- a/remove.txt\n+++ /dev/null", patch)
        self.assertNotIn("binary.dat", patch)
        self.assertIs(verification["non_git"], True)
        self.assertIs(verification["ok"], True)
        self.assertIsNone(verification["base_oid"])
        for key in ("candidate_tree_oid", "reconstructed_tree_oid"):
            self.assertEqual(verification[key], diff["snapshot_digest"])

    def test_non_git_protection_overrides_weight_exclusions_and_hashes_large_files(self):
        from codex_orch import non_git

        weights = self.corpus / "weights"
        weights.mkdir()
        (weights / "model.pt").write_bytes(b"x" * (600 * 1024))
        (weights / "data[1].npy").write_bytes(b"\0before")
        (weights / "ignored.npy").touch()
        exact = non_git.snapshot_workspace(self.corpus, self.out, exact_protected_paths=["weights/data[1].npy"])
        self.assertEqual(list(exact), ["weights/data[1].npy"])
        self._stub_action(r"""
            with (target / 'weights/model.pt').open('r+b') as stream:
                stream.seek(-1, 2)
                stream.write(b'y')
            (target / 'weights/data[1].npy').write_bytes(b'\0after')
            (target / 'weights/ignored.npy').write_bytes(b'ignored')
        """)
        self._run_single("implement", "--dir", self.corpus, "--prompt", "Check.",
                         "--protected-path", "weights/*.pt", "--protected-path", "**/data*.npy", exit_code=5)
        summary = self._read_json(self.out / "summary.json")
        paths = ["weights/data[1].npy", "weights/model.pt"]
        self.assertEqual(summary["status"], "protected_path_violation")
        self.assertEqual(summary["path_policy"]["protected_violations"], paths)
        self.assert_fields(summary["patch"], modified=paths, changed_files=paths, text_diff_omitted=paths, patch_bytes=0)

    def test_non_git_allowlist_covers_ignored_weights_without_text(self):
        (self.corpus / "model.npy").write_text("before")
        self._stub_action("(target / 'model.npy').write_text('edited')")
        self._run_single("implement", "--dir", self.corpus, "--prompt", "Check.",
                         "--allowed-path", "src/**", exit_code=5)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["path_policy"]["allowed_violations"], ["model.npy"])
        self.assert_fields(summary["patch"], modified=["model.npy"], text_diff_omitted=["model.npy"])

    def test_non_git_protected_descendants_override_ignored_directories(self):
        from codex_orch import non_git

        for directory in ("checkpoint.pt", "__pycache__"):
            (self.corpus / directory).mkdir()
            (self.corpus / directory / "config.json").write_text("before")
        paths = ["__pycache__/config.json", "checkpoint.pt/config.json"]
        self.assertEqual(sorted(non_git.snapshot_workspace(self.corpus, self.out, exact_protected_paths=paths)), paths)
        self._stub_action("""
            for path in target.glob('*/config.json'):
                path.write_text('edited')
        """)
        self._run_single("implement", "--dir", self.corpus, "--prompt", "Check.",
                         "--protected-path", "checkpoint.pt/config.json", "--protected-path", "__pycache__/**",
                         exit_code=5)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["path_policy"]["protected_violations"], paths)

    def test_non_git_policy_and_explicit_preset(self):
        contract = self.corpus / ".codex-orchestrator.json"
        contract.write_text(json.dumps({"verify_commands": {"unit": [sys.executable, "-B", "-c", "print('ran')"]}}))
        args = ("run_codex.sh", "implement", "--dir", self.corpus, "--prompt", "Implement.", "--verify-preset", "unit")
        for status, action, policy in (
            ("protected_path_violation", "(target / 'protected.txt').touch()", "--protected-path"),
            ("scope_violation", "(target / 'out-of-scope.txt').touch()", "--allowed-path"),
        ):
            with self.subTest(status=status):
                self.out = self.temp / status
                self._stub_action(action)
                self._run_wrapper(*args, "--contract", contract, policy, "protected.txt", exit_code=5)
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["status"], status)
                self.assertEqual(summary["contract_source"], f"file:{contract}")
                proof = self._read_json(self.out / "verification.json")
                self.assertEqual(proof["exit_code"], 5)
                self.assertEqual(proof["stdout_tail"], "")

    def test_non_git_review_uses_read_only_inventory(self):
        (self.corpus / "notes.md").touch()
        args = ("run_codex.sh", "review", "--dir", self.corpus)
        self._run_wrapper(*args)
        summary = self._read_json(self.out / "summary.json")
        argv = self._read_json(self.out / "codex-argv.json")
        prompt = (self.out / "review_prompt.md").read_text()
        self.assertEqual((summary["review_engine"], summary["max_cmds"]), ("read-only-exec", 0))
        self.assertIn("## Execution Guidance", prompt)
        self.assertNotIn("DDP", prompt)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertIn("notes.md", prompt)
        self.assertNotIn("git diff", prompt)
        self.out = self.temp / "tree-review"
        self._run_wrapper(*args, "--tree")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["review_target"], summary["review_engine"]), ("tree", "read-only-exec"))
        self.assertIn("notes.md", (self.out / "review_prompt.md").read_text())

    def test_resume_last_inherits_matching_non_ephemeral_session(self):
        extra = self.temp / "extra"
        extra.mkdir()
        session = {
            "thread_id": "last-stub-thread", "dir": str(self.corpus), "model": "gpt-6.2-astra",
            "effort": "max",
            "add_dirs": [str(extra)], "tokens": {"input": 1_000_000}, "status": "timeout",
        }
        now = time.time()
        for index, update in enumerate(({}, {"ephemeral": True}, {"dir": str(extra)}, {"thread_id": "unknown"})):
            path = self.temp / f"prior-{index}" / "summary.json"
            path.parent.mkdir()
            path.write_text(json.dumps({**session, **update}))
            os.utime(path, (now + index, now + index))
        result = self._run_wrapper("run_codex.sh", "resume", "--last", "--sandbox", "workspace-write",
                                   "--dir", self.corpus, "--prompt", "Continue.")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["model"], session["model"])
        self.assertEqual((summary["effort"], summary["speed"]), (session["effort"], "fast"))
        self.assertEqual(summary["add_dirs"], [str(extra)])
        self.assertEqual(summary["resume_bloat_reasons"], [
            "prior uncached input tokens (1,000,000) >= 500,000", "prior session ended with status 'timeout'",
        ])
        self.assertIn("resuming thread last-stub-thread", result.stderr)
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertIn(session["thread_id"], argv)
        self.assertEqual(argv[argv.index("-m") + 1], session["model"])
        self.assertIn('model_reasoning_effort="max"', argv)
        self.assertIn('service_tier="fast"', argv)


class SingleRunnerGitTests(CodexGitTestCase):
    def test_unborn_head_diagnostic_when_implement_requires_a_commit(self):
        repo = self.temp / "unborn"
        self._git(self.temp, "init", "-q", repo)
        for option in ("--worktree", "--allowed-path"):
            with self.subTest(option=option):
                args = [option] if option == "--worktree" else [option, "existing.txt"]
                self._run_single(
                    "implement", "--dir", repo, "--prompt", "Edit existing.txt.", *args,
                    real_git=True, exit_code=2,
                    error="Git repository has an unborn HEAD (no commits yet); create an initial commit "
                          "(e.g. git commit -m init) or run in a plain non-Git directory",
                )

    def test_in_place_implement_diff_uses_dirty_tree_as_baseline(self):
        nested = self.repo / "nested"
        nested.mkdir()
        lines = [f"original {number}\n" for number in range(1, 16)]
        file_a = self.repo / "A.txt"
        file_a.write_text("".join(lines))
        self._commit_fixture()
        lines[0] = "pre-existing staged edit\n"
        file_a.write_text("".join(lines))
        self._git(self.repo, "add", "A.txt")
        lines[0] = "pre-existing unstaged edit\n"
        file_a.write_text("".join(lines))
        (self.repo / "B.txt").write_text("untouched dirty file\n")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        self._stub_action("""
            file_a = target.parent / "A.txt"
            file_a.write_text(file_a.read_text().replace("original 10\\n", "changed 10\\n"))
            (target.parent / "C.txt").write_text("new file\\n")
        """)

        self._run_wrapper("run_codex.sh", "implement", "--dir", nested, "--prompt", "Update A.txt and add C.txt.")

        summary = self._read_json(self.out / "summary.json")
        patch_meta = summary["patch"]
        self.assertEqual(patch_meta["basis"], "pre_run_tree")
        self.assertEqual(patch_meta["capture_status"], "complete")
        self.assertEqual(patch_meta["changed_files"], ["A.txt", "C.txt"])
        self.assertNotIn("custody_verified", patch_meta)
        self.assertEqual(index.read_bytes(), before)
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("-original 10\n+changed 10\n", patch)
        self.assertIn("+++ b/C.txt\n", patch)
        self.assertIn("+new file\n", patch)
        self.assertNotIn("pre-existing", patch)
        self.assertNotIn("B.txt", patch)
        self.assertEqual(Path(summary["attempt_artifacts"]["patch_file"]).read_text(), patch)

    def test_full_access_resume_observes_changes_and_injects_budget_rules(self):
        self._stub_action("(target / 'A.txt').write_text('resumed edit\\n')\n")
        self._run_wrapper("run_codex.sh", "resume", "--id", "test-thread", "--dir", self.repo,
                          "--prompt", "Continue.", "--sandbox", "danger-full-access", "--max-cmds", "5")
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertEqual(argv[argv.index("-s") + 1], "danger-full-access")
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["patch"]["changed_files"], ["A.txt"])
        prompt = (self.out / "effective_prompt.md").read_text()
        self.assertIn("## Execution Budget", prompt)
        self.assertIn("task.finish()", prompt)
        self.assertNotIn("network_access=false", prompt)

    def test_only_writable_resume_observes_changes(self):
        args = ("resume", "--id", "test-thread", "--dir", self.repo, "--prompt", "Continue.")
        self._stub_action("(target / 'A.txt').write_text('resumed edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, "--sandbox", "workspace-write")
        first = self._read_json(self.out / "summary.json")
        self.assertEqual(first["patch"]["changed_files"], ["A.txt"])
        self.assertIn("+resumed edit\n", (self.out / "changes.patch").read_text())

        self._stub_action("(target / 'A.txt').write_text('read-only stub edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, "--sandbox", "read-only")
        self.assertNotIn("patch", self._read_json(self.out / "summary.json"))
        self.assertFalse((self.out / "changes.patch").exists())
        self.assertTrue(Path(first["patch"]["patch_file"]).is_file())

    def test_in_place_observation_supports_unborn_head_with_or_without_index(self):
        self._stub_action("(target / 'existing.txt').write_text('worker edit\\n')\n")
        for staged in (False, True):
            with self.subTest(staged=staged):
                repo = self.temp / f"unborn-{staged}"
                self._git(self.temp, "init", "-q", repo)
                (repo / "existing.txt").write_text("pre-run content\n")
                index = repo / ".git" / "index"
                if staged:
                    self._git(repo, "add", "existing.txt")
                before = index.read_bytes() if staged else None
                self._run_wrapper("run_codex.sh", "implement", "--dir", repo, "--prompt", "Edit existing.txt.")
                summary = self._read_json(self.out / "summary.json")
                self.assertEqual(summary["patch"]["capture_status"], "complete")
                self.assertEqual(summary["patch"]["changed_files"], ["existing.txt"])
                self.assertIn("-pre-run content\n+worker edit\n", (self.out / "changes.patch").read_text())
                self.assertEqual(index.read_bytes() if index.exists() else None, before)

    def test_in_place_observation_excludes_tracked_and_untracked_output_files(self):
        self.out = self.repo / "runs[1]"
        self.out.mkdir()
        (self.out / "tracked.txt").write_text("original artifact\n")
        self._commit_fixture()
        (self.out / "tracked.txt").write_text("staged artifact\n")
        self._git(self.repo, "add", "runs[1]/tracked.txt")
        (self.out / "tracked.txt").write_text("unstaged artifact\n")
        self._stub_action("""
            (target / "runs[1]" / "tracked.txt").write_text("modified tracked artifact\\n")
            (target / "runs[1]" / "untracked.txt").write_text("new artifact\\n")
            sibling = target / "runs1"
            sibling.mkdir()
            (sibling / "source.txt").write_text("real source\\n")
        """)

        self._run_wrapper("run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Add source.txt.")

        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["patch"]["changed_files"], ["runs1/source.txt"])
        patch = (self.out / "changes.patch").read_text()
        self.assertIn("+real source\n", patch)
        self.assertNotIn("runs[1]", patch)

    def test_skipped_observation_does_not_claim_zero_changed_files(self):
        with mock.patch.object(single_runner.verify, "snapshot_observation_tree", side_effect=TimeoutError):
            result = self._run_single("implement", "--dir", self.repo, "--prompt", "Update.", real_git=True)
        self.assertIn("host_changed_files: unknown (Git observation deadline exceeded)", result.stdout)
        self.assertNotIn("changed_files: 0", result.stdout)
        self.assertNotIn("patch_file: None", result.stdout)

    def test_in_place_observation_skips_oversized_patch_and_removes_previous_alias(self):
        args = ("implement", "--dir", self.repo, "--prompt", "Update files.")
        self._stub_action("(target / 'A.txt').write_text('first edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args)
        first = self._read_json(self.out / "summary.json")
        self.assertTrue((self.out / "changes.patch").is_file())
        self._stub_action("(target / 'big.txt').write_text(('x' * 1023 + '\\n') * 9216)\n")

        self._run_wrapper("run_codex.sh", *args)

        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("ok", 0))
        self.assertEqual(summary["patch"]["capture_status"], "skipped")
        self.assertEqual(summary["patch"]["reason"], "patch exceeded 8388608 byte limit")
        self.assertEqual(summary["patch"]["changed_files"], ["big.txt"])
        self.assertFalse((self.out / "changes.patch").exists())
        self.assertNotIn("patch_file", summary["attempt_artifacts"])
        self.assertEqual(list(Path(summary["attempt_dir"]).glob("*changes.patch*")), [])
        self.assertTrue(Path(first["patch"]["patch_file"]).is_file())

    def test_in_place_observation_preserves_nonzero_exit_and_writes_empty_patch_for_no_change(self):
        args = ("implement", "--dir", self.repo, "--prompt", "Update A.txt.")
        self.env["TEST_CODEX_EXIT"] = "17"
        self._stub_action("(target / 'A.txt').write_text('partial edit\\n')\n")
        self._run_wrapper("run_codex.sh", *args, exit_code=17)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual((summary["status"], summary["exit_code"]), ("error", 17))
        self.assertIs(summary["patch"]["partial"], True)
        self.assertIn("+partial edit\n", (self.out / "changes.patch").read_text())

        self.env["TEST_CODEX_EXIT"] = "0"
        self._run_wrapper("run_codex.sh", *args)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["patch"]["capture_status"], "complete")
        self.assertEqual(summary["patch"]["patch_bytes"], 0)
        self.assertEqual(summary["patch"]["changed_files"], [])
        self.assertNotIn("partial", summary["patch"])
        self.assertEqual((self.out / "changes.patch").read_bytes(), b"")

    def test_git_schema_error_keeps_candidate_and_enforces_policy_without_verifying(self):
        self.env["TEST_CODEX_LAST_MESSAGE"] = "{}"
        self._stub_action("(target / 'A.txt').write_text('candidate')")
        for flags, status, code in (
            ((), "schema_error", 3), (("--allowed-path", "B.txt"), "scope_violation", 5),
            (("--protected-path", "A.txt"), "protected_path_violation", 5),
        ):
            with self.subTest(status=status):
                self.out = self.temp / status
                summary = self._implement("--worktree", "--structured", "--verify-cmd", "false", *flags,
                                          real_child=False, exit_code=code)
                self.assert_fields(summary, status=status, exit_code=code, codex_exit_code=0,
                                   structured_valid=False, worktree_preserved=True)
                self.assert_fields(summary["patch"], changed_files=["A.txt"], custody_verified=True)
                self.assertNotIn("proof_of_work", summary)
                self.assertIn("+candidate", (self.out / "changes.patch").read_text())
                self.assertIs(summary["path_policy"]["ok"], code == 3)
                self.assertNotIn("verification", summary)

    def test_terminal_failure_captures_protected_git_edits_without_verifying(self):
        self._stub_action("""
            (target / 'A.txt').write_text('partial')
            print('{"type":"turn.failed","error":{"message":"failed"}}')
            raise SystemExit(0)
        """)
        summary = self._implement("--protected-path", "A.txt", "--verify-cmd", "false", real_child=False, exit_code=1)
        self.assert_fields(summary, status="error", codex_exit_code=0, terminal_turn_failed=True)
        self.assert_fields(summary["patch"], changed_files=["A.txt"], custody_verified=True)
        self.assertEqual(summary["path_policy"]["protected_violations"], ["A.txt"])
        self.assertIn("+partial", (self.out / "changes.patch").read_text())
        self.assertNotIn("verification", summary)

    def test_summary_serializes_large_proof_once(self):
        paths = [f"src/{i:04d}/" + "a" * 60 for i in range(2000)]
        original = single_runner.verify.export_and_verify_patch

        def export(*args):
            return {**original(*args), "changed_files": paths}

        with mock.patch.object(single_runner.verify, "export_and_verify_patch", side_effect=export):
            summary = self._implement("--worktree", real_child=False)
        self.assertEqual(summary["patch"]["changed_files"], paths)
        self.assertLess((self.out / "summary.json").stat().st_size, len(json.dumps(paths)) * 1.25)

    def test_git_custody_error_keeps_schema_error_exit_and_records_failure(self):
        self.env["TEST_CODEX_LAST_MESSAGE"] = "{}"
        with mock.patch.object(single_runner.verify, "export_and_verify_patch",
                               side_effect=subprocess.CalledProcessError(1, ["git", "apply"])):
            summary = self._implement("--worktree", "--structured", real_child=False, exit_code=3)
        self.assert_fields(summary, status="schema_error", exit_code=3, worktree_preserved=True)
        self.assertIn("git", summary["verification"]["error"])

    def test_verified_worktree_cleanup_failure_is_a_warning(self):
        git_checked = single_runner.git_checked

        def reject_cleanup(repo, *args):
            if args[:2] == ("worktree", "remove"):
                raise RuntimeError("worker cleanup failed")
            return git_checked(repo, *args)

        with mock.patch.object(single_runner, "git_checked", side_effect=reject_cleanup):
            summary = self._implement("--worktree", "--verify-cmd", "true", real_child=False)
        self.assert_fields(summary, status="ok", exit_code=0, cleanup_warning="worker cleanup failed",
                           worktree_preserved=True)
        self.assertIs(summary["verification"]["ok"], True)

    def test_prune_only_failure_does_not_claim_preservation(self):
        git_checked = single_runner.git_checked

        def reject_prune(repo, *args):
            if args[:2] == ("worktree", "prune"):
                raise RuntimeError("prune failed")
            return git_checked(repo, *args)

        with mock.patch.object(single_runner, "git_checked", side_effect=reject_prune):
            summary = self._implement("--worktree", real_child=False)
        self.assert_fields(summary, status="ok", cleanup_warning="prune failed", worktree_preserved=False)
        self.assertFalse(Path(summary["worktree_dir"]).exists())

    def test_detached_subdir_remaps_sibling_and_ancestor_but_preserves_external(self):
        src, sibling = self.repo / "src", self.repo / "tests"
        src.mkdir()
        sibling.mkdir()
        (src / "main.py").touch()
        self._commit_fixture()
        self._stub_action("""
            import sys
            from pathlib import Path
            roots = [Path(sys.argv[i+1]) for i, arg in enumerate(sys.argv) if arg == '--add-dir']
            assert roots == [target.parent / 'tests', target.parent, artifacts.parent / 'corpus']
            (roots[0] / 'new').touch()
        """)
        self._run_single("implement", "--dir", src, "--worktree", "--prompt", "Check.",
                         "--add-dir", sibling, "--add-dir", self.repo, "--add-dir", self.corpus, real_git=True)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["external_add_dirs"], [str(self.corpus)])
        self.assertEqual(summary["patch"]["changed_files"], ["tests/new"])
        self.assertFalse((sibling / "new").exists())

    def test_detached_worker_remaps_internal_add_dir_and_reports_external_dirs(self):
        internal = self.repo / "empty dir"
        internal.mkdir()
        self._stub_action("""
            import sys
            added = sys.argv[sys.argv.index('--add-dir') + 1]
            assert str(target / 'empty dir') == added
            (target / 'empty dir' / 'new').touch()
        """)
        summary = self._implement("--worktree", "--add-dir", internal, "--add-dir", self.corpus, real_child=False)
        self.assertEqual(summary["external_add_dirs"], [str(self.corpus)])
        self.assertEqual(summary["patch"]["changed_files"], ["empty dir/new"])
        self.assertFalse((internal / "new").exists())

    def test_run_codex_allows_self_hosting_with_worktree_flag(self):
        # Run from a committed copy so the test creates worktrees only in its own Git repository.
        scripts = self.repo / SCRIPTS.relative_to(ROOT)
        shutil.copytree(SCRIPTS, scripts)
        shutil.copytree(PROFILES.parent, scripts.parent / "config")
        self._commit_fixture()
        launcher = scripts / "run_codex.sh"
        self._run_wrapper(
            launcher, "implement", "--dir", self.repo, "--prompt", "Inspect the target.", "--worktree",
        )
        argv = self._read_json(self.out / "codex-argv.json")
        summary = self._read_json(self.out / "summary.json")
        worker = argv[argv.index("-C") + 1]
        self.assertNotEqual(Path(worker).resolve(), self.repo)
        self.assertEqual(Path(worker), Path(summary["worktree_dir"]))
        self.assertNotIn("--worktree", argv)
        self.assertIs(summary["worktree"], True)
        self.assertIs(summary["worktree_preserved"], False)
        self.assertIs(summary["patch"]["custody_verified"], True)
        self.assertEqual(summary["patch"]["basis"], "base_oid")

    def test_review_rejects_bad_refs_and_keeps_native_engine_with_command_budget(self):
        for flag in ("--base", "--commit"):
            self._run_single("review", "--dir", self.repo, flag, "nonexistent", real_git=True,
                             exit_code=2, error=f"invalid {flag}")
        self._run_single("review", "--dir", self.repo, "--base", "HEAD", "--max-cmds", "5", real_git=True)
        self.assert_fields(self._read_json(self.out / "summary.json"), review_engine="native-review", max_cmds=5)

    def test_run_codex_review_image_selects_read_only_exec(self):
        image = self._image()
        repo = self.repo
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--image", image)
        self._assert_exec_argv(self.out, target=repo, image=image.resolve())
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["review_engine"], "read-only-exec")

    def test_run_codex_review_uses_dedicated_review_schema(self):
        repo = self.repo
        review_schema = REFERENCES / "review-output-schema.json"
        receipt = {
            "verdict": "needs_revision", "summary": "The preview exposes implementation prose.",
            "findings": [{
                "severity": "P1", "category": "Output contract", "location": "runner.py:12",
                "issue": "The preview prints the complete report.",
                "impact": "The caller receives internal shorthand.",
                "suggested_fix": "Print the collection count and the report path.",
            }],
            "verification": [{"command": "git diff --check", "exit_code": 0, "key_output": "The check passed."}],
            "unverified_areas": ["Live model output was unavailable."],
        }
        self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps(receipt)
        result = self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--structured", "--stdout-mode", "compact")
        self._assert_exec_argv(self.out, target=repo, schema=review_schema.resolve())
        summary = self._read_json(self.out / "summary.json")
        self.assert_fields(summary, review_engine="read-only-exec", structured_valid=True, clarity_footer=False)
        self.assertIn("findings=1 (P1=1)", result.stdout)
        prompt = (Path(summary["attempt_dir"]) / "review_prompt.md").read_text(encoding="utf-8")
        self.assertNotIn("## Output Clarity Contract", prompt)
        self.assertIn("Honor applicable repository and project instructions (AGENTS.md) unless the user "
                      "or task spec explicitly overrides them.", prompt)
        self.assertIn("Avoid unrelated skill discovery under ~/.codex/skills/* or ~/.agents/skills/* "
                      "unless explicitly required by the task or applicable repository instructions.", prompt)
        self.assertNotIn("overrides repository AGENTS.md", prompt)

        self.out = self.temp / "invalid-review"
        self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps({**receipt, "findings": [
            {**receipt["findings"][0], "severity": "P4"},
        ]})
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--structured", exit_code=3)

        self.out = self.temp / "native-review"
        del self.env["TEST_CODEX_LAST_MESSAGE"]
        self._run_wrapper("run_codex.sh", "review", "--dir", repo, "--uncommitted")
        argv = self._read_json(self.out / "codex-argv.json")
        self.assertIn("--uncommitted", argv)
        self.assertEqual(argv.count('model_reasoning_summary="detailed"'), 1)
        summary = self._read_json(self.out / "summary.json")
        self.assertEqual(summary["review_engine"], "native-review")
        self.assertIs(summary["clarity_footer"], False)
        self.assertFalse((Path(summary["attempt_dir"]) / "review_prompt.md").exists())

    def test_git_tree_review_includes_clean_tracked_and_untracked_files(self):
        nested = self.repo / "subdir"
        nested.mkdir()
        (self.repo / "untracked.txt").touch()
        (self.repo / "ignored").mkdir()
        self._git(self.repo, "config", "core.excludesFile", self.temp / "excludes")
        (self.temp / "excludes").write_text("ignored/\n")
        (self.repo / "ignored" / "secret.txt").touch()
        for number in range(85):
            (self.repo / f"z{number:02d}.txt").touch()

        self._run_wrapper("run_codex.sh", "review", "--dir", nested, "--tree")
        summary = self._read_json(self.out / "summary.json")
        argv = self._read_json(self.out / "codex-argv.json")
        prompt = (self.out / "review_prompt.md").read_text()
        self.assertEqual((summary["review_target"], summary["review_engine"]), ("tree", "read-only-exec"))
        self.assertEqual(argv[1], "exec")
        self.assertNotIn("--tree", argv)
        self.assertIn("Review the entire repository working tree in place.", prompt)
        self.assertIn("do not restrict the review to uncommitted diffs.", prompt)
        self.assertIn("Run repository-wide inspection from", prompt)
        snapshot = prompt.split("Compact Git snapshot\n\n")[1].split("\n## Instruction Precedence")[0]
        self.assertLessEqual(len(snapshot.splitlines()), 80)
        self.assertIn("[snapshot truncated: showing 79 of 176 entries", snapshot)
        self.assertIn("    ?? untracked.txt\n", snapshot)
        self.assertIn("    A.txt\n", snapshot)
        self.assertNotIn("ignored/secret.txt", snapshot)

    def test_run_codex_implement_announces_host_verification_first(self):
        self._stub_action("(target / 'A.txt').write_text('verified change\\n', encoding='utf-8')\n")
        verify_argv = [
            "python3", "-B", "-c",
            "from pathlib import Path; assert Path('A.txt').read_text() == 'verified change\\n'",
        ]
        result = self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Update A.txt.",
            "--worktree", "--structured", "--verify-cmd", json.dumps(verify_argv),
        )
        summary = self._read_json(self.out / "summary.json")
        self.assertIs(summary["worktree_preserved"], False)
        self.assertFalse(Path(summary["worktree_dir"]).exists())
        self.assertEqual(summary["stdout_mode"], "facts")
        self.assertIs(summary["structured_valid"], True)
        receipt = self._read_json(self.out / "last_message.md")
        self.assertEqual(receipt["summary"], "Stub response")
        host, preview = result.stdout.split("--- last_message ---\n", 1)
        self.assertIn('host_changed_files: 1 ["A.txt"]\n', host)
        self.assertRegex(host, r"(?m)^patch_file: .+\n")
        self.assertRegex(host, r"(?m)^patch_bytes: [1-9]\d*\n")
        self.assertIn("host_verification: ok=true exit_code=0 ", host)
        self.assertIn("[facts preview:", preview)
        self.assertNotIn(receipt["summary"], result.stdout)

        self.assertIs(summary["worktree"], True)
        self.assertEqual(self._git(self.repo, "worktree", "list", "--porcelain").count(b"worktree "), 1)
        self.assertEqual((self.repo / "A.txt").read_text(), "base A.txt\n")
        patch = summary["patch"]
        self.assertIs(patch["custody_verified"], True)
        self.assertEqual(patch["changed_files"], ["A.txt"])
        patch_file = Path(patch["patch_file"])
        self.assertEqual(patch_file.name, "changes.patch")
        self._git(self.repo, "apply", "--check", patch_file)

    def test_incomplete_verdict_with_preserved_patch_has_no_apply_hint(self):
        schema = self.temp / "verdict.json"
        schema.write_text(json.dumps({"type": "object", "properties": {"verdict": {"type": "string"}}}))
        self._stub_action("(target / 'A.txt').write_text('candidate')")
        for verdict in ("blocked", "needs_review"):
            self.env["TEST_CODEX_LAST_MESSAGE"] = json.dumps({"verdict": verdict})
            result = self._run_single("implement", "--dir", self.repo, "--prompt", "Update.",
                                      "--worktree", "--keep-worktree", "--schema", schema, real_git=True)
            self.addCleanup(self._remove_worker, Path(self._read_json(self.out / "summary.json")["worktree_dir"]))
            self.assertNotIn("Apply the patch", result.stdout)

    def test_implement_keep_worktree_prints_shell_quoted_patch_hint(self):
        self.out = self.temp / "artifact path"
        self._stub_action("(target / 'A.txt').write_text('kept workspace\\n')\n")
        result = self._run_wrapper(
            "run_codex.sh", "implement", "--dir", self.repo, "--prompt", "Update A.txt.",
            "--worktree", "--keep-worktree",
        )
        summary = self._read_json(self.out / "summary.json")
        worker = Path(summary["worktree_dir"])
        self.addCleanup(self._remove_worker, worker)
        self.assertIs(summary["worktree_preserved"], True)
        self.assertTrue(worker.is_dir())
        self.assertIn(b"\ndetached\n", self._git(self.repo, "worktree", "list", "--porcelain"))
        self.assertIs(summary["patch"]["custody_verified"], True)
        self.assertIn(f"worktree_dir: {worker}", result.stdout)
        hint = next(line.removeprefix("Apply the patch with ") for line in result.stdout.splitlines()
                    if line.startswith("Apply the patch with "))
        self.assertEqual(shlex.split(hint), ["git", "-C", str(self.repo), "apply", summary["patch"]["patch_file"]])
