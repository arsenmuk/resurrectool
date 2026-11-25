import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def plain(s: str) -> str:
    """Strip ANSI colour so assertions are independent of TTY detection."""
    return _ANSI.sub("", s)

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("resurrectool", ROOT / "resurrectool.py")
assert _spec is not None and _spec.loader is not None
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


def write(dirpath: Path, name: str, text: str) -> str:
    p = dirpath / name
    p.write_text(text)
    return str(p)


class TmpDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="resurrectool-test-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)


class TestParseDefines(unittest.TestCase):
    def test_colon(self):
        self.assertEqual(rt.parse_defines(["A:1"]), {"A": "1"})

    def test_equals(self):
        self.assertEqual(rt.parse_defines(["A=1"]), {"A": "1"})

    def test_first_separator_wins(self):
        self.assertEqual(rt.parse_defines(["A:/x=y"]), {"A": "/x=y"})
        self.assertEqual(rt.parse_defines(["A=x:y"]), {"A": "x:y"})

    def test_invalid(self):
        with self.assertRaises(SystemExit):
            rt.parse_defines(["NOSEP"])


class TestVarsPriority(unittest.TestCase):
    def test_priority_order(self):
        root = {"V": "file-default"}      # tier 1
        named = {"V": "env-section"}      # tier 3
        used = {"V"}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("V", None)
            self.assertEqual(rt.resolve_context([root], {}, used, "f")["V"], "file-default")
            self.assertEqual(rt.resolve_context([root, {}, named], {}, used, "f")["V"],
                             "env-section")
        with mock.patch.dict(os.environ, {"V": "os-env"}):
            self.assertEqual(rt.resolve_context([root, {}, named], {}, used, "f")["V"],
                             "os-env")
            self.assertEqual(rt.resolve_context([root, {}, named], {"V": "define"}, used,
                                                "f")["V"], "define")

    def test_unresolved_fails(self):
        with self.assertRaises(SystemExit):
            rt.resolve_context([], {}, {"MISSING_VAR_XYZ"}, "f.yaml")


class TestSubstitution(unittest.TestCase):
    def test_braced_only_and_escape(self):
        out = rt._substitute("a ${V} $V $(cmd) $${V}", {"V": "x"})
        self.assertEqual(out, "a x $V $(cmd) ${V}")

    def test_preserves_line_dict(self):
        d = rt.LineDict({"k": "${V}"})
        d.key_lines = {"k": 7}
        out = rt._substitute(d, {"V": "x"})
        self.assertIsInstance(out, rt.LineDict)
        self.assertEqual(out["k"], "x")
        self.assertEqual(out.key_lines["k"], 7)


class TestConfigErrors(TmpDirTest):
    def _load(self, text):
        return rt._load_yaml(write(self.dir, "a.yaml", text))

    def test_duplicate_key_reports_file_line(self):
        with self.assertRaises(SystemExit) as cm:
            self._load("assets:\n  x: 1\n  x: 2\n")
        self.assertIn("Invalid config at", str(cm.exception))
        self.assertIn("a.yaml:3", str(cm.exception))
        self.assertIn("x: 2", str(cm.exception))

    def test_line_numbers_recorded(self):
        doc = self._load("vars:\n  - A: 1\nassets:\n  x:\n    type: cmd\n    cmd: true\n")
        self.assertEqual(rt.key_line(doc, "assets"), 3)
        self.assertEqual(rt.key_line(doc["assets"], "x"), 4)


class TestResolveSpec(TmpDirTest):
    def _spec(self, yaml_text, env, asset="a", env_type=None, env_names=frozenset()):
        p = write(self.dir, "a.yaml", yaml_text)
        doc = rt._load_yaml(p)
        node = doc["assets"][asset]
        return rt.resolve_spec(asset, node, env, env_type or env, set(env_names), p,
                               rt.key_line(doc["assets"], asset))

    def test_env_overrides_default(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    cmd: top-level\n"
            "    local:\n"
            "      cmd: local-wins\n",
            "local")
        self.assertEqual(spec["cmd"], "local-wins")

    def test_default_section_merges_with_top(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    skip-if: from-top\n"
            "    default:\n"
            "      cmd: from-default\n",
            "ssh")
        self.assertEqual(spec["cmd"], "from-default")
        self.assertEqual(spec["skip-if"], "from-top")

    def test_top_vs_default_section_is_ambiguous(self):
        with self.assertRaises(SystemExit) as cm:
            self._spec(
                "assets:\n"
                "  a:\n"
                "    type: cmd\n"
                "    cmd: top\n"
                "    default:\n"
                "      cmd: dupe\n",
                "local")
        self.assertIn("Invalid config at", str(cm.exception))
        self.assertIn("ambiguous", str(cm.exception))

    def test_not_applicable_without_matching_section(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    local:\n"
            "      cmd: x\n",
            "ssh")
        self.assertIsNone(spec)

    def test_default_section_makes_it_apply_everywhere(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    default:\n"
            "      cmd: x\n"
            "    local:\n"
            "      cmd: y\n",
            "ssh-docker")
        self.assertEqual(spec["cmd"], "x")

    def test_unknown_key_fails_with_location(self):
        with self.assertRaises(SystemExit) as cm:
            self._spec(
                "assets:\n"
                "  a:\n"
                "    type: cmd\n"
                "    cmd: x\n"
                "    bogus-key: y\n",
                "local")
        self.assertIn("Invalid config at", str(cm.exception))
        self.assertIn("a.yaml:5", str(cm.exception))
        self.assertIn("bogus-key", str(cm.exception))

    def test_source_path_alias(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: path\n"
            "    source-path: /src\n"
            "    target-path: /dst\n",
            "local")
        self.assertEqual(spec["local-source-path"], "/src")

    def test_legacy_key_aliases_normalize(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: path\n"
            "    source-path: /src\n"
            "    target: /dst\n"
            "    skip_if: 'true'\n"
            "    pre_hook:\n"
            "      cmd: echo pre\n",
            "local")
        self.assertEqual(spec["target-path"], "/dst")
        self.assertEqual(spec["skip-if"], "true")
        self.assertEqual(spec["pre-hook"], {"cmd": "echo pre"})

    def test_bare_bang_tag_rejected(self):
        with self.assertRaises(SystemExit) as cm:
            self._spec(
                "assets:\n"
                "  a:\n"
                "    type: cmd\n"
                "    skip-if: ! test -e /x\n"
                "    cmd: 'true'\n",
                "local")
        self.assertIn("Invalid config at", str(cm.exception))
        self.assertIn("bare '!'", str(cm.exception))

    def test_source_path_alias_duplicate_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self._spec(
                "assets:\n"
                "  a:\n"
                "    type: path\n"
                "    source-path: /src\n"
                  "    local-source-path: /src2\n"
                  "    target-path: /dst\n",
                  "local")
        self.assertIn("more than once", str(cm.exception))

    def test_relative_source_path_with_copy_is_target_side_copy(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: path\n"
            "    copy: true\n"
            "    relative-source-path: x\n"
            "    target-path: /dst\n",
            "local")
        self.assertEqual(spec["delivery-method"], "copy")   # copy: true -> delivery-method
        self.assertEqual(spec["relative-source-path"], "x")

    def test_cmd_where_local_accepted(self):
        spec = self._spec(
            "assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    where: local\n"
            "    cmd: true\n",
            "local-docker")
        self.assertEqual(spec["where"], "local")

    def test_cmd_where_invalid_value_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self._spec(
                "assets:\n"
                "  a:\n"
                "    type: cmd\n"
                "    where: bogus\n"
                "    cmd: true\n",
                "local")
        self.assertIn("where must be", str(cm.exception))


class TestLoadAssets(TmpDirTest):
    def test_load_assets_returns_raw_nodes(self):
        p = write(self.dir, "a.yaml",
                  "vars:\n  - ROOT: /default\n"
                  "assets:\n  a:\n    type: cmd\n    cmd: echo ${ROOT}\n")
        assets = rt.load_assets(p)          # raw, not substituted
        self.assertEqual(assets["a"]["cmd"], "echo ${ROOT}")

    def test_var_tiers_root_env_define(self):
        # tier 1 (root) < tier 3 (named-env) < environ < -D
        rt.set_system_vars(None, None, None)
        self.addCleanup(rt.SYS_VARS.clear)
        root = {"ROOT": "/default"}
        named = {"ROOT": "/from-env"}
        self.assertEqual(rt.resolve_context([root], {}, {"ROOT"}, "p")["ROOT"], "/default")
        self.assertEqual(rt.resolve_context([root, {}, named], {}, {"ROOT"}, "p")["ROOT"],
                         "/from-env")
        self.assertEqual(rt.resolve_context([root, {}, named],
                                            {"ROOT": "/from-D"}, {"ROOT"}, "p")["ROOT"],
                         "/from-D")
        with mock.patch.dict(os.environ, {"ROOT": "/from-environ"}):
            self.assertEqual(rt.resolve_context([root, {}, named], {}, {"ROOT"}, "p")["ROOT"],
                             "/from-environ")
            # -D still beats environ
            self.assertEqual(rt.resolve_context([root, {}, named],
                                                {"ROOT": "/from-D"}, {"ROOT"}, "p")["ROOT"],
                             "/from-D")


class TestEnvironments(TmpDirTest):
    def _envs(self, text):
        return rt.load_environments([write(self.dir, "a.yaml", text)])[0]

    def _type_vars(self, text):
        return rt.load_environments([write(self.dir, "a.yaml", text)])[1]

    def test_basic_declaration(self):
        envs = self._envs(
            "environments:\n"
            "  my-docker:\n"
            "    container: c1\n"
            "    compose-file: compose.yaml\n"
            "    vars:\n"
            "      X: 1\n"
            "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        e = envs["my-docker"]
        self.assertEqual(e.container, "c1")
        self.assertEqual(e.env_type, "local-docker")
        self.assertEqual(e.vars, {"X": "1"})
        self.assertTrue(e.compose_file.endswith("compose.yaml"))
        self.assertTrue(os.path.isabs(e.compose_file))

    def test_local_env_may_only_set_vars(self):
        envs = self._envs(
            "environments:\n"
            "  local:\n"
            "    vars:\n"
            "      X: 1\n"
            "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertEqual(envs["local"].env_type, "local")

    def test_non_local_without_host_or_container_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  just-vars:\n"
                "    vars:\n"
                "      X: 1\n"
                "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertIn("only 'local'", str(cm.exception))

    def test_bodyless_env_type_shares_next(self):
        # bodyless env-TYPE sections adopt the vars of the next env-TYPE section with a body
        tv = self._type_vars(
            "environments:\n"
            "  local-docker:\n"
            "  ssh:\n"
            "  ssh-docker:\n"
            "    vars:\n"
            "      REPO: /work/ninja\n"
            "      CXX: g++\n"
            "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        want = {"REPO": "/work/ninja", "CXX": "g++"}
        self.assertEqual(tv["ssh-docker"], want)
        self.assertEqual(tv["local-docker"], want)
        self.assertEqual(tv["ssh"], want)
        # shared copies are independent (mutating one must not affect the others)
        tv["ssh-docker"]["REPO"] = "changed"
        self.assertEqual(tv["local-docker"]["REPO"], "/work/ninja")

    def test_bodyless_env_type_dangling_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self._type_vars(
                "environments:\n"
                "  ssh-docker:\n"
                "    vars:\n"
                "      A: 1\n"
                "  ssh:\n"                       # trailing bodyless, nothing follows
                "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertIn("no following env-type section", str(cm.exception))

    def test_compose_body(self):
        envs = self._envs(
            "environments:\n"
            "  my-docker:\n"
            "    container: c1\n"
            "    compose-body: |\n"
            "      services:\n"
            "        x:\n"
            "          image: ubuntu:24.04\n"
            "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        e = envs["my-docker"]
        self.assertTrue(e.has_compose)
        self.assertIn("image: ubuntu:24.04", e.compose_text())
        self.assertIsNone(e.compose_file)

    def test_docker_pure_fields_rejected(self):
        # v2: docker is compose-only; docker-body/docker-file are removed
        for field in ("docker-body: 'FROM x'", "docker-file: Dockerfile",
                      "image-docker-file: Dockerfile", "image-tag: t", "docker-vars: {}"):
            with self.assertRaises(SystemExit) as cm:
                self._envs(
                    "environments:\n"
                    "  my-docker:\n"
                    "    container: c1\n"
                    f"    {field}\n"
                    "assets:\n  a:\n    type: step\n    cmd: true\n")
            self.assertIn("compose-only", str(cm.exception))

    def test_compose_file_and_body_conflict(self):
        # same family: only one compose source may be given
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  my-docker:\n"
                "    container: c1\n"
                "    compose-file: compose.yaml\n"
                "    compose-body: 'services: {}'\n"
                "assets:\n  a:\n    type: step\n    cmd: true\n")
        self.assertIn("give only one of", str(cm.exception))

    def test_compose_body_requires_container(self):
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  my-remote:\n"
                "    host: me@box\n"
                "    compose-body: 'services: {}'\n"
                "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertIn("requires container", str(cm.exception))

    def test_type_section_rejects_host(self):
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  ssh-docker:\n"
                "    container: c1\n"
                "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertIn("carries only 'vars'", str(cm.exception))

    def test_unknown_field_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self._envs(
                "environments:\n"
                "  my-docker:\n"
                "    container: c1\n"
                "    bogus: 1\n"
                "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertIn("unknown field", str(cm.exception))

    def test_env_asset_type_is_deprecated(self):
        p = write(self.dir, "a.yaml",
                  "assets:\n"
                  "  ghost:\n"
                  "    type: env\n")
        with self.assertRaises(SystemExit) as cm:
            rt.load_assets(p)
        self.assertIn("deprecated", str(cm.exception))

    def test_environments_only_file_needs_no_assets(self):
        p = write(self.dir, "a.yaml",
                  "environments:\n"
                  "  my-docker:\n"
                  "    container: c1\n")
        self.assertEqual(rt.load_assets(p), {})

    def test_assets_still_required_without_environments(self):
        p = write(self.dir, "a.yaml", "vars:\n  - X: 1\n")
        with self.assertRaises(SystemExit) as cm:
            rt.load_assets(p)
        self.assertIn("'assets:' mapping is required", str(cm.exception))

    def test_env_item_probe_only_without_definition(self):
        # declared with only a container (no compose/docker definition): probed,
        # never brought up — a missing container is an error, not a fix
        e = rt.EnvDef(name="probe-env", path="a.yaml",
                      container="resurrectool-test-does-not-exist")
        started: list = []
        with mock.patch.object(rt, "_container_state", return_value=None):
            it = rt._env_item(e, started)
        self.assertEqual(it.state, rt.BROKEN)
        self.assertIn("probed only", it.detail)
        self.assertIsNone(it.apply)
        with mock.patch.object(rt, "_container_state", return_value=False):
            it = rt._env_item(e, started)
        self.assertEqual(it.state, rt.BROKEN)
        self.assertIn("container stopped", it.detail)
        with mock.patch.object(rt, "_container_state", return_value=True):
            it = rt._env_item(e, started)
        self.assertEqual(it.state, rt.OK)
        self.assertEqual(started, [])

    def test_env_item_with_definition_offers_up(self):
        e = rt.EnvDef(name="def-env", path="a.yaml", container="resurrectool-test-c",
                      docker_body="FROM scratch\n")
        with mock.patch.object(rt, "_container_state", return_value=None):
            it = rt._env_item(e, [])
        self.assertEqual(it.state, rt.FIX)
        self.assertEqual(it.action, "up")
        self.assertIsNotNone(it.apply)


class TestServiceContainerName(unittest.TestCase):
    def test_explicit_container_name_wins(self):
        self.assertEqual(
            rt._service_container_name("proj", "dev", {"container_name": "my-dev"}), "my-dev")

    def test_default_is_project_service_index(self):
        self.assertEqual(rt._service_container_name("proj", "worker", {}), "proj-worker-1")


class TestContainerConfigMatches(unittest.TestCase):
    def _dex(self, cfg):
        dex = mock.Mock()
        dex.out.return_value = json.dumps(cfg)
        return dex

    def test_image_and_command_match(self):
        dex = self._dex({"Image": "img", "Cmd": ["sleep", "infinity"]})
        ok, why = rt._container_config_matches(dex, "c", "img", ["sleep", "infinity"])
        self.assertTrue(ok)
        self.assertEqual(why, "")

    def test_image_mismatch(self):
        dex = self._dex({"Image": "other", "Cmd": []})
        ok, why = rt._container_config_matches(dex, "c", "img", None)
        self.assertFalse(ok)
        self.assertIn("image", why)

    def test_command_mismatch(self):
        dex = self._dex({"Image": "img", "Cmd": ["sleep", "1"]})
        ok, why = rt._container_config_matches(dex, "c", "img", ["sleep", "infinity"])
        self.assertFalse(ok)
        self.assertIn("command", why)

    def test_none_legs_are_skipped(self):
        # image None + command None -> nothing pinned -> always matches
        dex = self._dex({"Image": "whatever", "Cmd": ["x"]})
        ok, _ = rt._container_config_matches(dex, "c", None, None)
        self.assertTrue(ok)

    def test_compose_dollar_escape_is_not_drift(self):
        # `docker compose config` keeps `$$`; the container was created with `$` — must match
        dex = self._dex({"Image": "img",
                         "Cmd": ["/bin/sh", "-c", "for i in $(seq 1 60); do :; done"]})
        want = ["/bin/sh", "-c", "for i in $$(seq 1 60); do :; done"]
        ok, why = rt._container_config_matches(dex, "c", "img", want)
        self.assertTrue(ok, why)

    def test_real_command_difference_still_mismatches(self):
        dex = self._dex({"Image": "img", "Cmd": ["/bin/sh", "-c", "echo hello"]})
        ok, why = rt._container_config_matches(dex, "c", "img",
                                               ["/bin/sh", "-c", "echo goodbye"])
        self.assertFalse(ok)
        self.assertIn("command", why)

    def test_uninspectable_is_mismatch(self):
        dex = mock.Mock()
        dex.out.return_value = "not-json"
        ok, why = rt._container_config_matches(dex, "c", "img", None)
        self.assertFalse(ok)
        self.assertIn("cannot inspect", why)


class TestComposeEnvItem(unittest.TestCase):
    """resurrectool owns every container the compose config defines, not just `container:`."""

    def _fleet(self):
        e = rt.EnvDef(name="fleet", path="a.yaml", container="dev-c",
                      compose_body="services:\n  dev:\n    image: x\n")
        services = [
            ("dev", "dev-c", {"image": "img-dev", "command": ["sleep", "infinity"]}),
            ("worker", "worker-c", {"image": "img-worker", "command": ["sleep", "infinity"]}),
        ]
        return e, services

    def test_ssh_inputs_are_staged_before_any_docker_inspection(self):
        e = rt.EnvDef(name="vm", path="a.yaml", host="fixture.invalid",
                      container="vm-dev-1", compose_file="/tmp/compose.yaml")
        events = []
        staged = {"done": False}

        def stale(_dex, _env):
            events.append("stale-check")
            return [] if staged["done"] else ["/tmp/compose.yaml"]

        def stage(_dex, _env):
            events.append("stage")
            staged["done"] = True

        def services(_env, _dex):
            events.append("docker-config")
            return [("dev", "vm-dev-1", {"image": "ubuntu:24.04"})], ""

        started = []
        with mock.patch.object(rt, "_stale_asset_files", side_effect=stale), \
             mock.patch.object(rt, "_sync_asset_files", side_effect=stage), \
             mock.patch.object(rt, "_compose_services", side_effect=services), \
             mock.patch.object(rt, "_container_state", return_value=None), \
             mock.patch.object(rt, "_env_up") as up:
            item = rt._compose_env_item(e, mock.Mock(), "vm", started)
            self.assertEqual(events, ["stale-check"])
            self.assertEqual(item.state, rt.FIX)
            item.apply()
        self.assertLess(events.index("stage"), events.index("docker-config"))
        up.assert_called_once_with(mock.ANY, e, rebuild=True)
        self.assertEqual(started[0][1], ["vm-dev-1"])

    def _assess(self, e, services, states, projects=None, matches=None, stale=None,
                hashes=None, labels=None):
        proj = e.project
        projects = projects if projects is not None else {c: proj for c in states}
        matches = matches or {}
        hashes, labels = hashes or {}, labels or {}
        dex = mock.Mock()
        dex.run.return_value = mock.Mock(returncode=0)
        started: list = []
        with mock.patch.object(rt, "_compose_services", return_value=(services, "")), \
             mock.patch.object(rt, "_container_state", side_effect=lambda d, c: states[c]), \
             mock.patch.object(rt, "_container_project",
                               side_effect=lambda d, c: projects.get(c)), \
             mock.patch.object(rt, "_container_config_matches",
                               side_effect=lambda d, c, img, cmd: matches.get(c, (True, ""))), \
             mock.patch.object(rt, "_stale_asset_files", return_value=list(stale or [])), \
             mock.patch.object(rt, "_compose_config_hashes", return_value=hashes), \
             mock.patch.object(rt, "_container_config_hash", side_effect=lambda d, c: labels.get(c)), \
             mock.patch.object(rt, "_env_up") as up:
            it = rt._compose_env_item(e, dex, "lbl", started)
            if it.apply:
                it.apply()
        return it, started, dex, up

    def test_all_running_matching_is_ok(self):
        e, services = self._fleet()
        it, started, _, up = self._assess(e, services, {"dev-c": True, "worker-c": True})
        self.assertEqual(it.state, rt.OK)
        self.assertIsNone(it.apply)
        self.assertEqual(started, [])
        up.assert_not_called()

    def test_compose_config_hash_drift_forces_recreate(self):
        e, services = self._fleet()
        states = {"dev-c": True, "worker-c": True}
        it, _, _, up = self._assess(e, services, states, hashes={"dev": "h-new", "worker": "h-w"},
                                    labels={"dev-c": "h-old", "worker-c": "h-w"})
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertIn("dev-c: compose config changed", it.detail)
        self.assertNotIn("worker-c", it.detail)
        up.assert_called_once()
        it, _, _, up = self._assess(e, services, states, hashes={"dev": "h", "worker": "h-w"},
                                    labels={"dev-c": "h", "worker-c": "h-w"})
        self.assertEqual(it.state, rt.OK)
        it, _, _, _ = self._assess(e, services, states, hashes={}, labels={"dev-c": "x"})
        self.assertEqual(it.state, rt.OK)              # hash unsupported -> no false drift

    def test_compose_config_hash_command_and_parsing(self):
        e = rt.EnvDef(name="vm", path="/tmp/a.yaml", host="h.invalid", compose_file="/tmp/compose.yaml")
        dex = mock.Mock()
        dex.run.return_value = mock.Mock(returncode=0, stdout="dev abc123\nworker def456\n")
        self.assertEqual(rt._compose_config_hashes(e, dex), {"dev": "abc123", "worker": "def456"})
        self.assertIn("config --hash '*'", dex.run.call_args.args[0])
        dex.run.return_value = mock.Mock(returncode=1, stdout="")
        self.assertEqual(rt._compose_config_hashes(e, dex), {})

    def test_missing_service_offers_up_and_tracks_only_that_one(self):
        e, services = self._fleet()
        it, started, dex, up = self._assess(e, services, {"dev-c": True, "worker-c": None})
        self.assertEqual(it.state, rt.FIX)
        self.assertEqual(it.action, "up")
        self.assertIn("worker-c (missing)", it.detail)
        up.assert_called_once()                       # compose up -d (starts every service)
        self.assertEqual(started, [(e, ["worker-c"])])  # only the one that was down is ours
        # a plain up must NOT remove anything
        self.assertFalse(any("rm -f" in str(c.args[0]) for c in dex.run.call_args_list))

    def test_stopped_service_offers_up(self):
        e, services = self._fleet()
        it, started, _, up = self._assess(e, services, {"dev-c": True, "worker-c": False})
        self.assertEqual(it.state, rt.FIX)
        self.assertIn("worker-c (stopped)", it.detail)
        self.assertEqual(started, [(e, ["worker-c"])])

    def test_drift_recreates_all_containers_clean_slate(self):
        e, services = self._fleet()
        it, started, dex, up = self._assess(
            e, services, {"dev-c": True, "worker-c": True},
            matches={"worker-c": (False, "command differs")})
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertEqual(it.action, "recreate")
        self.assertIn("worker-c: command differs", it.detail)
        rm = [str(c.args[0]) for c in dex.run.call_args_list if "rm -f" in str(c.args[0])]
        self.assertTrue(any("dev-c" in c for c in rm))     # ALL expected removed, not just drifted
        self.assertTrue(any("worker-c" in c for c in rm))
        up.assert_called_once()
        self.assertEqual(started, [(e, [])])               # both were running -> none newly ours

    def test_foreign_project_ownership_is_mismatch(self):
        e, services = self._fleet()
        it, _, _, _ = self._assess(
            e, services, {"dev-c": True, "worker-c": True},
            projects={"dev-c": e.project, "worker-c": "some-other-project"})
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertIn("worker-c owned by project 'some-other-project'", it.detail)

    def test_non_compose_squatter_is_mismatch(self):
        e, services = self._fleet()
        it, _, _, _ = self._assess(
            e, services, {"dev-c": True, "worker-c": True},
            projects={"dev-c": e.project, "worker-c": None})
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertIn("no compose project", it.detail)

    def test_stale_staged_assets_force_recreate(self):
        e, services = self._fleet()
        it, _, _, up = self._assess(
            e, services, {"dev-c": True, "worker-c": True}, stale=["/x/compose.yaml"])
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertIn("staged asset(s)", it.detail)
        up.assert_called_once()

    def test_recreate_tracks_only_containers_that_were_not_running(self):
        e, services = self._fleet()
        it, started, _, _ = self._assess(
            e, services, {"dev-c": False, "worker-c": True},
            matches={"dev-c": (False, "command differs")})
        self.assertEqual(it.state, rt.MISMATCH)
        self.assertEqual(started, [(e, ["dev-c"])])        # only the stopped one becomes ours

    def test_env_item_routes_compose_env_to_fleet_assessment(self):
        e, services = self._fleet()
        started: list = []
        with mock.patch.object(rt, "_compose_services", return_value=(services, "")), \
             mock.patch.object(rt, "_container_state", return_value=None), \
             mock.patch.object(rt, "_stale_asset_files", return_value=[]):
            it = rt._env_item(e, started)
        self.assertEqual(it.state, rt.FIX)
        self.assertEqual(it.action, "up")
        self.assertIn("dev-c (missing)", it.detail)
        self.assertIn("worker-c (missing)", it.detail)


class TestEnvUpComposeCommand(unittest.TestCase):
    def test_compose_host_identity_vars_are_evaluated_on_docker_host(self):
        e = rt.EnvDef(name="worker", path="a.yaml",
                      compose_vars={"HOST_UID": "host-uid()", "HOST_GID": "host-gid()"})
        self.assertEqual(rt._compose_env_prefix(e),
                         "HOST_UID=$(id -u) HOST_GID=$(id -g) ")

    def test_compose_up_uses_remove_orphans(self):
        e = rt.EnvDef(name="fleet", path="a.yaml", container="dev-c",
                      compose_body="services:\n  dev:\n    image: x\n")
        dex = mock.Mock()
        dex.run.return_value = mock.Mock(returncode=0)
        with mock.patch.object(rt, "_sync_asset_files"):
            rt._env_up(dex, e)
        cmds = " ".join(str(c.args[0]) for c in dex.run.call_args_list)
        self.assertIn("up -d --remove-orphans", cmds)


def _report_text(sections):
    return "\n".join(f"<<< {t} <<<\n" + "\n".join(ls) for t, ls in sections)


class TestVarsReport(TmpDirTest):
    def setUp(self):
        super().setUp()
        rt.set_system_vars(None, None, None)
        self.addCleanup(rt.SYS_VARS.clear)

    def test_single_env_one_block(self):
        p = write(self.dir, "a.yaml", "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        tctx = [("local", {"FOO": "bar"})]
        secs = rt.vars_report(p, {}, tctx, cli={"workdir": None, "env": None,
                                                "derived_env": "local"})
        self.assertEqual(len(secs), 1)
        title, lines = secs[0]
        self.assertEqual(title, "vars (a.yaml)")
        text = "\n".join(lines)
        self.assertRegex(text, r"RSRCTL_WORKDIR\s+= ")     # system vars, full names
        self.assertRegex(text, r"FOO\s+= bar")             # unmarked value: no indent

    def test_common_and_leftover_split(self):
        p = write(self.dir, "a.yaml", "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        tctx = [("ssh", {"UNIFORM": "same", "SPLIT": "s-val"}),
                ("ssh-docker", {"UNIFORM": "same", "SPLIT": "d-val"})]
        secs = rt.vars_report(p, {}, tctx, cli=None)
        titles = [t for t, _ in secs]
        self.assertIn("vars -- common (a.yaml)", titles)
        self.assertIn("vars -- ssh (a.yaml)", titles)
        self.assertIn("vars -- ssh-docker (a.yaml)", titles)
        common = dict(secs)["vars -- common (a.yaml)"]
        self.assertRegex("\n".join(common), r"UNIFORM\s+= same")
        self.assertNotIn("SPLIT", "\n".join(common))
        self.assertRegex("\n".join(dict(secs)["vars -- ssh (a.yaml)"]), r"SPLIT\s+= s-val")

    def test_source_markers(self):
        p = write(self.dir, "a.yaml", "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        tctx = [("local", {"FROM_YAML": "y", "FROM_D": "d-value", "FROM_ENV": "env-value"})]
        with mock.patch.dict(os.environ, {"FROM_ENV": "env-value"}):
            secs = rt.vars_report(p, {"FROM_D": "d-value"}, tctx, cli=None)
        text = _report_text(secs)
        self.assertRegex(text, r"FROM_D\s+= \[D\] d-value")     # marked: printed as-is
        self.assertRegex(text, r"FROM_ENV\s+= \[@\] env-value")
        self.assertRegex(text, r"FROM_YAML\s+= y")              # unmarked: no indent

    def test_cli_block(self):
        p = write(self.dir, "a.yaml", "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        text = _report_text(rt.vars_report(p, {}, [("local", {})], cli={
            "workdir": None, "env": None, "derived_env": "local",
            "host": "me@vm", "container": None}))
        self.assertRegex(text, r"workdir\s+= \[ \. \]")
        self.assertRegex(text, r"env\s+= \[ local \]")
        self.assertRegex(text, r"host\s+= me@vm")
        self.assertNotIn("container =", text)
        text = _report_text(rt.vars_report(p, {}, [("rdocker", {})], cli={
            "workdir": "/x", "env": "rdocker", "host": None, "container": None}))
        self.assertRegex(text, r"workdir\s+= /x")
        self.assertRegex(text, r"env\s+= rdocker")

    def test_align_by_widest_name(self):
        # every `=` in a block lines up at one column, set by the widest NAME in that block
        rows = rt._align_rows([("CXX", "    g++"), ("NINJA_BIN", "    /work/ninja/ninja"),
                               ("WORKER_CONTAINER", "    ninja-worker")])
        cols = {ln.index(" = ") for ln in rows}
        self.assertEqual(len(cols), 1)                 # all `=` aligned
        # width == len("WORKER_CONTAINER") (16), so its name is followed immediately by " ="
        self.assertTrue(any(ln.startswith("  WORKER_CONTAINER = ") for ln in rows))
        self.assertTrue(any(ln.startswith("  CXX              = ") for ln in rows))

    def test_align_skips_over_long_name(self):
        # a name > 40 chars must not set the width; alignment follows the next-widest <=40
        long_name = "X" * 45
        rows = rt._align_rows([("SHORT", "a"), ("MEDIUM_NAME", "b"), (long_name, "c")])
        # width is len("MEDIUM_NAME") == 11, not 45
        self.assertTrue(any(ln == "  SHORT       = a" for ln in rows))
        self.assertTrue(any(ln == "  MEDIUM_NAME = b" for ln in rows))
        # the over-long name overflows past the aligned column (no truncation, just runs on)
        self.assertTrue(any(ln == f"  {long_name} = c" for ln in rows))

    def test_align_all_names_over_cap_falls_back_to_narrowest(self):
        a, b = "A" * 41, "B" * 50
        rows = rt._align_rows([(a, "x"), (b, "y")])
        # no name <=40, so width == narrowest (41); both names still render in full
        self.assertTrue(any(ln == f"  {a} = x" for ln in rows))
        self.assertTrue(any(ln == f"  {b} = y" for ln in rows))


class TestMatrixReport(unittest.TestCase):
    def test_matrix_cells_and_notes(self):
        li = [rt.Item("cmd", "apt-update", rt.NA, "n/a for env local", asset="apt-update"),
              rt.Item("path", "vim: /a ← b", rt.OK, asset="vim"),
              rt.Item("path", "cc: /a ← b", rt.BROKEN, "source missing", asset="cc")]
        ld = [rt.Item("cmd", "apt-update", rt.FIX, "apt-get update", asset="apt-update"),
              rt.Item("path", "vim: /r ← b", rt.OK, asset="vim"),
              rt.Item("path", "cc: /r ← b", rt.MISMATCH, "content differs", asset="cc")]
        # _matrix_lines embeds status colour when stdout is a TTY, so compare
        # against colour-stripped output (see `plain`) to stay deterministic.
        lines = [plain(l) for l in
                 rt._matrix_lines([("local", li), ("unified-docker", ld)], force=False)]
        self.assertEqual(lines[0], "  [local][unified-docker]")
        self.assertEqual(lines[1], "  [n/a ][fix ] (cmd ) apt-update")
        self.assertIn("unified-docker: apt-get update", lines[2])
        self.assertEqual(lines[3], "  [ok  ][ok  ] (path) vim")
        self.assertEqual(lines[4], "  [err ][diff] (path) cc")
        self.assertIn("local: source missing", lines[5])
        self.assertIn("unified-docker: content differs", lines[6])
        self.assertIn("needs --force-yeah", lines[7])

    def test_matrix_unreachable_column(self):
        li = [rt.Item("cmd", "a", rt.OK, asset="a")]
        lines = [plain(l) for l in
                 rt._matrix_lines([("local", li), ("gone", None)], force=True)]
        self.assertEqual(lines[1], "  [ok  ][?   ] (cmd) a")


class TestNaState(unittest.TestCase):
    def test_plan_assets_marks_unmatched_asset_na(self):
        # an asset that is a no-op for this env (bodyless default) -> NA, not OK
        node = {"type": "cmd", "ninja-dev": {"cmd": "true"}, "default": None}
        assets = {"only-on-dev": node}
        items = rt.plan_assets("a.yaml", assets, rt.Ctx(), rt.Exec(rt.Target()),
                               {}, [{}], {}, "local", {"ninja-dev"})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].state, rt.NA)

    def test_report_renders_na_symbol_without_detail(self):
        items = [rt.Item("cmd", "rsync-changes", rt.NA, "n/a for env local", asset="rsync-changes"),
                 rt.Item("cmd", "check-deps", rt.OK, "skip-if satisfied", asset="check-deps")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rt.report("assets", items, rt.Ctx(assume_yes=True))
        out = plain(buf.getvalue())
        self.assertIn("[n/a ] (cmd) rsync-changes", out)
        self.assertNotIn("n/a for env local", out)      # detail suppressed — cell says it all
        self.assertIn("[ok  ] (cmd) check-deps  -- skip-if satisfied", out)

    def test_matrix_shows_na_cell(self):
        li = [rt.Item("cmd", "build", rt.NA, "n/a for env local", asset="build")]
        ld = [rt.Item("cmd", "build", rt.FIX, "bootstrap", asset="build")]
        lines = [plain(l) for l in rt._matrix_lines([("local", li), ("dev", ld)], force=False)]
        self.assertEqual(lines[1], "  [n/a ][fix ] (cmd) build")


class TestRenderSkill(TmpDirTest):
    def test_ai_hint_rows(self):
        p = write(self.dir, "a.yaml",
                  "assets:\n"
                  "  hinted:\n"
                  "    type: repo\n"
                  "    ai-hint: my hint text, with commas\n"
                  "    source-git: https://example.com/r\n"
                  "    target-path: /tmp/r\n"
                  "  silent:\n"
                  "    type: cmd\n"
                  "    cmd: true\n")
        out = rt.render_skill([p], {})
        self.assertIn("| asset | type | ai-hint |", out)
        self.assertIn("| hinted | repo | my hint text, with commas |", out)
        self.assertNotIn("silent", out)


class TestRenderInventory(TmpDirTest):
    YAML = ("# Demo config: builds things.\n"
            "\n"
            "ai-skill:\n"
            "  title: demo\n"
            "  keywords: [demo-kw]\n"
            "  commands:\n"
            "    build it: --env=box -y\n"
            "  notes: |\n"
            "    - note line\n"
            "vars:\n"
            "  # ---- section\n"
            "  TOKEN: secret()\n"
            "  MODE: fast   # how to run\n"
            "  # where it goes\n"
            "  OUT:\n"
            "environments:\n"
            "  local: {}\n"
            "  box:\n"
            "    host: ${RSRCTL_HOST}\n"
            "assets:\n"
            "  default-steps: [tag:t]\n"
            "  a:\n"
            "    type: step\n"
            "    tag: t\n"
            "    cmd: 'true'\n"
            "  b:\n"
            "    type: step\n"
            "    environments:\n"
            "      box: {cmd: 'true'}\n")

    def test_inventory(self):
        p = write(self.dir, "a.yaml", self.YAML)
        out = rt.render_inventory([p], {})
        self.assertIn("name: resurrectool", out)
        self.assertIn("Keywords: demo-kw.", out)
        self.assertIn("### demo", out)
        self.assertIn("— Demo config: builds things.", out)
        self.assertIn("`box` (ssh; host `--host`)", out)
        self.assertIn("`tag:t` = a; `b`", out)
        self.assertIn("default steps: `tag:t`", out)
        self.assertIn("  - local box: a", out)
        self.assertIn("  - box: b", out)
        self.assertIn("`TOKEN` (secret from local $TOKEN)\n", out)
        self.assertIn("`MODE` (`fast`) — how to run", out)
        self.assertIn("`OUT` (unset) — where it goes", out)
        self.assertIn("raise --assets " + rt._tilde(str(Path(p).resolve())) + " --env=box -y", out)
        self.assertIn("- note line", out)

    def test_bad_block(self):
        p = write(self.dir, "a.yaml", "ai-skill:\n  nope: 1\nassets:\n  a: {type: step, cmd: 'true'}\n")
        with self.assertRaises(SystemExit):
            rt.render_inventory([p], {})

    def test_inline_comment(self):
        self.assertEqual(rt._inline_comment("  A: 'x # y'  # real"), "real")
        self.assertEqual(rt._inline_comment("  A: x#y"), "")
        self.assertEqual(rt._inline_comment("  A: \"it''s\" # c"), "c")


class TestMultiEnvMatching(TmpDirTest):
    def _spec(self, yaml_text, env, asset="a"):
        p = write(self.dir, "a.yaml", yaml_text)
        doc = rt._load_yaml(p)
        return rt.resolve_spec(asset, doc["assets"][asset], env, env, set(), p)

    YAML = ("assets:\n"
            "  a:\n"
            "    type: cmd\n"
            "    ssh:\n"
            "    ssh-docker:\n"
            "      cmd: shared\n"
            "    default:\n")

    def test_bodyless_env_key_shares_next_body(self):
        self.assertEqual(self._spec(self.YAML, "ssh")["cmd"], "shared")
        self.assertEqual(self._spec(self.YAML, "ssh-docker")["cmd"], "shared")

    def test_bodyless_default_is_explicit_noop(self):
        self.assertIsNone(self._spec(self.YAML, "local"))
        self.assertIsNone(self._spec(self.YAML, "local-docker"))

    def test_top_level_default_with_override_and_trailing_bodyless_exclusion(self):
        y = ("assets:\n"
             "  a:\n"
             "    type: step\n"
             "    skip-if: 'command -v tool'\n"
             "    cmd: 'exit 1'\n"
             "    environments:\n"
             "      local: { cmd: 'install tool' }\n"
             "      ssh:\n")
        local = self._spec(y, "local")
        self.assertEqual((local["cmd"], local["skip-if"]), ("install tool", "command -v tool"))
        for env in ("local-docker", "ssh-docker"):
            self.assertEqual(self._spec(y, env)["cmd"], "exit 1")
        self.assertIsNone(self._spec(y, "ssh"))


class TestSystemVars(TmpDirTest):
    def setUp(self):
        super().setUp()
        rt.set_system_vars("me@host", "cont-1", str(self.dir))
        self.addCleanup(rt.SYS_VARS.clear)

    def test_top_level_vars_can_default_cli_backed_system_vars(self):
        p = write(self.dir, "a.yaml",
                  "vars:\n  - RSRCTL_HOST: cfg@default\n"
                  "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertEqual(rt.file_root_vars(p)["RSRCTL_HOST"], "cfg@default")

    def test_env_level_vars_default_cli_backed_system_vars(self):
        p = write(self.dir, "a.yaml",
                  "environments:\n"
                  "  d:\n"
                  "    container: c1\n"
                  "    vars:\n"
                  "      RSRCTL_HOST: nope\n"
                  "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        self.assertEqual(rt.load_environments([p])[0]["d"].vars["RSRCTL_HOST"], "nope")

    def test_derived_system_vars_stay_read_only(self):
        p = write(self.dir, "a.yaml",
                  "vars:\n  RSRCTL_WORKDIR_NAME: override\n"
                  "assets:\n  a: {type: step, cmd: true}\n")
        with self.assertRaises(SystemExit):
            rt.file_root_vars(p)

    def test_define_of_system_var_rejected(self):
        with self.assertRaises(SystemExit) as cm:
            rt.parse_defines(["RSRCTL_HOST:x"])
        self.assertIn("read-only", str(cm.exception))

    def test_environments_substituted_with_system_vars(self):
        p = write(self.dir, "a.yaml",
                  "environments:\n"
                  "  rdocker:\n"
                  "    host: ${RSRCTL_HOST}\n"
                  "    container: ${RSRCTL_CONTAINER}\n"
                  "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        e = rt.load_environments([p])[0]["rdocker"]
        self.assertEqual((e.host, e.container), ("me@host", "cont-1"))
        self.assertTrue(e.is_active)

    def test_parametrized_env_inactive_when_unresolved(self):
        rt.set_system_vars(None, "cont-1", str(self.dir))
        p = write(self.dir, "a.yaml",
                  "environments:\n"
                  "  rdocker:\n"
                  "    host: ${RSRCTL_HOST}\n"
                  "    container: ${RSRCTL_CONTAINER}\n"
                  "assets:\n  a:\n    type: cmd\n    cmd: true\n")
        e = rt.load_environments([p])[0]["rdocker"]
        self.assertFalse(e.is_active)

    def test_sys_vars_resolve_read_only(self):
        # system vars resolve from the named-args/init map only
        ctx = rt.resolve_context([], {}, {"RSRCTL_WORKDIR_NAME"}, "p")
        self.assertEqual(ctx["RSRCTL_WORKDIR_NAME"], self.dir.name)


# ======================================================================
# Parallel execution engine: Task serialization, worker protocol,
# scheduling/placement, barrier predicates, and the scheduler itself.
# ======================================================================

class TestTaskSerialization(unittest.TestCase):
    def test_asset_task_round_trip(self):
        t = rt.AssetTask(name="a", env_label="local", kind="cmd",
                         spec={"cmd": "true", "type": "cmd"}, base="/x",
                         var_lines=["V = 1"])
        t.state = rt.FIX
        t.detail = "run it"
        t.claims = ["/p"]
        s = t.to_json()
        u = rt.Task.from_json(s)
        self.assertIsInstance(u, rt.AssetTask)
        self.assertEqual(u.name, "a")
        self.assertEqual(u.spec, {"cmd": "true", "type": "cmd"})
        self.assertEqual(u.state, rt.FIX)
        self.assertEqual(u.claims, ["/p"])

    def test_env_task_round_trip_with_mutated_state(self):
        t = rt.EnvTask(name="e", env_label="e", kind="env",
                       container="c1", envdef={"name": "e", "container": "c1"})
        t.stage = "act"
        t.started = ["c1", "c2"]
        u = rt.Task.from_json(t.to_json())
        self.assertIsInstance(u, rt.EnvTask)
        self.assertEqual(u.stage, "act")
        self.assertEqual(u.started, ["c1", "c2"])
        self.assertEqual(u.envdef, {"name": "e", "container": "c1"})

    def test_runtime_handles_are_not_serialized(self):
        t = rt.AssetTask(name="a", kind="cmd", spec={"cmd": "true"})
        t._popen = object()            # runtime-only handle
        t._outfile = "/tmp/x"
        fields = json.loads(t.to_json())["fields"]
        self.assertNotIn("_popen", fields)
        self.assertNotIn("_outfile", fields)

    def test_unknown_class_rejected(self):
        with self.assertRaises(RuntimeError):
            rt.Task.from_json(json.dumps({"class": "Nope", "v": 1, "fields": {}}))

    def test_version_mismatch_rejected(self):
        with self.assertRaises(RuntimeError):
            rt.Task.from_json(json.dumps({"class": "AssetTask", "v": 99, "fields": {}}))


class TestWorkerProtocol(unittest.TestCase):
    def _worker(self, task_json):
        with tempfile.TemporaryDirectory() as d:
            res = os.path.join(d, "res.json")
            p = subprocess.run([sys.executable, str(ROOT / "resurrectool.py"),
                                "run-task", "--result", res],
                               input=task_json, text=True, capture_output=True)
            result = None
            if os.path.exists(res) and os.path.getsize(res):
                result = rt.Task.from_json(Path(res).read_text())
            return p.returncode, result, p.stdout + p.stderr

    def _cmd(self, **extra):
        return rt.AssetTask(name="c", env_label="local", kind="cmd", file="f",
                            spec={"cmd": extra.pop("cmd", "true"), "type": "cmd",
                                  "where": "local", **extra.pop("spec", {})},
                            base=str(ROOT), workdir=".", **extra)

    def test_check_classifies_fix(self):
        t = self._cmd()                      # no skip-if -> cmd asset is always FIX
        rc, res, _ = self._worker(t.to_json())
        self.assertEqual(rc, 0)
        assert res is not None
        self.assertEqual(res.state, rt.FIX)

    def test_check_skip_if_satisfied(self):
        # a step's default check is always FIX; a satisfied skip-if (rc 0) -> OK
        t = self._cmd(spec={"skip-if": "true"})
        rc, res, _ = self._worker(t.to_json())
        self.assertEqual(rc, 0)
        assert res is not None
        self.assertEqual(res.state, rt.OK)
        self.assertIn("skip-if", res.detail)

    def test_act_runs_and_reports_done(self):
        t = self._cmd(cmd="true")
        t.stage = "act"
        rc, res, _ = self._worker(t.to_json())
        self.assertEqual(rc, 0)
        assert res is not None
        self.assertEqual(res.result, "DONE")

    def test_act_failure_recorded_not_crash(self):
        t = self._cmd(cmd="exit 3")
        t.stage = "act"
        rc, res, _ = self._worker(t.to_json())
        self.assertEqual(rc, 0)              # worker itself completed
        assert res is not None
        self.assertEqual(res.result, "FAILED")
        self.assertTrue(res.error)

    def test_garbage_stdin_is_system_error(self):
        rc, res, _ = self._worker("not json at all")
        self.assertEqual(rc, 3)
        self.assertIsNone(res)


class TestSchedulePlacement(unittest.TestCase):
    def test_asset_fix_becomes_act_at_tail_with_checks_barrier(self):
        t = rt.AssetTask(name="a", kind="cmd", stage="check", state=rt.FIX)
        q = [object(), object()]            # existing heads
        t.schedule(q)
        self.assertEqual(t.stage, "act")
        self.assertEqual(t.getBarrierType(), "CHECKS")
        self.assertIs(q[-1], t)             # appended at TAIL

    def test_asset_ok_is_terminal(self):
        t = rt.AssetTask(name="a", kind="cmd", stage="check", state=rt.OK)
        q = []
        t.schedule(q)
        self.assertTrue(t.terminal())
        self.assertEqual(q, [])

    def test_asset_mismatch_needs_force(self):
        t = rt.AssetTask(name="a", kind="cmd", stage="check", state=rt.MISMATCH, force=False)
        q = []
        t.schedule(q)
        self.assertTrue(t.terminal())       # no force -> not actioned
        t2 = rt.AssetTask(name="a", kind="cmd", stage="check", state=rt.MISMATCH, force=True)
        q2 = []
        t2.schedule(q2)
        self.assertEqual(t2.stage, "act")
        self.assertIs(q2[-1], t2)

    def test_check_only_never_acts(self):
        t = rt.AssetTask(name="a", kind="cmd", stage="check", state=rt.FIX, check_only=True)
        q = []
        t.schedule(q)
        self.assertTrue(t.terminal())
        self.assertEqual(q, [])

    def test_env_fix_goes_to_head_with_no_barrier(self):
        t = rt.EnvTask(name="e", kind="env", stage="check", state=rt.FIX)
        q = [object()]
        t.schedule(q)
        self.assertEqual(t.stage, "act")
        self.assertIsNone(t.getBarrierType())
        self.assertIs(q[0], t)              # inserted at HEAD


class TestTrackBarrier(unittest.TestCase):
    def _asset(self, stage="check", barrier=None):
        t = rt.AssetTask(name="a", kind="cmd", stage=stage)
        t.barrier = barrier
        return t

    def test_reached_when_head_is_checks_action(self):
        tr = rt._Track("e", [self._asset("act", "CHECKS")], [], None)
        self.assertTrue(tr.reached_checks())

    def test_not_reached_while_head_is_a_check(self):
        tr = rt._Track("e", [self._asset("check", None)], [], None)
        self.assertFalse(tr.reached_checks())

    def test_not_reached_while_running(self):
        tr = rt._Track("e", [], [], None)
        tr.running = self._asset()
        self.assertFalse(tr.reached_checks())

    def test_empty_or_halted_counts_as_reached_and_done(self):
        tr = rt._Track("e", [], [], None)
        self.assertTrue(tr.reached_checks())
        self.assertTrue(tr.done())
        tr2 = rt._Track("e", [self._asset("check")], [], None)
        tr2.halted = True
        self.assertTrue(tr2.reached_checks())
        self.assertTrue(tr2.done())


class TestSchedulerIntegration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-sched-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _cmd(self, name, cmd, env):
        return rt.AssetTask(name=name, kind="cmd", env_label=env, file="f.yaml",
                            workdir=".", force=False, check_only=False, base=str(self.dir),
                            spec={"cmd": cmd, "type": "cmd", "where": "local"})

    def _track(self, env, tasks):
        return rt._Track(env, list(tasks), list(tasks), None)

    def _run(self, tracks, check_only=False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rt.run_scheduler(tracks, ["f.yaml"], rt.Ctx(assume_yes=True), check_only, True)
        return rc, plain(buf.getvalue())

    def test_envs_run_in_parallel(self):
        # two tracks, each a single ~0.5s action; parallel => well under the 1.0s serial sum
        a = self._track("e1", [self._cmd("s", "sleep 0.5", "e1")])
        b = self._track("e2", [self._cmd("s", "sleep 0.5", "e2")])
        t0 = time.monotonic()
        rc, _ = self._run([a, b])
        dt = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(dt, 0.9, f"expected parallel (<0.9s), took {dt:.2f}s")

    def test_action_failure_halts_only_its_own_track(self):
        # both tracks share the same asset NAMES (as real runs do); env e1's first
        # action fails, so its second is skipped, while e2 completes both.
        mA = self.dir / "A2"
        mB = self.dir / "B2"
        a = self._track("e1", [self._cmd("a1", "exit 1", "e1"),
                               self._cmd("a2", f"touch {mA}", "e1")])
        b = self._track("e2", [self._cmd("a1", "true", "e2"),
                               self._cmd("a2", f"touch {mB}", "e2")])
        rc, out = self._run([a, b])
        self.assertEqual(rc, 1)                       # an error occurred
        self.assertFalse(mA.exists(), "halted track must not run steps after the failure")
        self.assertTrue(mB.exists(), "other track must still complete")

    def test_check_only_stops_at_barrier_and_applies_nothing(self):
        marker = self.dir / "applied"
        a = self._track("e1", [self._cmd("c", f"touch {marker}", "e1")])
        for t in a.queue:
            t.check_only = True
        rc, out = self._run([a], check_only=True)
        self.assertEqual(rc, 1)                       # FIX outstanding => not ok
        self.assertIn("check:", out)
        self.assertFalse(marker.exists(), "check mode must not apply")

    def _drifted_env_run(self, force, check_only=False):
        """Run one track headed by an EnvTask whose (faked, in-process) probe reports
        a drifted env; returns (rc, out, whether the follow-up step ran)."""
        class _Done:
            returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        def launch(task, _tmp):
            task._popen = _Done()

        def read_result(task):
            res = rt.Task.from_json(task.to_json())
            if task.stage == "check":
                res.state, res.detail = rt.MISMATCH, "compose config changed"
            else:
                res.result = "DONE"
            return res

        marker = self.dir / "step-ran"
        et = rt.EnvTask(name="vm", env_label="vm", kind="env", force=force,
                        check_only=check_only, sysvars={"RSRCTL_KEEP_DOCKER_ON_EXIT": "1"})
        step = self._cmd("step", f"touch {marker}", "vm")
        step.check_only = check_only
        tr = rt._Track("vm", [et, step], [step], et)
        with mock.patch.object(rt.EnvTask, "launch", launch), \
                mock.patch.object(rt.EnvTask, "read_result", read_result), \
                mock.patch.object(rt.EnvTask, "read_output", lambda _t: ""):
            rc, out = self._run([tr], check_only=check_only)
        return rc, out, marker.exists()

    def test_drifted_env_without_force_aborts_before_steps(self):
        rc, out, ran = self._drifted_env_run(force=False)
        self.assertEqual(rc, 2)
        self.assertIn("aborted: vm: environment 'vm' compose config changed "
                      "(needs --force-yeah)", out)
        self.assertFalse(ran, "no step may run on a drifted env without --force-yeah")

    def test_drifted_env_with_force_recreates_and_continues(self):
        rc, out, ran = self._drifted_env_run(force=True)
        self.assertEqual(rc, 0, out)
        self.assertTrue(ran)

    def test_drifted_env_in_check_mode_is_reported_not_aborted(self):
        rc, out, ran = self._drifted_env_run(force=False, check_only=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("aborted", out)
        self.assertIn("needs attention", out)
        self.assertFalse(ran)

    def test_barrier_matrix_prints_before_any_action_output(self):
        marker_line = "APPLIED-MARKER"
        a = self._track("e1", [self._cmd("c", f"echo {marker_line}", "e1")])
        _, out = self._run([a])
        self.assertIn("assets (f.yaml)", out)
        self.assertIn(marker_line, out)
        self.assertLess(out.index("assets (f.yaml)"), out.index(marker_line),
                        "the consolidated matrix must print before actions run")


# ======================================================================
# Output model: live-tail reliability, single-env streaming vs multi-env
# summary blocks, \r/ANSI cleaning, log:false, and a multi-local-env
# execution-timeline test that reconstructs scheduling from side effects.
# ======================================================================

class TestTailReliability(unittest.TestCase):
    def test_tail_delivers_every_byte_exactly_once(self):
        # a child appends in bursts (incl. partial lines, \r, and a multibyte char);
        # tail() must yield each byte exactly once, and the final drain the remainder.
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "o.log")
            t = rt.AssetTask(name="x", kind="cmd")
            t._resultfile = os.path.join(d, "r.json")
            t._outfile = out
            t._out_fh = open(out, "w")
            t._in_fh = open(os.devnull)
            t._read_fh = open(out, "rb")
            bursts = ["line one\n", "partial ", "rest\n", "prog 1\rprog 2\r", "done\n", "café\n"]
            collected = bytearray()
            for b in bursts:
                t._out_fh.write(b)
                t._out_fh.flush()
                collected += t.tail()
            t._out_fh.close()
            collected += t.tail()                      # final drain
            self.assertEqual(bytes(collected), "".join(bursts).encode())
            t.close_streams()


class TestCleanOutput(unittest.TestCase):
    def test_collapses_cr_progress(self):
        s = "Receiving: 1%\rReceiving: 50%\rReceiving: 100%, done.\nnext line\n"
        cleaned = rt._clean_output(s)
        self.assertNotIn("1%", cleaned)
        self.assertNotIn("50%", cleaned)
        self.assertIn("Receiving: 100%, done.", cleaned)
        self.assertIn("next line", cleaned)

    def test_strips_ansi(self):
        s = "\x1b[32mgreen\x1b[0m \x1b[Kmoved"
        self.assertEqual(rt._clean_output(s), "green moved")

    def test_crlf_lines_are_not_eaten(self):
        # a CRLF-terminated line must survive: `line\r\n` must not collapse to "" via
        # split('\r')[-1]. Regression for PTY children (sshd -e, `ssh -t`).
        s = "building\r\nstep two\r\ndone\r\n"
        self.assertEqual(rt._clean_output(s), "building\nstep two\ndone\n")

    def test_strips_mouse_report_midline(self):
        # SGR mouse reports (`\x1b[<btn;col;rowM`) embedded mid-line — the transcript symptom.
        s = "summary: ok=3, fi\x1b[<35;79;37Mx=18"
        self.assertEqual(rt._clean_output(s), "summary: ok=3, fix=18")

    def test_strips_private_mode_toggles(self):
        # mouse-tracking / paste DECSET+DECRST must not leak into the transcript
        s = "\x1b[?1003h\x1b[?1006hlive\x1b[?1003l\x1b[?1006l"
        self.assertEqual(rt._clean_output(s), "live")

    def test_strips_osc_title(self):
        s = "\x1b]0;my title\x07hello"           # OSC terminated by BEL
        self.assertEqual(rt._clean_output(s), "hello")
        s2 = "\x1b]0;t\x1b\\hello"               # OSC terminated by ST
        self.assertEqual(rt._clean_output(s2), "hello")

    def test_collapses_consecutive_duplicates(self):
        # compose's plain writer double-emits network/volume events; a terminal repaints
        # them in place. Collapse adjacent identical lines.
        s = (" Network x Creating\n Network x Creating\n"
             " Network x Created\n Network x Created\n")
        self.assertEqual(rt._clean_output(s), " Network x Creating\n Network x Created\n")

    def test_strips_stray_c0_controls(self):
        s = "a\x00b\x08c\ttab-kept"             # NUL/BS dropped, TAB kept
        self.assertEqual(rt._clean_output(s), "abc\ttab-kept")


class TestReadOutputPath(unittest.TestCase):
    """Exercise the REAL path — write raw child bytes to the capture file, then
    read_output() -> _clean_output — the seam the isolated _clean_output tests miss.
    read_output() must NOT universal-newline-translate `\\r` away (that exploded git's
    progress into hundreds of lines)."""

    def _out(self, raw: bytes) -> str:
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        out = os.path.join(d, "o.log")
        Path(out).write_bytes(raw)
        t = rt.AssetTask(name="x", kind="cmd")
        t._outfile = out
        t._out_fh = open(out, "ab")
        return t.read_output()

    def test_cr_frames_survive_read_then_collapse(self):
        raw = (b"remote: Counting objects:   1% (2/185)\r"
               b"remote: Counting objects:  50% (93/185)\r"
               b"remote: Counting objects: 100% (185/185), done.\n")
        got = self._out(raw)
        self.assertIn("\r", got)                       # read_output kept the frames
        cleaned = rt._clean_output(got)
        self.assertNotIn("1% (2/185)", cleaned)
        self.assertNotIn("50%", cleaned)
        self.assertIn("Counting objects: 100% (185/185), done.", cleaned)
        self.assertEqual(cleaned.count("\n"), 1)       # one frame line + trailing newline

    def test_full_clone_section_collapses_to_a_handful(self):
        frames = "".join(f"Receiving objects: {p}% ({p*145}/14575)\r" for p in range(0, 100))
        raw = (b"Cloning into '/work/ninja'...\n"
               + frames.encode()
               + b"Receiving objects: 100% (14575/14575), done.\n")
        cleaned = rt._clean_output(self._out(raw))
        # 100 progress frames + the header collapse to just a few lines
        self.assertLessEqual(len([ln for ln in cleaned.splitlines() if ln]), 3)
        self.assertIn("Cloning into '/work/ninja'...", cleaned)


class TestStreamSanitizer(unittest.TestCase):
    """Live single-env streaming writes raw child bytes to the real terminal; strip the
    private-mode toggles that would corrupt it, but keep colours/CR so progress animates."""

    def test_strips_mode_toggles_keeps_colour_and_cr(self):
        emit, tail = rt._sanitize_stream("\x1b[?1003h\x1b[32m50%\rdone\x1b[0m\x1b[?1003l", "")
        self.assertEqual(tail, "")
        self.assertNotIn("\x1b[?1003h", emit)
        self.assertNotIn("\x1b[?1003l", emit)
        self.assertIn("\x1b[32m", emit)                # colour kept
        self.assertIn("\r", emit)                      # progress CR kept

    def test_escape_split_across_chunks_is_held_and_stripped(self):
        # a mode toggle straddling a chunk boundary must not half-leak
        emit1, tail1 = rt._sanitize_stream("progress\x1b[?100", "")
        self.assertEqual(emit1, "progress")
        self.assertEqual(tail1, "\x1b[?100")
        emit2, tail2 = rt._sanitize_stream("3h more", tail1)
        self.assertEqual(emit2, " more")               # completed toggle stripped whole
        self.assertEqual(tail2, "")

    def test_bare_trailing_esc_is_held(self):
        emit, tail = rt._sanitize_stream("text\x1b", "")
        self.assertEqual(emit, "text")
        self.assertEqual(tail, "\x1b")


class TestCmdFirstLine(unittest.TestCase):
    def test_skips_set_e_and_comments(self):
        self.assertEqual(rt._cmd_first_line("set -e\n# note\nssh host 'git clone x'"),
                         "ssh host 'git clone x'")

    def test_falls_back_when_only_boilerplate(self):
        self.assertEqual(rt._cmd_first_line("set -e"), "set -e")

    def test_empty(self):
        self.assertEqual(rt._cmd_first_line("   \n  \n"), "")


class TestLogField(unittest.TestCase):
    def _spec(self, text, env="local"):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        p = d / "a.yaml"
        p.write_text(text)
        node = rt.load_assets(str(p))["a"]
        return rt.resolve_spec("a", node, env, env, set(), str(p))

    def test_log_field_is_accepted_on_cmd(self):
        spec = self._spec("assets:\n  a:\n    type: cmd\n    log: false\n    cmd: true\n")
        self.assertIn("log", spec)
        self.assertIs(spec["log"], False)

    def test_task_logs_helper(self):
        on = rt.AssetTask(name="a", kind="cmd", spec={"cmd": "true"})
        off = rt.AssetTask(name="a", kind="cmd", spec={"cmd": "true", "log": False})
        self.assertTrue(rt._task_logs(on))
        self.assertFalse(rt._task_logs(off))
        self.assertTrue(rt._task_logs(rt.EnvTask(name="e", kind="env")))   # env always logs

    def test_scalar_and_dual_sink_forms(self):
        self.assertEqual(rt._log_options(self._spec("assets:\n  a:\n    type: step\n    log: stdout\n    cmd: true\n")["log"]),
                         (True, None))
        spec = self._spec("assets:\n  a:\n    type: step\n    log: [stdout, 'file:logs/build.log']\n    cmd: true\n")
        self.assertEqual(rt._log_options(spec["log"]), (True, "logs/build.log"))
        self.assertEqual(rt._log_options("file:/tmp/one.log"), (False, "/tmp/one.log"))
        for bad in ("file:", "unknown", [], ["stdout", "stdout"], ["no", "stdout"], {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rt._log_options(bad)


class TestOutputModes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-out-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _cmd(self, name, cmd, env, **spec):
        return rt.AssetTask(name=name, kind="cmd", env_label=env, file="f.yaml", workdir=".",
                            base=str(self.dir),
                            spec={"cmd": cmd, "type": "cmd", "where": "local", **spec})

    def _track(self, env, tasks):
        return rt._Track(env, list(tasks), list(tasks), None)

    def _run(self, tracks):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rt.run_scheduler(tracks, ["f.yaml"], rt.Ctx(assume_yes=True), False, True)
        return rc, plain(buf.getvalue())

    def test_single_env_streams_body_once_header_then_done(self):
        # first cmd line ':' keeps the markers out of the plan-matrix summary hint
        a = self._track("solo", [self._cmd("s", ":\necho LINE-A\necho LINE-B", "solo")])
        rc, out = self._run([a])
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("LINE-A"), 1)
        self.assertEqual(out.count("LINE-B"), 1)
        self.assertLess(out.index("asset: s"), out.index("LINE-A"))      # header before body
        self.assertLess(out.index("LINE-B"), out.index("-- DONE"))       # done after body

    def test_multi_env_blocks_are_contiguous_not_interleaved(self):
        a = self._track("e1", [self._cmd("s", "echo A1; echo A2; echo A3", "e1")])
        b = self._track("e2", [self._cmd("s", "echo B1; echo B2; echo B3", "e2")])
        _, out = self._run([a, b])
        lines = [l for l in out.splitlines() if l.strip().endswith(("A1", "A2", "A3", "B1", "B2", "B3"))]
        # each env's three lines must appear consecutively (no cross-env interleaving)
        joined = " ".join(l.split("]")[-1].strip() for l in lines)
        self.assertRegex(joined, r"A1 A2 A3")
        self.assertRegex(joined, r"B1 B2 B3")

    def test_log_false_suppresses_body_on_success_prints_on_failure(self):
        # ':' first line keeps the marker out of the plan-matrix summary hint
        ok = self._track("e1", [self._cmd("s", ":\necho SECRET-OK", "e1", **{"log": False})])
        _, out = self._run([ok])
        self.assertNotIn("SECRET-OK", out)                # body suppressed on success
        self.assertIn("-- DONE", out)
        bad = self._track("e2", [self._cmd("s", ":\necho SECRET-FAIL\nexit 1", "e2", **{"log": False})])
        rc, out = self._run([bad])
        self.assertEqual(rc, 1)
        self.assertIn("SECRET-FAIL", out)                 # always shown on failure
        self.assertIn("-- FAILED", out)

    def _background(self, tracks):
        import threading
        buf = io.StringIO()
        result = []

        def run():
            with contextlib.redirect_stdout(buf):
                result.append(rt.run_scheduler(tracks, ["f.yaml"], rt.Ctx(assume_yes=True), False, True))

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(lambda: thread.join(timeout=10))
        return buf, result, thread

    def _await(self, condition):
        import time
        until = time.monotonic() + 8
        while not condition():
            if time.monotonic() >= until:
                self.fail("task did not reach expected progress")
            time.sleep(0.02)

    def test_single_running_step_streams_live_indented_lines(self):
        started, release = self.dir / "single-started", self.dir / "single-release"
        cmd = f":\nprintf 'ONE\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done; printf 'TWO\\n'"
        buf, result, thread = self._background([self._track("solo", [self._cmd("s", cmd, "solo")])])
        self._await(lambda: started.exists() and "[solo] ONE" in buf.getvalue())
        self.assertTrue(thread.is_alive())
        release.touch()
        thread.join(timeout=10)
        self.assertEqual(result, [0])
        text = plain(buf.getvalue())
        self.assertEqual(text.count("  [solo] ONE"), 1)
        self.assertEqual(text.count("  [solo] TWO"), 1)

    def test_concurrent_steps_buffer_until_completion(self):
        release = self.dir / "multi-release"
        tracks = []
        for env in ("e1", "e2"):
            started = self.dir / (env + "-started")
            cmd = f":\nprintf '{env}-ONE\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done; printf '{env}-TWO\\n'"
            tracks.append(self._track(env, [self._cmd("s", cmd, env)]))
        buf, result, thread = self._background(tracks)
        self._await(lambda: (self.dir / "e1-started").exists() and (self.dir / "e2-started").exists())
        self.assertNotIn("e1-ONE", buf.getvalue())
        self.assertNotIn("e2-ONE", buf.getvalue())
        release.touch()
        thread.join(timeout=10)
        self.assertEqual(result, [0])
        text = plain(buf.getvalue())
        for env in ("e1", "e2"):
            self.assertEqual(text.count(f"[{env}] {env}-ONE"), 1)
            self.assertLess(text.index(f"[{env}] {env}-ONE"), text.index(f"[{env}] {env}-TWO"))

    def test_only_running_track_streams_even_when_other_track_is_empty(self):
        started, release = self.dir / "active-started", self.dir / "active-release"
        cmd = f":\nprintf 'ALONE\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done"
        idle = self._track("idle", [])
        idle.render = [rt.AssetTask(name="s", kind="cmd", env_label="idle", file="f.yaml",
                                    stage="done", state=rt.NA)]
        tracks = [self._track("active", [self._cmd("s", cmd, "active")]), idle]
        buf, result, thread = self._background(tracks)
        try:
            self._await(lambda: started.exists() and "[active] ALONE" in buf.getvalue())
            self.assertTrue(thread.is_alive())
        finally:
            release.touch()
            thread.join(timeout=10)
        self.assertEqual(result, [0])

    def test_dual_sink_streams_file_and_stdout_without_duplicates(self):
        started, release = self.dir / "file-started", self.dir / "file-release"
        path = self.dir / "logs" / "build.log"
        cmd = f":\nprintf 'FIRST\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done; printf 'SECOND\\n'"
        task = self._cmd("s", cmd, "solo", **{"log": ["stdout", "file:logs/build.log"]})
        task.workdir = str(self.dir)
        buf, result, thread = self._background([self._track("solo", [task])])
        self._await(lambda: started.exists() and path.exists() and b"FIRST\n" in path.read_bytes())
        self.assertIn("[solo] FIRST", buf.getvalue())
        release.touch()
        thread.join(timeout=10)
        self.assertEqual(result, [0])
        self.assertEqual(path.read_bytes(), b"FIRST\nSECOND\n")
        self.assertEqual(plain(buf.getvalue()).count("[solo] FIRST"), 1)

    def test_file_only_streams_to_file_while_single_task_is_running(self):
        started, release = self.dir / "only-file-started", self.dir / "only-file-release"
        path = self.dir / "only-file.log"
        cmd = f":\nprintf 'EARLY\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done; printf 'LATE\\n'"
        buf, result, thread = self._background([self._track("solo", [
            self._cmd("s", cmd, "solo", **{"log": "file:" + str(path)})])])
        try:
            self._await(lambda: started.exists() and path.exists() and b"EARLY\n" in path.read_bytes())
            self.assertNotIn("EARLY", buf.getvalue())
        finally:
            release.touch()
            thread.join(timeout=10)
        self.assertEqual(result, [0])
        self.assertEqual(path.read_bytes(), b"EARLY\nLATE\n")

    def test_concurrent_file_log_is_written_on_completion(self):
        started, release = self.dir / "buffered-started", self.dir / "buffered-release"
        path = self.dir / "buffered.log"
        blocking = self._cmd("s", f":\nprintf 'BUFFERED\\n'; touch {started}; while [ ! -e {release} ]; do sleep 0.02; done", "e1",
                             **{"log": "file:" + str(path)})
        other = self._cmd("s", f":\ntouch {self.dir / 'other-started'}; while [ ! -e {release} ]; do sleep 0.02; done", "e2")
        buf, result, thread = self._background([self._track("e1", [blocking]), self._track("e2", [other])])
        try:
            self._await(lambda: started.exists() and (self.dir / "other-started").exists())
            self.assertTrue(thread.is_alive())
            self.assertEqual(path.read_bytes() if path.exists() else b"", b"")
        finally:
            release.touch()
            thread.join(timeout=10)
        self.assertEqual(result, [0])
        self.assertEqual(path.read_bytes(), b"BUFFERED\n")

    def test_file_only_logs_raw_bytes_but_reports_failure_on_stdout(self):
        path = self.dir / "output.log"
        bad = self._track("solo", [self._cmd("s", ":\nprintf 'FAILED-BODY\\n'; exit 4", "solo",
                                        **{"log": "file:" + str(path)})])
        rc, text = self._run([bad])
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_bytes(), b"FAILED-BODY\n")
        self.assertIn("[solo] FAILED-BODY", text)

    def test_file_log_open_error_aborts_cleanly_before_launch(self):
        task = self._cmd("s", ":\nprintf 'SHOULD-NOT-RUN\\n'", "solo",
                         **{"log": "file:" + str(self.dir)})
        rc, text = self._run([self._track("solo", [task])])
        self.assertEqual(rc, 2)
        self.assertIn("cannot open log", text)
        self.assertNotIn("SHOULD-NOT-RUN", text)


    def test_done_footer_carries_the_step_duration(self):
        rc, out = self._run([self._track("solo", [self._cmd("s", ":\nsleep 0.3", "solo")])])
        self.assertEqual(rc, 0)
        m = re.search(r"\[solo\] -- DONE in (\d+\.\d)s", out)
        self.assertIsNotNone(m, out)
        self.assertGreaterEqual(float(m.group(1)), 0.3)
        bad = self._track("solo", [self._cmd("s", ":\nexit 1", "solo")])
        _, out = self._run([bad])
        self.assertNotIn("DONE", out.split("asset: s", 1)[1])    # a failed step has no DONE line


class TestLogPath(unittest.TestCase):
    """`raise --log-path DIR`: default per-asset log files and the whole-run log."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-logpath-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _task(self, name="build", env="vm-docker", **spec):
        return rt.AssetTask(name=name, kind="cmd", env_label=env, workdir=str(self.dir),
                            spec={"cmd": "true", **spec})

    def test_default_file_only_when_log_path_is_given_and_log_is_not_off_or_own_file(self):
        logs = self.dir / "logs"
        with mock.patch.object(rt, "LOG_PATH", None):
            self.assertIsNone(rt._log_file(self._task()))
        with mock.patch.object(rt, "LOG_PATH", logs):
            self.assertEqual(rt._log_file(self._task()), logs / "vm-docker-build.log")
            self.assertEqual(rt._log_file(self._task(log="stdout")), logs / "vm-docker-build.log")
            self.assertEqual(rt._log_file(self._task(name="a/b c", env="")), logs / "local-a_b_c.log")
            self.assertIsNone(rt._log_file(self._task(log="no")))
            self.assertIsNone(rt._log_file(self._task(log=False)))
            self.assertEqual(rt._log_file(self._task(log="file:own.log")), self.dir / "own.log")
            self.assertEqual(rt._log_file(self._task(log=["stdout", "file:/x/own.log"])),
                             Path("/x/own.log"))
            self.assertIsNone(rt._log_file(rt.EnvTask(name="e", kind="env")))

    def _raise(self, assets: str, *extra: str):
        (self.dir / "f.yaml").write_text(assets)
        return subprocess.run([sys.executable, str(ROOT / "resurrectool.py"), "raise",
                               "--assets", "f.yaml", "-y", "--log-path", "out/logs", *extra],
                              cwd=self.dir, capture_output=True, text=True, timeout=60)

    def test_run_log_holds_whole_output_and_exit_code_step_logs_go_beside_it(self):
        r = self._raise("assets:\n"
                        "  hello:\n    type: step\n"
                        "    cmd: \"echo HELLO-OUT; printf 'p1\\rp2\\n'; echo HELLO-ERR >&2\"\n"
                        "  quiet:\n    type: step\n    log: no\n    cmd: echo QUIET\n"
                        "  bad:\n    type: step\n    cmd: \"echo BAD; exit 3\"\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("HELLO-OUT", r.stdout)                    # the terminal still gets it all
        logs = self.dir / "out" / "logs"
        self.assertEqual(sorted(p.name for p in logs.iterdir()),
                         ["local-bad.log", "local-hello.log", "resurrectool.log"])
        self.assertEqual((logs / "local-hello.log").read_bytes(), b"HELLO-OUT\np1\rp2\nHELLO-ERR\n")
        run = (logs / "resurrectool.log").read_text()
        for want in ("[local] HELLO-OUT", "[local] p2", "[local] HELLO-ERR", "[local] BAD",
                     "-- FAILED", "<<< summary:"):
            self.assertIn(want, run)
        self.assertNotIn("[local] p1", run)                     # \r progress collapsed
        self.assertNotIn("\x1b", run)
        self.assertRegex(run, r"asset: quiet \(step\) <<<\n  \[local\] -- DONE in \d+\.\ds\n")
        self.assertTrue(run.endswith("\nresurrectool: exit=1\n"), run[-200:])

    def test_run_log_records_early_errors_too(self):
        r = subprocess.run([sys.executable, str(ROOT / "resurrectool.py"), "raise",
                            "--assets", "missing.yaml", "--log-path", "logs"],
                           cwd=self.dir, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("assets file not found", r.stderr)
        self.assertEqual((self.dir / "logs" / "resurrectool.log").read_text().splitlines()[-2:],
                         ["ERROR: assets file not found: missing.yaml", "resurrectool: exit=1"])


class TestExecutionTimeline(unittest.TestCase):
    """Several LOCAL envs, each a sequence of cmd assets. skip-if records a 'check'
    event and forces the action; the action records an 'act' event. The append-ordered
    event log is the real execution timeline, from which we assert scheduling: all
    checks precede all actions (CHECKS barrier), per-env order is preserved, and the
    action phase runs the envs in parallel."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-timeline-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.log = self.dir / "events.log"

    def _asset(self, env, name, sleep=0.0):
        skip = f"printf '%s check %s\\n' {env} {name} >> {self.log}; exit 1"   # record + not-skip
        act = f"printf '%s act %s\\n' {env} {name} >> {self.log}"
        if sleep:
            act = f"sleep {sleep}; " + act
        return rt.AssetTask(name=name, kind="cmd", env_label=env, file="f.yaml", workdir=".",
                            base=str(self.dir),
                            spec={"type": "cmd", "where": "local", "skip-if": skip, "cmd": act})

    def test_timeline_barrier_order_and_parallelism(self):
        envs = ["e1", "e2", "e3"]
        tracks = [rt._Track(e, ts := [self._asset(e, "a1", 0.3), self._asset(e, "a2", 0.3)],
                            list(ts), None) for e in envs]
        buf = io.StringIO()
        t0 = time.monotonic()
        with contextlib.redirect_stdout(buf):
            rc = rt.run_scheduler(tracks, ["f.yaml"], rt.Ctx(assume_yes=True), False, True)
        dt = time.monotonic() - t0
        self.assertEqual(rc, 0)

        events = [ln.split() for ln in self.log.read_text().splitlines() if ln.strip()]
        checks = [(i, e, n) for i, (e, ph, n) in enumerate(events) if ph == "check"]
        acts = [(i, e, n) for i, (e, ph, n) in enumerate(events) if ph == "act"]

        # every asset of every env recorded both a check and an act
        self.assertEqual(len(checks), 6)
        self.assertEqual(len(acts), 6)

        # CHECKS barrier: every check happens before every action, globally
        self.assertLess(max(i for i, _, _ in checks), min(i for i, _, _ in acts))

        # per-env ordering preserved for both phases (a1 before a2)
        for e in envs:
            ec = [n for _, ce, n in checks if ce == e]
            ea = [n for _, ae, n in acts if ae == e]
            self.assertEqual(ec, ["a1", "a2"], f"{e} checks out of order: {ec}")
            self.assertEqual(ea, ["a1", "a2"], f"{e} actions out of order: {ea}")

        # action phase ran the three envs in parallel (serial would be ~1.8s for 6x0.3s)
        self.assertLess(dt, 1.7, f"expected parallel action phase, took {dt:.2f}s")

    def test_action_failure_stops_only_the_failing_env_timeline(self):
        good = ["e1", "e3"]
        tracks = []
        for e in good:
            ts = [self._asset(e, "a1"), self._asset(e, "a2")]
            tracks.append(rt._Track(e, list(ts), list(ts), None))
        # e2's first action fails -> its a2 must never record an act
        bad_a1 = rt.AssetTask(name="a1", kind="cmd", env_label="e2", file="f.yaml", workdir=".",
                              base=str(self.dir),
                              spec={"type": "cmd", "where": "local",
                                    "skip-if": f"printf 'e2 check a1\\n' >> {self.log}; exit 1",
                                    "cmd": f"printf 'e2 act a1\\n' >> {self.log}; exit 1"})
        bad_a2 = self._asset("e2", "a2")
        tracks.insert(1, rt._Track("e2", [bad_a1, bad_a2], [bad_a1, bad_a2], None))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rt.run_scheduler(tracks, ["f.yaml"], rt.Ctx(assume_yes=True), False, True)
        self.assertEqual(rc, 1)
        acts = [ln for ln in self.log.read_text().splitlines() if " act " in ln]
        self.assertIn("e2 act a1", acts)               # the failing action ran
        self.assertNotIn("e2 act a2", acts)            # but the halted track went no further
        self.assertIn("e1 act a2", acts)               # other envs completed
        self.assertIn("e3 act a2", acts)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0); it is gone for our purposes
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(st.stdout.strip()) and not st.stdout.strip().startswith("Z")


class TestAbortStopsEverything(unittest.TestCase):
    """Ctrl+C (or SIGTERM) on `raise` stops every process the run started, at once:
    local ones by their process group, target-side ones by their pidfile."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-abort-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _start(self, body: str):
        (self.dir / "f.yaml").write_text(
            "assets:\n"
            "  long:\n    type: step\n    cmd: |\n"
            + "".join(f"      {ln}\n" for ln in body.splitlines())
            + "  never:\n    type: step\n    cmd: touch never-ran\n")
        p = subprocess.Popen([sys.executable, str(ROOT / "resurrectool.py"), "raise",
                              "--assets", "f.yaml", "-y"], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        until = time.monotonic() + 30
        pids = self.dir / "pids"
        while not (pids.exists() and len(pids.read_text().split()) >= 2):
            if time.monotonic() > until or p.poll() is not None:
                self.fail("step did not start: " + (p.stdout.read() if p.poll() is not None else ""))
            time.sleep(0.05)
        return p, [int(x) for x in pids.read_text().split()]

    def _assert_all_stopped(self, p, sig, pids):
        t0 = time.monotonic()
        p.send_signal(sig)
        out, _ = p.communicate(timeout=20)
        took = time.monotonic() - t0
        self.assertEqual(p.returncode, 130, out)
        self.assertLess(took, 5, f"exit took {took:.1f}s\n{out}")
        time.sleep(0.2)
        self.assertEqual([x for x in pids if _alive(x)], [], out)
        self.assertFalse((self.dir / "never-ran").exists(), "queued step ran after abort")
        self.assertIn("aborted: interrupted", plain(out))
        return out

    def test_sigint_stops_local_job_even_if_it_ignores_term(self):
        p, pids = self._start("trap '' TERM\nsleep 300 & echo $! >> pids\n"
                              "sleep 301 & echo $! >> pids\nwait")
        out = self._assert_all_stopped(p, signal.SIGINT, pids)
        self.assertRegex(plain(out), r"stopped 1 running task\(s\) and 1 process group")

    def test_sigterm_is_an_interrupt_too(self):
        p, pids = self._start("sleep 300 & echo $! >> pids\nsleep 301 & echo $! >> pids\nwait")
        self._assert_all_stopped(p, signal.SIGTERM, pids)


class TestOwnedTargetCmd(unittest.TestCase):
    """The target-side wrapper and reap script, run with the local sh (setsid, or the perl
    fallback on macOS): exit codes survive, a pre-cancelled job never starts, and the reap
    stops a whole job group, TERM-ignoring members included."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rt-owned-")
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _sh(self, script, **kw):
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30, **kw)

    def test_exit_code_and_pidfile_cleanup(self):
        pf = str(self.dir / "j.pid")
        r = self._sh(rt._owned_target_cmd("echo out; exit 7", pf))
        self.assertEqual((r.returncode, r.stdout), (7, "out\n"))
        self.assertFalse(Path(pf).exists())

    def test_cancelled_job_never_starts(self):
        pf = str(self.dir / "j.pid")
        Path(pf + ".cancel").touch()
        r = self._sh(rt._owned_target_cmd(f"touch {self.dir}/ran", pf))
        self.assertEqual(r.returncode, 130)
        self.assertFalse((self.dir / "ran").exists())

    def test_reap_stops_the_whole_group(self):
        pf, pids = str(self.dir / "j.pid"), self.dir / "pids"
        job = rt._owned_target_cmd(f"trap '' TERM; sleep 300 & echo $! >> {pids}; "
                                   f"sleep 301 & echo $! >> {pids}; wait", pf)
        p = subprocess.Popen(["sh", "-c", job], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        until = time.monotonic() + 10
        while not (pids.exists() and len(pids.read_text().split()) >= 2 and Path(pf).exists()):
            self.assertLess(time.monotonic(), until, "job did not start")
            time.sleep(0.05)
        t0 = time.monotonic()
        r = self._sh(rt._reap_script([pf, str(self.dir / "missing.pid")]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.monotonic() - t0, 4)
        p.wait(timeout=5)
        self.assertEqual([x for x in map(int, pids.read_text().split()) if _alive(x)], [])

    def test_reap_with_nothing_registered_is_a_noop(self):
        r = self._sh(rt._reap_script([str(self.dir / "none.pid")]))
        self.assertEqual(r.returncode, 0)
