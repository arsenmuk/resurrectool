"""Unit tests for the resurrectool v2 core subsystems:
platform detection, the exec engine (PyInlineParser / composition / rc mapping /
bundle paths), and the system-var model. These prove the redesign's foundational
layers independent of the (in-progress) asset/scheduler transform."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import resurrectool as R


class TestPlatformDetection(unittest.TestCase):
    def test_linux(self):
        self.assertEqual(R.detect_platform("Linux"), "Linux")

    def test_linux_uname_variants(self):
        # `uname -s` on ubuntu is exactly "Linux"; tolerate trailing whitespace/newline
        self.assertEqual(R.detect_platform("Linux\n"), "Linux")
        self.assertEqual(R.detect_platform("  Linux  "), "Linux")

    def test_darwin(self):
        self.assertEqual(R.detect_platform("Darwin"), "Darwin")
        self.assertEqual(R.detect_platform("Darwin\n"), "Darwin")

    def test_unsupported(self):
        for bad in ("Windows", "FreeBSD", "", "   ", "SunOS"):
            with self.assertRaises(ValueError):
                R.detect_platform(bad)

    def test_local_matches_running_host(self):
        import platform
        self.assertEqual(R.detect_platform(platform.system()),
                         "Darwin" if sys.platform == "darwin" else "Linux")


class TestPyInlineParser(unittest.TestCase):
    def test_imports_and_defs(self):
        imps, fns = R.PyInlineParser.parse(
            "import os\nfrom sys import argv\n\ndef f(a):\n    return a\n")
        self.assertEqual(imps, ["import os", "from sys import argv"])
        self.assertEqual([f.name for f in fns], ["f"])
        self.assertIn("return a", fns[0].source)

    def test_multiline_signature(self):
        imps, fns = R.PyInlineParser.parse("def g(a,\n      b):\n    return a + b\n")
        self.assertEqual(fns[0].name, "g")
        self.assertIn("b):", fns[0].signature)

    def test_reject_toplevel_statement(self):
        with self.assertRaises(R.PyInlineError):
            R.PyInlineParser.parse("x = 1\n")

    def test_reject_stray_indent(self):
        with self.assertRaises(R.PyInlineError):
            R.PyInlineParser.parse("    print('x')\n")

    def test_comments_and_blanks_ignored(self):
        imps, fns = R.PyInlineParser.parse("# a comment\n\nimport os\n")
        self.assertEqual(imps, ["import os"])
        self.assertEqual(fns, [])


class TestExecCompose(unittest.TestCase):
    def test_override_last_tier_wins(self):
        src, venv, deps = R.compose_python(
            [R.ExecBlock(py_body="import os\n\ndef has(c):\n    return 0\n"),
             R.ExecBlock(py_body="def has(c):\n    return 1\n")], lambda p: "")
        self.assertEqual(src.count("def has(c):"), 1)
        self.assertIn("return 1", src)
        self.assertNotIn("return 0", src)
        self.assertIn("import os", src)
        self.assertIsNone(venv)

    def test_signature_mismatch_errors(self):
        with self.assertRaises(R.ExecComposeError):
            R.compose_python(
                [R.ExecBlock(py_body="def has(c):\n    return 0\n"),
                 R.ExecBlock(py_body="def has(c, x):\n    return 0\n")], lambda p: "")

    def test_single_venv_ok(self):
        _src, venv, deps = R.compose_python(
            [R.ExecBlock(py_venv="/v", py_dependencies=["requests"]),
             R.ExecBlock(py_body="def f():\n    return 0\n")], lambda p: "")
        self.assertEqual(venv, "/v")
        self.assertEqual(deps, ["requests"])

    def test_venv_conflict_errors(self):
        with self.assertRaises(R.ExecComposeError):
            R.compose_python(
                [R.ExecBlock(py_venv="/a", py_dependencies=["x"]),
                 R.ExecBlock(py_venv="/b", py_dependencies=["y"])], lambda p: "")

    def test_deps_without_venv_errors(self):
        with self.assertRaises(R.ExecComposeError):
            R.compose_python([R.ExecBlock(py_dependencies=["x"])], lambda p: "")

    def test_py_path_collected(self):
        src, _v, _d = R.compose_python(
            [R.ExecBlock(py_path="helpers.py")],
            lambda p: "def helper():\n    return 0\n")
        self.assertIn("def helper():", src)

    def test_shell_compose_concat_order(self):
        sh = R.compose_shell(
            [R.ExecBlock(sh_body="f() { echo a; }"),
             R.ExecBlock(sh_body="g() { echo b; }")], lambda p: "")
        self.assertLess(sh.index("f()"), sh.index("g()"))


class TestRcMapping(unittest.TestCase):
    def _run(self, module_src, action, glbls=None):
        prog = R.build_python_program(module_src, action, glbls or {})
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write(prog)
            name = fh.name
        try:
            return subprocess.run([sys.executable, name],
                                  capture_output=True).returncode
        finally:
            Path(name).unlink()

    def test_falsy_success(self):
        self.assertEqual(self._run("def f():\n    return 0\n", "f()"), 0)
        self.assertEqual(self._run("def f():\n    return None\n", "f()"), 0)
        self.assertEqual(self._run("def f():\n    return []\n", "f()"), 0)

    def test_truthy_failure(self):
        self.assertEqual(self._run("def f():\n    return ['missing']\n", "f()"), 1)
        self.assertEqual(self._run("def f():\n    return True\n", "f()"), 0)  # True -> 0
        self.assertEqual(self._run("def f():\n    return False\n", "f()"), 1)

    def test_int_used_directly(self):
        self.assertEqual(self._run("def f():\n    return 3\n", "f()"), 3)

    def test_exception_is_failure(self):
        self.assertEqual(self._run("def f():\n    raise RuntimeError('x')\n", "f()"), 1)

    def test_vars_injected_as_globals(self):
        rc = self._run("def check():\n    return 0 if LLVM_VERSION == '21' else 1\n",
                       "check()", {"LLVM_VERSION": "21"})
        self.assertEqual(rc, 0)


class TestBundlePaths(unittest.TestCase):
    def setUp(self):
        R.set_system_vars(workdir="/tmp/work/myproject")

    def test_hash_stable_and_short(self):
        h1 = R.bundle_hash("print(1)\n")
        h2 = R.bundle_hash("print(1)\n")
        h3 = R.bundle_hash("print(2)\n")
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)
        self.assertEqual(len(h1), 16)

    def test_segments_full(self):
        segs = R.bundle_dir_segments("ssh-docker", "dev-vm", "Linux", "build")
        self.assertEqual(segs, ["myproject", "ssh-docker", "dev-vm", "Linux", "build"])

    def test_segments_env_name_equals_type_dropped(self):
        segs = R.bundle_dir_segments("local", "local", "Darwin", "")
        self.assertEqual(segs, ["myproject", "local", "Darwin"])


class TestSystemVars(unittest.TestCase):
    def test_cli_backed_and_derived_lists_disjoint(self):
        self.assertFalse(set(R.SYS_ARG_VARS) & set(R.SYS_DERIVED_VARS))

    def test_defaults_seeded(self):
        R.set_system_vars()
        merged = {**R.SYS_DEFAULTS, **R.SYS_VARS}
        self.assertEqual(merged["RSRCTL_ARTIFACTS"], R.DEFAULT_ARTIFACTS)
        self.assertEqual(merged["RSRCTL_CHECK"], "0")

    def test_cli_wins_over_global_default(self):
        # global vars provides a default; the CLI arg overrides it
        R.set_system_vars(artifacts="/cli/art",
                          global_defaults={"RSRCTL_ARTIFACTS": "/global/art"})
        self.assertEqual(R.SYS_VARS["RSRCTL_ARTIFACTS"], "/cli/art")

    def test_global_default_used_when_arg_absent(self):
        R.set_system_vars(global_defaults={"RSRCTL_ARTIFACTS": "/global/art"})
        self.assertEqual(R.SYS_VARS["RSRCTL_ARTIFACTS"], "/global/art")

    def test_flags_mapped(self):
        R.set_system_vars(yes=True, force_yeah=True, check=True, keep_docker=True)
        self.assertEqual(R.SYS_VARS["RSRCTL_YES"], "1")
        self.assertEqual(R.SYS_VARS["RSRCTL_FORCE_YEAH"], "1")
        self.assertEqual(R.SYS_VARS["RSRCTL_CHECK"], "1")
        self.assertEqual(R.SYS_VARS["RSRCTL_KEEP_DOCKER_ON_EXIT"], "1")

    def test_workdir_name_derived(self):
        R.set_system_vars(workdir="/a/b/myproject")
        self.assertEqual(R.SYS_VARS["RSRCTL_WORKDIR_NAME"], "myproject")

    def test_runtime_vars_layered(self):
        R.set_system_vars(workdir="/a/b/repo")
        R.set_runtime_vars(env_type="ssh", env_name="dev-vm", platform="Linux",
                           asset_name="build")
        self.assertEqual(R.SYS_VARS["RSRCTL_ENV_TYPE"], "ssh")
        self.assertEqual(R.SYS_VARS["RSRCTL_PLATFORM"], "Linux")
        self.assertEqual(R.SYS_VARS["RSRCTL_ASSET_NAME"], "build")

    def test_defines_reject_system_prefix(self):
        with self.assertRaises(SystemExit):
            R.parse_defines(["RSRCTL_HOST:evil"])


if __name__ == "__main__":
    unittest.main()


class TmpDir(unittest.TestCase):
    def setUp(self):
        import tempfile, os
        self.dir = tempfile.mkdtemp(prefix="rsrctl-v2-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def write(self, text):
        p = Path(self.dir) / "a.yaml"
        p.write_text(text)
        return str(p)

    def spec(self, text, env, env_type=None, platform="", asset="a"):
        p = self.write(text)
        doc = R._load_yaml(p)
        return R.resolve_spec(asset, doc["assets"][asset], env, env_type or env,
                              set(R._env_names_of(p)), p, platform=platform)


class TestNestedEnvironments(TmpDir):
    YAML = (
        "environments:\n"
        "  dev-vm: { host: me@vm }\n"
        "assets:\n"
        "  a:\n"
        "    type: path\n"
        "    local-source-path: base.conf\n"
        "    target-path: /default\n"
        "    environments:\n"
        "      local:\n"
        "        Darwin: { target-path: /mac }\n"
        "        Linux:  { target-path: /lin }\n"
        "      ssh: { delivery-method: symlink }\n"
        "      dev-vm: { target-path: /devvm }\n")

    def test_default_base_inherited(self):
        s = self.spec(self.YAML, "local-docker", "local-docker")
        self.assertEqual(s["target-path"], "/default")
        self.assertEqual(s["local-source-path"], "base.conf")

    def test_platform_refinement(self):
        s = self.spec(self.YAML, "local", "local", platform="Darwin")
        self.assertEqual(s["target-path"], "/mac")
        s = self.spec(self.YAML, "local", "local", platform="Linux")
        self.assertEqual(s["target-path"], "/lin")

    def test_env_type_field_and_inherit(self):
        s = self.spec(self.YAML, "ssh", "ssh")
        self.assertEqual(s["delivery-method"], "symlink")   # from ssh section
        self.assertEqual(s["target-path"], "/default")      # inherited from default

    def test_env_name_beats_type(self):
        # dev-vm is a declared ssh env; its section overrides target-path
        s = self.spec(self.YAML, "dev-vm", "ssh")
        self.assertEqual(s["target-path"], "/devvm")

    def test_na_when_no_match_no_default(self):
        y = ("assets:\n  a:\n    type: step\n    environments:\n"
             "      ssh: { cmd: 'echo hi' }\n")
        self.assertIsNone(self.spec(y, "local", "local"))
        self.assertIsNotNone(self.spec(y, "ssh", "ssh"))


class TestSkipIfPipeline(TmpDir):
    def _worker(self, task):
        import subprocess, tempfile, os
        d = tempfile.mkdtemp()
        res = os.path.join(d, "res.json")
        infile = os.path.join(d, "in.json")
        Path(infile).write_text(task.to_json())
        with open(infile) as fh:
            subprocess.run([str(R.VENV / "bin" / "python"), str(R.TOOL_DIR / "resurrectool.py"),
                            "run-task", "--result", res], stdin=fh,
                           capture_output=True)
        return R.Task.from_json(Path(res).read_text())

    def test_step_no_skipif_is_fix(self):
        t = R.AssetTask(name="s", kind="step", spec={"type": "step", "cmd": "true"}, base=self.dir)
        self.assertEqual(self._worker(t).state, R.FIX)

    def test_step_skipif_sh_rc0_is_ok(self):
        t = R.AssetTask(name="s", kind="step",
                        spec={"type": "step", "cmd": "true", "skip-if": "true"}, base=self.dir)
        res = self._worker(t)
        self.assertEqual(res.state, R.OK)              # satisfied skip-if -> ok
        self.assertIn("skip-if", res.detail)

    def test_step_skipif_sh_rc1_is_fix(self):
        t = R.AssetTask(name="s", kind="step",
                        spec={"type": "step", "cmd": "true", "skip-if": "false"}, base=self.dir)
        self.assertEqual(self._worker(t).state, R.FIX)

    def test_step_skipif_pyprogram(self):
        prog = R.build_python_program("", "0", {})           # rc 0 -> conditions met -> ok
        t = R.AssetTask(name="s", kind="step",
                        spec={"type": "step", "cmd": "true", "__skip_pyprogram__": prog},
                        base=self.dir)
        self.assertEqual(self._worker(t).state, R.OK)


class TestStepArtifacts(TmpDir):
    def test_exist_assert_pass_and_fail(self):
        ex = R.Exec(R.Target())
        good = os.path.join(self.dir, "present")
        Path(good).write_text("x")
        R._run_artifacts(ex, {"artifacts": [good]})          # no raise
        with self.assertRaises(RuntimeError):
            R._run_artifacts(ex, {"artifacts": [os.path.join(self.dir, "absent")]})

    def test_non_critical_missing_warns(self):
        ex = R.Exec(R.Target())
        # non-critical missing -> warn, no raise
        R._run_artifacts(ex, {"artifacts": [{os.path.join(self.dir, "absent"): {"critical": False}}]})

    def test_parse_size(self):
        self.assertEqual(R._parse_size("10"), 10)
        self.assertEqual(R._parse_size("1K"), 1024)
        self.assertEqual(R._parse_size("2M"), 2 * 1024**2)
        self.assertIsNone(R._parse_size("abc"))


class TestExecActionComposition(TmpDir):
    def test_py_action_composed_end_to_end(self):
        y = ("exec:\n  py-body: |\n    def have(cmds):\n        import shutil\n"
             "        return [c for c in cmds if shutil.which(c) is None]\n"
             "assets:\n  a:\n    type: step\n"
             "    exec-py-code: \"have(['sh'])\"\n")
        p = self.write(y)
        R.set_system_vars(workdir=self.dir)
        doc = R._load_yaml(p)
        spec = R.resolve_spec("a", doc["assets"]["a"], "local", "local", set(), p)
        assert spec is not None
        gexec = R.file_global_exec(p)
        R._compose_exec_actions("a", "step", spec, gexec, self.dir, {}, p, None)
        self.assertIn("__pyprogram__", spec)
        self.assertIn("def have(cmds):", spec["__pyprogram__"])
        self.assertNotIn("exec-py-code", spec)

    def test_timeout_parsing(self):
        self.assertEqual(R._parse_timeout("90s"), 90)
        self.assertEqual(R._parse_timeout("30m"), 1800)
        self.assertEqual(R._parse_timeout("2h"), 7200)
        self.assertIsNone(R._parse_timeout("nope"))


class TestMainProcessEval(unittest.TestCase):
    def _rc(self, module, action, glbls=None):
        prog = R.build_python_program(module, action, glbls or {})
        return R._eval_in_process(prog)

    def test_falsy_zero(self):
        self.assertEqual(self._rc("def f():\n    return []\n", "f()"), 0)

    def test_truthy_fail(self):
        self.assertEqual(self._rc("def f():\n    return ['x']\n", "f()"), 1)

    def test_int_direct(self):
        self.assertEqual(self._rc("def f():\n    return 7\n", "f()"), 7)

    def test_run_py_program_main_process(self):
        prog = R.build_python_program("def f():\n    return 0\n", "f()", {})
        r = R._run_py_program(R.Exec(R.Target()), prog, None, [], timeout=30,
                              main_process=True)
        self.assertEqual(r.returncode, 0)


class TestVenvProvision(TmpDir):
    def test_creates_venv_no_deps(self):
        ex = R.Exec(R.Target())
        venv = os.path.join(self.dir, "venv")
        R._ensure_venv(ex, venv, [])
        self.assertTrue(os.path.exists(os.path.join(venv, "bin", "python")))

    def test_run_under_venv_interpreter(self):
        ex = R.Exec(R.Target())
        venv = os.path.join(self.dir, "venv2")
        # a venv sets sys.prefix to the venv dir; compare resolved paths (macOS symlinks)
        prog = R.build_python_program(
            "import os, sys",
            "0 if os.path.realpath(sys.prefix) == os.path.realpath(%r) else 1" % venv, {})
        r = R._run_py_program(ex, prog, venv, [], timeout=60)
        self.assertEqual(r.returncode, 0)          # ran under the venv's python

    def test_deps_marker_idempotent(self):
        # a matching marker short-circuits the (network) install
        ex = R.Exec(R.Target())
        venv = os.path.join(self.dir, "venv3")
        R._ensure_venv(ex, venv, [])               # create the venv
        import hashlib
        digest = hashlib.sha256("\n".join(sorted(["pkg==1"])).encode()).hexdigest()[:16]
        Path(venv, ".rsrctl-deps").write_text(digest)
        R._ensure_venv(ex, venv, ["pkg==1"])       # marker matches -> no install attempted


class TestComposeOnly(TmpDir):
    def _envs(self, text):
        p = self.write(text)
        R.set_system_vars(workdir=self.dir)
        return R.load_environments([p])[0]

    def test_extra_paths_staged(self):
        Path(self.dir, "Dockerfile").write_text("FROM ubuntu\n")
        envs = self._envs(
            "environments:\n"
            "  builder:\n"
            "    container: c1\n"
            "    compose-body: 'services: {}'\n"
            "    compose-extra-paths: [ Dockerfile ]\n"
            "assets:\n  a:\n    type: step\n    cmd: 'true'\n")
        e = envs["builder"]
        self.assertEqual(len(e.compose_extra_paths), 1)
        files = R._env_asset_files(e)
        self.assertTrue(any(f.endswith("Dockerfile") for f in files))

    def test_extra_paths_requires_compose(self):
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  builder:\n"
                "    container: c1\n"
                "    compose-extra-paths: [ Dockerfile ]\n"
                "assets:\n  a:\n    type: step\n    cmd: 'true'\n")
        self.assertIn("requires compose", str(cm.exception))


class TestArtifactPull(TmpDir):
    def test_local_pull_copies_file(self):
        ex = R.Exec(R.Target())
        src = os.path.join(self.dir, "out.bin")
        Path(src).write_text("payload")
        dest = os.path.join(self.dir, "pulled", "out.bin")
        R._run_artifacts(ex, {"artifacts": [{src: {"pull": True, "local-pull-path": dest}}]})
        self.assertTrue(os.path.exists(dest))
        self.assertEqual(Path(dest).read_text(), "payload")

    def test_max_size_critical_fails(self):
        ex = R.Exec(R.Target())
        big = os.path.join(self.dir, "big.bin")
        Path(big).write_text("x" * 4096)
        with self.assertRaises(RuntimeError):
            R._run_artifacts(ex, {"artifacts": [{big: {"max_size": "1"}}]})   # 1 byte cap


class TestAssetsVars(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rsrctl-assets-vars-")
        self.addCleanup(temp.cleanup)
        self.fixture = Path(temp.name) / "assets.yaml"
        self.fixture.write_text("assets:\n  item: {type: step, cmd: 'true'}\n")

    def test_assets_pair_derived_from_cli(self):
        R.set_system_vars(assets=[str(self.fixture)])
        d = R.SYS_VARS["RSRCTL_ASSETS"]
        n = R.SYS_VARS["RSRCTL_ASSETS_NAME"]
        self.assertTrue(os.path.isabs(d))
        self.assertEqual(n, "assets.yaml")
        # the contract: dir + '/' + name == the assets file's full path
        self.assertTrue(os.path.isfile(os.path.join(d, n)))

    def test_set_assets_vars_repoints_per_file(self):
        R.set_system_vars(assets=[str(self.fixture)])
        other = self.fixture.with_name("cleanup.yaml")
        other.write_text("assets: {}\n")
        R.set_assets_vars(str(other))
        self.assertEqual(R.SYS_VARS["RSRCTL_ASSETS_NAME"], "cleanup.yaml")
        self.assertEqual(R.SYS_VARS["RSRCTL_ASSETS"], str(self.fixture.parent.resolve()))

    def test_assets_vars_are_derived_readonly(self):
        self.assertIn("RSRCTL_ASSETS", R.SYS_DERIVED_VARS)
        self.assertIn("RSRCTL_ASSETS_NAME", R.SYS_DERIVED_VARS)
        self.assertNotIn("RSRCTL_ASSETS", R.SYS_ARG_VARS)
        with self.assertRaises(SystemExit):
            R.parse_defines(["RSRCTL_ASSETS:/evil"])

    def test_resolution_uses_assets_vars(self):
        import tempfile, shutil
        d = tempfile.mkdtemp(prefix="rsrctl-av-")
        try:
            p = Path(d) / "spec.yaml"
            p.write_text("assets:\n  s:\n    type: step\n"
                         "    cmd: run ${RSRCTL_ASSETS}/${RSRCTL_ASSETS_NAME}\n")
            R.set_system_vars(workdir="/tmp/w", assets=[str(p)])
            doc = R._load_yaml(str(p))
            spec = R.resolve_spec("s", doc["assets"]["s"], "local", "local", set(), str(p))
            assert spec is not None
            used = R._used_vars({k: v for k, v in spec.items() if k != "type"})
            ctx = R.resolve_context([{}], {}, used, str(p), strict=True)
            out = R._substitute(spec, ctx, True)
            self.assertEqual(out["cmd"], f"run {Path(d).resolve()}/spec.yaml")
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestHooksNormalization(TmpDir):
    def _compose(self, spec, cwd=None):
        R.set_system_vars(workdir=self.dir)
        R._compose_exec_actions("a", spec.get("type", "step"), spec, None, self.dir,
                                {}, "x.yaml", None, cwd=cwd)
        return spec

    def test_short_sh_form(self):
        s = self._compose({"type": "step", "cmd": "true",
                           "hooks": {"post__exec-sh-code": "touch done"}}, cwd="/tmp/w")
        self.assertIn("touch done", s["post-hook"]["cmd"])
        self.assertTrue(s["post-hook"]["cmd"].startswith("cd /tmp/w || exit $?"))
        self.assertNotIn("hooks", s)

    def test_short_py_form_heredoc(self):
        s = self._compose({"type": "step", "cmd": "true",
                           "hooks": {"pre__exec-py-code": "0"}})
        self.assertIn("RSRCTL_PYEOF", s["pre-hook"]["cmd"])
        self.assertTrue(s["pre-hook"]["cmd"].startswith("python3 -"))

    def test_mapping_forms(self):
        s = self._compose({"type": "step", "cmd": "true",
                           "hooks": {"post": {"sh-code": "echo hi"},
                                     "pre": "echo pre"}})     # plain string = sh
        self.assertIn("echo hi", s["post-hook"]["cmd"])
        self.assertIn("echo pre", s["pre-hook"]["cmd"])

    def test_hook_actually_runs_on_apply(self):
        # end-to-end through the worker: a step whose post-hook creates a marker file
        marker = os.path.join(self.dir, "hook-ran")
        spec = {"type": "step", "cmd": "true",
                "hooks": {"post__exec-sh-code": f"touch {marker}"}}
        R._compose_exec_actions("a", "step", spec, None, self.dir, {}, "x.yaml", None)
        t = R.AssetTask(name="a", kind="step", spec=spec, base=self.dir, stage="act")
        import subprocess, tempfile
        d = tempfile.mkdtemp()
        res = os.path.join(d, "res.json")
        infile = os.path.join(d, "in.json")
        Path(infile).write_text(t.to_json())
        with open(infile) as fh:
            subprocess.run([str(R.VENV / "bin" / "python"), str(R.TOOL_DIR / "resurrectool.py"),
                            "run-task", "--result", res], stdin=fh, capture_output=True)
        out = R.Task.from_json(Path(res).read_text())
        self.assertEqual(out.result, "DONE")
        self.assertTrue(os.path.exists(marker), "post-hook did not run")

    def test_bad_hook_key_rejected(self):
        with self.assertRaises(SystemExit):
            self._compose({"type": "step", "cmd": "true", "hooks": {"mid": "x"}})


class TestVarsAnnotations(TmpDir):
    def test_annotation_classes(self):
        self.assertEqual(R._sysvar_annotation("RSRCTL_ENV_TYPE", ""),
                         ".. set at runtime (per target env) ..")
        self.assertEqual(R._sysvar_annotation("RSRCTL_ENV_NAME", ""),
                         ".. set at runtime (per target env) ..")
        self.assertEqual(R._sysvar_annotation("RSRCTL_PLATFORM", ""),
                         ".. set at runtime (per target env) ..")
        self.assertEqual(R._sysvar_annotation("RSRCTL_ASSET_NAME", ""),
                         ".. set at runtime (per asset) ..")
        self.assertEqual(R._sysvar_annotation("RSRCTL_HOST", ""), ".. not set ..")
        self.assertIsNone(R._sysvar_annotation("RSRCTL_HOST", "me@box"))   # given -> value
        self.assertIsNone(R._sysvar_annotation("RSRCTL_WORKDIR", "/w"))    # always known

    def test_report_renders_annotations(self):
        p = self.write("assets:\n  a:\n    type: step\n    cmd: 'true'\n")
        R.set_system_vars(workdir=self.dir, assets=[p])
        secs = R.vars_report(p, {}, [("local", {})], cli=None)
        text = "\n".join(secs[0][1])
        self.assertRegex(text, r"RSRCTL_PLATFORM\s+= \.\. set at runtime \(per target env\) \.\.")
        self.assertRegex(text, r"RSRCTL_ENV_TYPE\s+= \.\. set at runtime \(per target env\) \.\.")
        self.assertRegex(text, r"RSRCTL_ASSET_NAME\s+= \.\. set at runtime \(per asset\) \.\.")
        self.assertRegex(text, r"RSRCTL_HOST\s+= \.\. not set \.\.")
        self.assertRegex(text, r"RSRCTL_ASSETS_NAME\s+= a\.yaml")          # per-file: real value

    def test_report_shows_given_cli_values(self):
        p = self.write("assets:\n  a:\n    type: step\n    cmd: 'true'\n")
        R.set_system_vars(host="me@box", workdir=self.dir, assets=[p])
        secs = R.vars_report(p, {}, [("ssh", {})], cli=None)
        text = "\n".join(secs[0][1])
        self.assertRegex(text, r"RSRCTL_HOST\s+= me@box")


class TestEnvPlatformSuffix(unittest.TestCase):
    def test_local_env_gets_platform(self):
        # host=None container=None -> local detection (this machine)
        e = R.EnvDef(name="x", path="a.yaml")
        import platform as _p
        want = R.detect_platform(_p.system())
        self.assertEqual(R._env_platform_suffix(e), f" :: RSRCTL_PLATFORM={want}")

    def test_undetectable_is_empty(self):
        from unittest import mock
        e = R.EnvDef(name="x", path="a.yaml", container="c1")
        with mock.patch.object(R, "_detect_platform_cached", return_value=""):
            self.assertEqual(R._env_platform_suffix(e), "")

    def test_detected_container_platform_echoed(self):
        from unittest import mock
        e = R.EnvDef(name="x", path="a.yaml", container="c1")
        with mock.patch.object(R, "_detect_platform_cached", return_value="Linux"):
            self.assertEqual(R._env_platform_suffix(e), " :: RSRCTL_PLATFORM=Linux")


class TestMultiPath(TmpDir):
    def _spec(self, sources, tgt, method=None, field="local-source-path"):
        s = {"type": "path", field: sources, "target-path": tgt}
        if method:
            s["delivery-method"] = method
        return s

    def _item(self, spec):
        R.set_system_vars(workdir=self.dir)
        fs = R.FS(R.Exec(R.Target()))
        return R._path_item(fs, R.Ctx(workdir=self.dir), Path(self.dir),
                            "m", dict(spec), {})

    def _mk(self, *names):
        srcd = os.path.join(self.dir, "src"); os.makedirs(srcd, exist_ok=True)
        out = []
        for n in names:
            p = os.path.join(srcd, n); Path(p).write_text(n + "\n"); out.append(p)
        return out

    def test_validation_accepts_list(self):
        p = self.write("assets:\n  a:\n    type: path\n"
                       "    local-source-path: [x, y]\n    target-path: /d\n")
        doc = R._load_yaml(p)
        spec = R.resolve_spec("a", doc["assets"]["a"], "local", "local", set(), p)
        self.assertEqual(spec["local-source-path"], ["x", "y"])

    def test_validation_rejects_empty_list(self):
        p = self.write("assets:\n  a:\n    type: path\n"
                       "    local-source-path: []\n    target-path: /d\n")
        doc = R._load_yaml(p)
        with self.assertRaises(SystemExit):
            R.resolve_spec("a", doc["assets"]["a"], "local", "local", set(), p)

    def test_validation_rejects_body_list(self):
        p = self.write("assets:\n  a:\n    type: path\n"
                       "    source-body: [a, b]\n    target-path: /d\n")
        doc = R._load_yaml(p)
        with self.assertRaises(SystemExit):
            R.resolve_spec("a", doc["assets"]["a"], "local", "local", set(), p)

    def test_missing_dir_is_fix_then_delivers_under_basenames(self):
        srcs = self._mk("a.conf", "b.conf", "c.conf")
        it = self._item(self._spec(srcs, os.path.join(self.dir, "dst")))
        self.assertEqual(it.state, R.FIX)
        it.apply()
        for n in ("a.conf", "b.conf", "c.conf"):
            self.assertTrue(os.path.isfile(os.path.join(self.dir, "dst", n)))

    def test_converges_to_ok(self):
        srcs = self._mk("a.conf", "b.conf")
        spec = self._spec(srcs, os.path.join(self.dir, "dst"))
        self._item(spec).apply()
        self.assertEqual(self._item(spec).state, R.OK)

    def test_partial_is_fix(self):
        srcs = self._mk("a.conf", "b.conf")
        tgt = os.path.join(self.dir, "dst")
        self._item(self._spec([srcs[0]], tgt)).apply()      # deliver only a.conf
        it = self._item(self._spec(srcs, tgt))              # now a ok, b missing
        self.assertEqual(it.state, R.FIX)
        self.assertIn("1 to deliver, 1 ok", it.detail)

    def test_not_a_dir_is_mismatch_and_force_backs_up(self):
        srcs = self._mk("a.conf")
        tgt = os.path.join(self.dir, "dst")
        Path(tgt).write_text("i am a file\n")
        it = self._item(self._spec(srcs, tgt))
        self.assertEqual(it.state, R.MISMATCH)
        it.apply()                                          # force path (apply always runs here)
        self.assertTrue(os.path.isdir(tgt))
        self.assertTrue(os.path.isfile(os.path.join(tgt, "a.conf")))
        self.assertTrue(any(f.startswith("dst.bak-") for f in os.listdir(self.dir)))

    def test_duplicate_basename_is_broken(self):
        a = self._mk("a.conf")[0]
        os.makedirs(os.path.join(self.dir, "other"))
        b = os.path.join(self.dir, "other", "a.conf"); Path(b).write_text("x\n")
        it = self._item(self._spec([a, b], os.path.join(self.dir, "dst")))
        self.assertEqual(it.state, R.BROKEN)
        self.assertIn("duplicate source basename", it.detail)

    def test_symlink_delivery(self):
        srcs = self._mk("a.conf", "b.conf")
        tgt = os.path.join(self.dir, "lnk")
        self._item(self._spec(srcs, tgt, method="symlink")).apply()
        self.assertTrue(os.path.islink(os.path.join(tgt, "a.conf")))
        self.assertTrue(os.path.islink(os.path.join(tgt, "b.conf")))

    def test_hooks_fire_once_via_worker(self):
        srcs = self._mk("a.conf", "b.conf")
        marker = os.path.join(self.dir, "hookcount")
        R.set_system_vars(workdir=self.dir)
        spec = {"type": "path", "local-source-path": srcs,
                "target-path": os.path.join(self.dir, "dst"),
                "hooks": {"post__exec-sh-code": f"echo x >> {marker}"}}
        R._compose_exec_actions("m", "path", spec, None, self.dir, {}, "x.yaml", None)
        t = R.AssetTask(name="m", kind="path", spec=spec, base=self.dir, stage="act")
        import subprocess, tempfile
        d = tempfile.mkdtemp(); res = os.path.join(d, "r.json"); inf = os.path.join(d, "i.json")
        Path(inf).write_text(t.to_json())
        with open(inf) as fh:
            subprocess.run([str(R.VENV / "bin" / "python"), str(R.TOOL_DIR / "resurrectool.py"),
                            "run-task", "--result", res], stdin=fh, capture_output=True)
        self.assertEqual(Path(marker).read_text().count("x"), 1)  # hook ran exactly once
