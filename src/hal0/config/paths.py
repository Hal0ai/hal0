"""FHS-aligned path resolver for hal0.

All filesystem paths used by hal0 flow through this module.  The
HAL0_HOME environment variable overrides all roots for dev installs and
integration tests.

FHS layout (when HAL0_HOME is unset):
    /usr/lib/hal0/current/    — code (symlink to versioned dir)
    /etc/hal0/                — user-editable config (preserved on update)
    /var/lib/hal0/            — mutable runtime state (preserved on update)
    /var/log/hal0/            — optional log files (journald is primary)

HAL0_HOME layout (when HAL0_HOME=/some/path):
    $HAL0_HOME/usr-lib/       — code root
    $HAL0_HOME/etc/           — config root
    $HAL0_HOME/var-lib/       — state root
    $HAL0_HOME/var-log/       — log root

Port target: haloai lib/paths.py (adapted for hal0's FHS layout).
See PLAN.md §2 (filesystem layout) and PLAN.md §3 (module port plan).
"""

from __future__ import annotations

import os
from pathlib import Path


def _hal0_home() -> Path | None:
    """Return the HAL0_HOME override path, or None if unset."""
    val = os.environ.get("HAL0_HOME", "").strip()
    return Path(val) if val else None


def usr_lib() -> Path:
    """Return the hal0 code root.

    FHS: /usr/lib/hal0/current  (the current symlink)
    HAL0_HOME: $HAL0_HOME/usr-lib/hal0/current
    """
    home = _hal0_home()
    if home is not None:
        return home / "usr-lib" / "hal0" / "current"
    return Path("/usr/lib/hal0/current")


def lib() -> Path:
    """Return the hal0 shipped-tree root (the whole ``/usr/lib/hal0`` dir).

    Distinct from :func:`usr_lib` (which returns the ``current`` version
    symlink): this is the PARENT that also holds every versioned release dir,
    the ``bin/`` wrapper seams (``hal0-agentenv``, ``hal0-benchctl``,
    ``hal0-systemctl``), and the guards/hooks/bench trees — the whole
    read-only, root-owned shipped surface (P3-perms, ``OwnershipStore``).

    FHS: /usr/lib/hal0
    HAL0_HOME: $HAL0_HOME/usr-lib/hal0
    """
    home = _hal0_home()
    if home is not None:
        return home / "usr-lib" / "hal0"
    return Path("/usr/lib/hal0")


def etc() -> Path:
    """Return the hal0 config root (/etc/hal0 or $HAL0_HOME/etc/hal0).

    Files under this path are preserved across updates and uninstall
    (unless --purge is passed).
    """
    home = _hal0_home()
    if home is not None:
        return home / "etc" / "hal0"
    return Path("/etc/hal0")


#: The one permission mode ``api.env`` is written at, by every writer (#1466).
#:
#: ``api.env`` is the systemd ``EnvironmentFile=`` for ``hal0-api``. It carries
#: provider credentials, operator-set secrets, and — after a rotation — the
#: ``HAL0_ADMIN_KEY`` / ``HAL0_CLIENT_KEY`` auth keys. It had FOUR writers with
#: three different opinions (installer 0644, ``_env_store`` 0600,
#: ``service_identity`` 0640, ``install/perms`` 0644), so on a real box the
#: strictest one always lost: the perms engine and every installer re-run
#: flattened it back to world-readable while it held live tokens.
#:
#: 0600, not 0640: systemd reads ``EnvironmentFile=`` as the service manager
#: (root) before dropping privileges, and the CLI reads it as root or as the
#: service user, so nothing needs the group bit — and a group-readable file
#: becomes world-readable the moment a second account joins the group.
API_ENV_MODE = 0o600

#: Mode for ``/etc/hal0/upstreams.toml``.
#:
#: The file carries no credential *values* (``auth_value_env`` names a variable
#: the upstream registry resolves from the environment at request time), but the
#: provider/endpoint inventory it does carry is not public information — ADR-0002
#: dropped it from 0644. 0640, not 0600: every consumer is ``hal0`` or root, and
#: the group bit keeps an operator added to the ``hal0`` group able to read it.
#:
#: One constant, two writers: :mod:`hal0.install.perms` converges it and
#: :func:`hal0.config.loader.save_upstreams_config` applies it on every atomic
#: rewrite. api.env earned its comment above by having four disagreeing writers;
#: this one starts with one number.
UPSTREAMS_TOML_MODE = 0o640


def api_env() -> Path:
    """Return the api.env path (/etc/hal0/api.env or the HAL0_HOME sandbox).

    The systemd ``EnvironmentFile=`` for ``hal0-api``. Written at
    :data:`API_ENV_MODE` by every writer — see that constant for why it had
    four of them.
    """
    return etc() / "api.env"


def var_lib() -> Path:
    """Return the hal0 runtime state root (/var/lib/hal0 or $HAL0_HOME/var-lib/hal0).

    Preserved across updates.  Survives the default (conservative) uninstall.
    """
    home = _hal0_home()
    if home is not None:
        return home / "var-lib" / "hal0"
    return Path("/var/lib/hal0")


def var_log() -> Path:
    """Return the hal0 log directory (/var/log/hal0 or $HAL0_HOME/var-log/hal0).

    journald is the primary log sink; this directory is for optional
    supplementary files (e.g. installer transcript).
    """
    home = _hal0_home()
    if home is not None:
        return home / "var-log" / "hal0"
    return Path("/var/log/hal0")


# ── Derived paths ──────────────────────────────────────────────────────────────
# These functions build on the four roots above.  Using functions (rather than
# module-level constants) means HAL0_HOME changes during tests are always
# reflected.


def slots_config_dir() -> Path:
    """Return the slot config directory (/etc/hal0/slots/)."""
    return etc() / "slots"


def slot_path_component(name: str | int) -> str:
    """Return *name* if it is one path component, else refuse it.

    Every slot file and directory is ``<base>/<name>...``. A name that is
    empty, ``.`` or ``..``, or that carries a ``/`` or a NUL, would put that
    path somewhere other than ``<base>``, so it is refused here, where the
    path is built, whatever the caller checked before. This is not the slot
    name rule (:func:`hal0.slots.naming.is_valid_slot_name`): a slot stored
    under a name that breaks the rule, but stays inside, still resolves, so it
    still lists and deletes.
    """
    if isinstance(name, int) and not isinstance(name, bool):
        name = str(name)  # an id-keyed slot's numeric stem
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\x00" in name:
        from hal0.errors import BadRequest

        raise BadRequest(
            f"slot name {name!r} is not usable as a file name",
            code="slot.invalid_name",
            details={"slot": name},
        )
    return name


def slot_path_inside(base: Path, path: Path) -> Path:
    """Return *path* if, resolved, it is still inside *base*; else refuse it.

    The component check keeps a name from naming another place; this keeps a
    symbolic link planted inside the slots directory from leading a read or a
    write somewhere else. Both sides are resolved, so a slots directory that is
    itself a link is fine.
    """
    resolved = Path(os.path.realpath(path))
    root = Path(os.path.realpath(base))
    if resolved != root and root not in resolved.parents:
        from hal0.errors import BadRequest

        raise BadRequest(
            f"slot path {str(path)!r} resolves outside {str(base)!r}",
            code="slot.path_outside",
            details={"path": str(path)},
        )
    return path


def slot_config_file(name: str | int) -> Path:
    """Return a slot's config path (/etc/hal0/slots/<name>.toml), never outside it."""
    base = slots_config_dir()
    return slot_path_inside(base, base / f"{slot_path_component(name)}.toml")


def registry_dir() -> Path:
    """Return the model registry directory (/var/lib/hal0/registry/)."""
    return var_lib() / "registry"


def model_tombstones_path() -> Path:
    """Return the ignored-model-paths file (/var/lib/hal0/registry/ignored-paths.json).

    Resolved paths the discovery scan must never re-register: written when an
    operator deletes a model but its files stay on disk (see
    :mod:`hal0.registry.tombstones` and ADR-0026).
    """
    return registry_dir() / "ignored-paths.json"


def agents_config_dir() -> Path:
    """Return the per-agent allow-list config directory.

    Each bundled or user-added agent gets one TOML at
    ``/etc/hal0/agents/<name>.toml`` carrying its workspace path,
    enabled MCP servers, per-server auth, and the three-tier tool
    classification (allow / gated / blocked).
    """
    return etc() / "agents"


def agent_workspace_dir(agent_name: str) -> Path:
    """Return the filesystem sandbox root for a bundled agent.

    The agent driver chroots/bind-mounts the agent process
    to this path; writes outside require approval. Each agent
    gets its own subtree so a malicious / buggy agent can't poke at
    another's workspace.
    """
    return var_lib() / "agents" / agent_name / "workspace"


def models_dir() -> Path:
    """Return the default model cache directory (/var/lib/hal0/models/)."""
    return var_lib() / "models"


def activity_db() -> Path:
    """Return the durable activity/audit store path (/var/lib/hal0/activity.db).

    SQLite file (plus its -wal/-shm siblings) holding the audit trail of
    every config-mutating user action and system state change. Preserved
    across updates like the rest of ``var_lib()``. Under HAL0_HOME it lands
    in the tmp tree, so tests are auto-isolated.
    """
    return var_lib() / "activity.db"


def db_path() -> Path:
    """Return the primary hal0 SQLite database path (/var/lib/hal0/hal0.db).

    The ``db/`` foundation's single embedded-DB substrate (see
    ``hal0.db.connection``): the model registry (ML-1), and later
    PortAuthority/metrics/runtime-state tables, all live in this one file.
    Same Runtime tier as :func:`activity_db` — preserved across updates and
    survives the default (conservative) uninstall. Under HAL0_HOME it lands in the
    tmp tree, so tests are auto-isolated.
    """
    return var_lib() / "hal0.db"


def plugin_health_path() -> Path:
    """Where the last plugin health report of each agent is kept (#4639).

    FHS:       /var/lib/hal0/plugin-health.json
    HAL0_HOME: $HAL0_HOME/var/lib/hal0/plugin-health.json
    """
    return var_lib() / "plugin-health.json"


def bridge_db() -> Path:
    """Return the agent-bridge store path (/var/lib/hal0/bridge.db).

    A separate SQLite file from :func:`db_path` because it holds credential
    hashes (bridge client keys) and the text of delegated runs, so it is kept
    owner/group-only at 0600, while ``hal0.db`` is world-readable 0644. See
    ADR-0043. Preserved across updates like the rest of ``var_lib()``; under
    HAL0_HOME it lands in the tmp tree, so tests are auto-isolated.
    """
    return var_lib() / "bridge.db"


def approval_socket() -> Path:
    """Return the root CLI's approval decision socket (/var/lib/hal0/approvals.sock).

    Under ``var_lib()`` rather than ``/run/hal0``: only ``hal0-agent@`` declares
    that runtime directory, so a box without an agent would have no place to bind
    it, and an update does not rewrite the API unit. See ADR-0048. Under HAL0_HOME
    it lands in the tmp tree, so tests are auto-isolated.
    """
    return var_lib() / "approvals.sock"


#: Conventional external model-store mount and the historic default for slot
#: container bind-mounts. Most hal0 deployments target an NFS / fast-disk
#: mount here; overridable per-install via ``[models].store`` or the
#: ``HAL0_MODEL_STORE`` env var (see :func:`model_store_root`).
DEFAULT_MODEL_STORE = "/mnt/ai-models"

#: ``statfs.f_type`` magic for an NFS mount (``NFS_SUPER_MAGIC``). A Quadlet
#: ``Volume=`` on an NFS source must OMIT the SELinux ``:z``/``:Z`` relabel —
#: ``chcon`` is ENOTSUP on NFS and podman aborts the bind (rework §23.3).
_NFS_SUPER_MAGIC = 0x6969


def is_nfs(path: str | Path) -> bool:
    """Return True iff *path* lives on an NFS mount.

    Used by :meth:`hal0.providers.base.Mount.render_quadlet` to decide whether a
    slot bind mount may carry the SELinux ``:z`` relabel — NFS can't be
    relabelled (``chcon`` → ENOTSUP), and podman refuses the bind if we ask.

    Resolves the longest ``/proc/mounts`` prefix covering *path* and checks its
    filesystem type (``nfs`` / ``nfs4``). Fail-soft to ``False`` (assume a
    relabel-capable local FS) on any error: a missing/unreadable ``/proc/mounts``
    (non-Linux, CI, container-in-container) must never be the thing that decides
    a mount is NFS. Walking ``/proc/mounts`` rather than issuing the raw
    ``statfs(2)`` (which Python's stdlib doesn't expose without ctypes) keeps the
    check dependency-free and unit-testable, and matches ``f_type == 0x6969``
    for every real NFS mount.
    """
    try:
        target = os.path.realpath(str(path))
    except OSError:
        return False
    best_prefix = ""
    best_fstype = ""
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point, fstype = parts[1], parts[2]
                # Longest mount point that is a path-prefix of target wins.
                if (
                    target == mount_point or target.startswith(mount_point.rstrip("/") + "/")
                ) and len(mount_point) >= len(best_prefix):
                    best_prefix = mount_point
                    best_fstype = fstype
    except OSError:
        return False
    return best_fstype.startswith("nfs")


def model_store_root() -> str:
    """Resolve the model-store directory that slot containers bind-mount.

    THIN SHIM (ML-3 / plan §7.1e) delegating to
    :func:`hal0.config.store.store_root` — the ONE resolver now shared,
    identically, by every reader (this function; provider container mounts)
    AND every writer (the pull engine). Historically this function and
    ``registry.pull._pull_root()`` had different precedence and different
    fallback defaults (``/mnt/ai-models`` here vs ``models_dir()`` there),
    which let a pull land where the container's read-only mount didn't
    reach — the "🔴 dual-resolver store trap" (plan §7.1e defect #1). That
    divergence is gone: both now call :func:`hal0.config.store.store_root`.

    NOTE the default fallback CHANGED as part of that fix: it used to be
    :data:`DEFAULT_MODEL_STORE` (``/mnt/ai-models``); it is now
    ``paths.models_dir()`` (``/var/lib/hal0/models``), matching the write
    side. :data:`DEFAULT_MODEL_STORE` is kept only as the conventional/
    historic constant a few call sites still reference.

    Kept as a ``str``-returning function (not repointed to return a
    ``Path``) for signature compatibility with the ~dozen existing callers.
    """
    from hal0.config.store import store_root

    return str(store_root())


def _covers(ancestor: str, descendant: str) -> bool:
    """True iff *ancestor* is *descendant* or a path-ancestor of it.

    Purely lexical (``normpath`` + component compare) — no symlink resolution,
    so an identical-path bind mount stays identical-path. ``/a`` covers ``/a``
    and ``/a/b`` but not ``/ab``.
    """
    a = os.path.normpath(str(ancestor))
    d = os.path.normpath(str(descendant))
    if a == d:
        return True
    try:
        Path(d).relative_to(Path(a))
        return True
    except ValueError:
        return False


def model_mount_roots() -> list[str]:
    """Model-store roots a slot container must bind-mount, deduped.

    The renderer historically mounted only :func:`model_store_root` (the
    effective ``[models].store``). But registry file paths are absolute and can
    live under ``[models].pull_root`` — a *distinct* external tree (e.g.
    ``/mnt/ai-models``) — even when ``store`` points elsewhere. Mounting only
    ``store`` then leaves the model file unreachable in-container and the slot
    flaps ``error``↔``warming`` (rework O25). This returns every configured
    model root (effective store + ``pull_root``) so both are reachable.

    Deduped lexically: an exact duplicate, or a root nested under another kept
    root, collapses to the covering ancestor — ``store==pull_root`` renders ONE
    mount, and a nested pair renders only the outer root.
    """
    roots: list[str] = [model_store_root()]
    try:
        from hal0.config.loader import load_hal0_config

        pull_root = (load_hal0_config().models.pull_root or "").strip()
        if pull_root:
            roots.append(pull_root)
    except Exception:
        pass

    # Normalise + exact-dedup, order-preserving (normpath collapses trailing
    # slashes so a mutual-cover tie between "/a" and "/a/" can't drop both).
    seen: list[str] = []
    for r in roots:
        s = str(r).strip()
        if not s:
            continue
        s = os.path.normpath(s)
        if s not in seen:
            seen.append(s)

    # Drop any root covered by a *different* kept root (equal or nested).
    result: list[str] = []
    for r in seen:
        if any(other != r and _covers(other, r) for other in seen):
            continue
        result.append(r)
    return result


def model_roots() -> list[str]:
    """Every directory hal0 manages model files in, from configuration only.

    The effective store (:func:`model_store_root`), ``[models].pull_root`` and
    each ``[models].roots`` entry the scan walks, normalised, absolute only,
    order-preserving, and deduped only when two are the same path. Unlike
    :func:`model_mount_roots`, a root nested under another is kept: it may be a
    link to somewhere else, and containment is decided on real paths.
    """
    roots = [model_store_root()]
    try:
        from hal0.config.loader import load_hal0_config

        models = load_hal0_config().models
        if (models.pull_root or "").strip():
            roots.append(models.pull_root)
        roots.extend(str(r) for r in (models.roots or []))
    except Exception:
        pass
    result: list[str] = []
    for r in roots:
        s = str(r).strip()
        if not s:
            continue
        s = os.path.normpath(os.path.expanduser(s))
        if os.path.isabs(s) and s not in result:
            result.append(s)
    return result


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def inside_model_roots(path: str | os.PathLike[str], roots: list[str] | None = None) -> str | None:
    """The real path of ``path`` when it lies inside a model root, else ``None``.

    ``path`` is a ``str`` or a path-like object whose path is a ``str``; any
    other value (``bytes`` included) is outside. ``~`` is not expanded: a path
    starting with ``~`` is relative, and a relative path is outside. ``roots``
    defaults to :func:`model_roots`. Inside means:

    * first, from the text alone: the absolute, normalised path is a root or
      below one, either as configured or as the root's real path (a store that
      is a link to a data disk records its models under the disk's path). A
      path under neither is refused without being looked up on disk; only the
      roots are resolved;
    * then, once links are resolved: the path's real path is a root's real path
      or below it, so a link inside a root that leads elsewhere is refused.

    The value returned is the path that was checked: its real path, with no
    link left in it. Callers open, read or register that value, never the
    string they were given, so the decision and the use are about one file.
    ``..`` is folded by text before links are resolved, so ``store/linkdir/../x``
    is decided, and returned, as ``store/x``; that is safe only because callers
    use the returned value. A path that does not exist yet is checked through
    its existing parent; a link loop, or a component that cannot be looked up,
    is outside.
    """
    roots = model_roots() if roots is None else roots
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    if not os.path.isabs(raw):
        return None
    candidate = os.path.normpath(raw)
    if candidate.startswith("//"):  # POSIX keeps a leading "//"; on Linux it is "/"
        candidate = "/" + candidate.lstrip("/")
    configured = [os.path.normpath(r) for r in roots if os.path.isabs(r)]
    real_roots = [os.path.realpath(r) for r in configured]
    if not any(_within(candidate, r) for r in configured + real_roots):
        return None
    try:
        real = os.path.realpath(candidate, strict=True)
    except FileNotFoundError:  # not there yet: checked through its existing parent
        real = os.path.realpath(candidate)
    except OSError:  # a link loop, or a component that cannot be looked up
        return None
    if any(_within(real, r) for r in real_roots):
        return real
    return None


def default_flm_models_dir() -> str:
    """Return FLM's default model cache (/var/lib/hal0/.config/flm/models).

    The FLM binary hardcodes ``~/.config/flm/models`` (not configurable in
    FLM itself); the hal0 service HOME is ``var_lib()``, so this is both the
    default store and the in-container mount target for NPU slots.
    """
    return str(var_lib() / ".config" / "flm" / "models")


def flm_models_dir() -> str:
    """Resolve the FLM (NPU) model-store directory.

    Single source of truth shared by the FLM container mount, the host
    ``flm`` probe/pull bookkeeping, and the installer, so the directory the
    NPU slot bind-mounts can never drift from where pulls land. Precedence
    mirrors :func:`model_store_root`:

      1. ``HAL0_FLM_MODELS_DIR`` env var — explicit operator / CI override,
      2. ``[models].flm_store`` from hal0.toml — the persistent, settings-
         editable field (``ModelsConfig.flm_store``),
      3. :func:`default_flm_models_dir` — FLM's own ``~/.config/flm/models``
         cache under the hal0 service HOME.

    Operators relocating the store off the root filesystem (e.g. onto
    ``/mnt/ai-models/flm/models``) should prefer the TOML field: unlike the
    env var it survives api.env rewrites and shows up in config tooling.
    Config is read lazily so provider code can call this without an import
    cycle, degrading to the default during early bootstrap.
    """
    env = os.environ.get("HAL0_FLM_MODELS_DIR", "").strip()
    if env:
        return env
    try:
        from hal0.config.loader import load_hal0_config

        store = (load_hal0_config().models.flm_store or "").strip()
        if store:
            return store
    except Exception:
        pass
    return default_flm_models_dir()


def slot_data_dir(slot_name: str | int) -> Path:
    """Return the per-slot working directory (/var/lib/hal0/slots/<name>/), never outside it."""
    base = var_lib() / "slots"
    return slot_path_inside(base, base / slot_path_component(slot_name))


def slot_state_file(slot_name: str | int) -> Path:
    """Return a slot's state file (/var/lib/hal0/slots/<name>/state.json).

    The file itself is resolved and compared too, so a link planted at
    ``<dir>/state.json`` is not followed for a read or a write.
    """
    base = var_lib() / "slots"
    return slot_path_inside(base, slot_data_dir(slot_name) / "state.json")


def openwebui_data_dir() -> Path:
    """Return the OpenWebUI state directory (/var/lib/hal0/openwebui/)."""
    return var_lib() / "openwebui"


def hardware_json() -> Path:
    """Return the hardware probe result path (/etc/hal0/hardware.json)."""
    return etc() / "hardware.json"


def hal0_toml() -> Path:
    """Return the top-level config file path (/etc/hal0/hal0.toml)."""
    return etc() / "hal0.toml"


def first_run_lock() -> Path:
    """Return the first-run claim lockfile path.

    The lockfile is dropped by ``installer/install.sh`` on a fresh
    install and contains a single-use OTP (UUID hex) that the wizard
    presents back to the API to claim ownership before any password is
    set. Once the wizard finishes and the operator's password is set,
    the auth surface uses cookies + Bearer tokens and the lockfile is
    deleted.

    Location: ``$HAL0_HOME/var-lib/hal0/.first-run.lock`` (or
    ``/var/lib/hal0/.first-run.lock`` in production). Lives alongside
    ``.first_run_done`` so a single ``rm -rf /var/lib/hal0`` clears
    both. Mode 0600 — the OTP is the key to first-run claim, so it
    must not be world-readable.

    See FINDINGS.md §28 (lockfile consumption) and §36 (the auth-on-
    by-default flip this lockfile bridges).
    """
    return var_lib() / ".first-run.lock"


def profiles_toml() -> Path:
    """Return the profile catalog path (/etc/hal0/profiles.toml).

    The file is optional — :func:`hal0.config.loader.load_profiles_config`
    returns the built-in seed profiles when it is absent.

    FHS:       /etc/hal0/profiles.toml
    HAL0_HOME: $HAL0_HOME/etc/hal0/profiles.toml
    """
    return etc() / "profiles.toml"


def stacks_toml() -> Path:
    """Return the stack catalog path (/etc/hal0/stacks.toml).

    The file is optional and holds operator stacks only — the seed stacks are
    virtual, overlaid from code on every
    :func:`hal0.config.loader.load_stacks_config` and never written.

    FHS:       /etc/hal0/stacks.toml
    HAL0_HOME: $HAL0_HOME/etc/hal0/stacks.toml
    """
    return etc() / "stacks.toml"


def stacks_state_path() -> Path:
    """Return the active-stack pointer path (/var/lib/hal0/stacks/state.json).

    Records which stack is currently applied + a content hash for drift
    detection. HAL0_HOME-aware via :func:`var_lib`.
    """
    return var_lib() / "stacks" / "state.json"


def manifest_json() -> Path:
    """Return the release manifest path.

    The manifest carries the runner-image pin table (``runners``); the
    reader, :func:`hal0.runners.pins.manifest_path`, prefers the copy that
    ships with the running code and falls back to this path.

    FHS:        /etc/hal0/manifest.json
    HAL0_HOME:  $HAL0_HOME/etc/hal0/manifest.json
    """
    return etc() / "manifest.json"
