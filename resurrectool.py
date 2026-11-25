#!/usr/bin/env python3

import argparse
import codecs
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, NoReturn, Optional, Sequence, Set, Tuple, cast

TOOL_DIR = Path(__file__).resolve().parent
VENV = TOOL_DIR / ".venv"
LAUNCHER = TOOL_DIR / "resurrectool"
PYYAML_PIN = "pyyaml>=6,<7"
DEFAULT_ARTIFACTS = "/tmp/resurrectool/artifacts"

ENV_TYPES = ("local", "local-docker", "ssh", "ssh-docker")
PLATFORMS = ("Linux", "Darwin")
# section keys reserved across environments/asset-environments blocks
RESERVED_KEYS = ENV_TYPES + ("default",) + PLATFORMS
ASSET_DEFAULTS = ("default-envs", "default-steps")
# kept for back-compat with helpers that iterate the four system env-type names
ENV_NAMES = ENV_TYPES
ENV_KEYS = ENV_TYPES + ("default",)

SYS_PREFIX = "RSRCTL_"

# CLI-backed system vars: each mirrors a command-line arg. A file-GLOBAL `vars:` may set
# one of these as a DEFAULT (used only when the arg was not passed); the CLI always wins.
SYS_ARG_VARS = (
    "RSRCTL_HOST", "RSRCTL_CONTAINER", "RSRCTL_CONTAINER_USER", "RSRCTL_ENV",
    "RSRCTL_WORKDIR", "RSRCTL_REMOTE_WORKDIR", "RSRCTL_YES", "RSRCTL_FORCE_YEAH",
    "RSRCTL_KEEP_DOCKER_ON_EXIT", "RSRCTL_CHECK", "RSRCTL_ARTIFACTS",
)
# derived system vars: computed by the tool, READ-ONLY everywhere (never settable in yaml).
# RSRCTL_ASSETS = the DIR holding the assets file currently being resolved;
# RSRCTL_ASSETS_NAME = that file's name (from --assets), so
# ${RSRCTL_ASSETS}/${RSRCTL_ASSETS_NAME} is always the assets file's full path.
SYS_DERIVED_VARS = (
    "RSRCTL_WORKDIR_NAME", "RSRCTL_REMOTE_WORKDIR_NAME",
    "RSRCTL_ENV_TYPE", "RSRCTL_ENV_NAME",
    "RSRCTL_PLATFORM", "RSRCTL_ASSET_NAME",
    "RSRCTL_ASSETS", "RSRCTL_ASSETS_NAME",
)
SYS_ALL_VARS = SYS_ARG_VARS + SYS_DERIVED_VARS

# SYS_VARS: values resolved from the actual invocation (CLI / detection) — highest priority.
# SYS_DEFAULTS: fallbacks, incl. any CLI-backed defaults lifted from a file-global `vars:`.
SYS_VARS: Dict[str, str] = {}
SYS_DEFAULTS: Dict[str, str] = {}


def set_system_vars(host: Optional[str] = None, container: Optional[str] = None,
                     workdir: Optional[str] = None, *, container_user: Optional[str] = None,
                     remote_workdir: Optional[str] = None,
                    env: Optional[str] = None, assets: Optional[List[str]] = None,
                    yes: bool = False, force_yeah: bool = False,
                    keep_docker: bool = False, check: bool = False,
                    artifacts: Optional[str] = None,
                    global_defaults: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Seed the CLI-backed system vars from the invocation. Derived per-target vars
    (ENV_TYPE/ENV_NAME/PLATFORM/ASSET_NAME) are layered on later, per target/asset, via
    set_runtime_vars(). global_defaults carries CLI-backed RSRCTL_* lifted from a file's
    top-level vars: they fill an arg that was not passed."""
    SYS_VARS.clear()
    gd = global_defaults or {}

    def arg_or_default(name: str, value: Optional[str]) -> Optional[str]:
        if value not in (None, ""):
            return value
        return gd.get(name)

    host = arg_or_default("RSRCTL_HOST", host)
    container = arg_or_default("RSRCTL_CONTAINER", container)
    container_user = arg_or_default("RSRCTL_CONTAINER_USER", container_user)
    if host:
        SYS_VARS["RSRCTL_HOST"] = host
    if container:
        SYS_VARS["RSRCTL_CONTAINER"] = container
    if container_user:
        SYS_VARS["RSRCTL_CONTAINER_USER"] = container_user
    if env:
        SYS_VARS["RSRCTL_ENV"] = env
    if assets:
        # --assets maps to the DERIVED pair: RSRCTL_ASSETS (dir) + RSRCTL_ASSETS_NAME
        # (file name). Seeded from the first file here; re-pointed per file during
        # planning by set_assets_vars().
        set_assets_vars(assets[0])
    art = arg_or_default("RSRCTL_ARTIFACTS", artifacts) or DEFAULT_ARTIFACTS
    SYS_VARS["RSRCTL_ARTIFACTS"] = art
    for key, enabled in (("RSRCTL_YES", yes), ("RSRCTL_FORCE_YEAH", force_yeah),
                         ("RSRCTL_KEEP_DOCKER_ON_EXIT", keep_docker), ("RSRCTL_CHECK", check)):
        SYS_VARS[key] = "1" if enabled or gd.get(key, "").lower() in ("1", "true", "yes") else "0"

    wd_src = arg_or_default("RSRCTL_WORKDIR", workdir)
    cwd = os.getcwd()
    wd = os.path.abspath(expand(wd_src)) if wd_src else cwd
    remote_src = arg_or_default("RSRCTL_REMOTE_WORKDIR", remote_workdir)
    remote = remote_src or wd
    if not os.path.isabs(remote):
        raise ValueError(f"remote workdir must be an absolute path: {remote!r}")
    SYS_VARS["RSRCTL_WORKDIR"] = wd
    SYS_VARS["RSRCTL_WORKDIR_NAME"] = os.path.basename(wd.rstrip("/")) or "/"
    SYS_VARS["RSRCTL_REMOTE_WORKDIR"] = remote
    SYS_VARS["RSRCTL_REMOTE_WORKDIR_NAME"] = os.path.basename(remote.rstrip("/")) or "/"
    SYS_DEFAULTS.clear()
    SYS_DEFAULTS.update({
        "RSRCTL_HOST": "", "RSRCTL_CONTAINER": "", "RSRCTL_CONTAINER_USER": "",
        "RSRCTL_ENV": "",
        "RSRCTL_ASSETS": "", "RSRCTL_ASSETS_NAME": "",
        "RSRCTL_ARTIFACTS": DEFAULT_ARTIFACTS,
        "RSRCTL_YES": "0", "RSRCTL_FORCE_YEAH": "0",
        "RSRCTL_KEEP_DOCKER_ON_EXIT": "0", "RSRCTL_CHECK": "0",
        "RSRCTL_WORKDIR": cwd,
        "RSRCTL_WORKDIR_NAME": os.path.basename(cwd.rstrip("/")) or "/",
        "RSRCTL_REMOTE_WORKDIR": cwd,
        "RSRCTL_REMOTE_WORKDIR_NAME": os.path.basename(cwd.rstrip("/")) or "/",
        "RSRCTL_ENV_TYPE": "", "RSRCTL_ENV_NAME": "",
        "RSRCTL_PLATFORM": "", "RSRCTL_ASSET_NAME": "",
    })
    return {**SYS_DEFAULTS, **SYS_VARS}


def set_assets_vars(path: str) -> None:
    """Point the derived RSRCTL_ASSETS / RSRCTL_ASSETS_NAME pair at one assets file:
    RSRCTL_ASSETS = the file's absolute directory, RSRCTL_ASSETS_NAME = its file name.
    Called per assets file during planning (each file's assets resolve against their own
    file's location), so ${RSRCTL_ASSETS}/${RSRCTL_ASSETS_NAME} is always the full path
    of the file that declared the asset."""
    p = Path(expand(path)).resolve()
    SYS_VARS["RSRCTL_ASSETS"] = str(p.parent)
    SYS_VARS["RSRCTL_ASSETS_NAME"] = p.name


def set_runtime_vars(env_type: Optional[str] = None, env_name: Optional[str] = None,
                     platform: Optional[str] = None, asset_name: Optional[str] = None) -> None:
    """Layer the per-target / per-asset DERIVED system vars onto SYS_VARS before resolving
    that target's (or asset's) fields. Read-only to yaml; only the tool sets them."""
    if env_type is not None:
        SYS_VARS["RSRCTL_ENV_TYPE"] = env_type
    if env_name is not None:
        SYS_VARS["RSRCTL_ENV_NAME"] = env_name
    if platform is not None:
        SYS_VARS["RSRCTL_PLATFORM"] = platform
    if asset_name is not None:
        SYS_VARS["RSRCTL_ASSET_NAME"] = asset_name


def detect_platform(uname_s: str) -> str:
    """Map `uname -s` (or platform.system()) output to a canonical platform. Pure and
    bulletproof: the ONLY place platform strings are interpreted, so it is exhaustively
    unit-tested against hardcoded outputs for macOS and Ubuntu Linux."""
    s = (uname_s or "").strip()
    low = s.lower()
    if low == "linux" or low.startswith("linux"):
        return "Linux"
    if low == "darwin" or low.startswith("darwin"):
        return "Darwin"
    raise ValueError(f"unsupported platform from uname: {s!r} (expected Linux or Darwin)")

_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


GREEN = functools.partial(_c, "32")
RED = functools.partial(_c, "31")
YELLOW = functools.partial(_c, "33")
DIM = functools.partial(_c, "2")
BOLD = functools.partial(_c, "1")


class Bar:

    def __init__(self, label: str, width: int = 28):
        self.label, self.width, self.frac = label, width, 0.0

    def set(self, frac: float):
        self.frac = max(0.0, min(1.0, frac))
        if not _TTY:
            return
        fill = int(self.width * self.frac)
        bar = "#" * fill + "." * (self.width - fill)
        sys.stdout.write(f"\r{int(self.frac * 100):3d}% [{bar}] {self.label}")
        sys.stdout.flush()

    def done(self):
        self.set(1.0)
        if _TTY:
            sys.stdout.write("\n")
            sys.stdout.flush()


@dataclass
class Ctx:
    assume_yes: bool = False
    force: bool = False
    workdir: str = "."
    remote_workdir: Optional[str] = None


def artifacts_root() -> str:
    """Staging + bundle root, per host. config.yaml is deprecated: this comes from
    RSRCTL_ARTIFACTS (CLI --artifacts / global vars default), else DEFAULT_ARTIFACTS.
    The value is resolved on whichever host it is used (~ and relative paths expand
    on the target's own shell)."""
    return SYS_VARS.get("RSRCTL_ARTIFACTS") or SYS_DEFAULTS.get("RSRCTL_ARTIFACTS",
                                                                 DEFAULT_ARTIFACTS)


def data_path() -> str:                       # back-compat alias for staging callers
    return artifacts_root()


@dataclass
class Target:
    host: Optional[str] = None
    container: Optional[str] = None
    container_user: Optional[str] = None

    @property
    def is_local(self) -> bool:
        return self.host is None and self.container is None

    @property
    def env_name(self) -> str:
        if self.host and self.container:
            return "ssh-docker"
        if self.host:
            return "ssh"
        if self.container:
            return "local-docker"
        return "local"

    def describe(self) -> str:
        parts = [self.host or "localhost"]
        if self.container:
            parts.append(f"container:{self.container}")
        return " :: ".join(parts)


def rq(path: str) -> str:
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


class Exec:

    def __init__(self, target: Target, secrets: Sequence[str] = ()):
        self.t = target
        # Secret NAMES this executor delivers (values come from the local process env):
        #   local         -> inherited by every subprocess
        #   local-docker  -> `docker exec -e NAME` (the docker CLI reads the value from its env)
        #   ssh           -> one value per stdin line, `IFS= read -r NAME; export NAME` remotely
        #   ssh-docker    -> stdin + read on the host, then `docker exec -e NAME`
        # The value never appears in argv, on disk, or in printed commands.
        self.secrets = [str(n) for n in secrets]

    def wrap(self, cmd: str) -> str:
        inner = cmd
        if self.t.container:
            u = f" -u {shlex.quote(self.t.container_user)}" if self.t.container_user else ""
            e = "".join(f" -e {n}" for n in self.secrets)
            inner = f"docker exec -i{u}{e} {shlex.quote(self.t.container)} sh -c {shlex.quote(inner)}"
        if self.t.host:
            if self.secrets:
                inner = "".join(f"IFS= read -r {n}; export {n}; " for n in self.secrets) + inner
            inner = f"ssh -o ServerAliveInterval=60 {self.t.host} {shlex.quote(inner)}"
        return inner

    def stdin(self, input_text: Optional[str] = None) -> Optional[str]:
        """stdin for a wrap()ed command: secret values (ssh only) precede the payload."""
        if self.t.host and self.secrets:
            return "".join(_secret_value(n) + "\n" for n in self.secrets) + (input_text or "")
        return input_text

    def run(self, cmd: str, check: bool = False, capture: bool = True,
             timeout: Optional[int] = None,
             input_text: Optional[str] = None) -> subprocess.CompletedProcess:
        pidfile = reg = None
        if self.t.host or self.t.container:
            # An SSH disconnect / docker exec interruption alone does not stop the job
            # on the target. Every target command runs as its own uniquely named process
            # group there, recorded in the reap registry while it runs, so an abort can
            # stop it over a fresh connection (here or, if this worker is gone, in main).
            pidfile = f"/tmp/rsrctl-job-{uuid.uuid4().hex}.pid"
            cmd = _owned_target_cmd(cmd, pidfile)
            reg = _reap_register("remote", {"host": self.t.host, "container": self.t.container,
                                            "pidfile": pidfile})
        wrapped = self.wrap(cmd)
        try:
            r = _run_owned(wrapped, timeout=timeout, capture=capture,
                           input_text=self.stdin(input_text))
        except BaseException:
            if pidfile:
                _reap_target(self.t.host, self.t.container, [pidfile])
            raise
        finally:
            _reap_unregister(reg)
        if check and r.returncode != 0:
            err = (r.stderr or "").strip() if capture else ""
            raise RuntimeError(f"command failed ({r.returncode}): {cmd}" + (f"\n{err}" if err else ""))
        return r

    def out(self, cmd: str) -> str:
        r = self.run(cmd)
        return (r.stdout or "").strip()

    def ok(self, cmd: str) -> bool:
        return self.run(cmd).returncode == 0

    @functools.cached_property
    def home(self) -> str:
        if self.t.is_local:
            return str(Path.home())
        h = self.out("echo $HOME")
        if not h:
            sys.exit(RED(f"cannot resolve $HOME on target {self.t.describe()}"))
        return h

    @functools.cached_property
    def euid(self) -> int:
        if self.t.is_local:
            return os.geteuid()
        try:
            return int(self.out("id -u") or "0")
        except ValueError:
            return 0

    def sudo(self) -> str:
        if self.euid == 0:
            return ""
        return "sudo " if self.ok("command -v sudo >/dev/null 2>&1") else ""

    def abspath(self, p: str) -> str:
        if p == "~":
            return self.home
        if p.startswith("~/"):
            return f"{self.home}/{p[2:]}"
        return p

    def push(self, local: Path, target_path: str) -> None:
        if self.t.is_local:
            dst = Path(os.path.abspath(os.path.expanduser(target_path)))
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy_path(local, dst)
            return
        if self.t.container is None:
            parent = os.path.dirname(target_path) or "."
            _sh(f"ssh {self.t.host} {shlex.quote(f'mkdir -p {rq(parent)}')}")
            src = str(local) + ("/" if local.is_dir() else "")
            _sh(f"rsync -aL --delete {shlex.quote(src)} {self.t.host}:{target_path}"
                + ("/" if local.is_dir() else ""))
            return
        abs_dst = self.abspath(target_path)
        parent = os.path.dirname(abs_dst) or "/"
        self.run(f"mkdir -p {shlex.quote(parent)}", check=True)
        if self.t.host is None:
            if local.is_dir():
                _sh(f"COPYFILE_DISABLE=1 tar --no-xattrs --no-acls "
                    f"-C {shlex.quote(str(local))} -chf - . | "
                    f"docker exec -i {shlex.quote(self.t.container)} "
                    f"sh -c {shlex.quote(f'mkdir -p {shlex.quote(abs_dst)} && tar -xf - -C {shlex.quote(abs_dst)}')}")
            else:
                _sh(f"docker cp -L {shlex.quote(str(local))} "
                    f"{shlex.quote(self.t.container)}:{shlex.quote(abs_dst)}")
            return
        host = Exec(Target(host=self.t.host))
        stage = f"{data_path()}/push/{int(time.time())}-{local.name}"
        stage_parent = os.path.dirname(stage)
        _sh(f"ssh {self.t.host} {shlex.quote(f'mkdir -p {rq(stage_parent)}')}")
        src = str(local) + ("/" if local.is_dir() else "")
        _sh(f"rsync -aL --delete {shlex.quote(src)} {self.t.host}:{stage}"
            + ("/" if local.is_dir() else ""))
        host.run(f"docker cp {rq(stage)} {shlex.quote(self.t.container)}:{shlex.quote(abs_dst)}",
                 check=True)
        host.run(f"rm -rf {rq(stage)}")


def _sh(cmd: str, timeout: Optional[int] = None) -> None:
    r = _run_owned(cmd, timeout=timeout, capture=False)
    if r.returncode != 0:
        raise RuntimeError(f"command failed ({r.returncode}): {cmd}")


def _run_owned(cmd: str, timeout: Optional[int], capture: bool,
               input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    """Always reap the entire *local* transport group, even on timeout or SIGTERM.
    The target-side group is separately reaped by Exec.run when needed."""
    proc = subprocess.Popen(cmd, shell=True, text=True, start_new_session=True,
                            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None)
    # its own session keeps it out of the worker's group: registered, so main can still
    # stop it when the worker itself is killed
    reg = _reap_register("local", {"pgid": proc.pid})
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        if proc.poll() is None:
            _stop_local_groups([proc.pid], reap=proc.poll)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        _reap_unregister(reg)


# ---- process ownership: the reap registry --------------------------------------------
# Every command a worker starts registers itself in the worker's reap dir (handed over in
# RSRCTL_REAP_DIR) for as long as it runs: a local transport by its process group, a
# target command by its pidfile on the target. When main aborts it kills the worker
# first (so nothing new can start), then stops everything still registered: TERM to all
# of it at once, KILL whatever is left after a short grace, then a check that it is gone.

REAP_DIR_ENV = "RSRCTL_REAP_DIR"
REAP_GRACE = 1.0                 # seconds between TERM and KILL on abort
REAP_TIMEOUT = 12                # ceiling for one target's reap (ssh connect included)


def _reap_register(kind: str, data: dict) -> Optional[str]:
    d = os.environ.get(REAP_DIR_ENV)
    if not d:
        return None
    path = os.path.join(d, f"{kind}-{os.getpid()}-{uuid.uuid4().hex}.json")
    try:
        Path(path + ".tmp").write_text(json.dumps({"kind": kind, **data}))
        os.replace(path + ".tmp", path)                 # readers never see a partial entry
    except OSError:
        return None
    return path


def _reap_unregister(path: Optional[str]) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _reap_entries(d: Optional[str]) -> List[dict]:
    out: List[dict] = []
    if not d or not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if name.endswith(".json"):
            try:
                out.append(json.loads(Path(d, name).read_text()))
            except (OSError, ValueError):
                pass
    return out


def _owned_target_cmd(cmd: str, pidfile: str) -> str:
    """Run `cmd` on the target as the leader of a fresh process group whose id lands in
    `pidfile`. A reaper that got there first leaves `<pidfile>.cancel`: the job then never
    starts. The exit code is preserved."""
    pf = shlex.quote(pidfile)
    inner = f"[ -e {pf}.cancel ] && exit 130; echo $$ > {pf}; exec sh -c {shlex.quote(cmd)}"
    qi = shlex.quote(inner)
    # setsid(1) is util-linux/busybox; macOS has none, but always has perl
    return (f"if command -v setsid >/dev/null 2>&1; then setsid sh -c {qi}; "
            f"elif command -v perl >/dev/null 2>&1; then "
            f"perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' sh -c {qi}; "
            f"else sh -c {qi}; fi; rc=$?; rm -f {pf}; exit $rc")


def _reap_script(pidfiles: List[str], grace: float = REAP_GRACE) -> str:
    """Target-side: TERM every job group at once, KILL what outlives `grace`, then
    verify. Exits 1 (listing the survivors) only if something is still alive."""
    pfs = " ".join(shlex.quote(p) for p in pidfiles)
    ticks = max(1, int(grace * 10))
    # ga <pgid>: does a live (non-zombie) process of that group, or that pid, exist? With
    # /proc, zombies don't count: a killed job whose parent is gone may stay a zombie for
    # good under a container's non-reaping PID 1. Builtins only, so polling stays cheap.
    ga = ('ga() { g=$1; if [ -r /proc/self/stat ]; then for s in /proc/[0-9]*/stat; do '
          '{ read -r l < "$s"; } 2>/dev/null || continue; l=${l##*) }; set -- $l; '
          '[ "$1" != Z ] && { [ "$3" = "$g" ] || [ "$s" = "/proc/$g/stat" ]; } && return 0; '
          'done; return 1; fi; kill -0 -"$g" 2>/dev/null || kill -0 "$g" 2>/dev/null; }; ')
    alive = 'alive=""; for p in $ps; do ga "$p" && alive="$alive $p"; done'
    return (ga + f'ps=""; for f in {pfs}; do : > "$f.cancel" 2>/dev/null; '
            'p=$(cat "$f" 2>/dev/null); [ -n "$p" ] && ps="$ps $p"; done; '
            '[ -n "$ps" ] || exit 0; '
            'for p in $ps; do kill -TERM -"$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null; done; '
            f'i=0; while [ $i -lt {ticks} ]; do {alive}; [ -z "$alive" ] && break; '
            'sleep 0.1; i=$((i+1)); done; '
            '[ -z "$alive" ] || for p in $alive; do kill -KILL -"$p" 2>/dev/null; '
            'kill -KILL "$p" 2>/dev/null; done; '
            f'i=0; while [ -n "$alive" ] && [ $i -lt 10 ]; do sleep 0.1; {alive}; i=$((i+1)); done; '
            f'for f in {pfs}; do rm -f "$f"; done; '
            '[ -z "$alive" ] || { echo "still running:$alive" >&2; exit 1; }')


def _reap_target(host: Optional[str], container: Optional[str], pidfiles: List[str],
                 grace: float = REAP_GRACE) -> Optional[str]:
    """Stop target-side jobs over a fresh connection (the original transport may be
    gone). Inside a container as root, so a job is stoppable whichever user ran it.
    Returns None when they are all gone, else what went wrong."""
    tgt = Target(host=host, container=container, container_user="0" if container else None)
    try:
        r = _run_owned(Exec(tgt).wrap(_reap_script(pidfiles, grace)),
                       timeout=REAP_TIMEOUT, capture=True)
    except subprocess.TimeoutExpired:
        return f"no answer within {REAP_TIMEOUT}s"
    except Exception as exc:                          # noqa: BLE001
        return str(exc)
    if r.returncode == 0:
        return None
    return ((r.stderr or "").strip().splitlines() or [f"reap exited {r.returncode}"])[-1]


def _pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stop_local_groups(pgids: List[int], grace: float = REAP_GRACE,
                       reap: Optional[Callable[[], object]] = None) -> List[int]:
    """TERM all the groups at once, KILL the ones that outlive `grace`; returns the
    groups still alive afterwards. `reap` collects our own exited child, which would
    otherwise linger as a zombie that still counts as a group member."""

    def still(gs: List[int]) -> List[int]:
        if reap is not None:
            reap()
        return [g for g in gs if _pg_alive(g)]
    for g in pgids:
        try:
            os.killpg(g, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    until = time.monotonic() + grace
    alive = still(pgids)
    while alive and time.monotonic() < until:
        time.sleep(0.05)
        alive = still(alive)
    for g in alive:
        try:
            os.killpg(g, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    until = time.monotonic() + 1
    while alive and time.monotonic() < until:
        time.sleep(0.05)
        alive = still(alive)
    return alive


class FS:

    def __init__(self, ex: Exec):
        self.ex = ex
        self.local = ex.t.is_local

    def lexists(self, p: str) -> bool:
        if self.local:
            return os.path.lexists(p)
        return self.ex.ok(f"test -e {rq(p)} || test -L {rq(p)}")

    def exists(self, p: str) -> bool:
        if self.local:
            return os.path.exists(p)
        return self.ex.ok(f"test -e {rq(p)}")

    def islink(self, p: str) -> bool:
        if self.local:
            return os.path.islink(p)
        return self.ex.ok(f"test -L {rq(p)}")

    def isdir(self, p: str) -> bool:
        if self.local:
            return os.path.isdir(p)
        return self.ex.ok(f"test -d {rq(p)}")

    def readlink(self, p: str) -> str:
        if self.local:
            return os.readlink(p)
        return self.ex.out(f"readlink {rq(p)}")

    def realpath(self, p: str) -> str:
        if self.local:
            return os.path.realpath(p)
        return self.ex.out(f"readlink -f {rq(p)} 2>/dev/null || echo {rq(p)}")

    def mkdirp(self, p: str) -> None:
        if self.local:
            Path(p).mkdir(parents=True, exist_ok=True)
        else:
            self.ex.run(f"mkdir -p {rq(p)}", check=True)

    def backup(self, p: str) -> str:
        suffix = f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
        if self.local:
            dst = str(p) + suffix
            os.rename(p, dst)
            return os.path.basename(dst)
        self.ex.run(f"mv {rq(p)} {rq(p + suffix)}", check=True)
        return os.path.basename(p + suffix)

    def symlink(self, body: str, target: str) -> None:
        if self.local:
            os.symlink(body, target)
        else:
            self.ex.run(f"ln -s {shlex.quote(body)} {rq(target)}", check=True)

    def digest(self, p: str) -> str:
        if self.local:
            return canon_digest_local(Path(p))
        sha = 'sha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }; '
        cmd = (sha +
               f'p={rq(p)}; '
               'if [ -f "$p" ]; then sha < "$p" | awk \'{print $1}\'; '
               'elif [ -d "$p" ]; then cd "$p" && find . -type f | LC_ALL=C sort '
               '| while IFS= read -r f; do sha "$f"; done | sha | awk \'{print $1}\'; fi')
        return self.ex.out(cmd)


def hash_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def canon_digest_local(p: Path) -> str:
    if p.is_file():
        return hash_file(p)
    if not p.is_dir():
        return ""
    entries = []
    for root, _dirs, files in os.walk(p, followlinks=True):
        for name in files:
            f = Path(root) / name
            if f.is_file():
                entries.append(("./" + f.relative_to(p).as_posix(), f))
    entries.sort()
    lines = [f"{hash_file(f)}  {rel}" for rel, f in entries]
    blob = ("\n".join(lines) + "\n").encode() if lines else b""
    return hashlib.sha256(blob).hexdigest()


def copy_path(src: Path, dst: Path):
    if src.is_dir():
        files = []
        for root, _dirs, names in os.walk(src, followlinks=True):
            for name in names:
                f = Path(root) / name
                if f.is_file():
                    files.append(f)
        bar = Bar(f"copy {dst.name}")
        for i, p in enumerate(files, 1):
            rel = p.relative_to(src)
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst / rel)
            bar.set(i / max(len(files), 1))
        bar.done()
    else:
        shutil.copy2(src, dst)


OK, FIX, MISMATCH, BROKEN, SHADOWED, NA = "ok", "fix", "mismatch", "broken", "shadowed", "n/a"


@dataclass
class Item:
    cat: str
    name: str
    state: str
    detail: str = ""
    apply: Optional[Callable[[], None]] = None
    action: str = "apply"
    asset: str = ""
    var_lines: List[str] = field(default_factory=list)


def expand(p: str) -> str:
    return os.path.expanduser(os.path.expandvars(p))


def is_abs_style(raw: str) -> bool:
    return raw.startswith(("/", "~", "$"))


def home_mirror(local_path: Path) -> str:
    try:
        return f"~/{local_path.resolve().relative_to(Path.home())}"
    except ValueError:
        return str(local_path.resolve())


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_VAR_ESC = "\x00RESURRECTOOL_DOLLAR_BRACE\x00"
_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class LineDict(dict):
    __slots__ = ("key_lines",)

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.key_lines: Dict = {}


class _ConfigLineError(Exception):
    def __init__(self, line: Optional[int], msg: str):
        super().__init__(msg)
        self.line = line
        self.msg = msg


def key_line(node, key) -> Optional[int]:
    if isinstance(node, LineDict):
        return node.key_lines.get(key)
    return None


def invalid_config(path: str, line: Optional[int], msg: str) -> NoReturn:
    loc = f"{path}:{line}" if line else path
    out = f"Invalid config at {loc} -- {msg}:"
    if line:
        try:
            out += f"\n  {Path(expand(path)).read_text().splitlines()[line - 1].strip()}"
        except Exception:
            pass
    sys.exit(out)


# ---- secrets: `NAME: secret()` / `NAME: secret(LOCAL_ENV_VAR)` in a file's root `vars:` ----
# A secret has no default and is read only from the local process environment. It is never
# substituted into templates, never injected as a Python global, never printed; an asset opts
# in with `secrets: [NAME]` and Exec delivers it to that asset's commands by name.
_SECRET_DECL_RE = re.compile(r"\s*secret\(\s*([A-Za-z_][A-Za-z0-9_]*)?\s*\)\s*")
SECRETS: Dict[str, str] = {}               # NAME -> local env var it is read from
FILE_SECRETS: Dict[str, Set[str]] = {}     # resolved assets path -> NAMEs declared there


def _secret_decl(value: Optional[str], name: str) -> Optional[str]:
    """Local env var a `secret()` declaration reads from, or None for a normal value."""
    if value is None:
        return None
    m = _SECRET_DECL_RE.fullmatch(str(value))
    return (m.group(1) or name) if m else None


def file_secrets(path: str) -> Dict[str, str]:
    return {k: src for k, v in _declared_vars(_load_yaml(path), path).items()
            if (src := _secret_decl(v, k))}


def register_secrets(paths: List[str], defines: Dict[str, str]) -> None:
    """Collect declarations from every assets file, reject -D for them, and expose an aliased
    source (`secret(GH_TOKEN)`) under the declared NAME in this process env (inherited by every
    subprocess; never written anywhere)."""
    SECRETS.clear()
    FILE_SECRETS.clear()
    for path in paths:
        for name, src in file_secrets(path).items():
            if SECRETS.get(name, src) != src:
                sys.exit(f"secret {name} is read from different env vars across --assets files")
            SECRETS[name] = src
            FILE_SECRETS.setdefault(str(Path(path).resolve()), set()).add(name)
    for name, src in SECRETS.items():
        if name in defines or src in defines:
            sys.exit(f"-D {name}: secrets come from the environment only "
                     f"(-D values land in argv and shell history) — export {src} instead")
        if src != name and src in os.environ:
            os.environ[name] = os.environ[src]
        if "\n" in os.environ.get(name, ""):
            sys.exit(f"secret {name}: multi-line values are not supported")


def _check_asset_secrets(asset: str, spec: dict, path: str, line: Optional[int]) -> None:
    """A selected, applicable asset's `secrets:` must be declared in its file and set locally."""
    names = spec.get("secrets")
    if names is None:
        return
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        invalid_config(path, line, f"asset {asset!r}: 'secrets' must be a list of secret names")
    declared = FILE_SECRETS.get(str(Path(path).resolve()), set())
    undeclared = [n for n in names if n not in declared]
    if undeclared:
        invalid_config(path, line, f"asset {asset!r}: secrets {', '.join(undeclared)} are not declared "
                                   f"as `NAME: secret()` in this file's vars")
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        sys.exit(f"{path}: asset {asset!r} needs secret(s) {', '.join(missing)}: export "
                 + ", ".join(SECRETS[n] for n in missing) + " in the local environment")


def _secret_value(name: str) -> str:
    value = os.environ.get(name)
    if value is None:
        raise RuntimeError(f"secret {name} is not set in the local environment")
    return value


def _scrub(text: str) -> str:
    """Mask any accidental occurrence of a secret value in output shown or logged."""
    for name in SECRETS:
        value = os.environ.get(name, "")
        if len(value) >= 4:
            text = text.replace(value, "***")
    return text


def _secrets_report(path: str) -> List[Tuple[str, str]]:
    rows = []
    for name in sorted(FILE_SECRETS.get(str(Path(path).resolve()), ())):
        src = SECRETS[name]
        origin = f"${src}" if src != name else "environment"
        rows.append((name, f"*** (secret, from {origin})" if os.environ.get(name)
                     else RED(f".. not set (secret, export {src}) ..")))
    return rows


def parse_defines(pairs: Optional[List[str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for raw in pairs or []:
        seps = [i for i in (raw.find(":"), raw.find("=")) if i > 0]
        if not seps:
            sys.exit(f"invalid -D value {raw!r}: expected NAME:VALUE")
        i = min(seps)
        if raw[:i].startswith(SYS_PREFIX):
            sys.exit(f"-D {raw[:i]}: {SYS_PREFIX}* system vars are read-only — set via the "
                     f"named params (--host / --container / --workdir), not -D")
        out[raw[:i]] = raw[i + 1:]
    return out


def _declared_vars(doc: dict, path: str) -> Dict[str, Optional[str]]:
    raw = doc.get("vars")
    if raw is None:
        return {}
    line = key_line(doc, "vars")
    entries: List[Tuple[str, Optional[str], Optional[int]]] = []
    if isinstance(raw, dict):
        entries = [(k, v, key_line(raw, k)) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or len(item) != 1:
                invalid_config(path, line, "each 'vars' list entry must be a single 'NAME: default' mapping")
            k, v = next(iter(item.items()))
            entries.append((k, v, key_line(item, k)))
    else:
        invalid_config(path, line, "'vars' must be a mapping or a list of 'NAME: default' entries")
    return _var_pairs(entries, path, line, allow_system=True)


def _var_pairs(entries: List[Tuple[str, Optional[str], Optional[int]]],
               path: str, line: Optional[int], allow_system: bool = False) -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {}
    for name, default, nline in entries:
        name = str(name)
        if not _VAR_NAME_RE.fullmatch(name):
            invalid_config(path, nline or line, f"invalid var name {name!r}")
        if name.startswith(SYS_PREFIX):
            if not allow_system or name not in SYS_ARG_VARS:
                invalid_config(path, nline or line,
                               f"var {name!r}: {SYS_PREFIX}* names are read-only system vars "
                               f"(only CLI-backed defaults may be declared before assets)")
        if name in out:
            invalid_config(path, nline or line, f"var {name!r} declared more than once")
        out[name] = None if default is None else str(default)
    return out


def _vars_section(raw, path: str, line: Optional[int],
                  allow_system: bool = False) -> Dict[str, str]:
    if raw is None:
        return {}
    entries: List[Tuple[str, Optional[str], Optional[int]]] = []
    if isinstance(raw, dict):
        entries = [(k, v, key_line(raw, k)) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or len(item) != 1:
                invalid_config(path, line, "each 'vars' list entry must be a single "
                                           "'NAME: value' mapping")
            k, v = next(iter(item.items()))
            entries.append((k, v, key_line(item, k)))
    else:
        invalid_config(path, line, "'vars' must be a mapping or a list of 'NAME: value' entries")
    pairs = _var_pairs(entries, path, line, allow_system=allow_system)
    for k, v in pairs.items():
        if _secret_decl(v, k):
            invalid_config(path, line, f"var {k!r}: secret() may only be declared in the "
                                       f"file-level 'vars:' section")
    return {k: v for k, v in pairs.items() if v is not None}


def _used_vars(node) -> Set[str]:
    used: Set[str] = set()
    if isinstance(node, str):
        used.update(_VAR_RE.findall(node.replace("$${", _VAR_ESC)))
    elif isinstance(node, dict):
        for v in node.values():
            used |= _used_vars(v)
    elif isinstance(node, list):
        for v in node:
            used |= _used_vars(v)
    return used


def _sys_value(name: str) -> Optional[str]:
    if name in SYS_VARS:
        return SYS_VARS[name]
    return SYS_DEFAULTS.get(name)


def _lookup(name: str, yaml_merged: Dict[str, str], defines: Dict[str, str]) -> Optional[str]:
    if name.startswith(SYS_PREFIX):
        return _sys_value(name)
    if name in defines:
        return defines[name]
    if name in os.environ:
        return os.environ[name]
    return yaml_merged.get(name)


def resolve_context(layers: List[Dict[str, str]], defines: Dict[str, str],
                    used: Optional[Set[str]] = None, path: str = "",
                    strict: bool = True) -> Dict[str, str]:
    merged: Dict[str, str] = {}
    for layer in layers:
        for k, v in (layer or {}).items():
            if v is not None:
                merged[k] = v if isinstance(v, str) else str(v)
    # A declared value can reference a process-env var that has no declaration
    # of its own (e.g. DEV_USER: ${USER}). Resolve those dependencies as well,
    # including when the value is used while loading a Compose environment.
    names = set(merged) | set(SYS_DEFAULTS) | (used or set()) | _used_vars(merged)
    if SECRETS:
        refs = set(used or set())
        for k, v in merged.items():
            if k not in SECRETS:
                refs |= _used_vars(v)
        bad = sorted(refs & set(SECRETS))
        if bad:
            sys.exit(f"{path}: secret(s) {', '.join(bad)} cannot be substituted as ${{NAME}}: they "
                     f"reach commands as environment variables — list them in the asset's "
                     f"'secrets:' and use $NAME in shell or os.environ['NAME'] in Python")
        names -= set(SECRETS)
    values: Dict[str, str] = {}
    missing: List[str] = []
    for name in sorted(names):
        v = _lookup(name, merged, defines)
        if v is not None:
            values[name] = v
        elif strict and used and name in used:
            missing.append(name)
    if missing:
        sys.exit(f"{path}: unresolved var(s): {', '.join(missing)} "
                 f"(set via -D NAME:VALUE or the environment)")
    return _expand_values(values)


def _expand_values(values: Dict[str, str]) -> Dict[str, str]:
    for _ in range(10):
        changed = False
        for k, v in values.items():
            s = v.replace("$${", _VAR_ESC)
            nv = _VAR_RE.sub(lambda m: values.get(m.group(1), m.group(0)), s)
            nv = nv.replace(_VAR_ESC, "$${")
            if nv != v:
                values[k] = nv
                changed = True
        if not changed:
            break
    return values


def _substitute(node, values: Dict[str, str], strict: bool = True):
    if isinstance(node, str):
        s = node.replace("$${", _VAR_ESC)
        if strict:
            s = _VAR_RE.sub(lambda m: values[m.group(1)], s)
        else:
            s = _VAR_RE.sub(lambda m: values.get(m.group(1), m.group(0)), s)
        return s.replace(_VAR_ESC, "${")
    if isinstance(node, dict):
        out = LineDict()
        for k, v in node.items():
            out[k] = _substitute(v, values, strict)
        if isinstance(node, LineDict):
            out.key_lines = dict(node.key_lines)
        return out
    if isinstance(node, list):
        return [_substitute(v, values, strict) for v in node]
    return node


# ===========================================================================
# EXEC ENGINE
#
# An `exec` is executable code — sh or py — that either DECLARES context (named
# helper functions / imports, contributed per tier) or is an ACTION (a single
# statement run for its return code). Actions live in skip-if, hooks, and a
# step's `cmd`. The resolution law for exec is the SAME tier chain as vars: a
# later tier's declarations override an earlier tier's by name.
#
# Python contract (PyInlineParser): a `py-body` block may contain ONLY top-level
# `import`/`from ... import ...` and `def NAME(sig): ...` blocks. Override across
# tiers is by function name; the signature string must match exactly or it is an
# error. Anything more complex must live in a `py-path` file.
#
# rc mapping (both languages): result falsy (None/0/False/''/[]) -> rc 0
# (success); truthy -> failure; an int is used as the rc directly; an exception
# -> failure with a traceback trimmed to the user's own frames.
# ===========================================================================

# --- primitive top-level python parser (imports + defs only) --------------

class PyFunc:
    __slots__ = ("name", "signature", "source")

    def __init__(self, name: str, signature: str, source: str):
        self.name = name
        self.signature = signature      # the verbatim "def name(args):" header line(s)
        self.source = source            # the whole def block (header + body), dedented base


class PyInlineError(Exception):
    def __init__(self, lineno: int, msg: str):
        super().__init__(msg)
        self.lineno = lineno
        self.msg = msg


def _dedent_common(lines: List[str]) -> List[str]:
    indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    if not indents:
        return lines
    cut = min(indents)
    return [l[cut:] if l.strip() else "" for l in lines]


class PyInlineParser:
    """Parse an inline py-body into (imports, funcs). ONLY top-level imports and
    `def` blocks are accepted; anything else raises PyInlineError pointing at the
    offending line and steering to py-path."""

    _IMPORT = re.compile(r"^(import\s+\S|from\s+\S+\s+import\s+\S)")
    _DEF = re.compile(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")

    @classmethod
    def parse(cls, body: str) -> Tuple[List[str], List["PyFunc"]]:
        raw = body.split("\n")
        lines = _dedent_common(raw)
        imports: List[str] = []
        funcs: List[PyFunc] = []
        i, n = 0, len(lines)
        while i < n:
            line = lines[i]
            if not line.strip() or line.lstrip().startswith("#"):
                i += 1
                continue
            if line[0] in (" ", "\t"):
                raise PyInlineError(i + 1, "unexpected indentation at top level of py-body "
                                           "(only top-level imports and def blocks are allowed; "
                                           "use py-path for anything more complex)")
            if cls._IMPORT.match(line):
                imports.append(line.rstrip())
                i += 1
                continue
            m = cls._DEF.match(line)
            if not m:
                raise PyInlineError(i + 1, f"unexpected statement {line.strip()!r} at top level "
                                           "of py-body (only imports and `def` blocks are "
                                           "allowed; use py-path for anything more complex)")
            # capture the def header (may span multiple lines until the ':' at paren depth 0)
            header_lines = [line]
            depth = line.count("(") - line.count(")")
            j = i
            while depth > 0 and j + 1 < n:
                j += 1
                header_lines.append(lines[j])
                depth += lines[j].count("(") - lines[j].count(")")
            # now consume the indented body until dedent to column 0
            block = list(header_lines)
            k = j + 1
            while k < n:
                nxt = lines[k]
                if nxt.strip() and not nxt[0] in (" ", "\t"):
                    break
                block.append(nxt)
                k += 1
            # trim trailing blank lines of the block
            while block and not block[-1].strip():
                block.pop()
            signature = " ".join(h.strip() for h in header_lines)
            funcs.append(PyFunc(m.group(1), signature, "\n".join(block)))
            i = k
        return imports, funcs


@dataclass
class ExecBlock:
    """A declarable code block contributing context to a tier. Never self-runs."""
    sh_body: Optional[str] = None
    sh_path: Optional[str] = None
    py_body: Optional[str] = None
    py_path: Optional[str] = None
    py_venv: Optional[str] = None
    py_dependencies: List[str] = field(default_factory=list)

    def has_python(self) -> bool:
        return bool(self.py_body or self.py_path)

    def has_shell(self) -> bool:
        return bool(self.sh_body or self.sh_path)


@dataclass
class ExecAction:
    """A runnable exec: exactly one of sh_code / py_code. rc 0 = success."""
    sh_code: Optional[str] = None
    py_code: Optional[str] = None

    @property
    def is_python(self) -> bool:
        return self.py_code is not None

    @property
    def code(self) -> str:
        return cast(str, self.py_code if self.is_python else self.sh_code)


_EXEC_BLOCK_KEYS = ("sh-body", "sh-path", "py-body", "py-path", "py-venv", "py-dependencies")


def parse_exec_block(node, path: str, line: Optional[int]) -> Optional[ExecBlock]:
    """Parse an `exec:` declaration mapping into an ExecBlock. Accepts a plain string as
    shorthand for sh-body. Returns None for an empty/absent block."""
    if node is None:
        return None
    if isinstance(node, str):
        return ExecBlock(sh_body=node)
    if not isinstance(node, dict):
        invalid_config(path, line, "'exec' must be a mapping or a shell string")
    for k in node:
        if k not in _EXEC_BLOCK_KEYS:
            invalid_config(path, key_line(node, k) or line,
                           f"exec: unknown key {k!r} (allowed: {', '.join(_EXEC_BLOCK_KEYS)})")
    deps = node.get("py-dependencies") or []
    if deps and not isinstance(deps, list):
        invalid_config(path, key_line(node, "py-dependencies") or line,
                       "exec: py-dependencies must be a list")
    return ExecBlock(
        sh_body=node.get("sh-body"), sh_path=node.get("sh-path"),
        py_body=node.get("py-body"), py_path=node.get("py-path"),
        py_venv=node.get("py-venv"),
        py_dependencies=[str(d) for d in deps],
    )


def file_global_exec(path: str) -> Optional[ExecBlock]:
    doc = _load_yaml(path)
    return parse_exec_block(doc.get("exec"), path, key_line(doc, "exec"))


def _exec_path_reader(base: str) -> Callable[[str], str]:
    def reader(p: str) -> str:
        fp = Path(expand(p)) if is_abs_style(p) else (Path(base) / p)
        return fp.read_text()
    return reader


def _compose_exec_actions(name: str, typ: str, spec: dict, gexec: Optional[ExecBlock],
                          base: str, var_globals: Dict[str, str], path: str,
                          line: Optional[int], cwd: Optional[str] = None) -> None:
    """Fold exec-action fields into the executable form the worker runs. Python actions
    (skip-if__exec-py-code / exec-py-code) are composed against the tier exec blocks
    (file-global `exec:` + this asset's `exec:`) into a full program stored in
    spec['__skip_pyprogram__'] / spec['__pyprogram__']; shell actions become the
    skip-if / cmd shell string with the composed sh-body helpers prepended."""
    asset_exec = parse_exec_block(spec.pop("exec", None), path, line)
    blocks = [b for b in (gexec, asset_exec) if b is not None]
    reader = _exec_path_reader(base)

    def _py(stmt: str) -> Tuple[str, Optional[str], List[str]]:
        try:
            module, venv, deps = compose_python(blocks, reader)
        except (ExecComposeError, PyInlineError) as e:
            invalid_config(path, line, f"asset {name!r}: exec composition failed: {e}")
        return build_python_program(module, stmt, var_globals, cwd=cwd), venv, deps

    def _sh(code: str) -> str:
        helpers = compose_shell(blocks, reader)
        return (helpers + code) if helpers else code

    def _cwd_wrap(sh: str) -> str:
        return f"cd {rq(str(cwd))} || exit $?\n{sh}" if cwd else sh

    def _py_hook_cmd(stmt: str) -> str:
        prog, venv, _deps = _py(stmt)         # cwd already baked into the program
        interp = f"{rq(venv)}/bin/python" if venv else "python3"
        return f"{interp} - <<'RSRCTL_PYEOF'\n{prog}\nRSRCTL_PYEOF"

    # ---- hooks: {pre,post} exec actions (+ the __exec-*-code short forms) ----
    # normalized into the executable pre-hook/post-hook {cmd} form the worker runs.
    hooks = spec.pop("hooks", None)
    if hooks is not None:
        if not isinstance(hooks, dict):
            invalid_config(path, line, f"asset {name!r}: 'hooks' must be a mapping")
        for hk, hv in hooks.items():
            which = str(hk).split("__", 1)[0]
            if which not in ("pre", "post"):
                invalid_config(path, line, f"asset {name!r}: hooks: unknown key {hk!r} "
                                           f"(allowed: pre, post, pre__exec-sh-code, "
                                           f"pre__exec-py-code, post__exec-sh-code, "
                                           f"post__exec-py-code)")
            if f"{which}-hook" in spec:
                invalid_config(path, line, f"asset {name!r}: {which}-hook given twice "
                                           f"(hooks.{hk} and {which}-hook)")
            if hk == f"{which}__exec-sh-code":
                cmd_s = _cwd_wrap(_sh(str(hv)))
            elif hk == f"{which}__exec-py-code":
                cmd_s = _py_hook_cmd(str(hv))
            elif isinstance(hv, str):                      # plain string = sh-code
                cmd_s = _cwd_wrap(_sh(hv))
            elif isinstance(hv, dict) and ("sh-code" in hv) != ("py-code" in hv):
                cmd_s = _cwd_wrap(_sh(str(hv["sh-code"]))) if "sh-code" in hv \
                    else _py_hook_cmd(str(hv["py-code"]))
            elif isinstance(hv, dict) and "cmd" in hv:     # back-compat {cmd: ...}
                cmd_s = _cwd_wrap(_sh(str(hv["cmd"])))
            else:
                invalid_config(path, line, f"asset {name!r}: hooks.{hk} must be a shell "
                                           f"string or a mapping with exactly one of "
                                           f"sh-code / py-code")
            spec[f"{which}-hook"] = {"cmd": cmd_s}

    # exec-action fields are only valid where an action is expected
    if "exec-py-code" in spec or "exec-sh-code" in spec:
        if typ != "step":
            invalid_config(path, line, f"asset {name!r}: exec-sh-code/exec-py-code is only "
                                       f"valid on a step (its cmd)")
        if "cmd" in spec or "cmd-path" in spec:
            invalid_config(path, line, f"asset {name!r}: give only one of cmd / cmd-path / "
                                       f"exec-sh-code / exec-py-code")

    if "exec-py-code" in spec:
        prog, venv, deps = _py(str(spec.pop("exec-py-code")))
        spec["__pyprogram__"] = prog
        if venv:
            spec["__pyvenv__"] = venv
            spec["__pydeps__"] = deps
        spec.pop("cmd", None)
    elif "exec-sh-code" in spec:
        spec["cmd"] = _sh(str(spec.pop("exec-sh-code")))

    if "skip-if__exec-py-code" in spec:
        prog, venv, deps = _py(str(spec.pop("skip-if__exec-py-code")))
        spec["__skip_pyprogram__"] = prog
        if venv:
            spec["__skip_pyvenv__"] = venv
            spec["__skip_pydeps__"] = deps
        spec.pop("skip-if", None)
    elif "skip-if__exec-sh-code" in spec:
        spec["skip-if"] = _sh(str(spec.pop("skip-if__exec-sh-code")))


@functools.lru_cache(maxsize=None)
def _detect_platform_cached(host: Optional[str], container: Optional[str],
                            container_user: Optional[str]) -> str:
    tgt = Target(host=host, container=container, container_user=container_user)
    if tgt.is_local:
        import platform as _p
        return detect_platform(_p.system())
    try:
        out = Exec(tgt).out("uname -s")
        return detect_platform(out) if out else ""
    except Exception:
        return ""


def detect_target_platform(target: Target) -> str:
    """Best-effort platform of a target (RSRCTL_PLATFORM). Empty string when a remote
    target is unreachable — the env probe reports reachability separately."""
    return _detect_platform_cached(target.host, target.container, target.container_user)


def _target_cwd(spec: dict, target: Target, ctx: Ctx) -> Optional[str]:
    """The cwd a step/skip-if runs in. Remote hosts use the resolved remote workdir."""
    explicit = spec.get("cwd")
    if explicit:
        return str(explicit)
    if target.host and spec.get("where") != "local":
        return ctx.remote_workdir or ctx.workdir
    return ctx.workdir


class ExecComposeError(Exception):
    pass


def compose_python(blocks: List[ExecBlock], path_reader: Callable[[str], str]) -> Tuple[str, Optional[str], List[str]]:
    """Compose the tier-ordered python declarations into a single module source.
    Deduped imports (exact-string) + last-tier-wins function bodies keyed by name;
    an identical name at a later tier must carry an identical signature or it is an
    error. Returns (module_source, venv, dependencies). At most ONE venv+deps along
    the whole path is allowed."""
    imports: List[str] = []
    seen_imports: Set[str] = set()
    funcs: Dict[str, PyFunc] = {}
    order: List[str] = []
    venv: Optional[str] = None
    deps: List[str] = []
    for b in blocks:
        if b.py_venv:
            if venv is not None and (venv != b.py_venv or deps != b.py_dependencies):
                raise ExecComposeError("more than one py-venv along the resolved exec path "
                                       "(only one venv+dependencies is allowed)")
            venv = b.py_venv
            deps = list(b.py_dependencies)
        elif b.py_dependencies:
            raise ExecComposeError("py-dependencies requires py-venv in the same exec block")
        srcs: List[str] = []
        if b.py_body:
            srcs.append(b.py_body)
        if b.py_path:
            srcs.append(path_reader(b.py_path))
        for src in srcs:
            imps, fns = PyInlineParser.parse(src)
            for imp in imps:
                if imp not in seen_imports:
                    seen_imports.add(imp)
                    imports.append(imp)
            for fn in fns:
                if fn.name in funcs and funcs[fn.name].signature != fn.signature:
                    raise ExecComposeError(
                        f"function {fn.name!r} redefined with a different signature across tiers "
                        f"({funcs[fn.name].signature!r} vs {fn.signature!r}); "
                        f"an override must keep the exact same signature")
                if fn.name not in funcs:
                    order.append(fn.name)
                funcs[fn.name] = fn
    parts = list(imports)
    if imports:
        parts.append("")
    for name in order:
        parts.append(funcs[name].source)
        parts.append("")
    return "\n".join(parts).rstrip("\n") + "\n", venv, deps


def compose_shell(blocks: List[ExecBlock], path_reader: Callable[[str], str]) -> str:
    """Concatenate tier-ordered sh-body / sh-path declarations. Shell redefinition
    naturally lets a later tier win."""
    parts: List[str] = []
    for b in blocks:
        if b.sh_body:
            parts.append(b.sh_body.rstrip("\n"))
        if b.sh_path:
            parts.append(path_reader(b.sh_path).rstrip("\n"))
    return ("\n".join(parts) + "\n") if parts else ""


_PY_DRIVER = r'''
import sys, traceback
def _rsrctl_rc(_v):
    if _v is None or _v is True:
        return 0
    if _v is False:
        return 1
    if isinstance(_v, int):
        return _v
    return 0 if not _v else 1
try:
    _rsrctl_result = eval(compile({expr!r}, "<exec-py-code>", "eval"), globals())
except SystemExit:
    raise
except BaseException:
    tb = traceback.format_exc()
    sys.stderr.write(tb)
    sys.exit(1)
sys.exit(_rsrctl_rc(_rsrctl_result))
'''


def build_python_program(module_source: str, action_py_code: str,
                         var_globals: Dict[str, str], cwd: Optional[str] = None) -> str:
    """Assemble the full python program executed for a py-code action: injected var
    globals, the composed helper module, then the driver that eval()s the action
    statement and maps its result to a return code."""
    lines = ["#!/usr/bin/env python3", "# generated by resurrectool — do not edit"]
    if cwd:
        lines.append("import os as _os")
        lines.append(f"_os.chdir({cwd!r})")
        lines.append("")
    if var_globals:
        lines.append("# --- injected resolved vars (as globals) ---")
        for k in sorted(var_globals):
            lines.append(f"{k} = {var_globals[k]!r}")
        lines.append("")
    lines.append(module_source.rstrip("\n"))
    lines.append(_PY_DRIVER.format(expr=action_py_code).strip("\n"))
    return "\n".join(lines) + "\n"


def bundle_hash(program: str) -> str:
    return hashlib.sha256(program.encode()).hexdigest()[:16]


def bundle_dir_segments(env_type: str, env_name: str, platform: str,
                        asset_name: str) -> List[str]:
    """The artifacts-tree path segments for a persisted exec bundle:
    RSRCTL_WORKDIR_NAME / ENV_TYPE [/ENV_NAME] / PLATFORM [/ASSET_NAME]."""
    workdir_name = SYS_VARS.get("RSRCTL_WORKDIR_NAME") or SYS_DEFAULTS.get(
        "RSRCTL_WORKDIR_NAME", "workdir")
    segs = [workdir_name, env_type or "local"]
    if env_name and env_name != env_type:
        segs.append(env_name)
    segs.append(platform or "unknown")
    if asset_name:
        segs.append(asset_name)
    return segs


# Common fields available on EVERY asset type (v2). exec-action short forms
# (skip-if__exec-sh-code, hooks: pre__exec-sh-code, ...) are expanded in _norm before
# validation, so only the canonical keys need listing here.
COMMON_FIELDS = {"skip-if", "where", "cwd", "timeout", "runtime", "log",
                 "hooks", "pre-hook", "post-hook", "exec", "secrets",
                 # exec-action short forms (skip-if / step cmd)
                 "skip-if__exec-sh-code", "skip-if__exec-py-code",
                 "exec-sh-code", "exec-py-code"}

TYPE_FIELDS = {
    "path": {"local-source-path", "relative-source-path", "source-body",
             "target-path", "delivery-method", "copy"} | COMMON_FIELDS,
    "repo": {"git-source", "target-path", "submodules"} | COMMON_FIELDS,
    "package": {"system", "name", "version", "venv-path"} | COMMON_FIELDS,
    "step": {"cmd", "cmd-path", "artifacts"} | COMMON_FIELDS,
}
PACKAGE_MANAGERS = ("brew", "apt", "pip3", "uv")
DELIVERY_METHODS = ("symlink", "copy")
RUNTIMES = ("main-process", "sub-process")

# deprecated type name -> canonical
_TYPE_ALIASES = {"cmd": "step"}

# deprecated / snake field name -> canonical v2 field name
_KEY_ALIASES = {
    "source-path": "local-source-path",
    "target": "target-path",
    "cmd_path": "cmd-path",
    "skip_if": "skip-if",
    "pre_hook": "pre-hook",
    "post_hook": "post-hook",
    # v1 -> v2 renames (accepted as deprecated aliases)
    "source-git": "git-source",
    "package-manager": "system",
    "package-name": "name",
    "package-version": "version",
    "package_manager": "system",
    "package_name": "name",
    "package_version": "version",
    "delivery_method": "delivery-method",
    "git_source": "git-source",
}


def _norm_key(k: str) -> str:
    return _KEY_ALIASES.get(k, k)


def asset_type(name: str, node, path: str, line: Optional[int] = None) -> str:
    if not isinstance(node, dict):
        invalid_config(path, line, f"asset {name!r} must be a mapping")
    typ = node.get("type")
    if isinstance(typ, str):
        typ = _TYPE_ALIASES.get(typ, typ)      # cmd -> step
    if typ == "env":
        invalid_config(path, key_line(node, "type") or line,
                       f"asset {name!r}: 'type: env' assets are deprecated — declare the "
                       f"environment under 'environments:' instead; just remove this asset")
    if typ not in TYPE_FIELDS:
        invalid_config(path, key_line(node, "type") or line,
                       f"asset {name!r}: 'type' must be one of {', '.join(TYPE_FIELDS)} "
                       f"(got {node.get('type')!r})")
    return typ


@dataclass
class _Section:
    fields: LineDict = field(default_factory=LineDict)
    vars: Dict[str, str] = field(default_factory=dict)
    platforms: Dict[str, "_Section"] = field(default_factory=dict)


def _parse_section(name: str, typ: str, allowed: set, skey: str, v: dict, path: str,
                   kl: Optional[int], allow_platform: bool = True) -> _Section:
    """Parse one env/asset section: fields + `vars` + (when allowed) Darwin:/Linux:
    platform sub-sections (which recurse once, without further platform nesting)."""
    sec = _Section()
    for ek, ev in v.items():
        el = key_line(v, ek) or kl
        if ek == "vars":
            sec.vars = _vars_section(ev, path, el)
            continue
        if allow_platform and ek in PLATFORMS:
            if not isinstance(ev, dict):
                invalid_config(path, el, f"asset {name!r}: platform section {ek!r} must be a mapping")
            sec.platforms[ek] = _parse_section(name, typ, allowed, f"{skey}.{ek}", ev,
                                               path, el, allow_platform=False)
            continue
        nk = _norm_key(ek)
        if nk not in allowed:
            invalid_config(path, el, f"asset {name!r} (type {typ}): unknown key {ek!r} "
                                     f"(allowed: {', '.join(sorted(allowed)) or 'none'}, vars, "
                                     f"{'/'.join(PLATFORMS)})")
        if nk in sec.fields:
            invalid_config(path, el, f"asset {name!r}: {nk!r} given more than once in "
                                     f"section {skey!r}")
        sec.fields[nk] = ev
        sec.fields.key_lines[nk] = el
    return sec


# kept as a thin shim: old callers/tests expect a mapping with __vars__
def _section_body(name: str, typ: str, allowed: set, skey: str, v: dict, path: str,
                  kl: Optional[int]) -> dict:
    sec = _parse_section(name, typ, allowed, skey, v, path, kl, allow_platform=False)
    out = LineDict(sec.fields)
    out.key_lines = dict(sec.fields.key_lines)
    out["__vars__"] = sec.vars
    return out


def resolve_spec(name: str, node: dict, env_label: str, env_type: str,
                 env_names: Set[str], path: str, line: Optional[int] = None,
                 platform: str = "", validate_required: bool = True) -> Optional[dict]:
    """Resolve one asset for a concrete (env_type, env_name, platform) target using the
    single tier law (default < platform < env-type[/platform] < env-name[/platform]),
    merged PER FIELD. Env-specific fields live under `environments:` (canonical); direct
    env-keyed sections at the asset top level are still accepted (deprecated). Top-level
    fields are the `default` tier. Returns None when the asset is n/a for this target."""
    typ = asset_type(name, node, path, line)
    allowed = TYPE_FIELDS[typ]
    section_keys = set(ENV_KEYS) | set(env_names)
    top_fields: dict = {}
    top_vars: Dict[str, str] = {}
    sections: Dict[str, _Section] = {}
    empty_sections: Set[str] = set()
    direct_block = LineDict()               # deprecated direct env-keyed sections, gathered

    def add_sections_block(block: dict, block_line: Optional[int]) -> None:
        pending: List[str] = []
        for k, v in block.items():
            kl = key_line(block, k) or block_line
            if k not in section_keys:
                invalid_config(path, kl, f"asset {name!r}: unknown environments section {k!r} "
                                         f"(allowed: {', '.join(ENV_KEYS)} or a declared env name)")
            if v is None:
                pending.append(k)
                continue
            if not isinstance(v, dict):
                invalid_config(path, kl, f"asset {name!r}: env section {k!r} must be a mapping")
            sec = _parse_section(name, typ, allowed, k, v, path, kl)
            sections[k] = sec
            for pk in pending:                 # bodyless chaining: share this body
                sections[pk] = sec
            pending.clear()
        empty_sections.update(pending)

    for k, v in node.items():
        kl = key_line(node, k) or line
        if k in ("type", "ai-hint", "tag"):
            continue
        if k == "vars":
            top_vars = _vars_section(v, path, kl)
            continue
        if k == "environments":
            if not isinstance(v, dict):
                invalid_config(path, kl, f"asset {name!r}: 'environments' must be a mapping")
            add_sections_block(v, kl)
            continue
        if k in section_keys:                   # deprecated: direct env-keyed section
            direct_block[k] = v                 # gather; processed once to keep chaining
            direct_block.key_lines[k] = kl
            continue
        nk = _norm_key(k)
        if nk not in allowed:
            invalid_config(path, kl, f"asset {name!r} (type {typ}): unknown key {k!r} "
                                     f"(allowed: {', '.join(sorted(allowed)) or 'none'}, vars, "
                                     f"environments; env sections: {', '.join(ENV_KEYS)} "
                                     f"or a declared env name)")
        if nk in top_fields:
            invalid_config(path, kl, f"asset {name!r}: {nk!r} given more than once")
        top_fields[nk] = v

    if direct_block:
        add_sections_block(direct_block, line)

    has_any_section = bool(sections) or bool(empty_sections)
    # top-level fields ARE the `default` tier (apply everywhere) per the v2 spec
    has_default = bool(top_fields) or ("default" in sections)
    # applicability / n/a
    if has_any_section:
        # a bodyless section for THIS env (or its type) is an explicit no-op here
        if env_label in empty_sections or env_type in empty_sections:
            return None
        matched = (env_label in sections) or (env_type in sections)
        if not matched and not has_default:
            # no matching section and no default -> n/a (a bodyless `default` likewise
            # leaves every otherwise-unmatched env a no-op)
            return None

    # build the tier-ordered (fields, vars) chain, low -> high
    tiers: List[Tuple[dict, Dict[str, str]]] = []

    def push(sec: Optional[_Section]) -> None:
        if sec is None:
            return
        tiers.append((dict(sec.fields), dict(sec.vars)))
        if platform and platform in sec.platforms:
            ps = sec.platforms[platform]
            tiers.append((dict(ps.fields), dict(ps.vars)))

    # tier: default (top-level fields, then an explicit `default` section merged in)
    base = _Section(fields=LineDict(top_fields), vars=dict(top_vars))
    dflt = sections.get("default")
    if dflt is not None:
        for fk, fv in dflt.fields.items():
            if fk in base.fields:
                invalid_config(path, line,
                               f"asset {name!r}: {fk!r} is set both at the top level and in the "
                               f"'default' section — ambiguous")
            base.fields[fk] = fv
        base.vars = {**base.vars, **dflt.vars}
        base.platforms = dflt.platforms
    push(base)
    # tier: env-type [/platform]
    if env_type != "default":
        push(sections.get(env_type))
    # tier: env-name [/platform]  (only when distinct from the type)
    if env_label not in ("default", env_type):
        push(sections.get(env_label))

    spec: dict = {}
    merged_vars: Dict[str, str] = {}
    for f, vs in tiers:
        spec.update(f)
        merged_vars.update(vs)
    _normalize_spec_keys(spec)
    spec["type"] = typ
    spec["vars"] = merged_vars
    if validate_required:
        _validate_required(name, typ, spec, path, line)
    return spec


_TIMEOUT_RE = re.compile(r"^\s*(\d+)\s*([smh])\s*$")


def _parse_timeout(v: str) -> Optional[int]:
    """<n>s|m|h -> seconds. Returns None if malformed."""
    m = _TIMEOUT_RE.match(v or "")
    if not m:
        return None
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def _normalize_spec_keys(spec: dict) -> None:
    """In-place: fold deprecated key spellings into their v2 canonical form. Notably
    `copy: yes|no` -> `delivery-method: copy|symlink` (v1 back-compat)."""
    if "copy" in spec and "delivery-method" not in spec:
        spec["delivery-method"] = "copy" if spec.pop("copy") else "symlink"
    else:
        spec.pop("copy", None)


def _validate_required(name: str, typ: str, spec: dict, path: str,
                       line: Optional[int] = None) -> None:
    def need(cond: bool, msg: str):
        if not cond:
            invalid_config(path, line, f"asset {name!r} (type {typ}): {msg}")

    # common fields
    need(spec.get("where") in (None, "local", "target"),
         "where must be 'local' or 'target'")
    need(spec.get("runtime") in (None,) + RUNTIMES,
         f"runtime must be one of {', '.join(RUNTIMES)}")
    if spec.get("runtime") == "main-process" and spec.get("where") == "target":
        need(False, "runtime: main-process cannot run with where: target")
    if "timeout" in spec:
        need(_parse_timeout(str(spec["timeout"])) is not None,
             "timeout must look like <n>s|m|h (e.g. 90s, 30m, 2h)")

    if typ == "path":
        srcs = [k for k in ("local-source-path", "relative-source-path", "source-body") if k in spec]
        need(len(srcs) == 1,
             "exactly one of local-source-path (alias: source-path) / relative-source-path / "
             "source-body is required")
        need("target-path" in spec, "target-path is required")
        dm = spec.get("delivery-method")
        need(dm in (None,) + DELIVERY_METHODS,
             f"delivery-method must be one of {', '.join(DELIVERY_METHODS)}")
        if "source-body" in spec:
            need(dm != "symlink", "source-body implies copy (delivery-method: symlink is invalid)")
            need(not isinstance(spec["source-body"], list),
                 "source-body cannot be a list (anonymous bodies have no name to deliver under)")
        # a list source = MULTI mode: target-path is a dir, each source delivered under its
        # own basename. Must be a non-empty list of scalars.
        for k in ("local-source-path", "relative-source-path"):
            if k in spec and isinstance(spec[k], list):
                need(len(spec[k]) > 0, f"{k} list must not be empty")
                need(all(not isinstance(x, (list, dict)) for x in spec[k]),
                     f"{k} list entries must be plain paths")
    elif typ == "step":
        cmd_forms = [k for k in ("cmd", "cmd-path", "exec-sh-code", "exec-py-code")
                     if k in spec]
        need(len(cmd_forms) == 1,
             "exactly one of cmd / cmd-path / exec-sh-code / exec-py-code is required")
    elif typ == "package":
        need(spec.get("system") in PACKAGE_MANAGERS,
             f"system must be one of {', '.join(PACKAGE_MANAGERS)}")
        need("name" in spec, "name is required")
        ver = spec.get("version")
        if ver is not None:
            need(str(ver).startswith(("==", ">=")), "version must start with == or >=")
    elif typ == "repo":
        need("git-source" in spec, "git-source is required")
        need("target-path" in spec, "target-path is required")


def _hook_cmd(spec: dict, which: str) -> Optional[str]:
    h = spec.get(which)
    if h is None:
        return None
    if not isinstance(h, dict) or "cmd" not in h:
        sys.exit(f"{which} must be a mapping with a 'cmd' key")
    return str(h["cmd"])


# a shell body's first *meaningful* line — skip boilerplate (`set -e`, comments, blanks)
# so a summary reads `ssh … git clone …` instead of a useless `set -e`.
_TRIVIAL_CMD_LINE = re.compile(r"^\s*(set\s+[-+][a-zA-Z]|#|$)")


def _cmd_first_line(body: str) -> str:
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    for ln in lines:
        if not _TRIVIAL_CMD_LINE.match(ln):
            return ln
    return lines[0] if lines else ""


def with_hooks(ex: Exec, spec: dict, action_fn: Callable[[], None]) -> Callable[[], None]:
    pre = _hook_cmd(spec, "pre-hook")
    post = _hook_cmd(spec, "post-hook")

    def _run_hook(which: str, cmd: str) -> None:
        # a marker demarcates hook output from the main action's in the shared section
        # (worker stdout -> captured file; DIM is inert there, so this stays plain text).
        # flush=True: our buffered stdout must land *before* the hook subprocess, which
        # writes the raw fd directly — else the marker prints after the output it heads.
        print(DIM(f"-- {which}: {_cmd_first_line(cmd)}"), flush=True)
        r = ex.run(cmd, capture=False, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(f"{which} failed ({r.returncode})")

    def apply():
        if pre:
            _run_hook("pre-hook", pre)
        action_fn()
        if post:
            _run_hook("post-hook", post)
    return apply


def _resolve_target_path(fs: FS, ctx: Ctx, raw_tgt: str) -> str:
    if fs.local:
        if is_abs_style(raw_tgt):
            return expand(raw_tgt)
        return os.path.abspath(os.path.join(expand(ctx.workdir), expand(raw_tgt)))
    if is_abs_style(raw_tgt):
        return fs.ex.abspath(raw_tgt) if raw_tgt.startswith("~") else raw_tgt
    wd = (ctx.remote_workdir or ctx.workdir) if fs.ex.t.host else ctx.workdir
    return fs.ex.abspath(f"{wd.rstrip('/')}/{raw_tgt}")


def _parent(p: str) -> str:
    return os.path.dirname(p.rstrip("/")) or "/"


_BODY_DIR: Optional[tempfile.TemporaryDirectory] = None


def _materialize_body(name: str, body: str) -> Path:
    global _BODY_DIR
    if _BODY_DIR is None:
        _BODY_DIR = tempfile.TemporaryDirectory(prefix="resurrectool-body-")
    p = Path(_BODY_DIR.name) / name
    p.write_text(body)
    return p


def _path_src_field(spec: dict) -> Optional[str]:
    for k in ("local-source-path", "relative-source-path"):
        if k in spec:
            return k
    return None


def _multi_path_item(fs: FS, ctx: Ctx, base: Path, name: str, spec: dict, seen: dict) -> Item:
    """Multi-value path: target-path is a DIRECTORY, each listed source is delivered into
    it under its own basename. Classifies every entry via the single-source builders and
    aggregates into one Item; hooks fire once around the combined apply."""
    field = cast(str, _path_src_field(spec))
    sources = [str(s) for s in spec[field]]
    tgt_dir = _resolve_target_path(fs, ctx, str(spec["target-path"]))
    label = f"{name}: {tgt_dir}/ \u2190 [{len(sources)} sources]"

    def basename(raw: str) -> str:
        return os.path.basename(raw.rstrip("/")) or raw

    names = [basename(s) for s in sources]
    dups = sorted({n for n in names if names.count(n) > 1})
    if dups:
        return Item("path", label, BROKEN, f"duplicate source basename(s): {', '.join(dups)}")

    # per-entry sub-specs (hooks stripped so they fire once, at the aggregate)
    entries: List[Item] = []
    for raw, bn in zip(sources, names):
        sub = {k: v for k, v in spec.items()
               if k not in ("pre-hook", "post-hook", field, "target-path")}
        sub[field] = raw
        sub["target-path"] = f"{tgt_dir.rstrip('/')}/{bn}"
        entries.append(_path_item(fs, ctx, base, name, sub, seen))

    broken = next((it for it in entries if it.state == BROKEN), None)
    if broken is not None:
        return Item("path", label, broken.state, broken.detail)
    shadowed = next((it for it in entries if it.state == SHADOWED), None)
    if shadowed is not None:
        return Item("path", label, SHADOWED, shadowed.detail)

    dir_conflict = fs.lexists(tgt_dir) and not fs.isdir(tgt_dir)
    todo = [it for it in entries if it.state in (FIX, MISMATCH) and it.apply]

    def do_all():
        if dir_conflict:
            print(DIM(f"    backed up (not a dir) -> {fs.backup(tgt_dir)}"))
        fs.mkdirp(tgt_dir)
        for it in todo:
            cast(Callable[[], None], it.apply)()

    apply = with_hooks(fs.ex, spec, do_all)
    n_ok = sum(1 for it in entries if it.state == OK)
    n_fix = sum(1 for it in entries if it.state == FIX)
    n_diff = sum(1 for it in entries if it.state == MISMATCH)
    if dir_conflict:
        return Item("path", label, MISMATCH,
                    f"target exists and is not a directory ({n_fix} to add, {n_ok} ok)",
                    apply, "replace")
    if n_diff:
        return Item("path", label, MISMATCH,
                    f"{n_diff} differ, {n_fix} to add, {n_ok} ok", apply, "re-deliver")
    if n_fix:
        return Item("path", label, FIX, f"{n_fix} to deliver, {n_ok} ok", apply, "deliver")
    return Item("path", label, OK, f"{n_ok} in place")


def _path_item(fs: FS, ctx: Ctx, base: Path, name: str, spec: dict, seen: dict) -> Item:
    src_field = _path_src_field(spec)
    if src_field is not None and isinstance(spec[src_field], list):
        return _multi_path_item(fs, ctx, base, name, spec, seen)
    copy = spec.get("delivery-method", "copy") != "symlink"    # v2 default: copy
    tgt = _resolve_target_path(fs, ctx, str(spec["target-path"]))

    if "relative-source-path" in spec:
        raw_src = str(spec["relative-source-path"])
        label = f"{name}: {tgt} \u2190 {raw_src}"
        if tgt in seen:
            return Item("path", label, SHADOWED, f"target already claimed by {seen[tgt]}")
        seen[tgt] = name
        if is_abs_style(raw_src):
            if fs.local:
                src_abs = expand(raw_src)
            else:
                src_abs = fs.ex.abspath(raw_src) if raw_src.startswith("~") else raw_src
            body = src_abs
        else:
            src_abs = os.path.normpath(os.path.join(_parent(tgt), raw_src))
            body = raw_src
        if not fs.exists(src_abs):
            return Item("path", label, BROKEN, f"source missing on target: {src_abs}")
        if copy:
            return _target_copy_item(fs, label, src_abs, tgt, spec)
        return _link_item(fs, label, body, src_abs, tgt, spec)

    if "source-body" in spec:
        local_src = _materialize_body(name, str(spec["source-body"]))
        src_desc = "(embedded body)"
        copy = True
    else:
        raw_src = str(spec["local-source-path"])
        src_desc = raw_src
        local_src = Path(expand(raw_src)) if is_abs_style(raw_src) else (base / raw_src).resolve()

    label = f"{name}: {tgt} \u2190 {src_desc}"
    if tgt in seen:
        return Item("path", label, SHADOWED, f"target already claimed by {seen[tgt]}")
    seen[tgt] = name
    if not local_src.exists():
        return Item("path", label, BROKEN, f"source missing on localhost: {local_src}")
    if copy:
        return _copy_item(fs, label, local_src, tgt, spec)
    if not fs.local:
        return Item("path", label, BROKEN,
                    "local-source-path is on the local host — a symlink on a remote target "
                    "cannot point at it (use relative-source-path or delivery-method: copy)")
    src_abs = str(local_src)
    return _link_item(fs, label, src_abs, src_abs, tgt, spec)


def _target_copy_item(fs: FS, label: str, src_abs: str, tgt: str, spec: dict) -> Item:
    def do_copy():
        fs.mkdirp(_parent(tgt))
        if fs.lexists(tgt):
            print(DIM(f"    backed up -> {fs.backup(tgt)}"))
        if fs.local:
            copy_path(Path(src_abs), Path(os.path.abspath(os.path.expanduser(tgt))))
        else:
            fs.ex.run(f"cp -RpL {rq(src_abs)} {rq(tgt)}", check=True)

    apply = with_hooks(fs.ex, spec, do_copy)
    if not fs.lexists(tgt):
        return Item("path", label, FIX, "copy (on target)", apply, "copy")
    if fs.islink(tgt):
        return Item("path", label, MISMATCH, "want a real copy, found symlink", apply, "replace")
    if fs.digest(src_abs) == fs.digest(tgt):
        return Item("path", label, OK)
    return Item("path", label, MISMATCH, "content differs", apply, "re-copy")


def _copy_item(fs: FS, label: str, local_src: Path, tgt: str, spec: dict) -> Item:
    def do_copy():
        fs.mkdirp(_parent(tgt))
        if fs.lexists(tgt):
            print(DIM(f"    backed up -> {fs.backup(tgt)}"))
        fs.ex.push(local_src, tgt)

    apply = with_hooks(fs.ex, spec, do_copy)
    if not fs.lexists(tgt):
        return Item("path", label, FIX, "copy", apply, "copy")
    if fs.islink(tgt):
        return Item("path", label, MISMATCH, "want a real copy, found symlink", apply, "replace")
    if canon_digest_local(local_src) == fs.digest(tgt):
        return Item("path", label, OK)
    return Item("path", label, MISMATCH, "content differs", apply, "re-copy")


def _link_item(fs: FS, label: str, body: str, src_abs: str, tgt: str, spec: dict) -> Item:
    def do_symlink():
        fs.mkdirp(_parent(tgt))
        if fs.lexists(tgt):
            print(DIM(f"    backed up -> {fs.backup(tgt)}"))
        fs.symlink(body, tgt)

    apply = with_hooks(fs.ex, spec, do_symlink)
    if not fs.lexists(tgt):
        return Item("path", label, FIX, "symlink", apply, "link")
    if fs.islink(tgt):
        if fs.realpath(tgt) == fs.realpath(src_abs):
            return Item("path", label, OK)
        if not fs.exists(tgt):
            return Item("path", label, FIX, f"broken link -> {fs.readlink(tgt)}", apply, "relink")
        return Item("path", label, MISMATCH, f"links to {fs.readlink(tgt)}", apply, "relink")
    return Item("path", label, MISMATCH, "real file/dir where a symlink is wanted", apply, "replace")


def _step_body(base: Path, name: str, spec: dict) -> Tuple[Optional[str], str, Optional[str]]:
    """Return (shell_body_or_None, summary, error). A step's cmd is an exec action:
    a shell command (cmd / cmd-path — the common case) or a py-code action, which the
    worker composes+runs via the exec engine (spec['__pyprogram__'])."""
    if spec.get("__pyprogram__"):
        return None, "run (python)", None
    if "cmd-path" in spec:
        p = Path(expand(str(spec["cmd-path"])))
        if not p.is_absolute():
            p = (base / str(spec["cmd-path"])).resolve()
        if not p.is_file():
            return None, "", f"cmd-path missing on localhost: {p}"
        return p.read_text(), f"run {p.name}", None
    body = str(spec["cmd"])
    first = _cmd_first_line(body)
    return body, first[:60] + ("…" if len(first) > 60 else ""), None


def _run_artifacts(ex: Exec, spec: dict) -> None:
    """After a step's command succeeds, assert declared artifacts exist and optionally
    pull them locally. Each entry: a bare path (exist-assert) or a mapping with pull /
    local-pull-path / include / exclude / critical (default yes) / max_size."""
    for entry in spec.get("artifacts") or []:
        if isinstance(entry, str):
            path, opts = entry, {}
        elif isinstance(entry, dict) and len(entry) == 1:
            path, opts = next(iter(entry.items()))
            opts = opts or {}
        else:
            raise RuntimeError(f"invalid artifact entry: {entry!r}")
        critical = opts.get("critical", True)
        if not ex.ok(f"test -e {rq(str(path))}"):
            msg = f"artifact missing: {path}"
            if critical:
                raise RuntimeError(msg)
            print(YELLOW(f"    warning: {msg}"))
            continue
        max_size = opts.get("max_size")
        if max_size is not None:
            limit = _parse_size(str(max_size))
            size = _artifact_size(ex, str(path))
            if limit is not None and size > limit:
                msg = f"artifact {path} is {size}B > max_size {max_size}"
                if critical:
                    raise RuntimeError(msg)
                print(YELLOW(f"    warning: {msg}"))
        if opts.get("pull"):
            dest = opts.get("local-pull-path") or os.path.join(
                artifacts_root(), "pulled", os.path.basename(str(path).rstrip("/")))
            _pull_artifact(ex, str(path), str(dest), opts)


def _step_item(ex: Exec, base: Path, name: str, spec: dict) -> Item:
    body, summary, err = _step_body(base, name, spec)
    if err:
        return Item("step", name, BROKEN, err)
    if spec.get("where") == "local":
        summary = f"(on localhost) {summary}"
    timeout = _parse_timeout(str(spec.get("timeout", "1h"))) or 3600
    pyprog = spec.get("__pyprogram__")

    def do_run():
        if pyprog:
            r = _run_python(ex, spec, timeout)
        else:
            r = ex.run(_with_cwd(spec, cast(str, body)), capture=False, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"step failed ({r.returncode})")
        _run_artifacts(ex, spec)

    has_skip = bool(spec.get("skip-if") or spec.get("__skip_pyprogram__"))
    detail = summary if has_skip else f"{summary}  (no skip-if — runs every raise)"
    return Item("step", name, FIX, detail, with_hooks(ex, spec, do_run), "run")


# back-compat alias: older call sites / tests refer to _cmd_item
def _cmd_item(ex: Exec, base: Path, name: str, spec: dict) -> Item:
    it = _step_item(ex, base, name, spec)
    return it


def _with_cwd(spec: dict, body: str) -> str:
    """Fail closed if the intended cwd is absent; never run in an arbitrary directory."""
    cwd = spec.get("__cwd__")
    if not cwd:
        return body
    return f"cd {rq(str(cwd))} || exit $?\n{body}"


def _skip_satisfied(aex: Exec, spec: dict, check_only: bool = False) -> bool:
    """Evaluate a skip-if exec action. Returns True when it reports rc 0 (conditions met
    -> the asset is already fine, so it is reported OK). A py skip-if arrives pre-composed
    as spec['__skip_pyprogram__']; a shell skip-if is the plain string in spec['skip-if']."""
    pyprog = spec.get("__skip_pyprogram__")
    if pyprog:
        r = _run_py_program(aex, str(pyprog), spec.get("__skip_pyvenv__"),
                            spec.get("__skip_pydeps__") or [], timeout=3600,
                            main_process=spec.get("runtime") == "main-process",
                            provision=not check_only)
        return r.returncode == 0
    skip = spec.get("skip-if")
    if skip in (None, ""):
        return False                       # no skip-if -> never auto-skip
    return aex.ok(_with_cwd(spec, str(skip)))


def _ensure_venv(ex: Exec, venv: str, deps: List[str]) -> None:
    """Create the venv on the executing side if absent and install its dependencies once.
    A `.rsrctl-deps` marker holding the dependency digest makes the install idempotent —
    re-run only when the dependency set changes."""
    if not ex.ok(f"test -x {rq(venv)}/bin/python"):
        ex.run(f"python3 -m venv {rq(venv)}", check=True)
    if not deps:
        return
    digest = hashlib.sha256("\n".join(sorted(deps)).encode()).hexdigest()[:16]
    marker = f"{venv}/.rsrctl-deps"
    if ex.ok(f"test -f {rq(marker)} && grep -q {shlex.quote(digest)} {rq(marker)}"):
        return
    ex.run(f"{rq(venv)}/bin/pip install --quiet " + " ".join(shlex.quote(d) for d in deps),
           check=True)
    ex.run(f"printf %s {shlex.quote(digest)} > {rq(marker)}", check=True)


def _run_py_program(ex: Exec, program: str, venv: Optional[str], deps: List[str],
                    timeout: int, main_process: bool = False, provision: bool = True
                    ) -> subprocess.CompletedProcess:
    """Run a composed python program for its return code. With a venv, the deps are
    provisioned first and the program runs under that venv's interpreter (always a
    subprocess — the venv has its own interpreter). Without a venv, `main_process` runs
    it in-process (eval, honouring the baked-in chdir); otherwise it is piped to python3
    on the target — no physical file needed there."""
    if venv:
        if provision:
            _ensure_venv(ex, venv, deps)
        elif not ex.ok(f"test -x {rq(venv)}/bin/python"):
            return subprocess.CompletedProcess(args="<missing-venv>", returncode=1)
        return ex.run(f"{rq(venv)}/bin/python -", capture=False, timeout=timeout,
                      input_text=program)
    if main_process and ex.t.is_local:
        rc = _eval_in_process(program)
        return subprocess.CompletedProcess(args="<main-process>", returncode=rc)
    return ex.run("python3 -", capture=False, timeout=timeout, input_text=program)


def _eval_in_process(program: str) -> int:
    """Execute a composed program in THIS process (runtime: main-process). The program
    ends in sys.exit(rc); capture that as the return code. cwd changes it makes are its
    own (main-process is documented to respect cwd)."""
    g: Dict[str, object] = {"__name__": "__main__"}
    try:
        exec(compile(program, "<main-process>", "exec"), g)
        return 0
    except SystemExit as e:
        code = e.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1


def _run_python(ex: Exec, spec: dict, timeout: int) -> subprocess.CompletedProcess:
    """Execute a step's composed python program (spec['__pyprogram__'])."""
    return _run_py_program(ex, str(spec["__pyprogram__"]), spec.get("__pyvenv__"),
                           spec.get("__pydeps__") or [], timeout,
                           main_process=spec.get("runtime") == "main-process")


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\s*$", re.I)
_SIZE_MULT = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def _parse_size(v: str) -> Optional[int]:
    m = _SIZE_RE.match(v or "")
    if not m:
        return None
    return int(float(m.group(1)) * _SIZE_MULT[m.group(2).upper()])


def _artifact_size(ex: Exec, path: str) -> int:
    out = ex.out(f"du -sk {rq(path)} 2>/dev/null | cut -f1")
    try:
        return int(out.strip().split()[0]) * 1024
    except (ValueError, IndexError):
        return 0


def _pull_artifact(ex: Exec, remote: str, dest: str, opts: dict) -> None:
    """Pull an artifact from the target to the local host. Transport by env shape:
    local -> cp; ssh -> rsync; docker -> docker cp; ssh-docker -> docker cp on the VM
    then rsync back. include/exclude apply to rsync-based dir pulls."""
    Path(os.path.dirname(dest) or ".").mkdir(parents=True, exist_ok=True)
    t = ex.t
    inc = opts.get("include") or []
    exc = opts.get("exclude") or []
    filt = "".join(f" --include={shlex.quote(p)}" for p in inc) + \
           "".join(f" --exclude={shlex.quote(p)}" for p in exc)
    if t.is_local:
        _sh(f"cp -RpL {rq(remote)} {shlex.quote(dest)}")
    elif t.host and not t.container:
        _sh(f"rsync -aL{filt} {t.host}:{shlex.quote(remote)} {shlex.quote(dest)}")
    elif t.container and not t.host:
        _sh(f"docker cp {shlex.quote(t.container)}:{shlex.quote(remote)} {shlex.quote(dest)}")
    else:  # ssh-docker: docker cp on the VM to a stage, rsync back
        stage = f"{artifacts_root()}/pull/{int(time.time())}-{os.path.basename(remote.rstrip('/'))}"
        host = Exec(Target(host=t.host))
        host.run(f"mkdir -p {rq(os.path.dirname(stage))}", check=True)
        host.run(f"docker cp {shlex.quote(str(t.container))}:{shlex.quote(remote)} {rq(stage)}",
                 check=True)
        _sh(f"rsync -aL{filt} {t.host}:{shlex.quote(stage)} {shlex.quote(dest)}")
        host.run(f"rm -rf {rq(stage)}")


def _pip_bin(spec: dict) -> str:
    venv = spec.get("venv-path")
    return f"{venv}/bin/pip3" if venv else "pip3"


def _pkg_installed(ex: Exec, spec: dict) -> bool:
    m, pkg = spec["system"], str(spec["name"])
    venv = spec.get("venv-path")
    q = {
        "brew": f"brew list --versions {shlex.quote(pkg)} >/dev/null 2>&1",
        "apt": f"dpkg -s {shlex.quote(pkg)} >/dev/null 2>&1",
        "pip3": f"{_pip_bin(spec)} show {shlex.quote(pkg)} >/dev/null 2>&1",
        "uv": (f"uv pip show --python {rq(str(venv))}/bin/python {shlex.quote(pkg)} >/dev/null 2>&1"
               if venv else f"uv tool list 2>/dev/null | grep -q {shlex.quote(pkg)}"),
    }[m]
    return ex.ok(q)


def _pkg_install_cmd(ex: Exec, spec: dict) -> str:
    m, pkg = spec["system"], str(spec["name"])
    ver = str(spec.get("version") or "")
    venv = spec.get("venv-path")
    if m == "brew":
        name = f"{pkg}@{ver[2:]}" if ver.startswith("==") else pkg
        return f"brew install {shlex.quote(name)}"
    if m == "apt":
        name = f"{pkg}={ver[2:]}" if ver.startswith("==") else pkg
        return f"{ex.sudo()}apt-get install -y {shlex.quote(name)}"
    if m == "pip3":
        user = "" if venv else "--user "
        return f"{_pip_bin(spec)} install {user}{shlex.quote(pkg + ver)}"
    if m == "uv":
        if venv:
            return f"uv pip install --python {rq(str(venv))}/bin/python {shlex.quote(pkg + ver)}"
        return f"uv tool install {shlex.quote(pkg + ver)}"
    raise SystemExit(f"unknown package-manager: {m}")


def _package_item(ex: Exec, name: str, spec: dict) -> Item:
    if _pkg_installed(ex, spec):
        return Item("package", name, OK)
    ver = str(spec.get("version") or "")

    def do_install():
        r = ex.run(_pkg_install_cmd(ex, spec), capture=False, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(f"install failed ({r.returncode})")

    detail = f"{spec['system']} {spec['name']}{ver}"
    return Item("package", name, FIX, detail, with_hooks(ex, spec, do_install), "install")


def _repo_item(fs: FS, name: str, spec: dict) -> Item:
    ex = fs.ex
    url = str(spec["git-source"])
    raw_path = str(spec["target-path"])
    path = expand(raw_path) if fs.local else ex.abspath(raw_path)
    label = f"{name} @ {path}"

    def do_clone():
        fs.mkdirp(_parent(path))
        flags = "--recurse-submodules " if spec.get("submodules") else ""
        r = _run_owned(ex.wrap(f"git clone --progress {flags}{shlex.quote(url)} {rq(path)}"),
                       input_text=ex.stdin(),
                       timeout=3600, capture=False)
        if r.returncode:
            raise RuntimeError(f"clone failed: {name}")

    if not fs.exists(path):
        return Item("repo", label, FIX, f"clone {url}", with_hooks(ex, spec, do_clone), "clone")
    if fs.exists(f"{path}/.git"):
        origin = ex.out(f"git -C {rq(path)} remote get-url origin")
        norm = lambda u: u.strip().removesuffix(".git")
        if norm(origin) == norm(url):
            return Item("repo", label, OK)

        def do_repoint():
            ex.run(f"git -C {rq(path)} remote set-url origin {shlex.quote(url)}", check=True)
        return Item("repo", label, MISMATCH, f"origin={origin}",
                    with_hooks(ex, spec, do_repoint), "repoint origin")
    return Item("repo", label, BROKEN, "path exists and is not a git repo (refusing to touch)")


def load_assets(path: str) -> Dict[str, dict]:
    doc = _load_yaml(path)
    assets = doc.get("assets") or {}
    if not isinstance(assets, dict):
        sys.exit(f"{path}: top-level 'assets:' must be a mapping")
    if not assets and not isinstance(doc.get("environments"), dict):
        sys.exit(f"{path}: top-level 'assets:' mapping is required")
    for key in ASSET_DEFAULTS:
        if key not in assets:
            continue
        value = assets.pop(key)
        if not isinstance(value, list) or any(
                not isinstance(n, str) or not n.strip() or n != n.strip() for n in value):
            invalid_config(path, key_line(assets, key),
                           f"assets.{key} must be a list of non-empty ID strings (or [])")
    for name, node in assets.items():
        if not isinstance(node, dict):
            invalid_config(path, key_line(assets, name), f"asset {name!r} must be a mapping")
        asset_type(str(name), node, path, key_line(assets, name))
        asset_tags(str(name), node, path, key_line(node, "tag") or key_line(assets, name))
    return assets


TAG_PREFIX = "tag:"


def asset_tags(name: str, node: dict, path: str, line: Optional[int] = None) -> List[str]:
    """`tag: <name>` or `tag: [<name>, ...]` (asset level only): groups assets for
    `tag:<name>` selection in default-steps / --steps."""
    raw = node.get("tag")
    if raw is None:
        return []
    tags = raw if isinstance(raw, list) else [raw]
    for t in tags:
        if not isinstance(t, str) or not t or t != t.strip() or "," in t or " " in t:
            invalid_config(path, line, f"asset {name!r}: 'tag' must be a non-empty name "
                                       f"(no spaces/commas) or a list of them (got {t!r})")
    return list(tags)


def select_assets(paths: List[str], steps: Optional[List[str]]
                  ) -> Tuple[List[Tuple[str, str]], Dict[str, List[str]], Dict[str, Dict[str, dict]]]:
    """Resolve invocation-wide defaults and exact IDs before any target is probed."""
    assets_by_file = {path: load_assets(path) for path in paths}
    defaults: Dict[str, List[str]] = {}
    sources: Dict[str, str] = {}
    index: Dict[str, List[str]] = {}
    tagged: Dict[str, List[Tuple[str, str]]] = {}
    for path in paths:
        for name, node in assets_by_file[path].items():
            index.setdefault(name, []).append(path)
            for t in asset_tags(str(name), node, path):
                tagged.setdefault(t, []).append((path, name))
        raw = _load_yaml(path).get("assets") or {}
        for key in ASSET_DEFAULTS:
            if key not in raw:
                continue
            if key in defaults and defaults[key] != raw[key]:
                invalid_config(path, key_line(raw, key),
                               f"conflicting assets.{key} defaults in {sources[key]} and {path}")
            defaults[key] = raw[key]
            sources[key] = path

    def named(names: List[str]) -> List[Tuple[str, str]]:
        selected = []
        for name in names:
            if name not in index and name.startswith(TAG_PREFIX):
                members = tagged.get(name[len(TAG_PREFIX):])
                if not members:
                    sys.exit(f"unknown tag {name!r} (available: "
                             f"{', '.join(TAG_PREFIX + t for t in tagged) or 'none'})")
                for path, member in members:
                    if len(index[member]) != 1:
                        sys.exit(f"ambiguous asset ID {member!r} (via {name}): declared in "
                                 f"{', '.join(index[member])}")
                    selected.append((path, member))
                continue
            matches = index.get(name, [])
            if not matches:
                sys.exit(f"unknown asset ID {name!r} (available: {', '.join(map(str, index)) or 'none'})")
            if len(matches) != 1:
                sys.exit(f"ambiguous asset ID {name!r}: declared in {', '.join(matches)}")
            selected.append((matches[0], name))
        return selected

    # Invalid defaults are configuration errors even when CLI selection overrides them.
    if "default-steps" in defaults:
        named(defaults["default-steps"])
    if steps is not None:
        names = []
        for chunk in steps:
            if chunk in index:
                names.append(chunk)
            else:
                names.extend(name.strip() for name in chunk.split(",") if name.strip())
        if not names:
            sys.exit("--steps requires at least one asset ID (use default-steps: [] for no assets)")
        selected = named(names)
    elif "default-steps" in defaults:
        selected = named(defaults["default-steps"])
    else:
        selected = [(path, name) for path in paths for name in assets_by_file[path]]
    return selected, defaults, assets_by_file


def file_root_vars(path: str) -> Dict[str, str]:
    doc = _load_yaml(path)
    return {k: (v if v is not None else "") for k, v in _declared_vars(doc, path).items()
            if not _secret_decl(v, k)}


def preasset_value(raw: Optional[str], layers: List[Dict[str, str]],
                   defines: Dict[str, str], path: str) -> Optional[str]:
    if raw is None:
        return None
    values = resolve_context(layers, defines, _used_vars(raw), path, strict=True)
    value = cast(str, _substitute(str(raw), values))
    if _VAR_RE.search(value):
        sys.exit(f"{path}: cyclic or unresolved pre-assets default: {raw!r}")
    return value


def preasset_system_vars(args, label: str, target: Target, active: Optional["EnvDef"],
                         type_vars: Dict[str, Dict[str, str]],
                         root_defaults: Dict[str, str], root_custom: Dict[str, str],
                         defines: Dict[str, str], path: str) -> Dict[str, str]:
    """Resolve CLI-backed defaults after target selection, before resolving any assets.
    Workdir names are derived after their respective path has been selected; defaults
    in env vars may refer to the local name when computing the remote path."""
    env_type = target.env_name
    env_vars = [type_vars.get(env_type, {}), active.vars if active else {}]
    all_vars = [root_custom, *env_vars]
    defaults = dict(root_defaults)
    for layer in env_vars:
        defaults.update({k: v for k, v in layer.items() if k in SYS_ARG_VARS})
    custom = [{k: v for k, v in layer.items() if k not in SYS_ARG_VARS}
              for layer in all_vars]

    def seed(wd: Optional[str], remote: Optional[str]) -> None:
        set_system_vars(args.host if args.host is not None else target.host,
                        args.container if args.container is not None else target.container,
                        wd, remote_workdir=remote,
                        container_user=args.container_user or target.container_user,
                        env=label, assets=args.assets, yes=args.yes,
                        force_yeah=args.force_yeah, keep_docker=args.keep_docker_on_exit,
                        check=args.check, artifacts=args.artifacts,
                        global_defaults={k: v for k, v in defaults.items()
                                         if k not in ("RSRCTL_WORKDIR", "RSRCTL_REMOTE_WORKDIR")})

    # Seed base system vars so references to other CLI-backed values are resolvable.
    seed(args.workdir, None)
    local_raw = args.workdir if args.workdir is not None else defaults.get("RSRCTL_WORKDIR")
    local = preasset_value(local_raw, custom, defines, path)
    seed(local, None)
    remote_raw = (args.remote_workdir if args.remote_workdir is not None else
                  defaults.get("RSRCTL_REMOTE_WORKDIR"))
    remote = preasset_value(remote_raw, custom, defines, path)
    seed(local, remote)
    defaults = {k: (preasset_value(v, custom, defines, path) or "")
                for k, v in defaults.items()
                if k not in ("RSRCTL_WORKDIR", "RSRCTL_REMOTE_WORKDIR")}
    seed(local, remote)
    set_runtime_vars(env_type=env_type, env_name=label)
    return dict(SYS_VARS)


def _spec_var_lines(overlay: Dict[str, str], ctx: Dict[str, str],
                    defines: Dict[str, str]) -> List[str]:
    lines = []
    for k in sorted(overlay):
        v = ctx.get(k, "")
        marker = "[D] " if k in defines else ("[@] " if k in os.environ else "    ")
        lines.append(f"  {k} = {marker}{v}")
    return lines


def plan_assets(path: str, assets: Dict[str, dict], ctx: Ctx, ex: Exec, seen: dict,
                layers: List[Dict[str, str]], defines: Dict[str, str],
                env_label: str, env_names: Set[str], strict: bool = True) -> List[Item]:
    fs = FS(ex)
    env_type = ex.t.env_name
    base = Path(path).resolve().parent
    items: List[Item] = []
    for name, node in assets.items():
        line = key_line(assets, name)
        typ = asset_type(name, node, path, line)
        rspec = resolve_spec(name, node, env_label, env_type, env_names, path, line)
        if rspec is None:
            items.append(Item(typ, name, NA, f"n/a for env {env_label}"))
            items[-1].asset = name
            continue
        overlay = rspec.pop("vars", {})
        used = _used_vars({k: v for k, v in rspec.items() if k != "type"})
        local_ctx = resolve_context(layers + [overlay], defines, used, path, strict)
        spec = cast(dict, _substitute(rspec, local_ctx, strict))
        spec["type"] = typ
        var_lines = _spec_var_lines(overlay, local_ctx, defines)
        aex = Exec(Target()) if (typ == "cmd" and spec.get("where") == "local") else ex
        skip = spec.get("skip-if")
        if skip and aex.ok(str(skip)):
            items.append(Item(typ, name, OK, "skip-if satisfied"))
        elif typ == "path":
            items.append(_path_item(fs, ctx, base, name, spec, seen))
        elif typ == "cmd":
            items.append(_cmd_item(aex, base, name, spec))
        elif typ == "package":
            items.append(_package_item(ex, name, spec))
        elif typ == "repo":
            items.append(_repo_item(fs, name, spec))
        items[-1].asset = name
        items[-1].var_lines = var_lines
    return items


# v2: docker is COMPOSE-ONLY. docker-pure fields are rejected with a compose-only hint.
ENVIRONMENT_FIELDS = ("host", "container", "container-user",
                       "compose-file", "compose-body", "compose-vars",
                       "compose-extra-paths", "compose-project", "compose-env-file", "vars")
DOCKER_PURE_FIELDS = ("docker-file", "docker-body", "image-docker-file",
                      "image-tag", "docker-vars")


@dataclass
class EnvDef:
    name: str
    path: str
    host: Optional[str] = None
    container: Optional[str] = None
    container_user: Optional[str] = None
    docker_file: Optional[str] = None
    docker_body: Optional[str] = None
    compose_file: Optional[str] = None
    compose_body: Optional[str] = None
    compose_vars: Dict[str, str] = field(default_factory=dict)
    compose_extra_paths: List[str] = field(default_factory=list)
    compose_project: Optional[str] = None
    compose_env_file: Optional[str] = None
    image_docker_file: Optional[str] = None
    image_tag: Optional[str] = None
    docker_vars: Dict[str, str] = field(default_factory=dict)
    vars: Dict[str, str] = field(default_factory=dict)
    unresolved_param: bool = False

    @property
    def env_type(self) -> str:
        return Target(host=self.host, container=self.container).env_name

    @property
    def is_active(self) -> bool:
        if self.name == "local":
            return True
        return bool(self.host or self.container) and not self.unresolved_param

    @property
    def project(self) -> str:
        return re.sub(r"[^a-z0-9_-]", "-", (self.compose_project or self.name).lower()).strip("-") or "resurrectool"

    @property
    def has_compose(self) -> bool:
        return bool(self.compose_file or self.compose_body)

    @property
    def has_docker(self) -> bool:
        return bool(self.docker_file or self.docker_body)

    @property
    def has_definition(self) -> bool:
        return self.has_compose or self.has_docker

    def compose_text(self) -> str:
        return self.compose_body if self.compose_body is not None \
            else Path(self.compose_file or "").read_text()

    def docker_text(self) -> str:
        return self.docker_body if self.docker_body is not None \
            else Path(self.docker_file or "").read_text()


def load_environments(paths: List[str], defines: Optional[Dict[str, str]] = None
                      ) -> Tuple[Dict[str, EnvDef], Dict[str, Dict[str, str]]]:
    out: Dict[str, EnvDef] = {}
    type_vars: Dict[str, Dict[str, str]] = {}
    for path in paths:
        doc = _load_yaml(path)
        section = doc.get("environments")
        if section is None:
            continue
        if not isinstance(section, dict):
            invalid_config(path, key_line(doc, "environments"), "'environments' must be a mapping")
        root = {k: (v if v is not None else "") for k, v in _declared_vars(doc, path).items()}
        decl_ctx = resolve_context([root], defines or {}, strict=False)
        pending_types: List[str] = []       # bodyless env-TYPE sections awaiting a body to share
        pending_line: Optional[int] = None
        for name, node in section.items():
            name = str(name)
            line = key_line(section, name)
            is_type = name in ENV_NAMES and name != "local"
            # a bodyless env-TYPE section shares the NEXT env-TYPE section's vars
            if node is None and is_type:
                if name in type_vars or name in pending_types:
                    invalid_config(path, line, f"env-type section {name!r} already declared")
                pending_types.append(name)
                if pending_line is None:
                    pending_line = line
                continue
            if not isinstance(node, dict):
                invalid_config(path, line, f"environment {name!r} must be a mapping")
            if is_type:
                for k in node:
                    if k != "vars":
                        invalid_config(path, key_line(node, k) or line,
                                       f"environment type section {name!r} carries only 'vars' "
                                       f"(declare a named environment to target host/container)")
                if name in type_vars:
                    invalid_config(path, line, f"env-type section {name!r} already declared")
                shared = _vars_section(node.get("vars"), path,
                                       key_line(node, "vars") or line, allow_system=True)
                type_vars[name] = shared
                for pt in pending_types:                 # feed the shared vars to the bodyless ones
                    type_vars[pt] = dict(shared)
                pending_types.clear()
                pending_line = None
                continue
            if name in out:
                invalid_config(path, line, f"environment {name!r} already declared in {out[name].path}")
            for k in node:
                if k in DOCKER_PURE_FIELDS:
                    invalid_config(path, key_line(node, k) or line,
                                   f"environment {name!r}: {k!r} is removed in v2 — docker is "
                                   f"compose-only. Use compose-body/compose-file (+ "
                                   f"compose-extra-paths for a referenced Dockerfile)")
                if k not in ENVIRONMENT_FIELDS:
                    invalid_config(path, key_line(node, k) or line,
                                   f"environment {name!r}: unknown field {k!r} "
                                   f"(allowed: {', '.join(ENVIRONMENT_FIELDS)})")
            evars_raw = node.get("vars")
            evars = _vars_section(evars_raw, path, key_line(node, "vars") or line,
                                  allow_system=True)
            node = cast(dict, _substitute({k: v for k, v in node.items() if k != "vars"},
                                          resolve_context([root, evars], defines or {}, strict=False),
                                          strict=False))
            host = node.get("host")
            container = node.get("container")
            if host or container:
                if name in ENV_KEYS:
                    invalid_config(path, line, f"environment name {name!r} clashes with a system env name")
            elif name != "local" and not ("host" in node or "container" in node):
                invalid_config(path, line,
                               f"environment {name!r} has neither host nor container — only 'local' may")
            compose = node.get("compose-file")
            dockerf = node.get("docker-file")
            imagef = node.get("image-docker-file")
            defs = [k for k in ("compose-file", "compose-body", "docker-file", "docker-body")
                    if node.get(k)]
            if (defs or imagef) and not container and "container" not in node:
                invalid_config(path, line,
                               f"environment {name!r}: {(defs or ['image-docker-file'])[0]} "
                               f"requires container")
            if len(defs) > 1:
                invalid_config(path, line, f"environment {name!r}: give only one of "
                                           f"compose-file / compose-body / docker-file / docker-body")
            has_compose = bool(node.get("compose-file") or node.get("compose-body"))
            if imagef and not has_compose:
                invalid_config(path, key_line(node, "image-docker-file") or line,
                               f"environment {name!r}: image-docker-file pre-builds an image "
                               f"the compose references — it requires compose-file/compose-body")
            if node.get("image-tag") and not imagef:
                invalid_config(path, key_line(node, "image-tag") or line,
                               f"environment {name!r}: image-tag requires image-docker-file")
            if node.get("compose-vars") and not has_compose:
                invalid_config(path, key_line(node, "compose-vars") or line,
                               f"environment {name!r}: compose-vars requires compose-file/compose-body")
            if node.get("docker-vars") and not (imagef or node.get("docker-file")
                                                or node.get("docker-body")):
                invalid_config(path, key_line(node, "docker-vars") or line,
                               f"environment {name!r}: docker-vars requires a docker file "
                               f"(image-docker-file / docker-file / docker-body)")
            if node.get("compose-vars") is not None and not isinstance(node["compose-vars"], dict):
                invalid_config(path, key_line(node, "compose-vars") or line,
                               f"environment {name!r}: 'compose-vars' must be a mapping")
            if node.get("compose-extra-paths") is not None \
                    and not isinstance(node["compose-extra-paths"], list):
                invalid_config(path, key_line(node, "compose-extra-paths") or line,
                               f"environment {name!r}: 'compose-extra-paths' must be a list")
            if node.get("compose-extra-paths") and not (compose or node.get("compose-body")):
                invalid_config(path, key_line(node, "compose-extra-paths") or line,
                               f"environment {name!r}: compose-extra-paths requires "
                               f"compose-file/compose-body")
            base = Path(path).resolve().parent
            resolve = lambda p: str(p) if p is None or os.path.isabs(expand(str(p))) else str(base / str(p))
            out[name] = EnvDef(
                name=name, path=path,
                host=str(host) if host else None,
                container=str(container) if container else None,
                container_user=str(node["container-user"]) if node.get("container-user") else None,
                docker_file=resolve(dockerf) if dockerf else None,
                docker_body=str(node["docker-body"]) if node.get("docker-body") else None,
                compose_file=resolve(compose) if compose else None,
                compose_body=str(node["compose-body"]) if node.get("compose-body") else None,
                compose_vars={str(k): str(v) for k, v in (node.get("compose-vars") or {}).items()},
                compose_extra_paths=[resolve(p) for p in (node.get("compose-extra-paths") or [])],
                compose_project=str(node["compose-project"]) if node.get("compose-project") else None,
                compose_env_file=str(node["compose-env-file"]) if node.get("compose-env-file") else None,
                image_docker_file=resolve(imagef) if imagef else None,
                image_tag=str(node["image-tag"]) if node.get("image-tag") else None,
                docker_vars={str(k): str(v) for k, v in (node.get("docker-vars") or {}).items()},
                vars=evars,
                unresolved_param=bool(("host" in node and not host)
                                      or ("container" in node and not container)),
            )
            if name == "local":
                type_vars["local"] = evars
        if pending_types:
            invalid_config(path, pending_line,
                           f"bodyless env-type section(s) {', '.join(pending_types)} have no "
                           f"following env-type section to share vars from")
    return out, type_vars


def _var_marker(name: str, defines: Dict[str, str]) -> str:
    # a source tag when the value is overridden, else nothing: an unmarked value is not
    # indented past `= `, so it lines up with the (also unmarked) cli/system rows.
    return "[D] " if name in defines else ("[@] " if name in os.environ else "")


def _cli_rows(cli: dict) -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = []
    wd = cli.get("workdir")
    rows.append(("workdir", wd if wd is not None else "[ . ]"))
    if cli.get("env"):
        rows.append(("env", str(cli["env"])))
    else:
        rows.append(("env", f"[ {cli.get('derived_env') or 'local'} ]"))
    for k in ("host", "container"):
        if cli.get(k):
            rows.append((k, str(cli[k])))
    return rows


# When aligning a vars block, ignore names wider than this so a single long name doesn't
# shove the whole block right; drop to the next-widest until one fits.
_VAR_ALIGN_MAX = 40


def _align_rows(rows: List[Tuple[str, str]]) -> List[str]:
    """Render `  name = value` rows with the `=` aligned to the widest NAME in the block.
    A name wider than _VAR_ALIGN_MAX is skipped when choosing the alignment width — we drop
    to the next-widest until one is <=40 (matching the block to a sane column); such an
    over-long name simply overflows past the aligned column on its own line. If every name
    is over the cap, fall back to the narrowest so the column stays as far left as possible."""
    eligible = [len(n) for n, _ in rows if len(n) <= _VAR_ALIGN_MAX]
    width = max(eligible) if eligible else min((len(n) for n, _ in rows), default=0)
    return [f"  {n.ljust(width)} = {v}" for n, v in rows]


# lifecycle annotations for the vars report: several RSRCTL_* are narrower-scoped than
# the (per assets-file) report header, so instead of a misleading "" they are annotated
# with WHEN their value exists. Everything else prints its real, already-known value.
_ANNOTATE_PER_TARGET = ("RSRCTL_ENV_TYPE", "RSRCTL_ENV_NAME", "RSRCTL_PLATFORM")
_ANNOTATE_PER_ASSET = ("RSRCTL_ASSET_NAME",)
_ANNOTATE_CLI_OPTIONAL = ("RSRCTL_HOST", "RSRCTL_CONTAINER", "RSRCTL_CONTAINER_USER",
                          "RSRCTL_ENV")


def _sysvar_annotation(name: str, value: str) -> Optional[str]:
    """The annotation to print instead of the value, or None to print the value.
    - per-target vars: assigned per target env during resolution (a raise may target
      several envs, so no single header value exists); echoed on each env's probe line
    - per-asset vars: re-assigned for every asset
    - optional CLI args: '.. not set ..' when absent"""
    if name in _ANNOTATE_PER_TARGET:
        return ".. set at runtime (per target env) .."
    if name in _ANNOTATE_PER_ASSET:
        return ".. set at runtime (per asset) .."
    if name in _ANNOTATE_CLI_OPTIONAL and value == "":
        return ".. not set .."
    return None


def vars_report(path: str, defines: Dict[str, str],
                targets_ctx: List[Tuple[str, Dict[str, str]]],
                cli: Optional[dict] = None) -> List[Tuple[str, List[str]]]:
    fname = Path(path).name
    system = {**SYS_DEFAULTS, **SYS_VARS}
    per_env: List[Tuple[str, Dict[str, str]]] = [
        (label, {k: v for k, v in vals.items() if k not in system})
        for label, vals in targets_ctx]
    all_names = sorted({k for _, m in per_env for k in m})

    def suffix(name: str, val: Optional[str]) -> str:
        shown = val if val is not None else RED("<unresolved>")
        return f"{_var_marker(name, defines)}{shown}"

    head_rows: List[Tuple[str, str]] = []
    if cli:
        head_rows += _cli_rows(cli)
    head_rows += [(name, _sysvar_annotation(name, system[name]) or system[name])
                  for name in sorted(system)]
    head_rows += _secrets_report(path)

    if len(per_env) <= 1:
        vals = per_env[0][1] if per_env else {}
        rows = head_rows + [(n, suffix(n, vals.get(n))) for n in all_names]
        return [(f"vars ({fname})", _align_rows(rows))]

    common_names, split_names = [], []
    for n in all_names:
        present = [m.get(n) for _, m in per_env]
        if all(v is not None for v in present) and len(set(present)) == 1:
            common_names.append(n)
        else:
            split_names.append(n)
    out: List[Tuple[str, List[str]]] = [
        (f"vars -- common ({fname})",
         _align_rows(head_rows + [(n, suffix(n, per_env[0][1].get(n))) for n in common_names]))]
    for label, m in per_env:
        leftover = [(n, suffix(n, m.get(n))) for n in split_names if n in m]
        if leftover:
            out.append((f"vars -- {label} ({fname})", _align_rows(leftover)))
    return out


def _docker_exec(e: EnvDef) -> Exec:
    return Exec(Target(host=e.host))


def _container_state(dex: Exec, container: str) -> Optional[bool]:
    r = dex.run(f"docker inspect -f '{{{{.State.Running}}}}' {shlex.quote(container)}")
    if r.returncode != 0:
        return None
    return (r.stdout or "").strip() == "true"


def _env_image_tag(e: EnvDef) -> str:
    return e.image_tag or f"resurrectool-env-{e.project}"


def _compose_env_prefix(e: EnvDef) -> str:
    env_file = (f"set -a && . {rq(e.compose_env_file)} && set +a && "
                if e.compose_env_file else "")
    host_values = {"host-uid()": "$(id -u)", "host-gid()": "$(id -g)"}
    return env_file + "".join(
        f"{k}={host_values.get(v, shlex.quote(v))} " for k, v in e.compose_vars.items())



def _env_asset_files(e: EnvDef) -> List[str]:
    # v2: compose-only. compose file (if any) + any compose-extra-paths (referenced
    # Dockerfiles etc.) are staged together to the docker host, beside the compose.
    return [f for f in (e.compose_file, *e.compose_extra_paths) if f]


def _staged_dir(e: Optional[EnvDef] = None) -> str:
    name = SYS_VARS.get("RSRCTL_WORKDIR_NAME",
                         SYS_DEFAULTS.get("RSRCTL_WORKDIR_NAME", "default"))
    return f"{data_path()}/{name}" + (f"/{e.project}" if e else "")


def _staged_path(e: EnvDef, local: str) -> str:
    if not e.host:
        return local
    return f"{_staged_dir(e)}/{os.path.basename(local)}"


def _compose_path(e: EnvDef) -> str:
    if e.compose_file:
        return _staged_path(e, e.compose_file)
    return f"{_staged_dir(e)}/compose.yaml" if e.host else "-"


def _stale_asset_files(dex: Exec, e: EnvDef) -> List[str]:
    if not e.host:
        return []
    fs = FS(dex)
    stale = [f for f in _env_asset_files(e)
             if canon_digest_local(Path(f)) != fs.digest(_staged_path(e, f))]
    if e.compose_body and hashlib.sha256(e.compose_body.encode()).hexdigest() != fs.digest(_compose_path(e)):
        stale.append("(inline compose)")
    return stale


def _sync_asset_files(dex: Exec, e: EnvDef) -> None:
    for f in _stale_asset_files(dex, e):
        if f == "(inline compose)":
            body = _materialize_body("compose.yaml", e.compose_body or "")
            dex.push(body, _compose_path(e))
            continue
        staged = _staged_path(e, f)
        print(DIM(f"    staging {os.path.basename(f)} -> {e.host}:{staged}"))
        dex.push(Path(f), staged)


_SECRET_RE = re.compile(r"secret\(\s*\$?([A-Za-z_][A-Za-z0-9_]*)\s*\)")


def _build_image(dex: Exec, e: EnvDef, docker_file: str, tag: str) -> None:
    f = _staged_path(e, docker_file)
    flags: List[str] = []
    secrets: List[Tuple[str, str]] = []
    for k, v in e.docker_vars.items():
        m = _SECRET_RE.fullmatch(v.strip())
        if m:
            secrets.append((k.lower(), m.group(1)))
        else:
            flags.append(f"--build-arg {shlex.quote(f'{k}={v}')}")
    for sid, var in secrets:
        flags.append(f"--secret id={sid},env={var}")
    cmd = (f"docker build -f {rq(f)} -t {shlex.quote(tag)} "
           + "".join(fl + " " for fl in flags) + rq(_parent(f)))
    if secrets:
        missing = [var for _, var in secrets if var not in os.environ]
        if missing:
            raise RuntimeError(f"secret env var(s) not set locally: {', '.join(missing)}")
        exports = "".join(f"export {var}={shlex.quote(os.environ[var])}\n"
                          for _, var in secrets)
        cmd = f'eval "$(cat)"; DOCKER_BUILDKIT=1 {cmd}'
        r = dex.run(cmd, capture=False, timeout=3600, input_text=exports)
    else:
        r = dex.run(cmd, capture=False, timeout=3600)
    if r.returncode != 0:
        raise RuntimeError(f"docker build failed ({r.returncode})")


def _service_container_name(project: str, svc_name: str, svc: dict) -> str:
    """Resolve the container name docker will use for a compose service: an explicit
    container_name if given, else compose v2's default <project>-<service>-1 (scale=1)."""
    return svc.get("container_name") or f"{project}-{svc_name}-1"


def _compose_services(e: EnvDef, dex: Optional[Exec] = None) -> Tuple[Optional[List[Tuple[str, str, dict]]], str]:
    """Ask the docker CLI to fully resolve the compose config, and return every service
    it defines as (service_name, resolved_container_name, service_dict)."""
    dex = dex or _docker_exec(e)
    if e.compose_file and not Path(e.compose_file).is_file():
        return None, f"compose file missing: {e.compose_file}"
    config = (f"{_compose_env_prefix(e)}docker compose -p {shlex.quote(e.project)} "
              f"-f {rq(_compose_path(e))} config --format json")
    if not e.host:
        config = f"cd {rq(str(Path(e.path).resolve().parent))} && {config}"
    r = dex.run(config,
                 input_text=e.compose_text() if not e.host and e.compose_body else None)
    if r.returncode != 0:
        return None, f"docker compose config failed: {(r.stderr or '').strip()}"
    services = (json.loads(r.stdout or "{}") or {}).get("services") or {}
    if not services:
        return None, f"no services in {e.compose_file or '(embedded compose-body)'}"
    return [(name, _service_container_name(e.project, name, svc), svc)
            for name, svc in services.items()], ""


def _compose_config_hashes(e: EnvDef, dex: Exec) -> Dict[str, str]:
    """{service: hash} of the fully resolved compose config (`docker compose config --hash`). Compose
    stamps the same hash on each container it creates (com.docker.compose.config-hash), so any change
    to mounts, environment, ports, ... is visible as a mismatch. {} when unsupported or failing."""
    cmd = (f"{_compose_env_prefix(e)}docker compose -p {shlex.quote(e.project)} "
           f"-f {rq(_compose_path(e))} config --hash '*'")
    if not e.host:
        cmd = f"cd {rq(str(Path(e.path).resolve().parent))} && {cmd}"
    r = dex.run(cmd, input_text=e.compose_text() if not e.host and e.compose_body else None)
    out = r.stdout if r.returncode == 0 and isinstance(r.stdout, str) else ""
    return dict(line.split(None, 1) for line in out.splitlines() if len(line.split()) == 2)


def _container_config_hash(dex: Exec, container: str) -> Optional[str]:
    out = dex.out("docker inspect -f '{{index .Config.Labels \"com.docker.compose.config-hash\"}}' "
                  + shlex.quote(container))
    val = (out or "").strip()
    return val if val and val != "<no value>" else None


def _container_project(dex: Exec, container: str) -> Optional[str]:
    """The compose project a container belongs to (its com.docker.compose.project label),
    or None when the container carries no such label (not compose-managed)."""
    out = dex.out("docker inspect -f '{{index .Config.Labels \"com.docker.compose.project\"}}' "
                  + shlex.quote(container))
    val = (out or "").strip()
    return val if val and val != "<no value>" else None


def _container_config_matches(dex: Exec, container: str, image: Optional[str],
                              command) -> Tuple[bool, str]:
    """Compare a live container's image/command against the wanted values (shallow, matching
    the historical check). image/command of None mean 'not pinned', so skip that leg."""
    out = dex.out(f"docker inspect -f '{{{{json .Config}}}}' {shlex.quote(container)}")
    try:
        cfg = json.loads(out)
    except ValueError:
        return False, "cannot inspect container config"
    if image and image != cfg.get("Image"):
        return False, f"image {cfg.get('Image')!r} != {image!r}"
    if command is not None:
        want = shlex.split(command) if isinstance(command, str) else [str(x) for x in command]
        # `docker compose config` keeps compose's `$$` escaping, but the container was
        # created with the interpolated command (`$$` -> `$`); undo it before comparing,
        # else any command containing `$$` (e.g. `$$(seq 1 60)`) looks perpetually drifted.
        want = [tok.replace("$$", "$") for tok in want]
        have = [str(x) for x in (cfg.get("Cmd") or [])]
        if want != have:
            return False, "command differs"
    return True, ""


def _env_up(dex: Exec, e: EnvDef, rebuild: bool = False) -> None:
    if e.host:
        _sync_asset_files(dex, e)
    tag = _env_image_tag(e)
    if e.image_docker_file:
        _build_image(dex, e, e.image_docker_file, tag)
    if e.has_compose:
        up = f"{_compose_env_prefix(e)}docker compose -p {shlex.quote(e.project)}"
        flags = "up -d --build --force-recreate --remove-orphans" if rebuild \
            else "up -d --remove-orphans"
        if e.host or e.compose_file:
            r = dex.run(f"{up} -f {rq(_compose_path(e))} {flags}",
                         capture=False, timeout=3600)
        else:
            r = dex.run(f"cd {rq(str(Path(e.path).resolve().parent))} && {up} -f - {flags}",
                         capture=False, timeout=3600, input_text=e.compose_text())
        if r.returncode != 0:
            raise RuntimeError(f"docker compose up failed ({r.returncode})")
        return
    if e.docker_file:
        _build_image(dex, e, e.docker_file, tag)
    else:
        r = dex.run(f"docker build -t {shlex.quote(tag)} -", capture=False, timeout=3600,
                    input_text=e.docker_text())
        if r.returncode != 0:
            raise RuntimeError(f"docker build failed ({r.returncode})")
    r = dex.run(f"docker run -d --name {shlex.quote(str(e.container))} {shlex.quote(tag)}",
                capture=False, timeout=3600)
    if r.returncode != 0:
        raise RuntimeError(f"docker run failed ({r.returncode})")


def _env_platform_suffix(e: EnvDef) -> str:
    """The probed target's actual RSRCTL_PLATFORM, echoed on the env line — the header
    only annotates it as runtime-scoped. Empty when the target can't be probed yet
    (unreachable host / container not brought up)."""
    plat = _detect_platform_cached(e.host, e.container, e.container_user)
    return f" :: RSRCTL_PLATFORM={plat}" if plat else ""


def _env_item(e: EnvDef, started: List[Tuple[EnvDef, List[str]]]) -> Item:
    # A fresh SSH-docker env has no container to inspect until its compose inputs
    # have been staged. Host platform is enough for this pre-stage diagnostic.
    platform_target = (Target(host=e.host) if e.host and e.has_compose else
                       Target(host=e.host, container=e.container, container_user=e.container_user))
    label = (f"{e.name} ({e.env_type}: "
              f"{Target(host=e.host, container=e.container).describe()}"
              f"{_env_platform_suffix(e) if platform_target.container else _env_platform_suffix(EnvDef(name=e.name, path=e.path, host=e.host))})")
    if e.container is None:
        ok = Exec(Target(host=e.host)).ok("true")
        return Item("env", label, OK if ok else BROKEN,
                    "reachable" if ok else "unreachable over ssh")
    dex = _docker_exec(e)
    if e.host and not dex.ok("true"):
        return Item("env", label, BROKEN, f"host unreachable over ssh: {e.host}")
    if e.has_compose:
        return _compose_env_item(e, dex, label, started)

    # single-container path: docker-file / docker-body, or probe-only (no definition)
    state = _container_state(dex, e.container)
    if not e.has_definition:
        if state is True:
            return Item("env", label, OK, "running (probe only)")
        return Item("env", label, BROKEN,
                    ("container stopped" if state is False else "container missing")
                    + " — no compose/docker definition, probed only")
    if state is None:
        def do_up():
            started.append((e, [str(e.container)]))
            _env_up(dex, e)
        return Item("env", label, FIX, "container missing", do_up, "up")
    want_tag = _env_image_tag(e)
    matches, why = _container_config_matches(dex, str(e.container), want_tag, None)
    if matches:
        stale = _stale_asset_files(dex, e)
        if stale:
            matches = False
            why = ("docker asset(s) updated locally: "
                   + ", ".join(os.path.basename(f) for f in stale))
    if not matches:
        was_running = state

        def do_recreate():
            started.append((e, [] if was_running else [str(e.container)]))
            dex.run(f"docker rm -f {shlex.quote(str(e.container))}", check=True)
            _env_up(dex, e)
        return Item("env", label, MISMATCH, why, do_recreate, "recreate")
    if state is False:
        def do_start():
            started.append((e, [str(e.container)]))
            dex.run(f"docker start {shlex.quote(str(e.container))}", check=True)
        return Item("env", label, FIX, "container stopped", do_start, "start")
    return Item("env", label, OK)


def _compose_env_item(e: EnvDef, dex: Exec, label: str,
                       started: List[Tuple[EnvDef, List[str]]],
                       rebuild: bool = False) -> Item:
    """Assess EVERY container the compose config defines — resurrectool owns the whole
    fleet, not just the one named by `container:`. Missing/stopped -> up (compose up -d
    starts them all idempotently); a container whose config drifted or that is squatted
    by another compose project -> recreate the whole set from a clean slate."""
    if e.host:
        stale = _stale_asset_files(dex, e)
        if stale:
            def stage_first():
                _sync_asset_files(dex, e)
                ready = _compose_env_item(e, dex, label, started, rebuild=True)
                if ready.state == BROKEN:
                    raise RuntimeError(ready.detail)
                if ready.state == MISMATCH:
                    if not SYS_VARS.get("RSRCTL_FORCE_YEAH") == "1":
                        raise RuntimeError(ready.detail + " (needs --force-yeah)")
                    if ready.apply:
                        ready.apply()
                elif ready.apply:
                    ready.apply()
            return Item("env", label, FIX, "stage Compose inputs on SSH host before Docker probe: "
                        + ", ".join(os.path.basename(f) for f in stale), stage_first, "stage")
    services, err = _compose_services(e, dex)
    if services is None:
        return Item("env", label, BROKEN, err)
    all_names = [cname for _, cname, _ in services]
    hashes = _compose_config_hashes(e, dex)
    was_running: Dict[str, bool] = {}
    missing: List[str] = []
    stopped: List[str] = []
    problems: List[str] = []          # drift / foreign ownership -> forces recreate
    for sname, cname, svc in services:
        st = _container_state(dex, cname)
        was_running[cname] = st is True
        if st is None:
            missing.append(cname)
            continue
        proj = _container_project(dex, cname)
        if proj != e.project:
            problems.append(f"{cname} owned by "
                            + (f"project {proj!r}" if proj else "no compose project"))
            continue
        ok, why = _container_config_matches(dex, cname, svc.get("image"), svc.get("command"))
        if ok and hashes.get(sname):
            have = _container_config_hash(dex, cname)
            if have and have != hashes[sname]:
                ok, why = False, "compose config changed (mounts, environment, ...)"
        if not ok:
            problems.append(f"{cname}: {why}")
        elif st is False:
            stopped.append(cname)
    stale = _stale_asset_files(dex, e)
    if stale:
        problems.append("staged asset(s) updated locally: "
                        + ", ".join(os.path.basename(f) for f in stale))

    if problems:
        def do_recreate():
            started.append((e, [c for c in all_names if not was_running.get(c, False)]))
            for cname in all_names:          # clean slate: remove ALL expected containers
                dex.run(f"docker rm -f {shlex.quote(cname)}")
            _env_up(dex, e, rebuild=rebuild)
        return Item("env", label, MISMATCH, "; ".join(problems), do_recreate, "recreate")
    if missing or stopped:
        down = [f"{c} (missing)" for c in missing] + [f"{c} (stopped)" for c in stopped]
        to_track = missing + stopped

        def do_up():
            started.append((e, to_track))
            _env_up(dex, e, rebuild=rebuild)
        return Item("env", label, FIX, "service(s) down: " + ", ".join(down), do_up, "up")
    if rebuild:
        def do_up():
            _env_up(dex, e, rebuild=True)
        return Item("env", label, FIX, "rebuild from newly staged Compose inputs",
                    do_up, "rebuild")
    return Item("env", label, OK)


AGENT_SKILL_DIRS = {
    "claude": "~/.claude/skills",
    "codex": "~/.codex/skills",
    "opencode": "~/.config/opencode/skills",
}
SKILL_NAME = "env-map"
SKILL_TEMPLATE = TOOL_DIR / "ai-skill.template"


def _ai_hint(node: dict) -> str:
    h = node.get("ai-hint")
    if h is None:
        return ""
    if isinstance(h, list):
        return ", ".join(str(x) for x in h)
    return str(h).strip()


def _skill_location(node: dict, name: str, env_type: str, env_names: Set[str],
                    layers: List[Dict[str, str]], defines: Dict[str, str], path: str) -> str:
    spec = resolve_spec(name, node, env_type, env_type, env_names, path)
    if spec is None:
        return "-"
    typ = spec["type"]
    overlay = spec.pop("vars", {})
    ctx = resolve_context(layers + [overlay], defines, strict=False)
    spec = cast(dict, _substitute(spec, ctx, strict=False))
    if typ in ("path", "repo"):
        return str(spec["target-path"])
    if typ == "package":
        return f"{spec['package-manager']}:{spec['package-name']}"
    return "(cmd)"


def render_skill(files: List[str], defines: Optional[Dict[str, str]] = None) -> str:
    if not SKILL_TEMPLATE.is_file():
        sys.exit(f"ai skill template missing: {SKILL_TEMPLATE}")
    defines = defines or {}
    register_secrets(files, defines)
    entries: List[Tuple[str, str, dict, Dict[str, str], Set[str], Dict[str, Dict[str, str]]]] = []
    for f in files:
        root = file_root_vars(f)
        _, type_vars = load_environments([f], defines)
        env_names = set(_env_names_of(f))
        for name, node in load_assets(f).items():
            if _ai_hint(node):
                entries.append((f, name, node, root, env_names, type_vars))
    lines = [
        SKILL_TEMPLATE.read_text().rstrip("\n"),
        "",
        "| asset | type | ai-hint | " + " | ".join(ENV_NAMES) + " |",
        "|---|---|---|" + "---|" * len(ENV_NAMES),
    ]
    for f, name, node, root, env_names, type_vars in entries:
        set_assets_vars(f)                     # per-entry file: RSRCTL_ASSETS(_NAME)
        typ = node.get("type", "?")
        locs = [_skill_location(node, name, et, env_names,
                                [root, type_vars.get(et, {})], defines, f)
                for et in ENV_NAMES]
        lines.append(f"| {name} | {typ} | {_ai_hint(node)} | " + " | ".join(locs) + " |")
    lines.append("")
    return "\n".join(lines) + "\n"


def _env_names_of(path: str) -> List[str]:
    doc = _load_yaml(path)
    section = doc.get("environments")
    if not isinstance(section, dict):
        return []
    return [str(k) for k in section if str(k) not in ENV_NAMES]


# ---- the inventory skill: one short SKILL.md over every --assets file (how to run the
# tool, where each config is, its envs, steps, vars, canonical commands), built from the
# YAML and its comments so it never drifts; an optional top-level `ai-skill:` block per
# file adds title/about/keywords/commands/notes.

SKILL_SECTION = "ai-skill"
SKILL_FIELDS = ("title", "about", "keywords", "commands", "notes")
INVENTORY_NAME = "resurrectool"
_DIVIDER = re.compile(r"^\s*#\s*(-{3,}|={2,})")


def _tilde(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def _comment_text(line: str) -> str:
    return re.sub(r"^\s*#\s?", "", line).rstrip()


def _inline_comment(line: str) -> str:
    """The trailing `# comment` of a YAML line (a leading quoted scalar is skipped)."""
    m = re.match(r"^\s*(?:- )?[^\s#][^:]*:\s*", line)
    i = m.end() if m else 0
    if i < len(line) and line[i] in "'\"":
        q, i = line[i], i + 1
        while i < len(line):
            if line[i] == q:
                if q == "'" and line[i + 1:i + 2] == "'":
                    i += 2
                    continue
                break
            i += 2 if q == '"' and line[i] == "\\" else 1
        i += 1
    m = re.search(r"(?:^|\s)#\s?(.*)$", line[i:])
    return m.group(1).strip() if m else ""


def _key_doc(lines: List[str], line: Optional[int]) -> str:
    """Comment lines right above a key (same indent, no blank line between, no section
    dividers) followed by the key line's inline comment."""
    if not line:
        return ""
    key = lines[line - 1]
    indent = len(key) - len(key.lstrip())
    above: List[str] = []
    i = line - 2
    while i >= 0:
        ln = lines[i]
        if not ln.lstrip().startswith("#") or len(ln) - len(ln.lstrip()) != indent \
                or _DIVIDER.match(ln):
            break
        above.insert(0, _comment_text(ln))
        i -= 1
    parts = [t for t in (" ".join(above).strip(), _inline_comment(key)) if t]
    return "; ".join(parts)


def _header_comment(lines: List[str]) -> Tuple[str, List[str]]:
    """(first paragraph, sample lines after `== Samples ==`) of the file's leading comment."""
    block: List[str] = []
    for ln in lines:
        if ln.startswith("#"):
            block.append(_comment_text(ln))
        elif ln.strip():
            break
        else:
            block.append("")
    descr: List[str] = []
    for t in block:
        if not t.strip():
            break
        descr.append(t.strip())
    samples: List[str] = []
    in_samples = False
    for t in block:
        if re.match(r"^\s*==\s*Samples\s*==", t):
            in_samples = True
        elif in_samples:
            samples.append(t)
    while samples and not samples[-1].strip():
        samples.pop()
    return " ".join(descr), samples


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _skill_block(path: str, doc: dict) -> dict:
    blk = doc.get(SKILL_SECTION)
    if blk is None:
        return {}
    line = key_line(doc, SKILL_SECTION)
    if not isinstance(blk, dict):
        invalid_config(path, line, f"'{SKILL_SECTION}' must be a mapping")
    for k in blk:
        if k not in SKILL_FIELDS:
            invalid_config(path, key_line(blk, k) or line,
                           f"{SKILL_SECTION}: unknown field {k!r} (allowed: {', '.join(SKILL_FIELDS)})")
    for k in ("title", "about", "notes"):
        if blk.get(k) is not None and not isinstance(blk[k], str):
            invalid_config(path, key_line(blk, k) or line, f"{SKILL_SECTION}.{k} must be a string")
    kw = blk.get("keywords")
    if kw is not None and (not isinstance(kw, list) or any(not isinstance(x, str) for x in kw)):
        invalid_config(path, key_line(blk, "keywords") or line,
                       f"{SKILL_SECTION}.keywords must be a list of strings")
    cmds = blk.get("commands")
    if cmds is not None and (not isinstance(cmds, dict)
                             or any(not isinstance(v, str) for v in cmds.values())):
        invalid_config(path, key_line(blk, "commands") or line,
                       f"{SKILL_SECTION}.commands must map a label to a raise-args string")
    return blk


def _inventory_section(path: str, defines: Dict[str, str]) -> Tuple[str, List[str], List[str]]:
    """(title, keywords, markdown lines) describing one assets file."""
    doc = _load_yaml(path)
    blk = _skill_block(path, doc)
    abspath = str(Path(expand(path)).resolve())
    lines = Path(abspath).read_text().splitlines()
    header, _ = _header_comment(lines)
    set_assets_vars(path)
    envs, _ = load_environments([path], defines)
    env_names = set(_env_names_of(path))
    raw_assets = doc.get("assets") or {}
    assets = load_assets(path)
    title = blk.get("title") or Path(abspath).parent.name
    out = [f"### {title}", "", f"`{_tilde(abspath)}` — {(blk.get('about') or header or '').strip()}", ""]

    raw_envs = doc.get("environments") or {}

    def etype(name: str) -> str:            # from the raw section: ${RSRCTL_HOST} is unset here
        raw = raw_envs.get(name) or {}
        return Target(host="h" if raw.get("host") else None,
                      container="c" if raw.get("container") else None).env_name
    avail: Dict[str, List[str]] = {}
    tagged: Dict[str, List[str]] = {}
    untagged: List[str] = []
    for name, node in assets.items():
        name = str(name)
        tags = asset_tags(name, node, path)
        for t in tags:
            tagged.setdefault(t, []).append(name)
        if not tags:
            untagged.append(name)
        on = []
        for e in envs.values():
            try:
                spec = resolve_spec(name, node, e.name, etype(e.name), env_names, path,
                                    validate_required=False)
            except SystemExit:
                spec = None
            if spec is not None:
                on.append(e.name)
        avail[name] = on
    used = [e for e in envs if any(e in on for on in avail.values())]
    if envs:
        parts = []
        for e in envs.values():
            raw = raw_envs.get(e.name) or {}
            bits = [etype(e.name)]
            if raw.get("host"):
                bits.append("host " + ("`--host`" if raw["host"] == "${RSRCTL_HOST}" else f"`{raw['host']}`"))
            if raw.get("container"):
                bits.append(f"container `{raw['container']}`")
            if raw.get("vars"):
                bits.append(", ".join(f"{k}={v}" for k, v in raw["vars"].items()))
            if e.name not in used:
                bits.append("no steps")
            parts.append(f"`{e.name}` ({'; '.join(bits)})")
        out.append("- envs: " + ", ".join(parts))
    if raw_assets.get("default-envs"):
        out.append("- default env: " + " ".join(f"`{x}`" for x in raw_assets["default-envs"]))
    by_envs: Dict[Tuple[str, ...], List[str]] = {}
    for n, on in avail.items():
        by_envs.setdefault(tuple(on), []).append(n)
    limited = [f"{' '.join(k) or 'no env'}: {' '.join(v)}" for k, v in by_envs.items()] \
        if len(by_envs) > 1 else []
    groups = [f"`tag:{t}` = {' '.join(m)}" for t, m in tagged.items()]
    if untagged:
        groups.append(" ".join(f"`{n}`" for n in untagged))
    out.append("- steps, file order: " + "; ".join(groups))
    if raw_assets.get("default-steps"):
        out.append("- default steps: " + " ".join(f"`{x}`" for x in raw_assets["default-steps"]))
    if limited:
        out += ["- steps per env:"] + [f"  - {x}" for x in limited]

    raw_vars = doc.get("vars") or {}
    shown = []
    for k, v in raw_vars.items():
        if str(k).startswith(SYS_PREFIX):
            continue
        if _secret_decl(v, str(k)):
            dv = f"secret from local ${_secret_decl(v, str(k))}"
        elif v is None or v == "":
            dv = "unset"
        else:
            dv = f"`{v}`"
        meaning = _key_doc(lines, key_line(raw_vars, k))
        shown.append(f"  - `{k}` ({dv})" + (f" — {meaning}" if meaning else ""))
    if shown:
        out += ["- vars (`-D NAME=VALUE`):"] + shown

    cmds = blk.get("commands") or {}
    if cmds:
        out += ["", "```sh"]
        prefix = f"{_tilde(str(LAUNCHER))} raise --assets {_tilde(abspath)}"
        for label, args in cmds.items():
            out += [f"# {label}", f"{prefix} {' '.join(str(args).split())}"]
        out.append("```")
    notes = (blk.get("notes") or "").strip()
    if notes:
        out += [""] + notes.splitlines()
    out.append("")
    return str(title), list(blk.get("keywords") or []), out


def render_inventory(files: List[str], defines: Optional[Dict[str, str]] = None) -> str:
    defines = defines or {}
    register_secrets(files, defines)
    sections = [_inventory_section(f, defines) for f in files]
    keywords = sorted({k for _, kws, _ in sections for k in kws})
    titles = ", ".join(t for t, _, _ in sections)
    launcher = _tilde(str(LAUNCHER))
    out = ["---", f"name: {INVENTORY_NAME}", "description: >-",
           "  Inventory of resurrectool-managed setups: how to run the tool, where the working",
           f"  configs are ({titles}), their environments/hosts, steps and vars.",
           "  Use before building, testing or preparing an environment with resurrectool,",
           "  or when locating one of these configs, hosts or containers."]
    if keywords:
        out.append("  Keywords: " + ", ".join(keywords) + ".")
    out += ["---",
            "# resurrectool inventory (generated — do not edit; "
            f"regenerate: `{launcher} ai doctor " + " ".join(f"--assets {_tilde(str(Path(expand(f)).resolve()))}" for f in files) + "`)",
            "",
            f"Tool: `{launcher}` (repo `{_tilde(str(TOOL_DIR))}`, docs `README.md` there). "
            "It converges assets (packages, paths, repos, steps) on a target env.",
            "",
            "- `resurrectool raise --assets FILE [--env NAME[,NAME]] [--host USER@HOST] "
            "[--workdir DIR] [--steps ID|tag:T ...] [-D NAME=VALUE] -y`: check each step and run "
            "the fix where needed; `--steps` order is the run order, omitted = default steps.",
            "- `--check`: assess only (exit 1 if anything is not ok); `--plan`: offline preview, "
            "no probes. Docker envs stop their container on exit unless `--keep-docker-on-exit`.",
            "- Secrets (`secret()` vars) come only from the local process env; never pass them "
            "with -D or put them in commands.",
            "",
            "## Configs", ""]
    for _, _, sec in sections:
        out += sec
    hinted = render_skill(files, defines).split("\n---\n", 1)[1] \
        if any(_ai_hint(n) for f in files for n in load_assets(f).values()) else ""
    if hinted:
        rows = [ln for ln in hinted.splitlines() if ln.startswith("|")]
        out += ["## Asset locations", ""] + rows + [""]
    return "\n".join(out).rstrip("\n") + "\n"


def render_skills(files: List[str], defines: Optional[Dict[str, str]] = None) -> List[Tuple[str, str]]:
    return [(INVENTORY_NAME, render_inventory(files, defines))]


def plan_skill(skills: List[Tuple[str, str]]) -> List[Item]:
    items = []
    for agent, d in AGENT_SKILL_DIRS.items():
        root = Path(expand(d))
        if not root.parent.exists():
            continue
        for name, content in skills:
            target = root / name / "SKILL.md"

            def do_write(target=target, content=content):
                if target.parent.is_symlink():
                    target.parent.unlink()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)

            if target.exists() and not target.parent.is_symlink() and target.read_text() == content:
                items.append(Item("skill", f"{agent}:{name}", OK))
            else:
                why = "replace symlink" if target.parent.is_symlink() else "render"
                items.append(Item("skill", f"{agent}:{name}", FIX, why, do_write, "write"))
        legacy = root / SKILL_NAME / "SKILL.md"     # the pre-inventory generated env-map
        if all(n != SKILL_NAME for n, _ in skills) and legacy.is_file() \
                and "generated by resurrectool" in legacy.read_text():
            def do_rm(d=legacy.parent):
                shutil.rmtree(d) if not d.is_symlink() else d.unlink()
            items.append(Item("skill", f"{agent}:{SKILL_NAME}", FIX,
                              "stale (superseded by the inventory)", do_rm, "remove"))
    return items


def cmd_ai_plan(args) -> int:
    set_system_vars(None, None, None)
    skills = render_skills(args.assets, parse_defines(args.define))
    if not skills:
        print("nothing to render: no asset has an ai-hint and no file has an ai-skill: block")
        return 1
    for i, (name, content) in enumerate(skills):
        if len(skills) > 1:
            print(("\n" if i else "") + f"===== {name}/SKILL.md =====")
        print(content, end="")
    return 0


def cmd_ai_doctor(args) -> int:
    set_system_vars(None, None, None)
    ctx = Ctx(assume_yes=args.yes)
    skills = render_skills(args.assets, parse_defines(args.define))
    if not skills:
        print("nothing to render: no asset has an ai-hint and no file has an ai-skill: block")
        return 1
    items = plan_skill(skills)
    if not items:
        print("no ai tools detected (looked for ~/.claude, ~/.codex, ~/.config/opencode)")
        return 1
    report("ai skills", items, ctx)
    actionable = [it for it in items if it.apply and it.state == FIX]
    errors = apply_items(actionable, ctx) if actionable else 0
    return 1 if errors else 0


@functools.cache
def _yaml():
    try:
        import yaml
    except ImportError:
        sys.exit(f"PyYAML missing: run {sys.argv[0]} init  (or the launcher: {LAUNCHER})")

    class LineLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            event = self.peek_event()
            if getattr(event, "tag", None) == "!":
                raise _ConfigLineError(
                    event.start_mark.line + 1,
                    "a bare '!' starts a YAML tag and would be silently dropped — "
                    "quote the value (e.g. skip-if: '! test -e ...')")
            return super().compose_node(parent, index)

    def construct_mapping(loader, node, deep=False):
        mapping = LineDict()
        for k_node, v_node in node.value:
            key = loader.construct_object(k_node, deep=True)
            line = k_node.start_mark.line + 1
            if key in mapping:
                raise _ConfigLineError(line, f"duplicate key {key!r}")
            mapping[key] = loader.construct_object(v_node, deep=True)
            mapping.key_lines[key] = line
        return mapping

    LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)
    return yaml, LineLoader


def _load_yaml(path: str) -> dict:
    yaml, loader = _yaml()
    try:
        with open(expand(path)) as f:
            return yaml.load(f, loader) or {}
    except _ConfigLineError as e:
        invalid_config(path, e.line, e.msg)


_SYMBOL = {
    OK: GREEN("ok  "),
    FIX: YELLOW("fix "),
    MISMATCH: YELLOW("diff"),
    BROKEN: RED("err "),
    SHADOWED: DIM("shdw"),
    NA: DIM("n/a "),
}

QUIET_CATS = ("path", "package", "repo", "skill")


def section(title: str) -> None:
    print(BOLD(f"\n<<< {title} <<<"))


def _cat_width(items: List[Item]) -> int:
    return max((len(it.cat) for it in items), default=3)


def report(title: str, items: List[Item], ctx: Ctx):
    section(title)
    width = _cat_width(items)
    for it in items:
        detail = "" if it.state == NA else it.detail   # n/a is self-explanatory from the cell
        print(f"  [{_SYMBOL[it.state]}] ({it.cat:<{width}}) {it.name}"
              + (f"  {DIM('-- ' + detail)}" if detail else ""))
        if it.state == MISMATCH and not ctx.force:
            print(RED("      needs --force-yeah"))


class _Capture:

    def __enter__(self):
        sys.stdout.flush()
        sys.stderr.flush()
        self._tmp = tempfile.TemporaryFile(mode="w+", errors="replace")
        self._saved = (os.dup(1), os.dup(2))
        os.dup2(self._tmp.fileno(), 1)
        os.dup2(self._tmp.fileno(), 2)
        return self

    def __exit__(self, *_exc):
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(self._saved[0], 1)
        os.dup2(self._saved[1], 2)
        os.close(self._saved[0])
        os.close(self._saved[1])
        return False

    def text(self) -> str:
        self._tmp.seek(0)
        return self._tmp.read()


def _section_title(it: Item) -> str:
    name = it.asset or it.name
    if it.cat == "env":
        return f"environment: {name}"
    if it.cat == "skill":
        return f"skill: {it.name}"
    return f"asset: {name} ({it.cat})"


def _prompt(ctx: Ctx, text: str) -> Tuple[bool, bool]:
    if ctx.assume_yes:
        sys.stdout.write(f"{text} {DIM('[y]')}")
        sys.stdout.flush()
        return True, True
    while True:
        try:
            a = input(f"{text} [y/n/q] ").strip().lower()
        except EOFError:                  # non-interactive stdin and no -y: can't proceed
            sys.exit("no input available (non-interactive run) — pass -y to apply")
        if a in ("y", "yes"):
            return True, False
        if a in ("n", "no"):
            return False, False
        if a in ("q", "quit"):
            sys.exit("aborted")


def apply_items(items: List[Item], ctx: Ctx) -> int:
    errors = 0
    for it in items:
        if not it.apply:
            continue
        section(_section_title(it))
        for ln in it.var_lines:
            print(ln)
        proceed, inline = _prompt(ctx, f"{it.action}: {it.name}?")
        if not proceed:
            continue
        quiet = it.cat in QUIET_CATS
        if inline and not quiet:
            sys.stdout.write("\n")
            sys.stdout.flush()
            inline = False
        err: Optional[BaseException] = None
        captured = ""
        t0 = time.monotonic()
        if quiet:
            with _Capture() as cap:
                try:
                    it.apply()
                except Exception as e:
                    err = e
            captured = cap.text()
        else:
            try:
                it.apply()
            except Exception as e:
                err = e
        if err is None:
            done = _done(time.monotonic() - t0)
            if inline:
                sys.stdout.write(f" -- {GREEN(done)}\n")
                sys.stdout.flush()
            else:
                print(GREEN(f"-- {done}"))
        else:
            if inline:
                sys.stdout.write(f" -- {RED(f'FAILED: {err}')}\n")
                sys.stdout.flush()
            else:
                print(RED(f"-- FAILED: {err}"))
            if captured.strip():
                print(captured.rstrip())
            errors += 1
    return errors


def _not_ok(items: List[Item]) -> int:
    return sum(1 for it in items if it.state in (FIX, MISMATCH, BROKEN))


def _matrix_lines(cols: List[Tuple[str, Optional[List[Item]]]], force: bool) -> List[str]:
    lines = ["  " + "".join(f"[{label}]" for label, _ in cols)]
    base = next((its for _, its in cols if its is not None), [])
    width = _cat_width(base)
    for idx, base_it in enumerate(base):
        cells: List[str] = []
        notes: List[str] = []
        for label, its in cols:
            if its is None:
                cells.append("?   ")
                continue
            if idx >= len(its):          # ragged column (env lacks this row) -> blank
                cells.append("    ")
                continue
            it = its[idx]
            cells.append(_SYMBOL[it.state])
            if it.state in (FIX, MISMATCH, BROKEN, SHADOWED) and it.detail:
                notes.append(DIM(f"      {label}: {it.detail}"))
            if it.state == MISMATCH and not force:
                notes.append(RED(f"      {label}: needs --force-yeah"))
        lines.append("  " + "".join(f"[{c}]" for c in cells)
                     + f" ({base_it.cat:<{width}}) {base_it.asset or base_it.name}")
        lines.extend(notes)
    return lines


# ===========================================================================
# Parallel execution engine: a declarative sequential engine of complex tasks.
#
# resurrectool builds, per env, an ordered list of Task objects. Each Task is a
# self-contained, serialisable unit whose `run()` executes INSIDE a subprocess
# (`run-task`) using the exact same classify/apply builders as before; the mutated
# object is written back and swapped into the global map. The single-threaded main
# "grooming" scheduler runs one in-flight subprocess per env (true parallelism
# ACROSS envs, strictly sequential WITHIN an env) and carries no state between
# iterations beyond the map. Two sync points only: CHECKS (all envs assessed ->
# consolidated matrix) and END (all envs done -> summary). See the long design
# discussion; the barrier is enforced by main via head inspection, not generic
# machinery.
# ===========================================================================

_TASK_TYPES: Dict[str, type] = {}


def _task_type(cls):
    _TASK_TYPES[cls.__name__] = cls
    return cls


def _build_asset_item(kind: str, fs: "FS", ctx: Ctx, base: Path, name: str,
                      spec: dict, aex: Exec, ex: Exec, seen: dict) -> Item:
    """Reuse the existing per-type item builders verbatim (classify + apply closure)."""
    if kind == "path":
        return _path_item(fs, ctx, base, name, spec, seen)
    if kind in ("step", "cmd"):
        return _step_item(aex, base, name, spec)
    if kind == "package":
        return _package_item(ex, name, spec)
    if kind == "repo":
        return _repo_item(fs, name, spec)
    raise RuntimeError(f"unknown asset kind {kind!r}")


@dataclass
class Task:
    # placement / identity
    name: str = ""
    env_label: str = ""
    file: str = ""                       # source --assets file ("" for env tasks)
    kind: str = ""                       # path / cmd / package / repo / env
    # context (handed over to the worker)
    host: Optional[str] = None
    container: Optional[str] = None
    container_user: Optional[str] = None
    workdir: str = "."
    remote_workdir: Optional[str] = None
    sysvars: Dict[str, str] = field(default_factory=dict)
    force: bool = False
    check_only: bool = False
    # runtime state (mutated by run(), swapped back by main)
    stage: str = "check"                 # check -> act -> (terminal)
    state: str = ""                      # classification: OK/FIX/MISMATCH/BROKEN/SHADOWED/NA
    detail: str = ""
    action: str = ""
    label: str = ""                      # display label (path/repo carry a rich one)
    result: str = ""                     # "", DONE, FAILED
    error: str = ""
    barrier: Optional[str] = None        # None | CHECKS | END  (set by schedule())
    claims: List[str] = field(default_factory=list)
    started: List[str] = field(default_factory=list)
    seen: Dict[str, str] = field(default_factory=dict)
    var_lines: List[str] = field(default_factory=list)

    # ---- serialization (the handover; runtime-only handles are stripped) ----
    def to_json(self) -> str:
        fields = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        return json.dumps({"class": type(self).__name__, "v": 1, "fields": fields})

    @staticmethod
    def from_json(s: str) -> "Task":
        d = json.loads(s)
        cls = _TASK_TYPES.get(str(d.get("class")))
        if cls is None or d.get("v") != 1:
            raise RuntimeError(f"cannot load task: class={d.get('class')!r} v={d.get('v')!r}")
        obj = object.__new__(cls)       # bypass __init__; fields come from the envelope
        obj.__dict__.update(d.get("fields", {}))
        return obj

    # ---- barrier contract ----
    def getBarrierType(self) -> Optional[str]:
        return self.barrier

    def terminal(self) -> bool:
        return self.stage == "done"

    # ---- process management (object-owned; spawned NON-blocking by main) ----
    def launch(self, tmpdir: str) -> None:
        n = _next_worker_id()
        infile = os.path.join(tmpdir, f"in-{n}.json")
        self._resultfile = os.path.join(tmpdir, f"res-{n}.json")   # type: ignore[attr-defined]
        self._outfile = os.path.join(tmpdir, f"out-{n}.log")       # type: ignore[attr-defined]
        Path(infile).write_text(self.to_json())
        self._out_fh = open(self._outfile, "w")                    # type: ignore[attr-defined]
        self._in_fh = open(infile)                                 # type: ignore[attr-defined]
        self._read_fh = open(self._outfile, "rb")                  # type: ignore[attr-defined]
        self._reapdir = os.path.join(tmpdir, f"reap-{n}")          # type: ignore[attr-defined]
        os.makedirs(self._reapdir, exist_ok=True)                  # type: ignore[attr-defined]
        argv = [sys.executable, str(Path(__file__).resolve()), "run-task",
                "--result", self._resultfile]
        self._popen = subprocess.Popen(                            # type: ignore[attr-defined]
            argv, stdin=self._in_fh, stdout=self._out_fh, stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, REAP_DIR_ENV: self._reapdir})       # type: ignore[attr-defined]

    def poll(self) -> Optional[int]:
        return self._popen.poll()                                  # type: ignore[attr-defined]

    def tail(self) -> bytes:
        """Return output bytes written since the last tail() — exactly once, no gaps.
        A single writer (the child fd) + this private read handle advancing by its own
        position guarantees every byte is delivered once (used for single-env live streaming)."""
        fh = getattr(self, "_read_fh", None)
        if fh is None:
            return b""
        return fh.read()

    def read_output(self) -> str:
        try:
            self._out_fh.close()                                   # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            # read RAW bytes and decode ourselves: Path.read_text() opens in universal-
            # newlines mode, which rewrites every bare `\r` to `\n`. That would destroy the
            # carriage-return progress frames (git, compose) *before* _clean_output can
            # collapse them, exploding one progress line into hundreds. Keep the `\r`s.
            return Path(self._outfile).read_bytes().decode("utf-8", "replace")  # type: ignore[attr-defined]
        except OSError:
            return ""

    def close_streams(self) -> None:
        for a in ("_out_fh", "_in_fh", "_read_fh"):
            fh = getattr(self, a, None)
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass

    def read_result(self) -> Optional["Task"]:
        try:
            self._in_fh.close()                                    # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            return Task.from_json(Path(self._resultfile).read_text())  # type: ignore[attr-defined]
        except (OSError, ValueError, RuntimeError):
            return None

    def killpg(self, sig: int) -> None:
        p = getattr(self, "_popen", None)
        if p is None or p.poll() is not None:
            return
        try:
            # Give the worker a chance to run its finally handlers and reap its
            # remote/container children before resorting to a hard group kill.
            if sig == signal.SIGTERM:
                p.send_signal(sig)
            else:
                os.killpg(os.getpgid(p.pid), sig)
        except (ProcessLookupError, PermissionError):
            pass

    # ---- overridden by subclasses ----
    def run(self) -> None: ...                                     # worker side
    def schedule(self, queue: List["Task"]) -> None: ...           # main side (placement)


@_task_type
@dataclass
class AssetTask(Task):
    spec: Dict = field(default_factory=dict)
    base: str = ""

    def run(self) -> None:
        if self.sysvars:
            SYS_VARS.clear()
            SYS_VARS.update(self.sysvars)
        ctx = Ctx(force=self.force, workdir=self.workdir,
                  remote_workdir=self.remote_workdir)
        tgt = Target(self.host, self.container, self.container_user)
        ex = Exec(tgt, self.spec.get("secrets") or ())
        # `where: local` runs the asset (and its skip-if) on the local host instead; the
        # local process env (secrets included) is inherited there
        where_local = self.spec.get("where") == "local"
        aex = Exec(Target()) if where_local else ex
        fs = FS(aex)
        base = Path(self.base) if self.base else Path.cwd()
        if self.host or self.container:
            set_runtime_vars(env_type=tgt.env_name, env_name=self.env_label,
                             asset_name=self.name)
        if self.stage == "check":
            seen = dict(self.seen or {})
            before = set(seen)
            item = _build_asset_item(self.kind, fs, ctx, base, self.name, self.spec, aex, aex, seen)
            state, detail, action, label = item.state, item.detail, item.action, item.name
            # skip-if pipeline: the default check runs first. EITHER satisfaction path means
            # the asset is OK. So if the default check would fix/replace but skip-if reports
            # rc 0 (conditions met), the asset is already fine -> OK.
            if state in (FIX, MISMATCH) and _skip_satisfied(aex, self.spec, self.check_only):
                state, detail, action = OK, "skip-if satisfied", ""
            self.state, self.detail, self.action, self.label = state, detail, action, label
            self.claims = [k for k in seen if k not in before]
        else:  # act — apply the fix (skip-if already gated the CHECK stage)
            item = _build_asset_item(self.kind, fs, ctx, base, self.name, self.spec, aex, aex,
                                     dict(self.seen or {}))
            if item.state in (BROKEN, SHADOWED, NA):
                raise RuntimeError(f"asset changed before apply: {item.detail or item.state}")
            if item.apply and (item.state == FIX or (item.state == MISMATCH and self.force)):
                item.apply()
            self.result = "DONE"

    def schedule(self, queue: List["Task"]) -> None:
        if self.stage == "check" and not self.check_only \
                and (self.state == FIX or (self.state == MISMATCH and self.force)):
            self.stage = "act"
            self.barrier = "CHECKS"
            self.result = ""
            queue.append(self)                      # actionable -> tail, behind the CHECKS barrier
        else:
            self.stage = "done"                     # ok / n-a / broken / shadowed / applied


class _StartedLog(list):
    """The containers an env bring-up starts, also announced in the reap registry the
    moment they are known: if the worker is killed mid-bring-up, main still knows which
    containers are resurrectool's to stop."""

    def append(self, item) -> None:
        super().append(item)
        _reap_register("started", {"containers": [str(c) for c in item[1]]})


@_task_type
@dataclass
class EnvTask(Task):
    envdef: Dict = field(default_factory=dict)

    def run(self) -> None:
        if self.sysvars:
            SYS_VARS.clear()
            SYS_VARS.update(self.sysvars)
        else:
            set_system_vars(self.host, self.container, self.workdir,
                            remote_workdir=self.remote_workdir)
        e = EnvDef(**self.envdef)
        started: List[Tuple[EnvDef, List[str]]] = _StartedLog()
        item = _env_item(e, started)
        self.state, self.detail, self.action, self.label = \
            item.state, item.detail, item.action, item.name
        if self.stage == "act" and item.apply \
                and (item.state == FIX or (item.state == MISMATCH and self.force)):
            item.apply()
            self.started = [c for _e, names in started for c in names]
            self.result = "DONE"
        elif self.stage == "act":
            self.result = "DONE"

    def schedule(self, queue: List["Task"]) -> None:
        if self.stage == "check" and not self.check_only \
                and (self.state == FIX or (self.state == MISMATCH and self.force)):
            self.stage = "act"
            self.barrier = None                     # env staging runs pre-barrier, at the head
            self.result = ""
            queue.insert(0, self)
        else:
            self.stage = "done"


_WORKER_SEQ = 0


def _next_worker_id() -> int:
    global _WORKER_SEQ
    _WORKER_SEQ += 1
    return _WORKER_SEQ


def cmd_run_task(args) -> int:
    """Hidden worker: read a serialised Task on stdin, run it, write the mutated Task
    to --result. Human output goes to stdout/stderr (captured by main to a temp file)."""
    raw = sys.stdin.read()
    try:
        task = Task.from_json(raw)
    except Exception as e:                          # noqa: BLE001 — could not even parse
        sys.stderr.write(f"run-task: cannot load task: {e}\n")
        return 3
    try:
        def _cancel(_sig, _frame):
            raise KeyboardInterrupt("worker cancelled")
        signal.signal(signal.SIGTERM, _cancel)
        task.run()
    except BaseException as e:                       # noqa: BLE001 — action broke; record it
        task.result = "FAILED"
        task.error = f"{type(e).__name__}: {e}"
        if task.stage == "check":
            task.state, task.detail = BROKEN, task.error
    try:
        Path(args.result).write_text(task.to_json())
    except OSError as e:
        sys.stderr.write(f"run-task: cannot write result: {e}\n")
        return 3
    return 0


# ---- scheduler ----------------------------------------------------------

class _Track:
    """One env's execution track: the working queue (reordered as objects requeue
    themselves) plus the stable render list (same objects, declaration order)."""

    def __init__(self, label: str, queue: List[Task], render: List[Task],
                 env_task: Optional[EnvTask]):
        self.label = label
        self.queue = queue                 # deque-like; head is queue[0]
        self.render = render               # asset tasks, declaration order (for the matrix)
        self.env_task = env_task
        self.running: Optional[Task] = None
        self.halted = False

    def reached_checks(self) -> bool:
        # nothing in flight, and the head is empty or an action waiting on CHECKS
        if self.running is not None:
            return False
        if self.halted or not self.queue:
            return True
        return self.queue[0].getBarrierType() == "CHECKS"

    def done(self) -> bool:
        return self.running is None and (self.halted or not self.queue)


def _abort_all(tracks: List[_Track], sig: int) -> None:
    for tr in tracks:
        if tr.running is not None:
            tr.running.killpg(sig)


def _kill_local_registered(tracks: List[_Track]) -> None:
    """Last resort (a second Ctrl+C during shutdown): every worker and local transport
    group, KILLed at once, nothing awaited."""
    _abort_all(tracks, signal.SIGKILL)
    for tr in tracks:
        if tr.running is not None:
            for ent in _reap_entries(getattr(tr.running, "_reapdir", None)):
                if ent.get("kind") == "local":
                    try:
                        os.killpg(int(ent["pgid"]), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, KeyError, ValueError):
                        pass


def _shutdown_running(tracks: List[_Track]) -> None:
    """Stop every in-flight task and everything it started, at once and for sure:
    1. KILL the workers (each is its own group): nothing new can start after this;
    2. read what they had registered and stop it all in parallel: local transport groups
       here, target jobs over one fresh connection per target -- TERM, KILL whatever
       outlives a short grace, then verify it is gone;
    3. hand the containers an interrupted bring-up started to its env task, so the
       --keep-docker-on-exit policy applies to them too."""
    running = [(tr, tr.running) for tr in tracks if tr.running is not None]
    if not running:
        return
    t0 = time.monotonic()
    for _tr, task in running:
        task.killpg(signal.SIGKILL)
    for _tr, task in running:
        try:
            task._popen.wait(timeout=2)                            # type: ignore[attr-defined]
        except (subprocess.TimeoutExpired, AttributeError):
            pass
    local: List[int] = []
    remote: Dict[Tuple[Optional[str], Optional[str]], List[str]] = {}
    for tr, task in running:
        for ent in _reap_entries(getattr(task, "_reapdir", None)):
            kind = ent.get("kind")
            if kind == "local" and isinstance(ent.get("pgid"), int):
                local.append(ent["pgid"])
            elif kind == "remote" and ent.get("pidfile"):
                remote.setdefault((ent.get("host"), ent.get("container")), []).append(ent["pidfile"])
            elif kind == "started" and tr.env_task is not None:
                for c in ent.get("containers") or []:
                    if c not in tr.env_task.started:
                        tr.env_task.started.append(c)
    failures: List[str] = []
    threads = []
    for (host, container), pidfiles in remote.items():
        where = Target(host=host, container=container).describe()

        def reap(host=host, container=container, pidfiles=pidfiles, where=where) -> None:
            err = _reap_target(host, container, pidfiles)
            if err:
                failures.append(f"{where}: {err}")
        th = threading.Thread(target=reap, daemon=True)
        th.start()
        threads.append(th)
    left = _stop_local_groups(local)
    if left:
        failures.append(f"local process group(s) still alive: {', '.join(map(str, left))}")
    for th in threads:
        th.join(timeout=REAP_TIMEOUT + 2)
    if any(th.is_alive() for th in threads):
        failures.append("a target did not answer in time")
    for _tr, task in running:
        logfile = getattr(task, "_log_fh", None)
        if logfile is not None:
            logfile.close()
        task.close_streams()
    n = len(local) + sum(len(p) for p in remote.values())
    took = f"{time.monotonic() - t0:.1f}s"
    if failures:
        for f in failures:
            print(RED(f"unable to stop: {f}"))
    else:
        print(DIM(f"stopped {len(running)} running task(s) and {n} process group(s) "
                  f"they had started in {took}"))


def _stop_started_containers(env_tasks: List[EnvTask], fast: bool = False) -> None:
    """Stop the containers resurrectool itself brought up, unless the run asked to keep
    them (--keep-docker-on-exit) -- after an abort as well. All in parallel; on an abort
    with a short grace, since whatever ran in them has already been stopped."""
    jobs = []
    for et in env_tasks:
        if not et.started or et.sysvars.get("RSRCTL_KEEP_DOCKER_ON_EXIT") == "1":
            continue
        e = EnvDef(**et.envdef)
        for cname in et.started:
            print(DIM(f"stopping container {cname} (brought up by resurrectool; "
                   f"--keep-docker-on-exit to keep it running)"))
            jobs.append((e, cname))

    def stop(e: EnvDef, cname: str) -> None:
        grace = " -t 2" if fast else ""
        try:
            r = _docker_exec(e).run(f"docker stop{grace} {shlex.quote(cname)}", timeout=30)
            if r.returncode != 0:
                print(RED(f"unable to stop {cname}: {(r.stderr or '').strip()}"))
        except Exception as exc:                      # noqa: BLE001
            print(RED(f"unable to stop {cname}: {exc}"))
    threads = [threading.Thread(target=stop, args=j, daemon=True) for j in jobs]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=35)


def _log_options(value) -> Tuple[bool, Optional[str]]:
    """Default is stdout. A scalar is enough for one sink; a list enables both."""
    if value is False or value == "no":
        return False, None
    if value is True or value is None:
        return True, None
    entries = value if isinstance(value, list) else [value]
    if not entries:
        raise ValueError("log must be stdout, no, file:<path>, or a list of stdout and file:<path>")
    stdout = False
    file = None
    for entry in entries:
        if entry == "stdout" and not stdout:
            stdout = True
        elif isinstance(entry, str) and entry.startswith("file:") and entry[5:].strip() and file is None:
            file = entry[5:].strip()
        else:
            raise ValueError("log must be stdout, no, file:<path>, or a list of stdout and file:<path>")
    return stdout, file


# `raise --log-path DIR` (local): every asset whose `log:` neither is `no` nor names its
# own `file:` also writes DIR/<env>-<asset>.log, and the whole run goes to DIR/RUN_LOG_NAME.
LOG_PATH: Optional[Path] = None
RUN_LOG_NAME = "resurrectool.log"


def _log_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "_"


def _log_file(t: Task) -> Optional[Path]:
    if not isinstance(t, AssetTask):
        return None
    stdout, name = _log_options(t.spec.get("log", "stdout"))
    if name is None:
        if LOG_PATH is None or not stdout:
            return None
        return LOG_PATH / f"{_log_name(t.env_label or 'local')}-{_log_name(t.name)}.log"
    path = Path(name).expanduser()
    return path if path.is_absolute() else Path(t.workdir) / path


def _indent_live(text: str, label: str, line_start: bool) -> Tuple[str, bool]:
    """Indent each emitted line and CR progress frame without buffering whole lines."""
    parts: List[str] = []
    for part in re.split(r"([\r\n])", text):
        if part in ("\n", "\r"):
            parts.append(part)
            line_start = True
        elif part:
            if line_start:
                parts.append(f"  [{label}] ")
                line_start = False
            parts.append(part)
    return "".join(parts), line_start


def _drain_output(t: Task, label: str, final: bool = False) -> None:
    chunk = t.tail()
    logfile = getattr(t, "_log_fh", None)
    if logfile is not None and getattr(t, "_file_stream", False) and chunk:
        logfile.write(_scrub(chunk.decode(errors="replace")).encode() if SECRETS else chunk)
        logfile.flush()
    if getattr(t, "_stream", False):
        decoder = t._decoder  # type: ignore[attr-defined]
        text = _scrub(decoder.decode(chunk, final=final))
        if text or final:
            emit, tail = _sanitize_stream(text, getattr(t, "_stream_tail", ""))
            if final:
                # Never leak an incomplete escape to the user's terminal.
                tail = ""
            t._stream_tail = tail  # type: ignore[attr-defined]
            body, t._line_start = _indent_live(emit, label, t._line_start)  # type: ignore[attr-defined]
            if body:
                sys.stdout.write(body)
                sys.stdout.flush()


def run_scheduler(tracks: List[_Track], files: List[str], ctx: Ctx,
                  check_only: bool, keep_docker: bool) -> int:
    tmp = tempfile.TemporaryDirectory(prefix="resurrectool-tasks-")
    interrupted = {"n": 0, "prompting": False}
    stop_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    prev: Dict[int, object] = {}

    def _interrupt(_s, _f):
        # 1st: the loop notices within one tick and shuts everything down (bounded, a
        # couple of seconds). 2nd: give up waiting -- KILL everything local and leave.
        interrupted["n"] += 1
        if interrupted["n"] >= 2:
            _kill_local_registered(tracks)
            os.write(2, b"\nforced exit: target-side jobs may not have been stopped\n")
            os._exit(130)
        if interrupted["prompting"]:
            raise KeyboardInterrupt
    for s in stop_signals:
        try:
            prev[s] = signal.signal(s, _interrupt)
        except (ValueError, OSError):
            pass                          # not on main thread (tests) — fine

    checks_fired = False
    system_error: Optional[str] = None
    errors = 0
    stop_scheduling = False

    try:
        try:
            while True:
                if interrupted["n"]:
                    system_error = "interrupted"
                    break

                # (1a) Tail tasks whose output mode was fixed when they launched.
                for tr in tracks:
                    if tr.running is not None and (getattr(tr.running, "_stream", False)
                                                   or getattr(tr.running, "_file_stream", False)):
                        _drain_output(tr.running, tr.label)

                # (1b) HARVEST completed workers
                for tr in tracks:
                    t = tr.running
                    if t is None or t.poll() is None:
                        continue
                    rc = t._popen.returncode                       # type: ignore[attr-defined]
                    elapsed = time.monotonic() - getattr(t, "_t0", time.monotonic())
                    ran_stage = t.stage                            # what it just executed
                    streamed = bool(getattr(t, "_stream", False))
                    if streamed or getattr(t, "_file_stream", False):
                        _drain_output(t, tr.label, final=True)      # deliver every byte once
                        if streamed and not t._line_start:  # type: ignore[attr-defined]
                            sys.stdout.write("\n")                # footer starts on a new line
                    out = t.read_output()
                    mutated = t.read_result()
                    logfile = getattr(t, "_log_fh", None)
                    if logfile is not None:
                        if not getattr(t, "_file_stream", False):
                            logfile.write(Path(t._outfile).read_bytes())  # type: ignore[attr-defined]
                        logfile.close()
                    t.close_streams()
                    tr.running = None
                    if rc != 0 or mutated is None:
                        system_error = (f"{tr.label}: worker for {t.name!r} failed "
                                        f"(rc={rc}) — treating as system error")
                        if out.strip():
                            print(_prefix(tr.label, _clean_output(out)))
                        break
                    _swap(tr, t, mutated)      # mutated object back into the map (identity for render)
                    # env classification prints at PROBE completion (before its bring-up runs)
                    if isinstance(mutated, EnvTask) and ran_stage == "check":
                        report(f"environment ({tr.label})", [_task_render_item(mutated)], ctx)
                    else:
                        _finish_step(tr.label, mutated, ran_stage, streamed, out, elapsed)
                    # failure policy
                    if isinstance(mutated, EnvTask):
                        if mutated.result == "FAILED" or (mutated.state == BROKEN and not check_only):
                            system_error = (f"{tr.label}: environment {mutated.name!r} "
                                            f"{mutated.detail or mutated.error}")
                            break
                        # A drifted env is the ground every later step runs on: without
                        # --force-yeah it is never silently used as-is (like stage_first).
                        if mutated.state == MISMATCH and not mutated.force and not check_only:
                            system_error = (f"{tr.label}: environment {mutated.name!r} "
                                            f"{mutated.detail} (needs --force-yeah)")
                            break
                    else:
                        if mutated.result == "FAILED":
                            errors += 1
                            tr.halted = True                     # broken action -> halt this track
                            continue
                        if mutated.state == BROKEN:
                            errors += 1
                            tr.halted = True                     # pre-detected broken -> halt track
                            continue
                    mutated.schedule(tr.queue)                   # requeue per the object's own logic
                    if mutated.claims:      # propagate claimed paths (shadow detection) to later checks
                        for q in tr.queue:
                            if q.stage == "check" and isinstance(q, AssetTask):
                                for c in mutated.claims:
                                    q.seen.setdefault(c, mutated.name)

                if system_error:
                    break

                # (2) BARRIER: CHECKS fires when every track has finished assessing
                if not checks_fired and all(tr.reached_checks() for tr in tracks):
                    _render_matrix(tracks, files, ctx)
                    if check_only:
                        not_ok = _count_not_ok(tracks)
                        print(BOLD("\n<<< check: " + ("all ok" if not not_ok
                                                      else f"{not_ok} item(s) need attention") + " <<<"))
                        return 1 if not_ok else 0
                    checks_fired = True

                # (3) COMPLETION: END
                if all(tr.done() for tr in tracks):
                    break

                # (4) DISPATCH: one in-flight per track, honouring the barrier
                if not stop_scheduling:
                    ready = [tr for tr in tracks if tr.running is None and not tr.halted
                             and tr.queue and (checks_fired or tr.queue[0].getBarrierType() != "CHECKS")]
                    stream_batch = sum(tr.running is not None for tr in tracks) + len(ready) == 1
                    for tr in tracks:
                        if tr.running is not None or tr.halted or not tr.queue:
                            continue
                        head = tr.queue[0]
                        b = head.getBarrierType()
                        # invariant: an assessment (check) step must never appear behind a
                        # fired CHECKS barrier — that would be an action->check regression.
                        if checks_fired and head.stage == "check" and isinstance(head, AssetTask):
                            raise RuntimeError(f"invariant violated: check step {head.name!r} "
                                               f"scheduled after CHECKS barrier fired")
                        if b == "CHECKS" and not checks_fired:
                            continue
                        auto_yes = head.sysvars.get("RSRCTL_YES", "1" if ctx.assume_yes else "0") == "1"
                        if head.stage == "act" and not auto_yes:
                            interrupted["prompting"] = True
                            try:
                                ok, _ = _prompt(Ctx(), f"[{tr.label}] {head.action or 'apply'}: {head.name}?")
                            finally:
                                interrupted["prompting"] = False
                            if not ok:
                                stop_scheduling = True
                                break
                        path = _log_file(head) if head.stage == "act" else None
                        if path is not None:
                            try:
                                path.parent.mkdir(parents=True, exist_ok=True)
                                head._log_fh = path.open("ab")  # type: ignore[attr-defined]
                            except OSError as exc:
                                system_error = f"{tr.label}: cannot open log for {head.name!r}: {exc}"
                                break
                        tr.queue.pop(0)
                        tr.running = head
                        # A task's mode is fixed at launch: concurrent tasks are
                        # buffered and printed as whole blocks by this main thread.
                        head._stream = stream_batch and head.stage == "act" and _task_logs(head)  # type: ignore[attr-defined]
                        head._file_stream = stream_batch and path is not None  # type: ignore[attr-defined]
                        if head._stream or head._file_stream:  # type: ignore[attr-defined]
                            head._decoder = codecs.getincrementaldecoder("utf-8")("replace")  # type: ignore[attr-defined]
                            head._line_start = True  # type: ignore[attr-defined]
                        if head._stream:                          # type: ignore[attr-defined]
                            _emit_header(tr.label, head)
                        head._t0 = time.monotonic()  # type: ignore[attr-defined]
                        head.launch(tmp.name)

                if not any(tr.running for tr in tracks) and stop_scheduling:
                    break
                time.sleep(0.05)
        except KeyboardInterrupt:              # Ctrl+C at a prompt
            system_error = "interrupted"

        # ---- summary / teardown ----
        if system_error:
            print(RED(f"\n<<< aborted: {system_error} <<<"))
            return 130 if interrupted["n"] else 2

        _render_summary(tracks)
        return 1 if errors else 0
    finally:
        # Whatever ended the loop (abort, error, exception), nothing it started outlives
        # it: in-flight workers, their local and target-side processes are all stopped.
        aborted = any(tr.running is not None for tr in tracks)
        _shutdown_running(tracks)
        env_tasks = [tr.env_task for tr in tracks if tr.env_task is not None]
        if env_tasks:
            _stop_started_containers(env_tasks, fast=aborted or bool(system_error))
        for s, h in prev.items():
            try:
                signal.signal(s, h)               # type: ignore[arg-type]
            except (ValueError, TypeError):
                pass
        tmp.cleanup()


def _swap(tr: _Track, old: Task, new: Task) -> None:
    # carry over the runtime handles are gone; replace the object in queue & render lists
    for lst in (tr.queue, tr.render):
        for i, x in enumerate(lst):
            if x is old:
                lst[i] = new
    if tr.env_task is old:
        tr.env_task = new  # type: ignore[assignment]


def _prefix(label: str, text: str) -> str:
    return "\n".join(f"  [{label}] {ln}" for ln in text.rstrip("\n").splitlines())


# Full ANSI/VT escape grammar, not just the common `CSI <digits> <letter>` case: git's
# mouse-reports (`\x1b[<35;62;31M`), compose's cursor moves, OSC title sets and DCS strings
# all need to go, or they leak into the transcript (or worse, re-arm the user's terminal).
_OUT_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"            # CSI: params 0x30-0x3f (incl. <=>?), inter, final
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: ... terminated by BEL or ST
    r"|\x1b[PX^_][^\x1b]*\x1b\\"          # DCS / SOS / PM / APC: ... terminated by ST
    r"|\x1b[@-Z\\-_]"                     # other two-byte Fe escapes (RIS, etc.)
)
# leftover C0 control bytes (keep TAB; NL is the line split; CR/ESC already consumed above)
_OUT_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_output(s: str) -> str:
    """Render captured output the way a terminal would: strip ANSI/VT control codes and
    collapse carriage-return progress updates to their final segment. Turns git's
    hundreds of `\\r` progress frames (and compose's cursor moves) into a few lines.

    NB: normalise CRLF *first*. A raw `line\\r\\n` would otherwise split to `line\\r`,
    whose `split('\\r')[-1]` is empty — silently eating every CRLF-terminated line
    (sshd, `ssh -t`, any PTY child)."""
    s = _scrub(s.replace("\r\n", "\n"))
    out: List[str] = []
    for line in s.split("\n"):
        clean = _OUT_CTRL.sub("", _OUT_ANSI.sub("", line.split("\r")[-1]))
        # collapse consecutive identical lines: a terminal repaints them in place, and
        # compose's plain writer double-emits network/volume events (`... Creating` twice).
        if out and out[-1] == clean:
            continue
        out.append(clean)
    return "\n".join(out)


# Private-mode toggles a build tool has no business setting on the *user's* terminal:
# mouse tracking (1000-1006), focus reporting (1004), alt-screen (47/1047/1049) and
# bracketed paste (2004). Leaking these to the live terminal is what leaves it spewing
# `\x1b[<..M` mouse reports (and the trashed prompts) after a single-env streamed run.
_STREAM_MODE = re.compile(r"\x1b\[\?[0-9;]*[hl]")
# a trailing, not-yet-complete escape at a chunk boundary — hold it back, finish next read
_STREAM_PARTIAL = re.compile(r"\x1b(?:\[[0-9;?]*)?\Z")


def _sanitize_stream(chunk: str, prev_tail: str) -> Tuple[str, str]:
    """Live single-env streaming writes raw child bytes to the real terminal. Strip the
    private-mode toggles that would corrupt it (mouse/alt-screen/paste) while keeping
    colours, carriage returns and cursor moves so progress still animates. Returns
    (emit, tail); tail is a partial escape straddling the chunk boundary, prepended next
    time so a split sequence is never half-written (and so half of it can't slip through)."""
    s = prev_tail + chunk
    tail = ""
    m = _STREAM_PARTIAL.search(s)
    if m:
        s, tail = s[:m.start()], s[m.start():]
    return _STREAM_MODE.sub("", s), tail


def _task_logs(t: Task) -> bool:
    if isinstance(t, AssetTask):
        return _log_options(t.spec.get("log", "stdout"))[0]
    return True                          # env staging output is always shown


def _emit_header(label: str, t: Task) -> None:
    print(BOLD(f"\n<<< [{label}] {_section_title(_task_render_item(t))} <<<"))
    for ln in t.var_lines:
        print(f"  [{label}] {ln}")


def _done(elapsed: Optional[float]) -> str:
    return "DONE" if elapsed is None else f"DONE in {elapsed:.1f}s"


def _emit_footer(label: str, t: Task, elapsed: Optional[float] = None) -> None:
    if t.result == "FAILED":
        print(RED(f"  [{label}] -- FAILED: {t.error or 'failed'}"))
    else:
        print(GREEN(f"  [{label}] -- {_done(elapsed)}"))


def _finish_step(label: str, t: Task, ran_stage: str, streamed: bool, out: str,
                 elapsed: Optional[float] = None) -> None:
    """Print a completed step. Streamed (live) steps already showed their body -> footer
    only. Check steps are silent unless they failed. Action steps print header+footer,
    and body when logging is on or the step failed (log:false hides successful bodies)."""
    failed = t.result == "FAILED"
    if streamed:                          # live: header + body already emitted
        _emit_footer(label, t, elapsed)
        return
    if ran_stage == "check":
        if failed:
            _emit_header(label, t)
            body = _clean_output(out)
            if body.strip():
                print(_prefix(label, body))
            _emit_footer(label, t, elapsed)
        return                            # a passing check is silent (planning)
    _emit_header(label, t)                # action step
    body = _clean_output(out)
    if body.strip() and (failed or _task_logs(t)):
        print(_prefix(label, body))
    _emit_footer(label, t, elapsed)


def _task_render_item(t: Task) -> Item:
    cat = "env" if isinstance(t, EnvTask) else t.kind
    it = Item(cat, t.label or t.name, t.state or NA, t.detail)
    it.asset = t.name
    it.action = t.action
    return it


def _render_matrix(tracks: List[_Track], files: List[str], ctx: Ctx) -> None:
    # env classification already printed at each env's PROBE completion; here it's the
    # asset matrix + legend only.
    multi = len(tracks) > 1
    # Group only adjacent rows: an explicit selection can alternate between files.
    groups: List[Tuple[str, List[int]]] = []
    for i, task in enumerate(tracks[0].render if tracks else []):
        if not groups or groups[-1][0] != task.file:
            groups.append((task.file, []))
        groups[-1][1].append(i)
    if not groups:
        groups = [(path, []) for path in files]
    for path, indices in groups:
        fname = Path(path).name
        cols = []
        for tr in tracks:
            its = [_task_render_item(tr.render[i]) for i in indices]
            cols.append((tr.label, its))
        base = next((its for _, its in cols if its), [])
        if multi:
            section(f"{len(base)} assets ({fname})")
            print("\n".join(_matrix_lines(cols, ctx.force)))
        elif cols:
            report(f"{len(base)} assets ({fname})", cols[0][1], ctx)
    print(DIM("\nlegend: ok=as configured  fix=missing, can create  diff=exists but differs "
              "(--force-yeah)  err=unfixable, needs attention  shdw=target claimed by an earlier "
              "asset  n/a=not applicable to this env"))


def _all_render_items(tracks: List[_Track]) -> List[Item]:
    out: List[Item] = []
    for tr in tracks:
        if tr.env_task is not None:
            out.append(_task_render_item(tr.env_task))
        out.extend(_task_render_item(t) for t in tr.render)
    return out


def _count_not_ok(tracks: List[_Track]) -> int:
    return _not_ok(_all_render_items(tracks))


def _render_summary(tracks: List[_Track]) -> None:
    every = _all_render_items(tracks)
    print(BOLD("\n<<< summary: " + ", ".join(
        f"{s}={sum(1 for it in every if it.state == s)}"
        for s in (OK, FIX, MISMATCH, BROKEN, SHADOWED, NA)) + " <<<"))


def _render_static_plan(selected: List[Tuple[str, str]], assets_by_file: Dict[str, Dict[str, dict]],
                         targets: List[Tuple[str, Target, Optional[EnvDef]]],
                         env_names: Set[str], ctx: Ctx,
                         contexts: Optional[Dict[str, Ctx]] = None) -> int:
    section("static plan (no operations)")
    print("Command previews are literal config templates; variables are not interpolated.\n"
          "No probes, checks, skip-if, hooks, actions, environment setup or worker files.\n"
          "At execution: environment setup, then selected checks, CHECKS barrier, then\n"
          "eligible actions in selection order. No implicit prerequisite assets.")
    if not targets:
        print("Targets: [] (no execution)")
    print("Selection: " + (", ".join(name for _, name in selected) or "[]"))

    def preview(spec: dict, indent: str = "    ") -> None:
        for key, value in spec.items():
            if key in ("vars", "type", "ai-hint", "tag"):
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True)
            print(f"{indent}{key}:")
            for line in text.splitlines():
                print(f"{indent}  {line}")

    for label, target, active in targets:
        target_ctx = (contexts or {}).get(label, ctx)
        # Do not use the detector, even for local plans: this path must never probe.
        plat = {"darwin": "Darwin", "linux": "Linux"}.get(sys.platform, "") if target.is_local else ""
        section(f"target {label}: {target.describe()}")
        print(f"  env-type: {target.env_name}; platform: {plat or 'unknown (not probed)'}")
        if target.container_user:
            print(f"  container-user: {target.container_user}")
        if active and active.has_compose:
            print("  environment setup: compose configured (not inspected or run)")
        elif not target.is_local:
            print("  environment setup: probe only at execution (not run)")
        if not plat:
            print("  Platform-conditioned previews are alternatives, not detected results;\n"
                  "  required-field validation is deferred until the platform is known.")
        for i, (path, name) in enumerate(selected, 1):
            assets = assets_by_file[path]
            typ = asset_type(name, assets[name], path, key_line(assets, name))
            print(f"  {i}. {name} ({typ}) [{path}]")
            set_assets_vars(path)
            variants = [plat] if plat else list(PLATFORMS)
            previews = [(variant, resolve_spec(
                name, assets[name], label, target.env_name, env_names,
                path, key_line(assets, name), platform=variant, validate_required=bool(plat)))
                for variant in variants]
            if not plat and all(spec == previews[0][1] for _, spec in previews[1:]):
                previews = [("/".join(variants), previews[0][1])]
            for variant, spec in previews:
                if not plat:
                    if len(previews) == 1:
                        print(f"    common preview for {variant} (platform unverified):")
                    else:
                        print(f"    if platform={variant} (unverified):")
                if spec is None:
                    print("    n/a for this environment")
                    continue
                print(f"    where: {spec.get('where', 'target')}; "
                      f"cwd: {_target_cwd(spec, target, target_ctx) or target_ctx.workdir}")
                gexec = file_global_exec(path)
                if gexec:
                    preview({"file exec helpers": {k: v for k, v in asdict(gexec).items() if v}})
                preview(spec)
    return 0


def _check_assets_and_raise(args) -> int:
    for pth in args.assets:
        if not Path(expand(pth)).is_file():
            sys.exit(f"ERROR: assets file not found: {pth}")
    return cmd_raise(args)


def cmd_raise(args) -> int:
    if getattr(args, "plan", False) and args.check:
        sys.exit("--plan and --check cannot be used together")
    selected, defaults, assets_by_file = select_assets(args.assets, getattr(args, "steps", None))
    defines = parse_defines(args.define)
    register_secrets(args.assets, defines)
    root_defaults: Dict[str, str] = {}
    for pth in args.assets:
        for k, v in file_root_vars(pth).items():
            if k in SYS_ARG_VARS:
                if k in root_defaults and root_defaults[k] != v:
                    sys.exit(f"conflicting pre-assets system default {k} across --assets files")
                root_defaults[k] = v
    # Bootstrap target identity from explicit CLI arguments or root defaults. Named
    # environment refinements are resolved per selected target below.
    seed_defaults = {k: v for k, v in root_defaults.items()
                     if k not in ("RSRCTL_WORKDIR", "RSRCTL_REMOTE_WORKDIR")}
    set_system_vars(args.host, args.container, args.workdir,
                    remote_workdir=args.remote_workdir,
                    container_user=args.container_user, assets=args.assets,
                    yes=args.yes, force_yeah=args.force_yeah,
                    keep_docker=args.keep_docker_on_exit, check=args.check,
                    artifacts=args.artifacts, global_defaults=seed_defaults)
    ctx = Ctx(assume_yes=args.yes, force=args.force_yeah,
              workdir=SYS_VARS["RSRCTL_WORKDIR"],
              remote_workdir=SYS_VARS["RSRCTL_REMOTE_WORKDIR"])
    env_selection = args.env if args.env else (
        None if args.host is not None or args.container is not None else defaults.get("default-envs"))
    env_names: List[str] = []
    for chunk in env_selection or []:
        if args.env and not any(n.strip() for n in chunk.split(",")):
            sys.exit("--env requires at least one environment ID per occurrence; "
                     "an explicit empty selection is invalid (use default-envs: [] for no targets)")
        for n in chunk.split(",") if args.env else [chunk]:
            n = n.strip()
            if n and n not in env_names:
                env_names.append(n)
    # Named environment identities may themselves use ${RSRCTL_WORKDIR_NAME}.
    # Resolve the root workdir before parsing those identities.
    preasset_system_vars(args, "local", Target(), None, {}, root_defaults,
                         file_root_vars(args.assets[0]), defines, args.assets[0])
    envs, type_vars = load_environments(args.assets, defines)

    for name in defaults.get("default-envs", []):
        if name not in envs and name != "local":
            sys.exit(f"unknown environment ID {name!r} in assets.default-envs "
                     f"(declared: {', '.join(envs) or 'none'})")

    targets: List[Tuple[str, Target, Optional[EnvDef]]] = []
    if env_names:
        for name in env_names:
            e = envs.get(name)
            if e is None and name != "local":
                sys.exit(f"unknown environment {name!r} (declared: {', '.join(envs) or 'none'})")
            if e is not None and not e.is_active:
                sys.exit(f"environment {name!r} resolved to neither host nor container — "
                         f"its declaration is parametrized, pass --host/--container")
            targets.append((name, Target(host=e.host if e else None,
                                         container=e.container if e else None,
                                         container_user=e.container_user if e else None), e))
    elif env_selection is None:
        t = Target(host=SYS_VARS.get("RSRCTL_HOST") or None,
                   container=SYS_VARS.get("RSRCTL_CONTAINER") or None,
                   container_user=SYS_VARS.get("RSRCTL_CONTAINER_USER") or None)
        targets.append((t.env_name, t, envs.get("local") if t.is_local else None))

    env_name_set = set(envs)
    system_by_label: Dict[str, Dict[str, str]] = {}
    contexts: Dict[str, Ctx] = {}
    refined_targets: List[Tuple[str, Target, Optional[EnvDef]]] = []
    for label, target, active in targets:
        source_path = active.path if active and active.path else args.assets[0]
        system = preasset_system_vars(args, label, target, active, type_vars,
                                      root_defaults, file_root_vars(source_path),
                                      defines, source_path)
        if active is not None:
            # Environment identity / Compose paths can contain the derived workdir
            # name. Reparse them under this target's effective pre-assets defaults.
            refined = load_environments(args.assets, defines)[0][label]
            target = Target(host=refined.host, container=refined.container,
                            container_user=refined.container_user)
            active = refined
            system = preasset_system_vars(args, label, target, active, type_vars,
                                          root_defaults, file_root_vars(source_path),
                                          defines, source_path)
        refined_targets.append((label, target, active))
        system_by_label[label] = system
        contexts[label] = Ctx(assume_yes=system["RSRCTL_YES"] == "1",
                              force=system["RSRCTL_FORCE_YEAH"] == "1",
                              workdir=system["RSRCTL_WORKDIR"],
                              remote_workdir=system["RSRCTL_REMOTE_WORKDIR"])
    if contexts:
        ctx = next(iter(contexts.values()))
    targets = refined_targets
    check_modes = {system["RSRCTL_CHECK"] for system in system_by_label.values()}
    if len(check_modes) > 1:
        sys.exit("RSRCTL_CHECK must resolve identically for all selected environments")
    check_only = args.check or check_modes == {"1"}
    if getattr(args, "plan", False):
        return _render_static_plan(selected, assets_by_file, targets, env_name_set, ctx, contexts)
    if not targets:
        print("No target environments selected (assets.default-envs: []).")
        return 0

    def env_layers(path: str, target: Target, active: Optional[EnvDef]) -> List[Dict[str, str]]:
        return [{k: v for k, v in layer.items() if k not in SYS_ARG_VARS} for layer in
                (file_root_vars(path), type_vars.get(target.env_name, {}),
                 active.vars if active else {})]

    # ---- vars report (pure) ----
    cli = {"workdir": args.workdir,
           "env": ",".join(env_names) if env_names else None,
           "derived_env": targets[0][0] if targets else "local",
           "host": args.host, "container": args.container}
    for path in dict.fromkeys(path for path, _ in selected):
        set_assets_vars(path)                  # RSRCTL_ASSETS(_NAME) for this file's report
        used_all = _used_vars([assets_by_file[path][name] for p, name in selected if p == path])
        tctx = []
        for lb, tg, a in targets:
            SYS_VARS.clear()
            SYS_VARS.update(system_by_label[lb])
            set_assets_vars(path)
            tctx.append((lb, resolve_context(env_layers(path, tg, a), defines,
                                             used_all, path, strict=False)))
        for title, lines in vars_report(path, defines, tctx, cli):
            if lines:
                section(title)
                print("\n".join(lines))

    # ---- build the per-env execution plan (pure: resolve, no IO) ----
    def build_asset_task(path: str, name: str, target: Target, active: Optional[EnvDef],
                          label: str, plat: str) -> AssetTask:
        SYS_VARS.clear()
        SYS_VARS.update(system_by_label[label])
        target_ctx = contexts[label]
        assets = assets_by_file[path]
        base = str(Path(path).resolve().parent)
        layers = env_layers(path, target, active)
        env_type = target.env_name
        gexec = file_global_exec(path)
        set_assets_vars(path)                  # each file's assets resolve vs THEIR file
        set_runtime_vars(env_type=env_type, env_name=label, platform=plat)

        def mk(name: str, typ: str, **extra) -> AssetTask:
            return AssetTask(name=name, kind=typ, env_label=label, file=path,
                              host=target.host, container=target.container,
                              container_user=target.container_user, workdir=target_ctx.workdir,
                              remote_workdir=target_ctx.remote_workdir,
                              sysvars=dict(SYS_VARS),
                              force=target_ctx.force, check_only=check_only, **extra)

        node = assets[name]
        line = key_line(assets, name)
        typ = asset_type(name, node, path, line)
        set_runtime_vars(asset_name=name)
        rspec = resolve_spec(name, node, label, env_type, env_name_set, path, line,
                             platform=plat)
        if rspec is None:
            return mk(name, typ, stage="done", state=NA,
                      detail=f"n/a for env {label}", label=name)
        overlay = rspec.pop("vars", {})
        used = _used_vars({k: v for k, v in rspec.items() if k != "type"})
        local_ctx = resolve_context(layers + [overlay], defines, used, path, strict=True)
        spec = cast(dict, _substitute(rspec, local_ctx, True))
        spec["type"] = typ
        _check_asset_secrets(name, spec, path, line)
        try:
            _log_options(spec.get("log", "stdout"))
        except ValueError as exc:
            invalid_config(path, line, f"asset {name!r}: {exc}")
        tcwd = _target_cwd(spec, target, target_ctx)
        if tcwd:
            spec["__cwd__"] = tcwd
        _compose_exec_actions(name, typ, spec, gexec, base, local_ctx, path, line, cwd=tcwd)
        var_lines = _spec_var_lines(overlay, local_ctx, defines)
        return mk(name, typ, spec=spec, base=base, var_lines=var_lines, label=name)

    def build_env_task(target: Target, active: Optional[EnvDef], label: str) -> Optional[EnvTask]:
        if target.is_local:
            return None
        if active is not None and active.is_active:
            e = active
        else:
            e = EnvDef(name=label, path="", host=target.host, container=target.container,
                       container_user=target.container_user)
        return EnvTask(name=e.name, env_label=label, kind="env", host=target.host,
                        container=target.container, container_user=target.container_user,
                        workdir=contexts[label].workdir,
                        remote_workdir=contexts[label].remote_workdir,
                        sysvars=dict(system_by_label[label]),
                        force=contexts[label].force, check_only=check_only,
                        envdef=asdict(e))

    tracks: List[_Track] = []
    for label, target, active in targets:
        SYS_VARS.clear()
        SYS_VARS.update(system_by_label[label])
        plat = detect_target_platform(Target(host=target.host) if active and active.has_compose
                                      and target.host else target)
        render_all: List[Task] = []
        queue: List[Task] = []
        for path, name in selected:
            task = build_asset_task(path, name, target, active, label, plat)
            render_all.append(task)
            if not task.terminal():
                queue.append(task)
        et = build_env_task(target, active, label)
        if et is not None:
            queue.insert(0, et)
        tracks.append(_Track(label, queue, render_all, et))

    return run_scheduler(tracks, list(args.assets), ctx, check_only,
                         args.keep_docker_on_exit)


class _RunLog:
    """Mirror fds 1 and 2 -- this process and every child that inherits them -- to where
    they pointed before and, rendered the way a terminal shows them (no ANSI, carriage-
    return progress collapsed, secrets scrubbed), line by line into one file."""

    _MAX_PENDING = 1 << 20

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("w", encoding="utf-8")
        self._lock = threading.Lock()
        self._saved: Dict[int, int] = {}
        self._threads: List[threading.Thread] = []
        sys.stdout.flush()
        sys.stderr.flush()
        for fd in (1, 2):
            r, w = os.pipe()
            self._saved[fd] = os.dup(fd)
            os.dup2(w, fd)
            os.close(w)
            th = threading.Thread(target=self._pump, args=(r, self._saved[fd]), daemon=True)
            th.start()
            self._threads.append(th)

    def _pump(self, r: int, out: int) -> None:
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""
        while True:
            try:
                chunk = os.read(r, 65536)
            except OSError:
                break
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                try:
                    view = view[os.write(out, view):]
                except OSError:
                    break
            head, sep, pending = (pending + dec.decode(chunk)).rpartition("\n")
            if sep:
                self._write(head)
            if len(pending) > self._MAX_PENDING:        # endless \r progress, no newline
                pending = pending.rsplit("\r", 1)[-1][-self._MAX_PENDING:]
        rest = pending + dec.decode(b"", final=True)
        if rest:
            self._write(rest)
        os.close(r)

    def _write(self, text: str) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.write(_clean_output(text) + "\n")
                self._fh.flush()

    def close(self, footer: str) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, saved in self._saved.items():
            os.dup2(saved, fd)                       # drops our pipe write end
        for th in self._threads:
            th.join(timeout=5)                       # a lingering child may keep a pipe open
        with self._lock:
            self._fh.write(footer)
            self._fh.close()
        for saved in self._saved.values():
            os.close(saved)


def _with_run_log(log_path: str, run: Callable[[], int]) -> int:
    """`raise --log-path`: tee the whole run into <log_path>/RUN_LOG_NAME, ending with an
    `exit=N` line whatever the outcome, and route default per-step logs under it."""
    global LOG_PATH
    LOG_PATH = Path(os.path.expanduser(log_path)).resolve()
    try:
        log = _RunLog(LOG_PATH / RUN_LOG_NAME)
    except OSError as exc:
        sys.exit(f"ERROR: cannot open run log under {LOG_PATH}: {exc}")
    print(DIM(f"logs: {LOG_PATH}/ (run: {RUN_LOG_NAME}, steps: <env>-<step>.log)"), flush=True)
    rc = 1
    try:
        rc = run()
    except SystemExit as e:
        if e.code is None or isinstance(e.code, int):
            rc = e.code or 0
        else:
            print(e.code, file=sys.stderr)
            rc = 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        rc = 130
    except BaseException:
        traceback.print_exc()
        rc = 1
    finally:
        log.close(f"resurrectool: exit={rc}\n")
    return rc


LAUNCHER_BODY = """\
#!/bin/sh
self=$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$0")
here=$(dirname "$self")
exec "$here/.venv/bin/python" "$here/resurrectool.py" "$@"
"""


def _q(cmd) -> bool:
    return subprocess.run(cmd, capture_output=True).returncode == 0


def cmd_init() -> int:
    py = VENV / "bin" / "python"
    venv_ok = py.exists() and _q([str(py), "-c", "import yaml"])
    if venv_ok:
        print(f"  [{GREEN('ok  ')}] venv {VENV}")
    else:
        if VENV.exists():
            print(YELLOW(f"  venv broken, recreating: {VENV}"))
            shutil.rmtree(VENV)
        print(f"  [{YELLOW('fix ')}] venv {VENV}")
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
        subprocess.run([str(py), "-m", "pip", "install", "--quiet", PYYAML_PIN], check=True)
        if not _q([str(py), "-c", "import yaml"]):
            sys.exit(RED("venv created but yaml import still fails"))
        print(GREEN(f"      created + {PYYAML_PIN}"))
    if LAUNCHER.exists() and LAUNCHER.read_text() == LAUNCHER_BODY:
        print(f"  [{GREEN('ok  ')}] launcher {LAUNCHER}")
    else:
        LAUNCHER.write_text(LAUNCHER_BODY)
        LAUNCHER.chmod(0o755)
        print(f"  [{YELLOW('fix ')}] launcher {LAUNCHER}")
    # config.yaml is DEPRECATED in v2 — nothing to create. Staging comes from
    # RSRCTL_ARTIFACTS (default {DEFAULT_ARTIFACTS}).
    return 0


def _st_capture(cmd: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, cwd=cwd, text=True,
                          stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def cmd_selftest(args) -> int:
    failures: List[str] = []
    cmd_init()
    py = str(VENV / "bin" / "python")

    print(BOLD("\n== unit tests =="))
    r = subprocess.run([py, "-m", "unittest", "discover", "-s", str(TOOL_DIR / "tests"),
                        "-t", str(TOOL_DIR), "-v"], cwd=TOOL_DIR)
    if r.returncode:
        failures.append("unit tests")

    if args.with_samples:
        # Every samples/<dir>/README.yaml is a self-contained, self-cleaning scenario.
        print(BOLD("\n== samples =="))
        t0 = time.monotonic()
        dirs = sorted(d for d in (TOOL_DIR / "samples").glob("*/") if (d / "README.yaml").is_file())
        sample_failures: List[str] = []
        for d in dirs:
            print(f"{d.name} ... ", end="", flush=True)
            cmd = f"{LAUNCHER} raise --assets README.yaml -y"
            r = _st_capture(cmd, d)
            if r.returncode == 0:
                print(GREEN("ok"))
                continue
            print(RED("FAIL"))
            sample_failures.append(d.name)
            print("=" * 70 + f"\n$ {cmd}  (in {d})\nrc={r.returncode}\n"
                  f"{(r.stdout or '').rstrip()}\n" + "=" * 70)
        print("\n" + "-" * 70)
        print(f"Ran {len(dirs)} sample{'' if len(dirs) == 1 else 's'} in {time.monotonic() - t0:.3f}s\n")
        print(RED(f"FAILED (failures={len(sample_failures)})") if sample_failures else GREEN("OK"))
        failures += sample_failures

    print(BOLD("\nselftest: ") + (GREEN("all ok") if not failures
                                  else RED("failed: " + ", ".join(failures))))
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser(
        prog="resurrectool",
        description="bring an environment (local / local-docker / ssh / ssh-docker) up to spec")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create .venv with pyyaml, the `resurrectool` launcher and the config")

    r = sub.add_parser(
        "raise",
        help="check the target against the assets, then offer fixes",
        epilog="the env is derived from the target args: none=local, --container=local-docker, "
               "--host=ssh, both=ssh-docker. --assets is repeatable; files are processed in order.")
    r.add_argument("--host", metavar="USER@HOST", help="run against a remote host over ssh")
    r.add_argument("--container", metavar="NAME", help="run inside a docker container")
    r.add_argument("--container-user", metavar="USER", help="user for docker exec")
    r.add_argument("--env", metavar="NAME", action="append", default=[],
                   help="target an environment declared in the assets file's 'environments' "
                        "section; repeatable or comma-separated — with several envs the report "
                        "becomes a per-env matrix. With --env, --host/--container only feed "
                        "the RSRCTL_HOST/RSRCTL_CONTAINER system vars")
    r.add_argument("--workdir", default=None, metavar="DIR",
                   help="base dir for relative path-asset targets (default: CWD; on remote "
                        "targets defaults to the $HOME-mirror of the local CWD); resolved "
                         "into the RSRCTL_WORKDIR / RSRCTL_WORKDIR_NAME system vars")
    r.add_argument("--remote-workdir", default=None, metavar="DIR",
                   help="remote host checkout path (defaults to the resolved local workdir); "
                        "sets RSRCTL_REMOTE_WORKDIR / RSRCTL_REMOTE_WORKDIR_NAME")
    r.add_argument("--artifacts", default=None, metavar="DIR",
                   help="staging + exec-bundle + pulled-artifact root, per host "
                        f"(RSRCTL_ARTIFACTS; default {DEFAULT_ARTIFACTS})")
    r.add_argument("--assets", metavar="FILE", action="append", required=True,
                   help="unified assets file (path/cmd/package/repo/env, per-env sections)")
    r.add_argument("--steps", metavar="ID", action="extend", nargs="+",
                   help="execute only these exact asset IDs (or tag:NAME = all assets with that "
                        "tag, in declaration order), in this order, replacing defaults; "
                        "repeatable, comma- or whitespace-separated; no implicit prerequisites")
    r.add_argument("-D", "--define", action="append", default=[], metavar="NAME:VALUE",
                   help="set a vars value (beats the environment and the file default)")
    r.add_argument("--yes", "-y", action="store_true", help="answer every prompt yes")
    r.add_argument("--force-yeah", action="store_true",
                   help="allow replacing mismatched target state")
    r.add_argument("--log-path", metavar="DIR",
                   help=f"local log dir: the whole run is written to DIR/{RUN_LOG_NAME} "
                        "(plain text, last line `resurrectool: exit=N`), and every asset whose "
                        "`log:` is neither `no` nor its own `file:` also to DIR/<env>-<asset>.log")
    r.add_argument("--keep-docker-on-exit", action="store_true",
                   help="keep a container resurrectool itself brought up running after the "
                        "raise (one that was already running is always left alone)")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true",
                      help="print an offline static config plan and literal command previews; "
                           "no probes, checks, actions or environment setup")
    mode.add_argument("--check", action="store_true",
                   help="assess and report only — never prompt or apply; exit 1 if "
                        "anything is not ok")

    ai = sub.add_parser("ai", help="AI agent integration")
    ai_sub = ai.add_subparsers(dest="ai_cmd", required=True)
    p = ai_sub.add_parser("plan", help="print the generated env-map skill text")
    p.add_argument("--assets", metavar="FILE", action="append", required=True)
    p.add_argument("-D", "--define", action="append", default=[], metavar="NAME:VALUE")
    d = ai_sub.add_parser("doctor",
                          help="install the skill into every detected ai tool (claude, codex, opencode)")
    d.add_argument("--assets", metavar="FILE", action="append", required=True)
    d.add_argument("-D", "--define", action="append", default=[], metavar="NAME:VALUE")
    d.add_argument("--yes", "-y", action="store_true")

    st = sub.add_parser("selftest", help="run the unit tests (--with-samples: also run "
                                         "every samples/*/README.yaml)")
    st.add_argument("--with-samples", action="store_true",
                    help="also run every samples/*/README.yaml")

    rt = sub.add_parser("run-task", help=argparse.SUPPRESS)   # hidden worker for the scheduler
    rt.add_argument("--result", required=True, metavar="FILE")

    args = ap.parse_args()

    if args.cmd == "run-task":
        sys.exit(cmd_run_task(args))

    if args.cmd == "init":
        sys.exit(cmd_init())
    if args.cmd == "selftest":
        sys.exit(cmd_selftest(args))
    if args.cmd == "raise" and args.log_path:
        sys.exit(_with_run_log(args.log_path, lambda: _check_assets_and_raise(args)))
    for pth in getattr(args, "assets", []) or []:
        if not Path(expand(pth)).is_file():
            sys.exit(f"ERROR: assets file not found: {pth}")
    if args.cmd == "raise":
        sys.exit(cmd_raise(args))
    if args.cmd == "ai":
        if args.ai_cmd == "plan":
            sys.exit(cmd_ai_plan(args))
        if args.ai_cmd == "doctor":
            sys.exit(cmd_ai_doctor(args))


if __name__ == "__main__":
    main()
