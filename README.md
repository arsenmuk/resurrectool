# resurrectool

## 1. About

`resurrectool` brings an environment up to a YAML spec and keeps it in sync when the spec changes. Every asset is checked first. Only what is missing or differs is fixed, so repeated runs converge.

## 2. Configuration

Target modes:

| mode | target | selected by |
|---|---|---|
| `local` | this host | default |
| `local-docker` | a container on this host | `--container` |
| `ssh` | a host over ssh | `--host` |
| `ssh-docker` | a container on an ssh host | `--host` + `--container` |

A spec can declare named environments and select them with `--env <name>`. A spec file has three sections: `vars`, `environments` and `assets`.

### 2.1. vars

Use `${NAME}` anywhere (`$${` escapes it). Python actions get resolved vars as globals. Values may reference other vars.

Lowest to highest priority:

> file `vars:` < env-type < env-name < asset < asset `environments.<env-type>` < asset `environments.<env-name>` < process env < `-D NAME:VALUE`

Inside an asset's env section, a nested `Darwin` / `Linux` block refines that tier for the detected platform. Platform is detected, never configured.

```yaml
vars:
  SANDBOX: /tmp/sandbox
  GREETING: hello
```

**System vars** (`RSRCTL_*`):
- **CLI-backed.** File or env `vars:` may give them defaults, and an explicit CLI value wins: `RSRCTL_HOST`, `_CONTAINER`, `_CONTAINER_USER`, `_ENV`, `_WORKDIR`, `_REMOTE_WORKDIR`, `_ARTIFACTS`, `_YES`, `_FORCE_YEAH`, `_KEEP_DOCKER_ON_EXIT`, `_CHECK`.
- **Read-only.** `RSRCTL_WORKDIR_NAME`, `_REMOTE_WORKDIR_NAME`, `_ENV_TYPE`, `_ENV_NAME`, `_PLATFORM`, `_ASSET_NAME`, `_ASSETS` (the spec's dir), `_ASSETS_NAME`.

**Secrets.** Declare a secret in the root `vars:` with `NAME: secret()`, or with `NAME: secret(LOCAL_VAR)` to read it from another variable. An asset opts in with `secrets: [NAME]`.
- Values come only from the local environment; `-D` is rejected.
- They are never substituted, printed or written to disk, and output is masked.
- They reach commands as env vars: `docker exec -e` for containers, stdin + `read` for ssh. Use `$NAME` in shell and `os.environ['NAME']` in Python.

**Workdir.** Default `cwd` for steps and the base for relative target paths.
- `--workdir` (default: the current dir) is used for local targets and `where: local`.
- `--remote-workdir` (default: same path) is used for ssh targets.
- Inside containers set `RSRCTL_WORKDIR: /` (or any existing dir) in the env's `vars`.

All staging goes under `RSRCTL_ARTIFACTS` (default `/tmp/resurrectool/artifacts`): exec bundles, compose files and pulled artifacts.

### 2.2. environments

```yaml
environments:
  local:                       # env-type section: applies to every target of that type (vars only)
    vars: { PKG: brew }

  vm:                          # named env: identity = host / container (rest from the CLI)
    host: [<user>@]<host>
    vars: { ... }

  builder:                     # compose env (docker is compose-only)
    container: app-build
    container-user: <user>     # optional, for docker exec
    compose-body: |            # inline, or compose-file: <path> (relative to the spec)
      services: { app-build: { image: ubuntu:24.04, command: [sleep, infinity] } }
    compose-extra-paths: [Dockerfile]   # extra build context staged with it
    compose-vars: { HOST_UID: host-uid(), HOST_GID: host-gid() }
    compose-project: <name>
    compose-env-file: <path>   # sourced on the docker host
```

**Reserved names.** `local`, `local-docker`, `ssh`, `ssh-docker` and `default` are reserved; so are `Darwin` / `Linux` (platforms).

**Bringing envs up.** An env targeted with `--env` is ensured first. A compose env is brought up: up if missing, start if stopped, recreate if drifted (needs `--force-yeah`). A host-only or container-only env is just probed. For `ssh-docker`, compose files are staged on the remote host.

**Containers after the run.**
- A container that resurrectool started is stopped afterwards, unless `--keep-docker-on-exit` is given.
- A container that was already running is left alone.
- `--check` never starts anything.

**Interrupting a run.** Ctrl+C (or SIGTERM / SIGHUP) stops the run at once, and with it every process the run started: local ones, and ones on the ssh host or inside a container, where each command runs as its own process group. All of them get TERM at the same time; whatever is still alive about a second later gets KILL; then resurrectool checks they are gone, prints what it stopped, and exits with 130. Queued steps don't start. Containers follow the rules above, so with `--keep-docker-on-exit` they stay up, and only the processes in them are stopped. A second Ctrl+C during that shutdown exits immediately: it kills only the local processes, and target-side ones may survive. Processes that a `py-code` action starts itself (for example its own `ssh ...` calls) are stopped together with the action on the local side; what such a call runs on the remote side is out of resurrectool's sight.

### 2.3. assets

Without `--steps`, the assets run in declaration order, or in the order of `default-steps`. Two reserved keys live inside `assets`:

```yaml
assets:
  default-envs: [builder]             # used when no --env / --host / --container is given
  default-steps: [check, tag:build]   # used when no --steps is given; `tag:X` = every asset tagged X
```

Asset types:
- **`path`** delivers a file or dir to `target-path` by `copy` (the default) or `symlink`.
  - The source is one of `local-source-path` (on this host, relative to the spec, links are absolute), `relative-source-path` (written as is, relative to the target) or `source-body` (inline content).
  - A list of sources makes `target-path` a directory, with one entry per basename; other entries in it are left alone.
  - A matching target is `ok`, a differing one is `diff`.
- **`step`** runs `cmd`, `cmd-path`, `exec-sh-code` or `exec-py-code` on the target, or on this host with `where: local`. Without `skip-if` it runs on every raise. `artifacts` asserts or pulls outputs.
- **`package`** installs a package: `system: brew | apt | pip3 | uv`, plus `name`, optional `version` and `venv-path`.
- **`repo`** clones `git-source` to `target-path`, re-points `origin` when the URL changes, and supports optional `submodules`.

**Per-environment sections.** Top-level fields are the `default` tier. An asset with env sections is `n/a` on envs that match no section, unless it has top-level fields or a `default` section. A bodyless section (`ssh:`) makes the asset a no-op there.

**`skip-if`.** The asset's own check runs first. If it already passes, the asset is `ok`. Otherwise `skip-if` exit code 0 also means `ok`, and anything else means `fix`.

**Actions.** Shell or Python code is run for its result.
- A falsy result (`None`, `0`, `False`, `[]`) is success. An `int` is the exit code, and an exception is a failure.
- Forms: `exec-sh-code` / `exec-py-code`, `skip-if__exec-py-code`, `hooks: { post__exec-sh-code: ... }`.

**Exec helpers.** `exec:` adds helpers (`py-body`, `py-path`, `sh-body`, `sh-path`, `py-venv` + `py-dependencies`) at file, env or asset level. A more specific tier overrides a Python function with the same name and signature.

All fields:

```yaml
assets:
  <name>:
    type: path | step | package | repo
    tag: <name> | [<name>, ...]
    skip-if: <cmd>                     # or skip-if__exec-sh-code / skip-if__exec-py-code
    where: local | target              # default: target
    cwd: <path>                        # default: the workdir
    timeout: <n>s|m|h                  # default: 1h
    runtime: main-process | sub-process
    log: stdout | 'file:<path>' | [stdout, 'file:<path>'] | no   # failures are always shown
    hooks: { pre: { cmd: ... }, post: { cmd: ... } }             # only around a fix
    vars: { <name>: <value> }
    secrets: [<NAME>]
    exec: { py-body | py-path | sh-body | sh-path: ..., py-venv: <path>, py-dependencies: [...] }
    ai-hint: <description for the generated ai skill>

    # path
    target-path: <path>
    local-source-path | relative-source-path: <path> | [<path>, ...]
    source-body: <content>
    delivery-method: copy | symlink

    # step
    cmd: <shell> | cmd-path: <file> | exec-sh-code: ... | exec-py-code: ...
    artifacts:
      - <path>                         # must exist
      - <path>: { pull: yes, local-pull-path: <p>, include: [...], exclude: [...],
                  critical: yes|no, max_size: 100M }

    # package
    system: brew | apt | pip3 | uv
    name: <name>
    version: ==<ver> | >=<ver>
    venv-path: <path>

    # repo
    git-source: <url>
    submodules: yes | no

    environments:
      default: { ... }
      local: { Darwin: { ... }, Linux: { ... } }
      <env-type> | <env-name>: { ... }   # bodyless = no-op there
```

Deprecated aliases still parse: `type: cmd`, `copy:`, `source-git`, `source-path`, `package-*`, and env sections placed directly under the asset.

## 3. Run

```bash
python3 resurrectool.py init     # once: creates .venv (pyyaml) and the ./resurrectool launcher
./resurrectool raise --assets spec.yaml
```

### raise

```
--assets FILE         spec file; repeatable, processed in order
--steps ID|tag:X ...  exact asset IDs / tags, in this order (replaces default-steps)
--env NAME[,NAME]     declared envs; several -> a per-env report matrix (replaces default-envs)
--host [USER@]HOST    ssh target
--container NAME      docker target
--container-user USER
-D NAME:VALUE         set a var; repeatable
--workdir DIR         local workdir (default: cwd)
--remote-workdir DIR  ssh workdir (default: the local path)
--artifacts DIR       staging root (default /tmp/resurrectool/artifacts)
-y, --yes             answer yes to every prompt
--force-yeah          allow replacing differing state (diff)
--keep-docker-on-exit keep containers resurrectool started
--plan                offline preview: no probes, commands or effects
--check               probes, checks and skip-if only; exit 1 unless everything is ok
```

**Report states.** `ok`, `fix` (missing, can create), `diff` (differs, needs `--force-yeah`), `err`, `shdw` (target claimed by an earlier asset), `n/a`.

**Selection.**
- `--steps` takes exact IDs: no prefixes and no dependency expansion. `--steps a,b` and `--steps a b` both select two assets.
- Per target, all selected checks run first, then a barrier across targets, then the fixes in selection order.
- Targets run in parallel.

**`--plan`.** Shows targets, the selection and literal command templates. It never shows var values. Remote platforms are shown as unknown, with both Linux and Darwin variants.

```bash
./resurrectool raise --assets spec.yaml --plan
./resurrectool raise --assets spec.yaml --steps build smoke -y
./resurrectool raise --assets spec.yaml --env vm,builder --check
```

### ai

Generates one inventory skill, `resurrectool`, from every `--assets` file and its comments. It covers how to run the tool, configs, envs, steps, vars and canonical commands. A var's meaning is the comment above it plus its inline comment. Assets with `ai-hint` go into an "Asset locations" table.

```
ai plan   --assets FILE [...] [-D NAME:VALUE]        # print the skill
ai doctor --assets FILE [...] [-D NAME:VALUE] [-y]   # install it (claude, codex, opencode)
```

An optional top-level block per file adds to the skill:

```yaml
ai-skill:
  title: <section title>           # default: the spec's dir name
  about: <one line>                # default: first paragraph of the header comment
  keywords: [<word>, ...]          # trigger words
  commands: { <label>: <raise args> }
  notes: <markdown>
```

### selftest

Runs the unit tests in `tests/`. `--with-samples` also runs every sample.

## 4. Samples

A sample is a `samples/<dir>/` with:
- `assets.yaml`, the sample itself; its header says what it shows and how to run it by hand.
- `README.yaml`, its launcher: clean start, raise, `--check`, teardown.

```bash
cd samples/01-local-tour && ../../resurrectool raise --assets README.yaml -y
```

`selftest --with-samples` runs every `samples/<dir>/` that has a `README.yaml`, as `raise --assets README.yaml -y` from that dir. No names are hard-coded.

| sample | needs | shows |
|---|---|---|
| `01-local-tour` | nothing | vars tiers, platform refinements, tags, path copy / symlink / list / inline body, sh and py actions, exec helpers, hooks, log files, artifacts |
| `02-local-docker` | docker | compose env with a Dockerfile and host-uid()/host-gid(), default-envs, package, repo, delivery into a container, `where: local` |
| `03-ninja-multi-env` | docker, network | one spec, four build shapes (local, container, ssh worker, docker on an ssh worker) as a per-env matrix |

Samples use `/tmp/resurrectool/samples/` and containers named `resurrectool-sample-*`.
