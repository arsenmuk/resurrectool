"""Ordered CLI selection and offline plans; real execution tests use local temp files only."""

import contextlib
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import resurrectool as R


class TestStepSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="rsrctl-selection-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.addCleanup(R.set_system_vars)

    def config(self, assets, name="assets.yaml", **sections):
        path = self.dir / name
        yaml, _ = R._yaml()
        path.write_text(yaml.safe_dump({**sections, "assets": assets}, sort_keys=False))
        return str(path)

    def argv(self, path, *extra):
        return ["raise", "--assets", path, "--workdir", str(self.dir), "-y", *extra]

    def invoke(self, path, *extra):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["resurrectool", *self.argv(path, *extra)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                R.main()
            except SystemExit as e:
                if isinstance(e.code, int):
                    return e.code, out.getvalue()
                return 1, out.getvalue() + str(e.code)
        self.fail("main must exit")

    def execute(self, path, *extra):
        result = subprocess.run([sys.executable, str(R.TOOL_DIR / "resurrectool.py"),
                                 *self.argv(path, *extra)],
                                text=True, capture_output=True, timeout=30)
        return result.returncode, result.stdout + result.stderr

    def tasks(self, path, *extra):
        with mock.patch.object(R, "detect_target_platform", return_value="Linux"), \
                mock.patch.object(R, "run_scheduler", return_value=0) as scheduler:
            rc, out = self.invoke(path, *extra)
        self.assertEqual(rc, 0, out)
        return scheduler.call_args.args[0]

    @contextlib.contextmanager
    def no_operations(self):
        # Reads of the config are allowed. Every operational entry point must stay unused.
        with contextlib.ExitStack() as stack:
            for obj, names in (
                (R, ("detect_target_platform", "_detect_platform_cached", "run_scheduler",
                     "_build_asset_item", "_env_item", "_skip_satisfied", "_ensure_venv",
                     "_compose_exec_actions", "_run_artifacts", "_sh")),
                (R.Exec, ("run", "push", "out", "ok")),
                (R.Task, ("launch",)),
                (R.AssetTask, ("run",)),
                (R.EnvTask, ("run",)),
                (subprocess, ("run", "Popen", "call", "check_call", "check_output")),
                (tempfile, ("TemporaryDirectory", "NamedTemporaryFile", "TemporaryFile", "mkdtemp")),
                (Path, ("write_text", "write_bytes", "mkdir", "touch")),
                (os, ("system", "mkdir", "makedirs")),
            ):
                for name in names:
                    stack.enter_context(mock.patch.object(
                        obj, name, side_effect=AssertionError(f"unexpected operation: {name}")))
            yield

    def steps(self) -> dict:
        return {name: {"type": "step", "cmd": f"echo {name} >> events"}
                for name in ("check", "build", "smoke")}

    def test_build_only_has_no_implicit_prerequisites_or_unselected_checks_hooks(self):
        assets = self.steps()
        assets["check"].update({"skip-if": "echo unchecked >> events; false",
                                 "hooks": {"pre": "echo unselected-hook >> events"}})
        assets["smoke"]["cmd"] = "echo ${UNSELECTED_MISSING_VARIABLE}"
        assets["smoke"]["exec"] = {"py-path": "unselected-missing-helper.py"}
        path = self.config(assets)
        rc, out = self.execute(path, "--steps", "build")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.dir / "events").read_text(), "build\n")
        self.assertNotIn("UNSELECTED_MISSING_VARIABLE", out)
        self.assertNotIn("(step) check", out)
        self.assertNotIn("(step) smoke", out)

    def test_reversed_selection_and_repeated_ids_execute_in_user_order(self):
        path = self.config(self.steps())
        rc, out = self.execute(path, "--steps", "smoke,build", "--steps", "check", "build")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.dir / "events").read_text(), "smoke\nbuild\ncheck\nbuild\n")

    def test_comma_repeated_and_separate_argv_cli_forms(self):
        path = self.config(self.steps())
        for args in (("--steps", "smoke,build"),
                     ("--steps", "smoke", "--steps", "build"),
                     ("--steps", "smoke", "build")):
            with self.subTest(args=args):
                tracks = self.tasks(path, *args)
                self.assertEqual([t.name for t in tracks[0].queue], ["smoke", "build"])

    def test_exact_argv_id_wins_over_delimiter_splitting(self):
        path = self.config({name: {"type": "step", "cmd": "true"}
                            for name in ("a", "b", "a b", "a,b", " a,b ")})
        for value in ("a b", "a,b", " a,b "):
            with self.subTest(value=value):
                tasks = self.tasks(path, "--steps", value)[0].queue
                self.assertEqual([t.name for t in tasks], [value])
        tasks = self.tasks(path, "--steps", "a", "b")[0].queue
        self.assertEqual([t.name for t in tasks], ["a", "b"])

    def test_comma_lists_preserve_spaces_within_ids(self):
        path = self.config({name: {"type": "step", "cmd": "true"}
                            for name in ("a b", "c d")})
        tasks = self.tasks(path, "--steps", "a b, c d", "--steps", "a b")[0].queue
        self.assertEqual([t.name for t in tasks], ["a b", "c d", "a b"])

    def test_unknown_whitespace_token_never_selects_other_assets(self):
        path = self.config(self.steps())
        with self.no_operations():
            rc, out = self.invoke(path, "--steps", "smoke build")
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown asset ID 'smoke build'", out)

    def test_ambiguous_whole_id_never_falls_back_to_split_ids(self):
        a = self.config({name: {"type": "step", "cmd": "true"} for name in ("a", "b", "a,b")})
        b = self.config({"a,b": {"type": "step", "cmd": "true"}}, "b.yaml")
        with self.no_operations():
            rc, out = self.invoke(a, "--assets", b, "--steps", "a,b")
        self.assertNotEqual(rc, 0)
        self.assertIn("ambiguous asset ID 'a,b'", out)

    def test_selection_accepts_every_asset_type(self):
        path = self.config({
            "file": {"type": "path", "source-body": "hello", "target-path": "out"},
            "pkg": {"type": "package", "system": "brew", "name": "cmake"},
            "repo": {"type": "repo", "git-source": "https://example.invalid/repo", "target-path": "repo"},
            "build": {"type": "step", "cmd": "true"},
        })
        tasks = self.tasks(path, "--steps", "repo,file,build,pkg")[0].queue
        self.assertEqual([(t.name, t.kind) for t in tasks],
                         [("repo", "repo"), ("file", "path"), ("build", "step"), ("pkg", "package")])

    def test_unknown_id_fails_before_any_probe_or_effect(self):
        path = self.config(self.steps())
        with self.no_operations():
            rc, out = self.invoke(path, "--steps", "build,missing", "--host", "offline.invalid")
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown asset ID 'missing'", out)

    def test_empty_cli_selection_is_an_error(self):
        path = self.config(self.steps())
        for value in ("", " , "):
            with self.no_operations():
                rc, out = self.invoke(path, "--steps", value)
            self.assertNotEqual(rc, 0)
            self.assertIn("--steps requires at least one asset ID", out)

    def test_reserved_metadata_is_not_an_asset_or_skill_row(self):
        path = self.config({"default-envs": ["local"], "default-steps": ["build"],
                            "build": {"type": "step", "cmd": "true", "ai-hint": "build hint"}})
        assets = R.load_assets(path)
        self.assertEqual(list(assets), ["build"])
        self.assertEqual(R.key_line(assets, "build"), 6)
        skill = R.render_skill([path])
        self.assertIn("build hint", skill)
        self.assertNotIn("| default-envs |", skill)
        self.assertNotIn("| default-steps |", skill)

    def test_default_steps_and_explicit_replacement(self):
        path = self.config({"default-steps": ["smoke", "build"], **self.steps()})
        self.assertEqual([t.name for t in self.tasks(path)[0].render], ["smoke", "build"])
        self.assertEqual([t.name for t in self.tasks(path, "--steps", "check")[0].render], ["check"])

    def tagged(self) -> dict:
        return {"default-steps": ["tag:prep", "build"],
                "check": {"type": "step", "tag": "prep", "cmd": "true"},
                "lint": {"type": "step", "tag": ["prep", "style"], "cmd": "true"},
                "build": {"type": "step", "cmd": "true"},
                "only-ssh": {"type": "step", "tag": "style",
                             "environments": {"ssh": {"cmd": "true"}}}}

    def test_tag_selection_expands_in_declaration_order(self):
        path = self.config(self.tagged())
        self.assertEqual([t.name for t in self.tasks(path)[0].render], ["check", "lint", "build"])
        self.assertEqual([t.name for t in self.tasks(path, "--steps", "build,tag:style")[0].render],
                         ["build", "lint", "only-ssh"])

    def test_tag_does_not_make_an_env_scoped_asset_apply_everywhere(self):
        node = self.tagged()["only-ssh"]
        self.assertIsNone(R.resolve_spec("only-ssh", node, "local", "local", set(), "x.yaml"))
        self.assertIsNotNone(R.resolve_spec("only-ssh", node, "ssh", "ssh", set(), "x.yaml"))

    def test_unknown_or_malformed_tag_fails_before_operations(self):
        path = self.config(self.tagged())
        with self.no_operations():
            rc, out = self.invoke(path, "--steps", "tag:nope", "--env", "local")
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown tag 'tag:nope'", out)
        for bad in ("", " x", "a,b", 1, ["ok", ""]):
            with self.subTest(tag=bad):
                path = self.config({"a": {"type": "step", "tag": bad, "cmd": "true"}})
                with self.no_operations():
                    rc, out = self.invoke(path, "--env", "local")
                self.assertNotEqual(rc, 0)
                self.assertIn("'tag' must be", out)

    def test_tag_is_rejected_inside_env_sections(self):
        path = self.config({"a": {"type": "step", "cmd": "true",
                                  "environments": {"local": {"tag": "x"}}}})
        rc, out = self.invoke(path, "--env", "local")
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown key 'tag'", out)

    def test_no_defaults_preserves_declaration_and_file_order(self):
        a = self.config(self.steps())
        b = self.config({"extra": {"type": "step", "cmd": "true"}}, "b.yaml")
        self.assertEqual([t.name for t in self.tasks(a, "--assets", b)[0].render],
                         ["check", "build", "smoke", "extra"])

    def test_default_envs_and_explicit_target_overrides(self):
        path = self.config({"default-envs": ["vm"], **self.steps()},
                           environments={"vm": {"host": "offline.invalid", "container": "builder"}})
        tracks = self.tasks(path)
        self.assertEqual(tracks[0].label, "vm")
        self.assertEqual(tracks[0].env_task.host, "offline.invalid")
        self.assertEqual(R.SYS_VARS["RSRCTL_ENV"], "vm")
        for flags, label, host, container in (
            (("--env", "local"), "local", None, None),
            (("--host", "explicit.invalid"), "ssh", "explicit.invalid", None),
            (("--container", "explicit"), "local-docker", None, "explicit"),
            (("--host", "explicit.invalid", "--container", "explicit"),
             "ssh-docker", "explicit.invalid", "explicit"),
        ):
            with self.subTest(flags=flags):
                tr = self.tasks(path, *flags)[0]
                self.assertEqual(tr.label, label)
                self.assertEqual((tr.render[0].host, tr.render[0].container), (host, container))

    def test_remote_workdir_default_env_override_and_cli_precedence(self):
        path = self.config({"default-envs": ["vm"],
                            "build": {"type": "step", "cmd": "pwd"}},
                           vars={"RSRCTL_REMOTE_WORKDIR": "/vm/${RSRCTL_WORKDIR_NAME}"},
                           environments={"vm": {"host": "offline.invalid", "vars": {
                               "RSRCTL_REMOTE_WORKDIR": "/other/${RSRCTL_WORKDIR_NAME}"}}})
        tr = self.tasks(path)[0]
        build = tr.render[0]
        self.assertEqual(build.sysvars["RSRCTL_WORKDIR"], str(self.dir))
        self.assertEqual(build.sysvars["RSRCTL_REMOTE_WORKDIR"], "/other/" + self.dir.name)
        self.assertEqual(build.sysvars["RSRCTL_REMOTE_WORKDIR_NAME"], self.dir.name)
        self.assertEqual(build.spec["__cwd__"], "/other/" + self.dir.name)
        explicit = self.tasks(path, "--remote-workdir", "/explicit/new-name")[0].render[0]
        self.assertEqual(explicit.spec["__cwd__"], "/explicit/new-name")
        self.assertEqual(explicit.sysvars["RSRCTL_REMOTE_WORKDIR_NAME"], "new-name")

    def test_root_system_defaults_resolve_after_workdir_and_enable_check(self):
        marker = self.dir / "never-created"
        path = self.config({"build": {"type": "step", "cmd": f"touch {marker}"}},
                           vars={"RSRCTL_REMOTE_WORKDIR": "/vm/${RSRCTL_WORKDIR_NAME}",
                                 "RSRCTL_ARTIFACTS": "/tmp/${RSRCTL_WORKDIR_NAME}/artifacts",
                                 "RSRCTL_CHECK": "1"})
        rc, output = self.execute(path)
        self.assertEqual(rc, 1, output)
        self.assertFalse(marker.exists())
        self.assertIn("/vm/" + self.dir.name, output)
        self.assertIn("/tmp/" + self.dir.name + "/artifacts", output)
        self.assertIn("check: 1 item(s) need attention", output)

    def test_local_step_and_relative_target_use_local_or_remote_workdir(self):
        path = self.config({"default-envs": ["vm"],
                            "check": {"type": "step", "where": "local", "cmd": "pwd"},
                            "link": {"type": "path", "source-body": "x", "target-path": "config"}},
                           environments={"vm": {"host": "offline.invalid"}})
        tr = self.tasks(path, "--remote-workdir", "/vm/checkout")[0]
        self.assertEqual(tr.render[0].spec["__cwd__"], str(self.dir))
        from resurrectool import Ctx, Exec, FS, Target, _resolve_target_path
        fs = FS(Exec(Target(host="offline.invalid")))
        self.assertEqual(_resolve_target_path(fs, Ctx(workdir=str(self.dir),
                                                      remote_workdir="/vm/checkout"), "config"),
                         "/vm/checkout/config")

    def test_empty_defaults_are_distinct_from_missing(self):
        path = self.config({"default-steps": [], **self.steps()})
        self.assertEqual(self.tasks(path)[0].render, [])
        self.assertEqual([t.name for t in self.tasks(path, "--steps", "build")[0].render], ["build"])
        path = self.config({"default-envs": [], **self.steps()})
        with self.no_operations():
            rc, out = self.invoke(path)
        self.assertEqual(rc, 0, out)
        self.assertIn("No target environments selected", out)
        self.assertEqual(self.tasks(path, "--env", "local")[0].label, "local")

    def test_explicit_empty_env_is_rejected_before_operations(self):
        path = self.config({"default-envs": [], **self.steps()})
        for value in ("", ",", " , \t , "):
            for flags in ((), ("--host", "offline.invalid"), ("--container", "builder"),
                          ("--env", "local"), ("--plan",),
                          ("--host", "offline.invalid", "--plan")):
                with self.subTest(value=value, flags=flags), self.no_operations():
                    rc, out = self.invoke(path, *flags, "--env", value)
                self.assertNotEqual(rc, 0)
                self.assertIn("--env requires at least one environment ID per occurrence", out)
                self.assertNotIn("No target environments selected", out)

    def test_malformed_defaults_fail_even_when_overridden(self):
        for key in R.ASSET_DEFAULTS:
            for value in (None, "build", 1, {}, [1], [True], [None], [""], [" build "]):
                with self.subTest(key=key, value=value):
                    path = self.config({key: value, **self.steps()})
                    with self.no_operations():
                        rc, out = self.invoke(path, "--steps", "build", "--env", "local")
                    self.assertNotEqual(rc, 0)
                    self.assertIn(f"assets.{key} must be a list", out)

    def test_unknown_default_ids_fail_even_when_overridden(self):
        for key in R.ASSET_DEFAULTS:
            with self.subTest(key=key):
                path = self.config({key: ["missing"], **self.steps()})
                with self.no_operations():
                    rc, out = self.invoke(path, "--steps", "build", "--env", "local")
                self.assertNotEqual(rc, 0)
                self.assertIn("unknown", out)
                self.assertIn("'missing'", out)

    def test_conflicting_multifile_defaults_fail_before_operations(self):
        for key, left, right in (("default-steps", ["a"], ["b"]),
                                 ("default-envs", ["local"], [])):
            with self.subTest(key=key):
                a = self.config({key: left, "a": {"type": "step", "cmd": "true"}})
                b = self.config({key: right, "b": {"type": "step", "cmd": "true"}}, "b.yaml")
                with self.no_operations():
                    rc, out = self.invoke(a, "--assets", b, "--plan")
                self.assertNotEqual(rc, 0)
                self.assertIn(f"conflicting assets.{key}", out)
                self.assertIn(a, out)
                self.assertIn(b, out)

    def test_matching_multifile_defaults_are_one_global_selection(self):
        a = self.config({"default-steps": ["b", "a"], "a": {"type": "step", "cmd": "true"}})
        b = self.config({"default-steps": ["b", "a"], "b": {"type": "step", "cmd": "true"}}, "b.yaml")
        self.assertEqual([t.name for t in self.tasks(a, "--assets", b)[0].render], ["b", "a"])

    def test_multifile_ambiguous_selected_id_fails_but_legacy_all_is_allowed(self):
        a = self.config({"a": {"type": "step", "cmd": "true"}})
        b = self.config({"a": {"type": "step", "cmd": "true"}}, "b.yaml")
        self.assertEqual([t.file for t in self.tasks(a, "--assets", b)[0].render], [a, b])
        with self.no_operations():
            rc, out = self.invoke(a, "--steps", "a", "--assets", b)
        self.assertNotEqual(rc, 0)
        self.assertIn("ambiguous asset ID 'a'", out)
        self.assertIn(a, out)
        self.assertIn(b, out)

    def test_interleaved_files_preserve_execution_report_order_and_per_file_vars(self):
        a = self.config({name: {"type": "step", "cmd": "echo ${RSRCTL_ASSETS_NAME}:%s >> events" % name}
                         for name in ("a1", "a2")}, "a.yaml")
        b = self.config({"b": {"type": "step", "cmd": "echo ${RSRCTL_ASSETS_NAME}:b >> events"}}, "b.yaml")
        rc, out = self.execute(a, "--steps", "a2", "--assets", b, "--steps", "b,a1")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.dir / "events").read_text(), "a.yaml:a2\nb.yaml:b\na.yaml:a1\n")
        matrix = out.split("legend:")[0]
        self.assertLess(matrix.index("(step) a2"), matrix.index("(step) b"))
        self.assertLess(matrix.index("(step) b"), matrix.index("(step) a1"))
        self.assertEqual(matrix.count("1 assets (a.yaml)"), 2)

    def test_checks_still_all_precede_actions(self):
        assets = self.steps()
        for name, spec in assets.items():
            spec["skip-if"] = f"echo probe-{name} >> events; false"
        path = self.config(assets)
        rc, out = self.execute(path, "--steps", "smoke,build")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.dir / "events").read_text(), "probe-smoke\nprobe-build\nsmoke\nbuild\n")

    def test_real_local_failure_propagates_and_halts_later_action(self):
        assets = self.steps()
        assets["build"]["cmd"] = "exit 7"
        path = self.config(assets)
        rc, out = self.execute(path, "--steps", "build,smoke")
        self.assertEqual(rc, 1, out)
        self.assertIn("step failed (7)", out)
        self.assertFalse((self.dir / "events").exists())

    def test_broken_check_fails_and_prevents_actions(self):
        assets = self.steps()
        assets["build"] = {"type": "step", "cmd-path": "does-not-exist.sh"}
        path = self.config(assets)
        for flags in ((), ("--check",)):
            with self.subTest(flags=flags):
                rc, out = self.execute(path, "--steps", "smoke,build", *flags)
                self.assertEqual(rc, 1, out)
                self.assertIn("cmd-path missing", out)
                self.assertFalse((self.dir / "events").exists())

    def test_worker_check_exception_cannot_report_success(self):
        path = self.config({"build": {"type": "step", "cmd": "true",
                                      "pre-hook": "invalid legacy hook"}})
        for flags in ((), ("--check",)):
            with self.subTest(flags=flags):
                rc, out = self.execute(path, "--steps", "build", *flags)
                self.assertEqual(rc, 1, out)
                self.assertIn("FAILED", out)
                self.assertNotIn("check: all ok", out)
                if flags:
                    self.assertIn("check: 1 item(s) need attention", out)

    def test_static_plan_has_zero_operations_and_does_not_interpolate_secrets(self):
        marker = self.dir / "must-not-exist"
        path = self.config({
            "default-envs": ["vm"], "default-steps": ["build"],
            "build": {"type": "step", "cmd": "echo ${PLAN_TOKEN} $PLAN_TOKEN",
                      "skip-if": f"touch {shlex.quote(str(marker))}",
                      "hooks": {"pre": "echo ${PLAN_TOKEN}"},
                      "exec": {"py-venv": str(self.dir / "venv"), "py-dependencies": ["example"]}},
            "unselected": {"type": "step", "cmd": "UNSELECTED-COMMAND"},
        }, environments={"vm": {"host": "${PLAN_HOST}", "container": "builder", "container-user": "user",
                                 "compose-file": "missing-compose.yaml"}},
           vars={"PLAN_HOST": "offline.invalid", "PLAN_TOKEN": "YAML-SECRET"},
           exec={"py-path": "not-read-or-executed.py"})
        for flags in ((), ("--env", "local")):
            with self.subTest(flags=flags), self.no_operations(), \
                    mock.patch.dict(os.environ, {"PLAN_TOKEN": "ENV-SECRET"}):
                rc, out = self.invoke(path, "--plan", "-D", "PLAN_TOKEN:CLI-SECRET", *flags)
            self.assertEqual(rc, 0, out)
            self.assertIn("1. build (step)", out)
            self.assertIn("echo ${PLAN_TOKEN} $PLAN_TOKEN", out)
            for secret in ("CLI-SECRET", "ENV-SECRET", "YAML-SECRET", "UNSELECTED-COMMAND"):
                self.assertNotIn(secret, out)
            if not flags:
                self.assertIn("offline.invalid :: container:builder", out)
                self.assertIn("platform: unknown (not probed)", out)
                self.assertIn("container-user: user", out)
                self.assertIn("compose configured (not inspected or run)", out)
        self.assertFalse(marker.exists())
        self.assertFalse((self.dir / "venv").exists())

    def test_remote_platform_only_plan_is_conditional_not_a_detected_result(self):
        path = self.config({"build": {"type": "step", "environments": {
            "ssh": {"Linux": {"cmd": "linux-command ${RUNTIME_ONLY}"},
                    "Darwin": {"cmd": "mac-command"}}}}})
        with self.no_operations():
            rc, out = self.invoke(path, "--plan", "--host", "offline.invalid")
        self.assertEqual(rc, 0, out)
        self.assertIn("platform: unknown (not probed)", out)
        self.assertIn("if platform=Linux (unverified)", out)
        self.assertIn("if platform=Darwin (unverified)", out)
        self.assertIn("linux-command ${RUNTIME_ONLY}", out)
        self.assertIn("mac-command", out)
        self.assertIn("required-field validation is deferred", out)

    def test_identical_platform_previews_collapse_without_operations(self):
        for spec in (
            {"type": "step", "cmd": "common-command ${RUNTIME_ONLY}"},
            {"type": "step", "environments": {"default": {
                "Linux": {"cmd": "common-command ${RUNTIME_ONLY}"},
                "Darwin": {"cmd": "common-command ${RUNTIME_ONLY}"}}}},
        ):
            path = self.config({"build": spec})
            for flags in (("--host", "offline.invalid"), ("--container", "builder")):
                with self.subTest(spec=spec, flags=flags), self.no_operations():
                    rc, out = self.invoke(path, "--plan", *flags)
                self.assertEqual(rc, 0, out)
                self.assertEqual(out.count("common-command ${RUNTIME_ONLY}"), 1)
                self.assertIn("common preview for Linux/Darwin (platform unverified)", out)
                self.assertIn("platform: unknown (not probed)", out)
                self.assertIn("required-field validation is deferred", out)
                self.assertNotIn("if platform=", out)

    def test_platform_var_differences_keep_conditional_previews(self):
        path = self.config({"build": {"type": "step", "cmd": "echo ${PLATFORM_VAR}",
                                      "environments": {"ssh": {
                                          "Linux": {"vars": {"PLATFORM_VAR": "linux-value"}},
                                          "Darwin": {"vars": {"PLATFORM_VAR": "mac-value"}}}}}})
        with self.no_operations():
            rc, out = self.invoke(path, "--plan", "--host", "offline.invalid")
        self.assertEqual(rc, 0, out)
        self.assertIn("if platform=Linux (unverified)", out)
        self.assertIn("if platform=Darwin (unverified)", out)
        self.assertNotIn("common preview", out)
        self.assertNotIn("linux-value", out)
        self.assertNotIn("mac-value", out)

    def test_identical_na_platform_previews_collapse(self):
        path = self.config({"build": {"type": "step", "environments": {
            "local": {"cmd": "local-only-command"}}}})
        with self.no_operations():
            rc, out = self.invoke(path, "--plan", "--host", "offline.invalid")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("n/a for this environment"), 1)
        self.assertIn("platform: unknown (not probed)", out)
        self.assertNotIn("local-only-command", out)

    def test_plan_order_matches_execution_selection_across_files(self):
        a = self.config(self.steps())
        b = self.config({"extra": {"type": "step", "cmd": "true"}}, "b.yaml")
        with self.no_operations():
            rc, out = self.invoke(a, "--steps", "smoke", "--assets", b,
                                  "--steps", "extra,build", "--plan")
        self.assertEqual(rc, 0, out)
        self.assertLess(out.index("1. smoke (step)"), out.index("2. extra (step)"))
        self.assertLess(out.index("2. extra (step)"), out.index("3. build (step)"))
        self.assertNotIn(". check (step)", out)

    def test_plan_and_check_are_incompatible(self):
        path = self.config(self.steps())
        with self.no_operations():
            rc, out = self.invoke(path, "--plan", "--check")
        self.assertEqual(rc, 2, out)
        self.assertIn("not allowed with argument", out)

    # ---- features relied on by multi-file personal setups (generic, no docker/ssh) ----

    def test_remote_workdir_default_resolves_through_custom_var_chain(self):
        path = self.config({"default-envs": ["vm"], "build": {"type": "step", "cmd": "pwd"}},
                           vars={"BASE_ROOT": "/base/${RSRCTL_WORKDIR_NAME}-root",
                                 "REMOTE_ROOT": "${BASE_ROOT}/nested",
                                 "RSRCTL_REMOTE_WORKDIR": "${REMOTE_ROOT}/${RSRCTL_WORKDIR_NAME}"},
                           environments={"vm": {"host": "offline.invalid"}})
        build = self.tasks(path)[0].render[0]
        expected = f"/base/{self.dir.name}-root/nested/{self.dir.name}"
        self.assertEqual(build.sysvars["RSRCTL_REMOTE_WORKDIR"], expected)
        self.assertEqual(build.spec["__cwd__"], expected)
        overridden = self.tasks(path, "-D", "REMOTE_ROOT=/elsewhere")[0].render[0]
        self.assertEqual(overridden.sysvars["RSRCTL_REMOTE_WORKDIR"], "/elsewhere/" + self.dir.name)

    def test_container_name_derives_from_custom_var_chain_and_define(self):
        path = self.config({"default-envs": ["box"], "build": {"type": "step", "cmd": "pwd"}},
                           vars={"ITEM_NAME": "${RSRCTL_WORKDIR_NAME}",
                                 "BOX_NAME": "box-${ITEM_NAME}"},
                           environments={"box": {"host": "offline.invalid",
                                                 "container": "${BOX_NAME}"}})
        tr = self.tasks(path)[0]
        self.assertEqual(tr.env_task.container, "box-" + self.dir.name)
        self.assertEqual(tr.render[0].container, "box-" + self.dir.name)
        tr = self.tasks(path, "-D", "ITEM_NAME=other")[0]
        self.assertEqual(tr.env_task.container, "box-other")

    def test_global_sh_body_helpers_reach_skip_if_exec_sh_code(self):
        ran, skipped = self.dir / "ran", self.dir / "skipped-ran"
        path = self.config({
            "needs-fix": {"type": "step", "cwd": str(self.dir),
                          "skip-if__exec-sh-code": "has_cmds sh definitely-missing-cmd-xyz",
                          "exec-sh-code": f"has_cmds sh && touch {ran}"},
            "already-ok": {"type": "step", "cwd": str(self.dir),
                           "skip-if__exec-sh-code": "has_cmds sh",
                           "cmd": f"touch {skipped}"}},
            exec={"sh-body": 'has_cmds() { for c in "$@"; do command -v "$c" >/dev/null 2>&1 '
                             '|| return 1; done; }\n'})
        rc, out = self.execute(path)
        self.assertEqual(rc, 0, out)
        self.assertTrue(ran.exists(), out)
        self.assertFalse(skipped.exists(), out)

    def test_skip_if_exec_py_code_with_py_path_module(self):
        helper = self.dir / "helper.py"
        helper.write_text("from pathlib import Path\n\n"
                          "def done(p):\n    return Path(p).exists()\n\n"
                          "def make(p):\n    Path(p).write_text('x')\n")
        target, other = self.dir / "made", self.dir / "present"
        other.write_text("already")
        path = self.config({
            "make": {"type": "step", "cwd": str(self.dir),
                     "skip-if__exec-py-code": "0 if done(TARGET) else 1",
                     "exec-py-code": "make(TARGET)"},
            "keep": {"type": "step", "cwd": str(self.dir),
                     "skip-if__exec-py-code": "0 if done(OTHER) else 1",
                     "exec-py-code": "make(OTHER)"}},
            vars={"TARGET": str(target), "OTHER": str(other)},
            exec={"py-path": "helper.py"})
        rc, out = self.execute(path)
        self.assertEqual(rc, 0, out)
        self.assertEqual(target.read_text(), "x")
        self.assertEqual(other.read_text(), "already")
        rc, out = self.execute(path, "--check")
        self.assertEqual(rc, 0, out)

    # ---- secrets: `NAME: secret()` delivered by name, never substituted or printed ----

    SECRET = "s3cr3t-Value-42"

    def secret_env(self, **extra):
        return mock.patch.dict(os.environ, {"TOK": self.SECRET, **extra})

    def test_secret_reaches_opted_in_shell_and_python_steps_and_is_masked(self):
        path = self.config({
            "sh": {"type": "step", "cwd": str(self.dir), "secrets": ["TOK"],
                   "cmd": 'test "$TOK" = "$EXPECTED" && echo "leak:$TOK"'},
            "py": {"type": "step", "cwd": str(self.dir), "secrets": ["TOK"],
                   "skip-if__exec-py-code": "1", "exec-py-code": "check()"}},
            vars={"TOK": "secret()", "PLAIN": "x"},
            exec={"py-body": "def check():\n    import os\n"
                             f"    return 0 if os.environ.get('TOK') == {self.SECRET!r} "
                             "and 'TOK' not in globals() else 1\n"})
        with self.secret_env(EXPECTED=self.SECRET):
            rc, out = self.execute(path)
        self.assertEqual(rc, 0, out)
        self.assertNotIn(self.SECRET, out)
        self.assertIn("leak:***", out)
        self.assertIn("*** (secret, from environment)", out)

    def test_secret_alias_reads_another_local_env_var(self):
        path = self.config({"sh": {"type": "step", "cwd": str(self.dir), "secrets": ["TOK"],
                                   "cmd": f'test "$TOK" = "{self.SECRET}"'}},
                           vars={"TOK": "secret(OTHER_SRC)"})
        with mock.patch.dict(os.environ, {"OTHER_SRC": self.SECRET}):
            os.environ.pop("TOK", None)
            rc, out = self.execute(path)
        self.assertEqual(rc, 0, out)
        self.assertIn("from $OTHER_SRC", out)

    def test_missing_secret_fails_only_for_selected_assets(self):
        path = self.config({"needs": {"type": "step", "secrets": ["TOK"], "cmd": "true"},
                            "plain": {"type": "step", "cwd": str(self.dir), "cmd": "true"}},
                           vars={"TOK": "secret()"})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOK", None)
            rc, out = self.execute(path, "--steps", "needs")
            self.assertNotEqual(rc, 0, out)
            self.assertIn("needs secret(s) TOK", out)
            rc, out = self.execute(path, "--steps", "plain")
            self.assertEqual(rc, 0, out)
            self.assertIn(".. not set (secret, export TOK) ..", out)

    def test_secret_misuse_is_rejected(self):
        cases = {
            "substituted": ({"a": {"type": "step", "cmd": "echo ${TOK}"}}, {"TOK": "secret()"}, {},
                            "cannot be substituted"),
            "via var": ({"a": {"type": "step", "cmd": "echo ${X}"}}, {"TOK": "secret()", "X": "${TOK}"}, {},
                        "cannot be substituted"),
            "undeclared": ({"a": {"type": "step", "cmd": "true", "secrets": ["NOPE"]}}, {"TOK": "secret()"}, {},
                           "not declared"),
            "asset vars": ({"a": {"type": "step", "cmd": "true", "vars": {"TOK": "secret()"}}}, {}, {},
                           "file-level"),
        }
        for name, (assets, vars_, envs, needle) in cases.items():
            with self.subTest(name), self.secret_env():
                rc, out = self.execute(self.config(assets, vars=vars_))
                self.assertNotEqual(rc, 0, out)
                self.assertIn(needle, out)
                self.assertNotIn(self.SECRET, out)
        with self.secret_env():
            rc, out = self.execute(self.config({"a": {"type": "step", "cmd": "true"}},
                                               vars={"TOK": "secret()"}), "-D", "TOK=x")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("environment only", out)

    def test_secret_delivery_never_puts_the_value_in_argv(self):
        user = dict(container_user="dev")
        with self.secret_env():
            local_docker = R.Exec(R.Target(container="box", **user), ["TOK"])
            ssh = R.Exec(R.Target(host="vm.invalid"), ["TOK"])
            ssh_docker = R.Exec(R.Target(host="vm.invalid", container="box", **user), ["TOK"])
            for ex in (local_docker, ssh, ssh_docker):
                self.assertNotIn(self.SECRET, ex.wrap("git fetch"))
            self.assertIn("docker exec -i -u dev -e TOK box", local_docker.wrap("x"))
            self.assertIsNone(local_docker.stdin())
            for ex in (ssh, ssh_docker):
                self.assertIn("IFS= read -r TOK; export TOK;", ex.wrap("x"))
                self.assertEqual(ex.stdin("payload"), self.SECRET + "\npayload")
            self.assertIn("-e TOK box", ssh_docker.wrap("x"))
            self.assertNotIn("-e TOK", ssh.wrap("x"))
            with mock.patch.object(R, "_run_owned",
                                   return_value=subprocess.CompletedProcess("", 0, "", "")) as run:
                ssh_docker.run("python3 -", input_text="print(1)", timeout=120, capture=False)
            cmd, kwargs = run.call_args.args[0], run.call_args.kwargs
            self.assertNotIn(self.SECRET, cmd)
            self.assertEqual(kwargs["input_text"], self.SECRET + "\nprint(1)")

    def test_secret_delivered_through_a_real_shell_read(self):
        # Exercise the ssh-side `read` + export exactly as wrap() builds it, minus ssh itself.
        with self.secret_env():
            ex = R.Exec(R.Target(host="vm.invalid"), ["TOK"])
            remote = shlex.split(ex.wrap('test "$TOK" = ' + shlex.quote(self.SECRET) + ' && cat'))[-1]
            p = subprocess.run(["sh", "-c", remote], input=ex.stdin("rest-of-stdin\n"),
                               text=True, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "rest-of-stdin\n")
