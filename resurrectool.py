#!/usr/bin/env python3

import argparse
import functools
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

TOOL_DIR = Path(__file__).resolve().parent
VENV = TOOL_DIR / ".venv"
LAUNCHER = TOOL_DIR / "resurrect"
PYYAML_PIN = "pyyaml>=6,<7"
CONFIG_FILE = "~/.config/resurrectool/config.yaml"
DEFAULT_DATA_PATH = "~/.local/share/resurrectool"

ENV_NAMES = ("local", "local-docker", "ssh", "ssh-docker")
ENV_KEYS = ENV_NAMES + ("default",)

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


def ask(ctx: Ctx, question: str) -> bool:
    if ctx.assume_yes:
        print(f"{question} {DIM('[y]')}")
        return True
    while True:
        a = input(f"{question} [y/n/q] ").strip().lower()
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False
        if a in ("q", "quit"):
            sys.exit("aborted")


@functools.cache
def tool_config() -> dict:
    p = Path(os.path.expanduser(CONFIG_FILE))
    if not p.is_file():
        return {}
    return _load_yaml(str(p)) or {}


def data_path() -> str:
    return str(tool_config().get("data_path", DEFAULT_DATA_PATH))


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

    def __init__(self, target: Target):
        self.t = target

    def wrap(self, cmd: str) -> str:
        inner = cmd
        if self.t.container:
            u = f" -u {shlex.quote(self.t.container_user)}" if self.t.container_user else ""
            inner = f"docker exec -i{u} {shlex.quote(self.t.container)} sh -c {shlex.quote(inner)}"
        if self.t.host:
            inner = f"ssh -o ServerAliveInterval=60 {self.t.host} {shlex.quote(inner)}"
        return inner

    def run(self, cmd: str, check: bool = False, capture: bool = True,
            timeout: Optional[int] = None,
            input_text: Optional[str] = None) -> subprocess.CompletedProcess:
        kw: dict = dict(shell=True, text=True, timeout=timeout)
        if input_text is not None:
            kw["input"] = input_text
        else:
            kw["stdin"] = subprocess.DEVNULL
        if capture:
            kw["capture_output"] = True
        r = subprocess.run(self.wrap(cmd), **kw)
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
    r = subprocess.run(cmd, shell=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"command failed ({r.returncode}): {cmd}")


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


OK, FIX, MISMATCH, BROKEN, SHADOWED = "ok", "fix", "mismatch", "broken", "shadowed"


@dataclass
class Item:
    cat: str
    name: str
    state: str
    detail: str = ""
    apply: Optional[Callable[[], None]] = None
    action: str = "apply"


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


def parse_defines(pairs: Optional[List[str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for raw in pairs or []:
        seps = [i for i in (raw.find(":"), raw.find("=")) if i > 0]
        if not seps:
            sys.exit(f"invalid -D value {raw!r}: expected NAME:VALUE")
        i = min(seps)
        out[raw[:i]] = raw[i + 1:]
    return out


def _declared_vars(doc: dict, path: str) -> Dict[str, Optional[str]]:
    raw = doc.get("vars")
    if raw is None:
        return {}
    entries: List[Tuple[str, Optional[str]]] = []
    if isinstance(raw, dict):
        entries = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or len(item) != 1:
                sys.exit(f"{path}: each 'vars' list entry must be a single 'NAME: default' mapping")
            entries.append(next(iter(item.items())))
    else:
        sys.exit(f"{path}: 'vars' must be a mapping or a list of 'NAME: default' entries")
    out: Dict[str, Optional[str]] = {}
    for name, default in entries:
        name = str(name)
        if not _VAR_NAME_RE.fullmatch(name):
            sys.exit(f"{path}: invalid var name {name!r}")
        out[name] = None if default is None else str(default)
    return out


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


def _resolve_vars(declared: Dict[str, Optional[str]], used: Set[str],
                  defines: Dict[str, str], path: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    missing: List[str] = []
    for name in sorted(used | set(declared)):
        default = declared.get(name)
        if name in defines:
            values[name] = defines[name]
        elif name in os.environ:
            values[name] = os.environ[name]
        elif default is not None:
            values[name] = default
        elif name in used:
            missing.append(name)
    if missing:
        sys.exit(f"{path}: unresolved var(s): {', '.join(missing)} "
                 f"(set via -D NAME:VALUE or the environment)")
    return values


def _substitute(node, values: Dict[str, str]):
    if isinstance(node, str):
        s = node.replace("$${", _VAR_ESC)
        s = _VAR_RE.sub(lambda m: values[m.group(1)], s)
        return s.replace(_VAR_ESC, "${")
    if isinstance(node, dict):
        return {k: _substitute(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [_substitute(v, values) for v in node]
    return node


TYPE_FIELDS = {
    "path": {"source-path", "source-body", "target", "copy",
             "skip_if", "pre_hook", "post_hook"},
    "cmd": {"cmd", "cmd-path", "skip_if", "pre_hook", "post_hook"},
    "package": {"package_manager", "package_name", "package_version", "venv-path",
                "skip_if", "pre_hook", "post_hook"},
    "repo": {"source-git", "target", "submodules", "skip_if", "pre_hook", "post_hook"},
}
PACKAGE_MANAGERS = ("brew", "apt", "pip3", "uv")


def _norm_key(k: str) -> str:
    return "cmd-path" if k == "cmd_path" else k


def asset_type(name: str, node) -> str:
    if not isinstance(node, dict):
        sys.exit(f"asset {name!r}: must be a mapping")
    typ = node.get("type")
    if typ not in TYPE_FIELDS:
        sys.exit(f"asset {name!r}: 'type' must be one of {', '.join(TYPE_FIELDS)} (got {typ!r})")
    return typ


def resolve_spec(name: str, node: dict, env: str) -> Optional[dict]:
    typ = asset_type(name, node)
    allowed = TYPE_FIELDS[typ]
    top: dict = {}
    env_sections: dict = {}
    for k, v in node.items():
        if k in ("type", "keywords"):
            continue
        if k in ENV_KEYS:
            if not isinstance(v, dict):
                sys.exit(f"asset {name!r}: env section {k!r} must be a mapping")
            env_sections[k] = {_norm_key(ek): ev for ek, ev in v.items()}
            continue
        k = _norm_key(k)
        if k not in allowed:
            sys.exit(f"asset {name!r} (type {typ}): unknown key {k!r} "
                     f"(allowed: {', '.join(sorted(allowed))}, env sections: {', '.join(ENV_KEYS)})")
        top[k] = v
    if env_sections:
        chosen = env_sections.get(env, env_sections.get("default"))
        if chosen is None:
            return None
        for k in chosen:
            if k not in allowed:
                sys.exit(f"asset {name!r} (type {typ}): unknown key {k!r} in env section")
            if k in top:
                sys.exit(f"asset {name!r}: {k!r} is set both at the top level and in an "
                         f"env section — invalid config")
        spec = {**top, **chosen}
    else:
        spec = dict(top)
    spec["type"] = typ
    _validate_required(name, typ, spec)
    return spec


def _validate_required(name: str, typ: str, spec: dict) -> None:
    def need(cond: bool, msg: str):
        if not cond:
            sys.exit(f"asset {name!r} (type {typ}): {msg}")

    if typ == "path":
        need(("source-path" in spec) != ("source-body" in spec),
             "exactly one of source-path / source-body is required")
        need("target" in spec, "target is required")
        if "source-body" in spec:
            need(spec.get("copy", True) is not False,
                 "source-body implies copy (copy: false is invalid)")
    elif typ == "cmd":
        need(("cmd" in spec) != ("cmd-path" in spec),
             "exactly one of cmd / cmd-path is required")
    elif typ == "package":
        need(spec.get("package_manager") in PACKAGE_MANAGERS,
             f"package_manager must be one of {', '.join(PACKAGE_MANAGERS)}")
        need("package_name" in spec, "package_name is required")
        ver = spec.get("package_version")
        if ver is not None:
            need(str(ver).startswith(("==", ">=")), "package_version must start with == or >=")
    elif typ == "repo":
        need("source-git" in spec, "source-git is required")
        need("target" in spec, "target is required")


def _hook_cmd(spec: dict, which: str) -> Optional[str]:
    h = spec.get(which)
    if h is None:
        return None
    if not isinstance(h, dict) or "cmd" not in h:
        sys.exit(f"{which} must be a mapping with a 'cmd' key")
    return str(h["cmd"])


def with_hooks(ex: Exec, spec: dict, action_fn: Callable[[], None]) -> Callable[[], None]:
    pre = _hook_cmd(spec, "pre_hook")
    post = _hook_cmd(spec, "post_hook")

    def apply():
        if pre:
            r = ex.run(pre, capture=False, timeout=3600)
            if r.returncode != 0:
                raise RuntimeError(f"pre_hook failed ({r.returncode})")
        action_fn()
        if post:
            r = ex.run(post, capture=False, timeout=3600)
            if r.returncode != 0:
                raise RuntimeError(f"post_hook failed ({r.returncode})")
    return apply


def _resolve_target_path(fs: FS, ctx: Ctx, raw_tgt: str) -> str:
    if fs.local:
        if is_abs_style(raw_tgt):
            return expand(raw_tgt)
        return os.path.abspath(os.path.join(expand(ctx.workdir), expand(raw_tgt)))
    if is_abs_style(raw_tgt):
        return fs.ex.abspath(raw_tgt) if raw_tgt.startswith("~") else raw_tgt
    wd = ctx.workdir if ctx.workdir != "." else home_mirror(Path.cwd())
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


def _path_item(fs: FS, ctx: Ctx, base: Path, name: str, spec: dict, seen: dict) -> Item:
    copy = bool(spec.get("copy", False))
    if "source-body" in spec:
        copy = True
        local_src = _materialize_body(name, str(spec["source-body"]))
        rel_link = False
        src_desc = "(embedded body)"
    else:
        raw_src = str(spec["source-path"])
        src_desc = raw_src
        if is_abs_style(raw_src):
            local_src = Path(expand(raw_src))
            rel_link = False
        else:
            local_src = (base / raw_src).resolve()
            rel_link = True

    tgt = _resolve_target_path(fs, ctx, str(spec["target"]))
    label = f"{name}: {tgt} \u2190 {src_desc}"
    if tgt in seen:
        return Item("path", label, SHADOWED, f"target already claimed by {seen[tgt]}")
    seen[tgt] = name

    check_local = fs.local or copy or rel_link
    if check_local and not local_src.exists():
        return Item("path", label, BROKEN, f"source missing on localhost: {local_src}")

    if copy:
        return _copy_item(fs, label, local_src, tgt, spec)
    return _link_item(fs, label, src_desc, local_src, rel_link, base, tgt, spec)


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


def _link_item(fs: FS, label: str, raw_src: str, local_src: Path, rel_link: bool,
               base: Path, tgt: str, spec: dict) -> Item:
    if fs.local:
        src_abs = str(local_src)
    elif is_abs_style(raw_src):
        src_abs = fs.ex.abspath(raw_src) if raw_src.startswith("~") else expand(raw_src)
    else:
        src_abs = fs.ex.abspath(f"{home_mirror(base).rstrip('/')}/{raw_src}")

    if not fs.local and not fs.exists(src_abs):
        return Item("path", label, BROKEN,
                    f"source missing on target: {src_abs} (deliver it first via a copy asset)")

    def do_symlink():
        fs.mkdirp(_parent(tgt))
        body = os.path.relpath(src_abs, fs.realpath(_parent(tgt))) if rel_link else src_abs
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


def _cmd_item(ex: Exec, base: Path, name: str, spec: dict) -> Item:
    if "cmd-path" in spec:
        p = Path(expand(str(spec["cmd-path"])))
        if not p.is_absolute():
            p = (base / str(spec["cmd-path"])).resolve()
        if not p.is_file():
            return Item("cmd", name, BROKEN, f"cmd-path missing on localhost: {p}")
        body = p.read_text()
        summary = f"run {p.name}"
    else:
        body = str(spec["cmd"])
        first = body.strip().splitlines()[0] if body.strip() else ""
        summary = first[:60] + ("…" if len(first) > 60 else "")

    def do_run():
        r = ex.run(body, capture=False, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(f"cmd failed ({r.returncode})")

    detail = summary if spec.get("skip_if") else f"{summary}  (no skip_if — runs every raise)"
    return Item("cmd", name, FIX, detail, with_hooks(ex, spec, do_run), "run")


def _pip_bin(spec: dict) -> str:
    venv = spec.get("venv-path")
    return f"{venv}/bin/pip3" if venv else "pip3"


def _pkg_installed(ex: Exec, spec: dict) -> bool:
    m, pkg = spec["package_manager"], str(spec["package_name"])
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
    m, pkg = spec["package_manager"], str(spec["package_name"])
    ver = str(spec.get("package_version") or "")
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
    raise SystemExit(f"unknown package_manager: {m}")


def _package_item(ex: Exec, name: str, spec: dict) -> Item:
    if _pkg_installed(ex, spec):
        return Item("package", name, OK)
    ver = str(spec.get("package_version") or "")

    def do_install():
        r = ex.run(_pkg_install_cmd(ex, spec), capture=False, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(f"install failed ({r.returncode})")

    detail = f"{spec['package_manager']} {spec['package_name']}{ver}"
    return Item("package", name, FIX, detail, with_hooks(ex, spec, do_install), "install")


def _repo_item(fs: FS, name: str, spec: dict) -> Item:
    ex = fs.ex
    url = str(spec["source-git"])
    raw_path = str(spec["target"])
    path = expand(raw_path) if fs.local else ex.abspath(raw_path)
    label = f"{name} @ {path}"

    def do_clone():
        fs.mkdirp(_parent(path))
        flags = "--recurse-submodules " if spec.get("submodules") else ""
        r = subprocess.run(ex.wrap(f"git clone --progress {flags}{shlex.quote(url)} {rq(path)}"),
                           shell=True)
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


def load_assets(path: str, defines: Optional[Dict[str, str]] = None) -> Dict[str, dict]:
    doc = _load_yaml(path)
    assets = doc.get("assets")
    if not isinstance(assets, dict) or not assets:
        sys.exit(f"{path}: top-level 'assets:' mapping is required")
    declared = _declared_vars(doc, path)
    values = _resolve_vars(declared, _used_vars(assets), defines or {}, path)
    out: Dict[str, dict] = {}
    for name, node in assets.items():
        sub = _substitute(node, values)
        if not isinstance(sub, dict):
            sys.exit(f"asset {name!r}: must be a mapping")
        out[str(name)] = sub
    return out


def plan_assets(path: str, ctx: Ctx, ex: Exec, seen: dict,
                defines: Optional[Dict[str, str]] = None) -> List[Item]:
    fs = FS(ex)
    env = ex.t.env_name
    base = Path(path).resolve().parent
    items: List[Item] = []
    for name, node in load_assets(path, defines).items():
        typ = asset_type(name, node)
        spec = resolve_spec(name, node, env)
        if spec is None:
            items.append(Item(typ, name, OK, f"n/a for env {env}"))
            continue
        skip = spec.get("skip_if")
        if skip and ex.ok(str(skip)):
            items.append(Item(typ, name, OK, "skip_if satisfied"))
            continue
        if typ == "path":
            items.append(_path_item(fs, ctx, base, name, spec, seen))
        elif typ == "cmd":
            items.append(_cmd_item(ex, base, name, spec))
        elif typ == "package":
            items.append(_package_item(ex, name, spec))
        elif typ == "repo":
            items.append(_repo_item(fs, name, spec))
    return items


AGENT_SKILL_DIRS = {
    "claude": "~/.claude/skills",
    "codex": "~/.codex/skills",
    "opencode": "~/.config/opencode/skills",
}
SKILL_NAME = "env-map"


def _skill_location(node: dict, name: str, env: str) -> str:
    spec = resolve_spec(name, node, env)
    if spec is None:
        return "-"
    typ = spec["type"]
    if typ in ("path", "repo"):
        return str(spec["target"])
    if typ == "package":
        return f"{spec['package_manager']}:{spec['package_name']}"
    return "(cmd)"


def render_skill(files: List[str], defines: Optional[Dict[str, str]] = None) -> str:
    entries: List[Tuple[str, dict]] = []
    for f in files:
        for name, node in load_assets(f, defines).items():
            kw = node.get("keywords") or []
            if kw:
                entries.append((name, node))
    all_kw = sorted({str(k) for _, node in entries for k in (node.get("keywords") or [])})
    lines = [
        "---",
        f"name: {SKILL_NAME}",
        "description: >-",
        "  Where everything lives across this machine's environments (local,",
        "  local-docker, ssh, ssh-docker): tools, configs, packages and repos.",
        "  Use when locating a repo, tool or config path in any environment.",
        f"  Keywords: {', '.join(all_kw)}." if all_kw else "",
        "---",
        "# Environment map (generated by resurrectool — do not edit)",
        "",
        "| asset | type | keywords | " + " | ".join(ENV_NAMES) + " |",
        "|---|---|---|" + "---|" * len(ENV_NAMES),
    ]
    for name, node in entries:
        typ = node.get("type", "?")
        kw = ", ".join(str(k) for k in (node.get("keywords") or []))
        locs = [_skill_location(node, name, env) for env in ENV_NAMES]
        lines.append(f"| {name} | {typ} | {kw} | " + " | ".join(locs) + " |")
    lines.append("")
    return "\n".join(l for l in lines if l is not None) + "\n"


def plan_skill(content: str) -> List[Item]:
    items = []
    for agent, d in AGENT_SKILL_DIRS.items():
        skills = Path(expand(d))
        if not skills.parent.exists():
            continue
        target = skills / SKILL_NAME / "SKILL.md"

        def do_write(target=target, content=content):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

        if target.exists() and target.read_text() == content:
            items.append(Item("skill", f"{agent}:{SKILL_NAME}", OK))
        else:
            items.append(Item("skill", f"{agent}:{SKILL_NAME}", FIX, "render", do_write, "write"))
    return items


def cmd_ai_plan(args) -> int:
    print(render_skill(args.assets, parse_defines(args.define)), end="")
    return 0


def cmd_ai_doctor(args) -> int:
    ctx = Ctx(assume_yes=args.yes)
    content = render_skill(args.assets, parse_defines(args.define))
    items = plan_skill(content)
    if not items:
        print("no ai tools detected (looked for ~/.claude, ~/.codex, ~/.config/opencode)")
        return 1
    report(f"{SKILL_NAME} skill", items, ctx)
    actionable = [it for it in items if it.apply and it.state == FIX]
    errors = apply_items(actionable, ctx) if actionable else 0
    return 1 if errors else 0


@functools.cache
def _yaml():
    try:
        import yaml
    except ImportError:
        sys.exit(f"PyYAML missing: run {sys.argv[0]} init  (or the launcher: {LAUNCHER})")

    class DupSafeLoader(yaml.SafeLoader):
        pass

    def no_dups(loader, node, deep=False):
        seen = set()
        for k, _ in node.value:
            key = loader.construct_object(k, deep=deep)
            if key in seen:
                raise SystemExit(f"duplicate key in YAML: {key!r}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    DupSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_dups)
    return yaml, DupSafeLoader


def _load_yaml(path: str) -> dict:
    yaml, loader = _yaml()
    with open(expand(path)) as f:
        return yaml.load(f, loader) or {}


_SYMBOL = {
    OK: GREEN("ok  "),
    FIX: YELLOW("fix "),
    MISMATCH: YELLOW("diff"),
    BROKEN: RED("err "),
    SHADOWED: DIM("shdw"),
}


def report(title: str, items: List[Item], ctx: Ctx):
    print(BOLD(f"\n{title}"))
    for it in items:
        print(f"  [{_SYMBOL[it.state]}] {it.name}" + (f"  {DIM(it.detail)}" if it.detail else ""))
        if it.state == MISMATCH and not ctx.force:
            print(RED("      needs --force-yeah"))


def apply_items(items: List[Item], ctx: Ctx) -> int:
    errors = 0
    for it in items:
        if not it.apply:
            continue
        if ask(ctx, f"  {it.action}: {it.name}?"):
            try:
                it.apply()
                print(GREEN(f"      {it.action} done"))
            except Exception as e:
                print(RED(f"      {it.action} failed: {e}"))
                errors += 1
    return errors


def cmd_raise(args) -> int:
    ctx = Ctx(assume_yes=args.yes, force=args.force_yeah, workdir=args.workdir)
    defines = parse_defines(args.define)
    target = Target(host=args.host, container=args.container,
                    container_user=args.container_user)
    ex = Exec(target)

    if not target.is_local:
        probe = Exec(Target(host=target.host))
        if target.host and not probe.ok("true"):
            sys.exit(RED(f"target unreachable over ssh: {target.host}"))
        if target.container and not ex.ok("true"):
            sys.exit(RED(f"container not running / not reachable: {target.container}"))

    print(BOLD(f"resurrectool raise  (env: {target.env_name}, target: {target.describe()})"))

    seen: dict = {}
    sections: List[Tuple[str, List[Item]]] = []
    for path in args.assets:
        sections.append((f"assets ({Path(path).name})", plan_assets(path, ctx, ex, seen, defines)))

    for title, its in sections:
        report(title, its, ctx)
    print(DIM("\nlegend: ok=as configured  fix=missing, can create  diff=exists but differs (--force-yeah)  "
              "err=unfixable, needs attention  shdw=target claimed by an earlier asset"))

    items = [it for _, its in sections for it in its]

    if args.check:
        not_ok = sum(1 for it in items if it.state in (FIX, MISMATCH, BROKEN))
        print(BOLD("\ncheck: ") + ("all ok" if not not_ok else f"{not_ok} item(s) need attention"))
        return 1 if not_ok else 0

    actionable = [it for it in items
                  if it.apply and (it.state == FIX or (it.state == MISMATCH and ctx.force))]
    errors = 0
    if actionable:
        print(BOLD(f"\nactions ({len(actionable)})"))
        errors += apply_items(actionable, ctx)

    errors += sum(1 for it in items if it.state == BROKEN or (it.state == MISMATCH and not ctx.force))
    print(BOLD("\nsummary: ") + ", ".join(
        f"{s}={sum(1 for it in items if it.state == s)}" for s in (OK, FIX, MISMATCH, BROKEN, SHADOWED)))
    return 1 if errors else 0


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
    cfg = Path(os.path.expanduser(CONFIG_FILE))
    if cfg.exists():
        print(f"  [{GREEN('ok  ')}] config {cfg}")
    else:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f"data_path: {DEFAULT_DATA_PATH}\n")
        print(f"  [{YELLOW('fix ')}] config {cfg}")
    return 0


def main():
    ap = argparse.ArgumentParser(
        prog="resurrectool",
        description="bring an environment (local / local-docker / ssh / ssh-docker) up to spec")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create .venv with pyyaml, the `resurrect` launcher and the config")

    r = sub.add_parser(
        "raise",
        help="check the target against the assets, then offer fixes",
        epilog="the env is derived from the target args: none=local, --container=local-docker, "
               "--host=ssh, both=ssh-docker. --assets is repeatable; files are processed in order.")
    r.add_argument("--host", metavar="USER@HOST", help="run against a remote host over ssh")
    r.add_argument("--container", metavar="NAME", help="run inside a docker container")
    r.add_argument("--container-user", metavar="USER", help="user for docker exec")
    r.add_argument("--workdir", default=".", metavar="DIR",
                   help="base dir for relative path-asset targets (default: CWD; on remote "
                        "targets defaults to the $HOME-mirror of the local CWD)")
    r.add_argument("--assets", metavar="FILE", action="append", required=True,
                   help="unified assets file (path/cmd/package/repo, per-env sections)")
    r.add_argument("-D", "--define", action="append", default=[], metavar="NAME:VALUE",
                   help="set a vars value (beats the environment and the file default)")
    r.add_argument("--yes", "-y", action="store_true", help="answer every prompt yes")
    r.add_argument("--force-yeah", action="store_true",
                   help="allow replacing mismatched target state")
    r.add_argument("--check", action="store_true",
                   help="assess and report only — never prompt or apply; exit 1 if "
                        "anything is not ok (used by orchestrators, e.g. dev-storm)")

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

    args = ap.parse_args()

    if args.cmd == "init":
        sys.exit(cmd_init())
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
