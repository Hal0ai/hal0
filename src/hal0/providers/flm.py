"""FLMProvider — AMD NPU (XDNA2) inference backend.

FLM (Flexible Language Model) targets the AMD Strix Halo NPU. Optional —
only loaded on hardware where the NPU driver is present and the FLM
binary tree + toolbox image are available.

Capabilities: chat, embed, ASR multiplexed on one NPU. A single
``flm serve <chat-tag> --embed 1 --asr 1`` process serves
``/v1/chat/completions`` + ``/v1/embeddings`` + ``/v1/audio/transcriptions``
against three different models simultaneously (embed-gemma + whisper-v3
+ the chat tag). The NPU serializes execution, so multiprocess FLM
provides no parallelism gain — port the single-multiplex design from
haloai's lib/providers/flm.py.

# Hybrid container packaging:
#   - Image: hal0-runner-flm carries Ubuntu 24.04 + ffmpeg + libxrt-npu2
#     + libboost-program-options. Freely redistributable, ~250 MB.
#   - Host: FLM binary tree (bin/, lib/, share/, deps/) bind-mounted in
#     at the SAME absolute path inside the container so that
#     ``bin/xclbins -> /mnt/ai-models/flm-ubuntu/share/flm/xclbins``
#     (an absolute symlink) still resolves. Discovered while
#     containerising on haloai 2026-05-15.
#   - Models: FLM's own cache dir (``~/.config/flm/models/``) bind-mounted
#     to a hal0-managed dir so model downloads persist across container
#     restarts.
# See docs/handoff-2026-05-15-autonomous.md for the test that proved
# this layout (Validate / serve / embed all succeeded; chat is blocked
# only by whoever currently holds the NPU's hardware context, not by
# anything container-side).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any

import httpx

from hal0.errors import Hal0Error
from hal0.http_client import async_client
from hal0.providers.base import Mount, Provider, RuntimeLaunchPlan

# ── Toolbox image ─────────────────────────────────────────────────────────────
# ── On-disk layout ────────────────────────────────────────────────────────────
# The toolbox image is self-contained: it bundles FLM at /opt/fastflowlm/
# (binary, libs, xclbins, share assets) and symlinks /usr/local/bin/flm
# at the binary. ENTRYPOINT runs the in-image flm via tini, so the
# container_spec only supplies the subcommand + args.
#
# Two distinct FLM install roots — kept clearly named so they never get
# confused again:
#   * _CONTAINER_FLM_ROOT — where the toolbox IMAGE bundles FLM (binary, libs,
#     xclbins, share assets). Used only to build the container's env
#     (FLM_CONFIG_PATH / LD_LIBRARY_PATH) in container_spec().
#   * _NATIVE_FLM_ROOT — where a HOST/native FLM tree lives for the non-
#     container fallback path used by start_cmd() (native systemd runs, tests,
#     debug shells). Container runs never reference it.
_CONTAINER_FLM_ROOT = "/opt/fastflowlm"
_NATIVE_FLM_ROOT = "/opt/hal0/flm-ubuntu"
# The in-image flm binary (``podman exec`` bypasses the image ENTRYPOINT).
_CONTAINER_FLM_BIN = f"{_CONTAINER_FLM_ROOT}/bin/flm"
# Where FLM reads its model cache inside the image: the image runs as the
# non-root ``hal0`` user (uid 1000, HOME=/var/lib/hal0) and FLM hardcodes
# ~/.config/flm/models. The serving slot mounts the store here. The one-shot
# ``flm pull`` / ``flm list`` containers (hal0-flmctl, #2993) run as the hal0
# account's uid, which cannot enter this 0700 HOME, so they get a tmpfs HOME
# and mount the store at the same ``.config/flm/models`` path under it.
_CONTAINER_FLM_MODELS = "/var/lib/hal0/.config/flm/models"
# Container env for every FLM container: the serving slot and the one-shot
# CLI containers (installer/wrappers/hal0-flmctl spells the same two values).
# Podman ``--env LD_LIBRARY_PATH=...`` REPLACES the image ENV set by the
# Dockerfile rather than augmenting it, so every path is spelled out:
# libxrt_coreutil.so.2 (XRT runtime) and the FLM libs (libllama_npu.so &c,
# dlopen'd when models load) both need to be findable; missing either crashes
# /usr/local/bin/flm at startup before main().
_CONTAINER_FLM_ENV = {
    "FLM_CONFIG_PATH": f"{_CONTAINER_FLM_ROOT}/share/flm/model_list.json",
    "LD_LIBRARY_PATH": f"{_CONTAINER_FLM_ROOT}/lib:/opt/xilinx/xrt/lib:/usr/lib/x86_64-linux-gnu",
}
# FLM's per-user model cache default lives in config.paths.default_flm_models_dir
# (bind-mounted writable so `flm pull` downloads survive container restarts).
# FLM hardcodes ~/.config/flm/models as its model cache. The container runs
# as the hal0 user with HOME=/var/lib/hal0, so the cache resolves to this
# path. The host source must be the SAME directory the host flm binary uses,
# otherwise flm reports every model as not-installed and hides them from
# the dashboard.

# ── Host FLM (validate + catalogue fallback) ───────────────────────────────────
# ``flm pull`` and ``flm list`` run inside the flm runner image the NPU slot
# serves with (:mod:`hal0.providers.flm_cli`, #2993, ADR-0036), so the host
# FastFlowLM .deb no longer decides which weights land in the store. The host
# binary is still used for ``flm validate`` (the setup-time NPU gate, which runs
# before any runner image is pulled) and as the labelled last-resort catalogue
# fallback when no route into the image answers.
#
# Run as the `hal0` user with HOME=/var/lib/hal0 so flm resolves its real cache
# at ~/.config/flm/models. All three are env-overridable for dev/test.
_HOST_FLM_BIN = os.environ.get("HAL0_FLM_BIN", "/usr/bin/flm")
_HOST_FLM_HOME = os.environ.get("HAL0_FLM_HOME", "/var/lib/hal0")
_HOST_FLM_USER = os.environ.get("HAL0_FLM_USER", "hal0")
# Real FLM cache (HOME/.config/flm/models), relocatable via [models].flm_store
# or HAL0_FLM_MODELS_DIR. Resolved lazily (not at import) so a TOML edit or a
# settings change is honoured without an api restart — the historic module-
# level constant froze the env var at import time and silently ignored config.


def _host_flm_models_dir() -> str:
    """FLM model store for probe/pull bookkeeping and the container mount.

    Delegates to :func:`hal0.config.paths.flm_models_dir` (env var >
    ``[models].flm_store`` > FLM's default HOME cache) so every consumer —
    serving container bind-mount, pull bookkeeping, installer — agrees on
    one directory.
    """
    from hal0.config import paths as _cfg_paths

    return _cfg_paths.flm_models_dir()


# uid the FLM toolbox container runs as — fixed by the image, NOT the host
# hal0 user's uid (an LXC host commonly maps hal0 to a different uid, which
# is exactly how a chown-hal0:hal0 store dir ends up unwritable for the
# container and `flm pull` dies with Permission denied on subdir creation).
_FLM_CONTAINER_UID = 1000


class FLMStoreLinkError(Hal0Error):
    """flm's hardcoded cache could not be pointed at the configured FLM store.

    Raised instead of letting a host ``flm pull`` continue into
    ``$HOME/.config/flm/models`` while the NPU slot mounts ``[models].flm_store``
    (#2446): that pull reports success and the slot never sees the weights.
    """

    code = "model.flm_store_unlinked"
    status = 500


_FLM_STORE_REPAIR_HINT = "run `sudo hal0 doctor perms --fix` to repair ownership and relink"


def _ensure_flm_models_dir(path: str) -> None:
    """Best-effort create the FLM store so the bind-mount source exists.

    A missing source dir makes podman exit 125 (``statfs ... no such file or
    directory``) — the classic failure after a reboot when the store lives on
    a mount that wasn't there yet or was recreated empty. Called at spec
    build time; the rendered unit additionally orders after the backing
    mount and re-runs mkdir at ExecStartPre for the reboot path.

    When running as root, ownership is set to the container uid (1000) with
    the hal0 group and mode 2775 so both the in-container FLM (uid 1000) and
    host-side ``flm pull`` (hal0 user via group + setgid) can write. As the
    service user (hal0-api runs ``User=hal0``) it cannot chown, but it still
    re-asserts 2775 on a dir it owns: ``makedirs`` masks the mode with the
    unit's ``UMask=0022`` and drops the group-write bit (#2446). ``sudo hal0
    doctor perms --fix`` hands such a dir to uid 1000. Never raises: a failure
    here surfaces later as the slot health probe, or as
    :class:`FLMStoreLinkError` from :func:`ensure_host_flm_store_link`.
    """
    try:
        os.makedirs(path, mode=0o2775, exist_ok=True)
        if os.geteuid() == 0:
            import grp as _grp

            try:
                gid = _grp.getgrnam(_HOST_FLM_USER).gr_gid
            except KeyError:
                gid = _FLM_CONTAINER_UID
            os.chown(path, _FLM_CONTAINER_UID, gid)
            os.chmod(path, 0o2775)
        elif os.stat(path).st_uid == os.geteuid():
            os.chmod(path, 0o2775)
    except OSError:
        pass


def require_flm_store(store: str) -> None:
    """Create the FLM store if it is missing; raise if it still is not a directory.

    Run before anything that mounts or writes the store (a pull, the host-cache
    link), so a store that does not exist yet is created with the shape
    :func:`_ensure_flm_models_dir` gives it rather than failing later with a
    less helpful error. Raises :class:`FLMStoreLinkError` naming the command
    that creates it as root.
    """
    _ensure_flm_models_dir(store)
    if not os.path.isdir(store):
        raise FLMStoreLinkError(
            f"FLM store {store} does not exist and this user cannot create it. "
            f"Create it as root (install -d -o {_FLM_CONTAINER_UID} -g {_HOST_FLM_USER} "
            f"-m 2775 {store}) or point [models].flm_store at a writable path.",
            details={"store": store},
        )


#: Name endings of entries that are not finished model folders (downloads in
#: progress or abandoned). Hidden entries are skipped too.
_PARTIAL_SUFFIXES = (".part", ".partial", ".tmp", ".download", ".incomplete")


def _stat_link_target(path: str) -> os.stat_result:
    """``os.stat`` of a link's target: a seam so tests can raise any error.

    The caller decides which errors mean "absent". ``Path.is_dir()`` cannot be
    used for that: on Python 3.14 it returns False for every error, so a
    directory hal0 cannot reach would read as empty (#3480 review).
    """
    return os.stat(path)


def _folder_signature(folder: Path) -> frozenset[tuple[str, int]]:
    """A model folder's entries one level down, with each regular file's size.

    The cheap test for "the same model": the same names and the same file sizes
    one level down. Subdirectories count by name only. Raises ``OSError``.
    """
    import stat as _stat

    out: set[tuple[str, int]] = set()
    for entry in folder.iterdir():
        st = entry.lstat()
        out.add((entry.name, st.st_size if _stat.S_ISREG(st.st_mode) else -1))
    return frozenset(out)


def _model_folders(directory: Path) -> tuple[dict[str, frozenset[tuple[str, int]]], int]:
    """``({name: signature}, ignored)`` for the plausible model folders in ``directory``.

    A model folder is a directory whose name is not hidden and does not end like
    a partial download. A link with such a name counts too, by its link text,
    since it may lead to a model; it is never followed. Everything else is
    counted in ``ignored``. Raises ``OSError`` on any error listing or reading it.
    """
    import stat as _stat

    folders: dict[str, frozenset[tuple[str, int]]] = {}
    ignored = 0
    for child in directory.iterdir():
        name = child.name
        st = child.lstat()
        if name.startswith(".") or name.endswith(_PARTIAL_SUFFIXES) or name == "lost+found":
            ignored += 1
        elif _stat.S_ISLNK(st.st_mode):
            folders[name] = frozenset({("-> " + os.readlink(child), -2)})
        elif _stat.S_ISDIR(st.st_mode):
            folders[name] = _folder_signature(child)
        else:
            ignored += 1
    return folders, ignored


def _compare_with_store(other: Path, store: Path) -> dict[str, Any]:
    """How the model folders in ``other`` and in the FLM store differ.

    ``stranded``: folders in ``other`` the store lacks, or holds with different
    content (see :func:`_folder_signature`). ``store_only``: folders in the
    store that ``other`` lacks or holds differently, which pointing
    ``[models].flm_store`` at ``other`` would hide. ``ignored``: entries in
    ``other`` that are not model folders. Raises ``OSError`` on any error
    reading either side, except a store that does not exist yet.
    """
    theirs, ignored = _model_folders(other)
    try:
        ours, _ = _model_folders(store)
    except FileNotFoundError:
        ours = {}
    return {
        "stranded": sorted(n for n, sig in theirs.items() if ours.get(n) != sig),
        "store_only": sorted(n for n, sig in ours.items() if theirs.get(n) != sig),
        "ignored": ignored,
    }


def _printable(text: str) -> str:
    """``text`` with control characters (escape sequences, newlines) replaced by ``?``.

    Folder names and link texts come from directories the service account, or
    anyone who can write a shared mount, controls; they reach the terminal of
    whoever runs ``doctor perms`` as root.
    """
    import unicodedata

    return "".join("?" if unicodedata.category(ch) in ("Cc", "Cf") else ch for ch in text)


def _names(names: list[str]) -> str:
    shown = ", ".join(_printable(n) for n in names[:5])
    return shown + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _stranded_link_message(default: str, old_target: str, store: str, cmp: dict[str, Any]) -> str:
    stranded, store_only, ignored = cmp["stranded"], cmp["store_only"], cmp["ignored"]
    remedy_one = f"set [models].flm_store to {old_target} (no files move"
    if store_only:
        remedy_one += (
            f"; but {store} holds {len(store_only)} model folder(s) that {old_target} "
            f"lacks or holds differently ({_names(store_only)}), which that would hide"
        )
    remedy_one += ")"
    text = (
        f"{default} links to {old_target}, which holds {len(stranded)} model folder(s) "
        f"that the FLM store {store} lacks or holds differently: {_names(stranded)}. "
        f"The NPU slot reads only {store}, so it cannot use them. The link and the "
        f"folders were left as they are. Either {remedy_one} and run `sudo hal0 doctor "
        f"perms --fix` again, or move those folders into {store}, remove the link "
        f"{default}, and run `sudo hal0 doctor perms --fix` again, which links flm's "
        f"cache to the store."
    )
    if ignored:
        text += (
            f" {ignored} other entr{'y' if ignored == 1 else 'ies'} there (files, hidden "
            f"entries or partial downloads) were not counted."
        )
    return text


def _missing_target_message(default: str, old_target: str, home: str) -> str:
    return (
        f"{default} links to {old_target}, which does not exist now. It is outside "
        f"{home}, so it may be a mount that is not up, and re-pointing the link now "
        f"would leave its models behind when it returns. The link was left as it is. "
        f"If that directory is gone for good, remove the link {default} and run "
        f"`sudo hal0 doctor perms --fix` again."
    )


def _empty_target_message(default: str, old_target: str, home: str) -> str:
    return (
        f"{default} links to {old_target}, which is an empty directory outside {home}. "
        f"An unmounted share looks exactly like that, and re-pointing the link now "
        f"would leave its models behind when it is mounted again. The link was left as "
        f"it is. If that directory is not used any more, remove the link {default} and "
        f"run `sudo hal0 doctor perms --fix` again."
    )


def _unreachable_target_message(default: str, old_target: str, store: str, exc: OSError) -> str:
    reason = exc.strerror or type(exc).__name__
    return (
        f"{default} links to {old_target}, which {_HOST_FLM_USER} cannot read ({reason}), "
        f"so hal0 cannot tell whether it holds models. The link was left as it is. If it "
        f"holds models the NPU slot should serve, either set [models].flm_store to "
        f"{old_target} (no files move), or move them into {store} and remove the link "
        f"{default}; if it is not used any more, remove the link {default}. Then run "
        f"`sudo hal0 doctor perms --fix` again."
    )


def _inside(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or below it, comparing real paths.

    Both sides are resolved, so a home that is itself a link, or a relative link
    target, compares by where it really is; ``/var/lib/hal0x`` is not inside
    ``/var/lib/hal0``.
    """
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _check_link_target(default: str, old_target: str, store: Path, home: str) -> None:
    """Raise :class:`FLMStoreLinkError` unless re-pointing ``default`` strands nothing.

    Re-pointing is allowed when the old target is a directory holding no model
    folder the store lacks or holds differently, when it is not a directory, or
    when it is missing or empty and lies inside the service account's home
    (hal0's own tree). A missing or empty target anywhere else may be a share
    that is not mounted, so it is refused; so is a target that cannot be read
    (permission, I/O, a link loop), with both remedies named.
    """
    import stat as _stat

    details = {"default": default, "old_target": old_target}
    try:
        st = _stat_link_target(old_target)
    except FileNotFoundError:
        if _inside(old_target, home):
            return
        raise FLMStoreLinkError(
            _missing_target_message(default, old_target, home), details=details
        ) from None
    except NotADirectoryError:
        return
    except OSError as exc:
        raise FLMStoreLinkError(
            _unreachable_target_message(default, old_target, str(store), exc), details=details
        ) from exc
    if not _stat.S_ISDIR(st.st_mode):
        return
    try:
        empty = not any(True for _ in os.scandir(old_target))
        cmp = _compare_with_store(Path(old_target), store)
    except OSError as exc:
        raise FLMStoreLinkError(
            _unreachable_target_message(default, old_target, str(store), exc), details=details
        ) from exc
    if empty and not _inside(old_target, home):
        raise FLMStoreLinkError(_empty_target_message(default, old_target, home), details=details)
    if cmp["stranded"]:
        raise FLMStoreLinkError(
            _stranded_link_message(default, old_target, str(store), cmp),
            details={"default": default, "old_target": old_target, **cmp},
        )


#: Name prefix of an entry being copied into the FLM store across filesystems
#: (#4207). The copy is renamed to its real name only once it is complete, so
#: an entry with this prefix is always partial.
_MOVING_PREFIX = ".hal0-moving-"


def _remove_entry(path: Path) -> None:
    """Remove ``path`` (a tree, file or link) without following a link."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _remove_moving_leftovers(store: Path, cache: Path) -> list[str]:
    """Clear copies an interrupted move left in the store; return the ones kept.

    A ``.hal0-moving-<name>`` entry is partial by construction (a complete copy
    has already been renamed to ``<name>``). It is removed only while
    ``<name>`` is still in flm's cache, so the move can simply be done again.
    When the source is gone it may be the only copy of that data, so it is
    left where it is and returned, for the log and the doctor row
    (:func:`_moving_leftovers`).
    """
    try:
        entries = list(store.iterdir())
    except FileNotFoundError:
        return []
    kept: list[str] = []
    for entry in entries:
        if not entry.name.startswith(_MOVING_PREFIX):
            continue
        source = cache / entry.name[len(_MOVING_PREFIX) :]
        if os.path.lexists(source):
            logging.getLogger(__name__).warning(
                "flm.store_move_leftover_removed", extra={"path": str(entry)}
            )
            _remove_entry(entry)
        else:
            kept.append(entry.name)
    if kept:
        logging.getLogger(__name__).warning(
            "flm.store_move_leftover_kept", extra={"store": str(store), "entries": kept}
        )
    return kept


def _moving_leftovers(store: str) -> list[str]:
    """Names in the store under the temporary prefix, listed from a no-follow descriptor."""
    try:
        fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        with os.scandir(fd) as it:
            return sorted(e.name for e in it if e.name.startswith(_MOVING_PREFIX))
    except OSError:
        return []
    finally:
        os.close(fd)


def _cache_guard(cache: Path, cache_fd: int, still_locked: Any) -> Any:
    """A check that ``cache`` still names the directory ``cache_fd`` holds, and the lock its own."""
    import stat as _stat

    held = os.fstat(cache_fd)

    def guard() -> None:
        if still_locked is not None:
            still_locked("during the move")
        try:
            now: os.stat_result | None = os.stat(cache, follow_symlinks=False)
        except OSError:
            now = None
        if (
            now is None
            or not _stat.S_ISDIR(now.st_mode)
            or (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino)
        ):
            raise FLMStoreLinkError(
                f"flm's cache {cache} was replaced during the move into the FLM store, so "
                f"the move was stopped: nothing more was published or removed. Check what "
                f"replaced it, then run `sudo hal0 doctor perms --fix` again.",
                details={"path": str(cache)},
            )

    return guard


def _move_into_store(child: Path, dest: Path, *, cache_fd: int, guard: Any = None) -> None:
    """Move ``child`` from flm's cache to ``dest`` in the store, never leaving a partial ``dest``.

    On the same filesystem this is one ``rename`` through ``cache_fd``. Across
    filesystems the entry is opened once through ``cache_fd`` as a
    :class:`_SourceTree` (every directory a descriptor, every file pinned by
    its inode), copied from those descriptors to ``<store>/.hal0-moving-<name>``,
    compared against them, renamed to ``dest`` once identical, and only then
    removed through the same descriptors. The bytes compared are therefore the
    bytes removed, whatever is renamed or swapped at the paths meanwhile
    (#4287). An interruption leaves either the temporary (removed on the next
    run, see :func:`_remove_moving_leftovers`) or, after the rename, a complete
    ``dest`` and a source being removed.
    """
    import errno

    check = guard or (lambda: None)
    check()
    try:
        os.rename(child.name, dest, src_dir_fd=cache_fd)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    tmp = dest.with_name(_MOVING_PREFIX + child.name)
    if os.path.lexists(tmp):
        _remove_entry(tmp)
    with _SourceTree(cache_fd, child) as tree:
        _copy_source(tree, tmp)
        # Published only once the copy holds the same content as its source:
        # the same relative names, each entry of the same kind, every regular
        # file of the same size and the same bytes, every link with the same
        # text, all read through the descriptors the removal will use.
        mismatch = tree.mismatch(tmp)
        if mismatch is not None:
            with contextlib.suppress(OSError):
                _remove_entry(tmp)
            raise FLMStoreLinkError(
                f"the copy of {_printable(child.name)} into the FLM store {dest.parent} did "
                f"not match flm's cache ({mismatch}), so it was not published and nothing was "
                f"removed. Check the free space in the store and that nothing is writing to "
                f"flm's cache, then run `sudo hal0 doctor perms --fix` again.",
                details={"path": str(child), "store": str(dest.parent), "mismatch": mismatch},
            )
        check()
        os.rename(tmp, dest)
        check()
        tree.remove()


#: One entry of a listing: ``("d",)``, ``("f", size)`` or ``("l", link text)``.
_Entry = tuple[str] | tuple[str, int] | tuple[str, str]

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class _SourceTree:
    """One model entry in flm's cache, opened once and held while it is moved (#4287).

    Opened through the cache directory's descriptor: every directory is held
    as a descriptor opened without following a link, relative to its parent's,
    and every file and link is pinned by ``(st_dev, st_ino)``. The listing, the
    reads for the copy, the comparison and the removal all go through these,
    and a file is read or removed only while its name still leads to the
    pinned inode. A stand-in swapped in at any path level, and swapped back,
    is therefore never what is compared or what is removed.
    """

    def __init__(self, cache_fd: int, child: Path) -> None:
        self.path = child
        self._cache_fd = cache_fd
        self.entries: dict[str, _Entry] = {}
        self._ids: dict[str, tuple[int, int]] = {}
        self._fds: dict[str, int] = {}
        self._stats: dict[str, os.stat_result] = {}
        #: Inodes the mover has unlinked a name of: their change time moves with
        #: the link count, so it says nothing about a write (hard links).
        self._unlinked: set[tuple[int, int]] = set()

    def __enter__(self) -> _SourceTree:
        try:
            self._open()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        for fd in self._fds.values():
            with contextlib.suppress(OSError):
                os.close(fd)
        self._fds.clear()

    # ── listing ──────────────────────────────────────────────────────────

    def _note(self, rel: str, st: os.stat_result, parent_fd: int, name: str) -> None:
        import stat as _stat

        mode = st.st_mode
        if _stat.S_ISLNK(mode):
            self.entries[rel] = ("l", os.readlink(name, dir_fd=parent_fd))
        elif _stat.S_ISDIR(mode):
            self.entries[rel] = ("d",)
        elif _stat.S_ISREG(mode):
            self.entries[rel] = ("f", st.st_size)
        else:
            shown = _printable(str(self.path / rel) if rel else str(self.path))
            raise FLMStoreLinkError(
                f"{shown} in flm's cache is not a file, a directory or a link, so it was "
                f"not copied into the FLM store. Move it out of the cache, then run "
                f"`sudo hal0 doctor perms --fix` again.",
                details={"path": shown},
            )
        self._ids[rel] = (st.st_dev, st.st_ino)
        self._stats[rel] = st

    def _open_dir(self, rel: str, parent_fd: int, name: str) -> int:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != self._ids[rel]:
            os.close(fd)
            raise self._changed(rel)
        self._fds[rel] = fd
        return fd

    def _open(self) -> None:
        name = self.path.name
        st = os.stat(name, dir_fd=self._cache_fd, follow_symlinks=False)
        self._note("", st, self._cache_fd, name)
        if self.entries[""] != ("d",):
            return
        pending = [("", self._open_dir("", self._cache_fd, name))]
        while pending:
            rel, fd = pending.pop()
            with os.scandir(fd) as it:
                names = sorted(e.name for e in it)
            for entry in names:
                sub = f"{rel}{os.sep}{entry}" if rel else entry
                self._note(sub, os.stat(entry, dir_fd=fd, follow_symlinks=False), fd, entry)
                if self.entries[sub] == ("d",):
                    pending.append((sub, self._open_dir(sub, fd, entry)))

    def _changed(self, rel: str) -> FLMStoreLinkError:
        shown = _printable(str(self.path / rel) if rel else str(self.path))
        return FLMStoreLinkError(
            f"{shown} in flm's cache changed during the move into the FLM store, so the "
            f"move was stopped: nothing more was published or removed. Run `sudo hal0 "
            f"doctor perms --fix` again once nothing is writing to flm's cache.",
            details={"path": shown},
        )

    def _parent(self, rel: str) -> tuple[int, str]:
        if not rel:
            return self._cache_fd, self.path.name
        parent, _, name = rel.rpartition(os.sep)
        return self._fds[parent], name

    def open_file(self, rel: str) -> Any:
        """Open a listed regular file for reading, only while its name leads to the pinned inode."""
        import stat as _stat

        parent_fd, name = self._parent(rel)
        # O_NONBLOCK: a FIFO swapped in for the file since the listing must not
        # hold the open (and the lock) until someone writes to it. It changes
        # nothing for a regular file's reads.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != self._ids[rel]:
            os.close(fd)
            raise self._changed(rel)
        return os.fdopen(fd, "rb")

    # ── comparison ───────────────────────────────────────────────────────

    def mismatch(self, copy: Path) -> str | None:
        """Why ``copy`` does not hold what this tree holds, or None when it does."""
        try:
            copied = _listing(copy)
        except OSError as exc:
            return f"the copy could not be read: {exc}"
        if copied.keys() != self.entries.keys():
            extra = sorted(copied.keys() - self.entries.keys())[:3]
            missing = sorted(self.entries.keys() - copied.keys())[:3]
            return f"different entries (missing {missing or 'none'}, extra {extra or 'none'})"
        for rel, entry in self.entries.items():
            shown = _printable(rel or self.path.name)
            if copied[rel] != entry:
                return f"{shown} differs in kind, size or link text"
            if entry[0] != "f":
                continue
            try:
                with self.open_file(rel) as src, open(copy / rel if rel else copy, "rb") as dst:
                    same = _same_stream(src, dst)
            except FLMStoreLinkError:
                raise
            except OSError as exc:
                return f"{shown} could not be compared: {exc}"
            if not same:
                return f"{shown} holds different bytes"
        return None

    # ── removal ──────────────────────────────────────────────────────────

    def _still(self, rel: str) -> bool:
        parent_fd, name = self._parent(rel)
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if (st.st_dev, st.st_ino) != self._ids[rel]:
            return False
        if self.entries[rel][0] != "f":
            return True
        # Same inode is not enough for a file: flm may have rewritten it in
        # place after the comparison. Any write moves its ctime. A write that
        # lands between this check and the unlink below cannot be caught: the
        # kernel has no "remove only if unchanged" call.
        was = self._stats[rel]
        if (st.st_dev, st.st_ino) in self._unlinked:
            # Another name of this inode was the mover's own unlink, which moved
            # its ctime; a write still moves its mtime (or its size).
            return (st.st_size, st.st_mtime_ns) == (was.st_size, was.st_mtime_ns)
        return (st.st_size, st.st_mtime_ns, st.st_ctime_ns) == (
            was.st_size,
            was.st_mtime_ns,
            was.st_ctime_ns,
        )

    def remove(self) -> None:
        """Remove the listed entries, each only while its name still leads to the pinned inode.

        Files and links first, then directories deepest first, all relative to
        the held descriptors. An entry whose name now leads elsewhere, or a
        directory that is not empty any more (something landed in the cache
        during the move), is left where it is and named; nothing unchecked is
        deleted.
        """
        import errno

        kept: list[str] = []
        for rel, entry in self.entries.items():
            if entry[0] == "d":
                continue
            if not self._still(rel):
                kept.append(rel or self.path.name)
                continue
            parent_fd, name = self._parent(rel)
            os.unlink(name, dir_fd=parent_fd)
            self._unlinked.add(self._ids[rel])
        dirs = sorted((r for r, e in self.entries.items() if e[0] == "d"), key=len, reverse=True)
        for rel in dirs:
            if not self._still(rel):
                kept.append(rel or self.path.name)
                continue
            parent_fd, name = self._parent(rel)
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    raise
                kept.append(rel or self.path.name)
        if kept:
            raise FLMStoreLinkError(
                f"{_printable(self.path.name)} was copied into the FLM store and checked, but "
                f"{', '.join(_printable(k) for k in kept[:5])} in {self.path} changed or "
                f"arrived during the move (written to after the copy was checked), so they "
                f"were kept there and not deleted, and the store's copy may hold an older "
                f"version of them. Compare them with the store's copy and keep the newer, "
                f"then run `sudo hal0 doctor perms --fix` again.",
                details={"path": str(self.path), "kept": kept},
            )


def _copy_source(tree: _SourceTree, dst: Path) -> None:
    """Copy ``tree`` to ``dst`` (in the store) from its held descriptors, links kept as links.

    The store side is written by path: it is the service account's own store,
    and the result is compared against the tree before it is published.
    """
    for rel, entry in sorted(tree.entries.items(), key=lambda item: len(item[0])):
        target = dst / rel if rel else dst
        if entry[0] == "d":
            target.mkdir()
        elif entry[0] == "l":
            os.symlink(entry[1], target)
        else:
            with tree.open_file(rel) as src, open(target, "xb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
    # Modes and times last, deepest first, so a read-only directory does not
    # stop its own contents being written.
    for rel, entry in sorted(tree.entries.items(), key=lambda item: len(item[0]), reverse=True):
        if entry[0] == "l":
            continue
        st = tree._stats[rel]
        target = dst / rel if rel else dst
        os.chmod(target, st.st_mode & 0o7777)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))


def _same_stream(a: Any, b: Any) -> bool:
    """True when two open binary files hold the same bytes, read side by side."""
    while True:
        chunk_a, chunk_b = a.read(1 << 20), b.read(1 << 20)
        if chunk_a != chunk_b:
            return False
        if not chunk_a:
            return True


def _same_file_contents(a: Path, b: Path) -> bool:
    """Compare regular files without following a path replaced by a symlink."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fds: list[int] = []
    try:
        left_fd = os.open(a, flags)
        fds.append(left_fd)
        right_fd = os.open(b, flags)
        fds.append(right_fd)
        left = os.fdopen(left_fd, "rb")
        fds.remove(left_fd)
        right = os.fdopen(right_fd, "rb")
        fds.remove(right_fd)
        with left, right:
            return _same_stream(left, right)
    except OSError:
        return False
    finally:
        for fd in fds:
            os.close(fd)


def _listing(root: Path) -> dict[str, _Entry]:
    """Every entry under ``root`` by relative path (``""`` for ``root``), links not followed."""
    import stat as _stat

    def _entry(path: Path) -> _Entry:
        st = path.lstat()
        if _stat.S_ISLNK(st.st_mode):
            return ("l", os.readlink(path))
        if _stat.S_ISDIR(st.st_mode):
            return ("d",)
        if _stat.S_ISREG(st.st_mode):
            return ("f", st.st_size)
        raise OSError(f"{path} is not a file, a directory or a link")

    out: dict[str, _Entry] = {"": _entry(root)}
    if out[""] == ("d",):
        for here, dirs, names in os.walk(root, followlinks=False, onerror=_raise):
            for name in (*dirs, *names):
                path = Path(here) / name
                out[str(path.relative_to(root))] = _entry(path)
    return out


def _tree_totals(path: Path) -> tuple[int, int, bool] | None:
    """Return file count, regular-file bytes, and whether any symlink exists."""
    import stat as _stat

    files = size = 0
    try:
        st = path.lstat()
        if not _stat.S_ISDIR(st.st_mode):
            return 1, st.st_size if _stat.S_ISREG(st.st_mode) else 0, _stat.S_ISLNK(st.st_mode)
        links = False
        for root, dirs, names in os.walk(path, followlinks=False, onerror=_raise):
            for name in dirs:
                links |= _stat.S_ISLNK(os.lstat(os.path.join(root, name)).st_mode)
            for name in names:
                est = os.lstat(os.path.join(root, name))
                files += 1
                links |= _stat.S_ISLNK(est.st_mode)
                size += est.st_size if _stat.S_ISREG(est.st_mode) else 0
    except OSError:
        return None
    return files, size, links


def _raise(exc: OSError) -> None:
    raise exc


def _entries_missing_from(here: Path, there: Path) -> list[str]:
    """Relative entries under ``here`` that ``there`` lacks or holds differently.

    Differently: another kind, size or link text, or a file whose modification
    time differs and its bytes differ. Copies can have rounded timestamps on
    coarse-resolution filesystems; comparing content only on that mismatch
    avoids false conflicts while preserving same-size changed-file detection.
    Empty when either directory cannot be listed.
    """
    try:
        mine, theirs = _listing(here), _listing(there)
    except OSError:
        return []
    out: list[str] = []
    for rel, entry in mine.items():
        if not rel:
            continue
        if rel not in theirs or theirs[rel] != entry:
            out.append(rel)
        elif entry[0] == "f":
            try:
                a = os.lstat(here / rel).st_mtime_ns
                b = os.lstat(there / rel).st_mtime_ns
            except OSError:
                continue
            if a != b and not _same_file_contents(here / rel, there / rel):
                out.append(rel)
    return sorted(out)


def _conflict_message(cache: Path, store: Path, conflicts: list[str]) -> str:
    """Why flm's cache cannot be linked yet, and which copy of each name to keep.

    Each copy is described by its file count and size. The larger one is
    named as the one to keep; when they match, either may go. The message
    never suggests removing the larger copy.
    """
    parts: list[str] = []
    for name in conflicts[:5]:
        here, there = _tree_totals(cache / name), _tree_totals(store / name)
        label = _printable(name)
        only_here = _entries_missing_from(cache / name, store / name)
        cache_larger = here is not None and there is not None and here[1] > there[1]
        if here is not None and there is not None and (here[2] or there[2]):
            parts.append(f"{label} (one or both copies contain links; compare them by hand)")
        elif only_here and not cache_larger:
            # A run that kept late files in the cache on purpose (#4287), or a
            # cache that simply holds more: keeping "the larger copy" could
            # delete the files only the cache has.
            shown = ", ".join(_printable(e) for e in only_here[:3])
            more_files = f" and {len(only_here) - 3} more" if len(only_here) > 3 else ""
            parts.append(
                f"{label} (flm's cache holds {shown}{more_files}, which the store's copy "
                f"lacks or holds in another version (a file written during an earlier "
                f"move is kept this way): do not delete the cache's copy until those "
                f"entries are in the store's copy or you know you do not need them)"
            )
        elif here is None or there is None:
            parts.append(f"{label} (one copy could not be read; compare them by hand)")
        elif here[:2] == there[:2]:
            parts.append(f"{label} (both {here[0]} files, {here[1]} bytes: they look the same)")
        else:
            keep = "flm's cache" if here[1] > there[1] else "the store"
            parts.append(
                f"{label} (flm's cache: {here[0]} files, {here[1]} bytes; the store: "
                f"{there[0]} files, {there[1]} bytes; keep the larger copy, in {keep})"
            )
    more = f"; and {len(conflicts) - 5} more" if len(conflicts) > 5 else ""
    return (
        f"{cache} and the FLM store {store} both hold {'; '.join(parts)}{more}. Nothing "
        f"was deleted. Remove the copy you do not keep, then run `sudo hal0 doctor "
        f"perms --fix` again so flm's cache can be linked to the store."
    )


def _reconcile_flm_store_link(store: str | None = None, *, still_locked: Any = None) -> str:
    """Reconcile flm's hardcoded host cache with the resolved store; return the store.

    Since #2993 hal0's own pulls run inside the flm runner image with the store
    bind-mounted, so they never depend on this link. It still keeps the host
    ``flm list`` fallback and any operator-run host ``flm`` pointed at the
    store, and ``hal0 doctor perms`` audits and repairs it.

    The host ``flm pull`` (and ``flm list``) always read/write
    ``$HOME/.config/flm/models`` — flm hardcodes it, with no dir flag or env
    override (confirmed via ``flm --help``). When the operator relocates the
    store via ``[models].flm_store`` / ``HAL0_FLM_MODELS_DIR``
    (:func:`~hal0.config.paths.flm_models_dir`), that path diverges from flm's
    default (:func:`~hal0.config.paths.default_flm_models_dir`), so a host pull
    silently lands weights on the default root-fs cache instead of the store —
    where the serving container (which bind-mounts the store at flm's hardcoded
    path) can't see them, and where the pull-progress poller (which watches the
    store) reads 0 bytes for the whole download.

    Make flm's default path a **symlink** to the store — the host analog of the
    container bind-mount — so one host pull lands in the store, progress tracks
    it, and serving finds it. When the default path is already a real directory
    with content (legacy / previously-mispulled weights), migrate its children
    into the store first (never clobbering existing store files), then replace
    it with the symlink.

    When the default path is already a symlink to a different directory, that
    directory is somewhere else on the box (often a shared mount), so nothing is
    moved out of it. The link is re-pointed only when nothing would be left
    behind (:func:`_check_link_target`, #3480): the target holds no model folder
    the store lacks or holds differently, is not a directory, or is missing and
    inside the service account's home. A missing target elsewhere may be a share
    that is not mounted, and any error reaching the target is a refusal too; in
    both cases the link is left as it is and the error says why.

    Idempotent: a no-op when the store IS the default, or when the link already
    points at the store. Raises :class:`FLMStoreLinkError` when the link cannot
    be made — a name present in both dirs, an old link target holding model
    folders the store lacks, a file where the dir should be, or
    an ``OSError`` such as a root-owned ``.config/flm`` under ``User=hal0``
    (#2446). Nothing is deleted on any of those paths. Raising stops the pull
    before it can write weights where the slot never looks; the old behaviour
    (log ``flm.store_link_failed`` and continue) reported success for a model
    the slot could not load.

    Not for the async event loop's thread: the one-time migration can copy
    multi-GB weights across filesystems. Callers on the loop must offload it
    (e.g. ``asyncio.to_thread``).
    """
    import logging
    from pathlib import Path

    from hal0.config.paths import default_flm_models_dir

    log = logging.getLogger(__name__)
    # The caller resolves the store once and passes it, so the decision to
    # lock and the move act on the same store (#4287).
    store = store if store is not None else _host_flm_models_dir()
    default = default_flm_models_dir()
    store_p = Path(store)
    default_p = Path(default)
    details = {"store": store, "default": default}

    # Default box: flm already writes to the store — nothing to reconcile.
    if os.path.normpath(store) == os.path.normpath(default):
        return store

    # A default cache link that already resolves exactly to the configured
    # store is the expected linked state. Every other canonical overlap is a
    # configuration error: moving entries between these paths can compare a
    # file with itself, or create a link loop when one path contains the other.
    store_real = Path(os.path.realpath(store_p))
    default_real = Path(os.path.realpath(default_p))
    if default_p.is_symlink() and default_real == store_real:
        return store
    if (
        store_real == default_real
        or store_real.is_relative_to(default_real)
        or default_real.is_relative_to(store_real)
    ):
        raise FLMStoreLinkError(
            f"flm's cache {default} and the configured FLM store {store} resolve to the "
            "same or overlapping directory. Set [models].flm_store to a separate path "
            "outside flm's cache (or to the exact cache path), then retry.",
            details=details,
        )

    try:
        require_flm_store(store)

        # Already a symlink → repoint only if it aims elsewhere, and never
        # past model folders the store lacks (#3480).
        if default_p.is_symlink():
            if os.path.realpath(default_p) != os.path.realpath(store_p):
                old_target = os.path.realpath(default_p)
                home = str(default_p.parent.parent.parent)
                _check_link_target(default, old_target, store_p, home)
                default_p.unlink()
                default_p.symlink_to(store_p)
                log.info(
                    "flm.store_link_repointed",
                    extra={"link": default, "target": store},
                )
            return store

        if default_p.exists():
            if not default_p.is_dir():
                raise FLMStoreLinkError(
                    f"{default} is a file, so flm pulls cannot be pointed at the FLM "
                    f"store {store}. Move the file aside, then retry.",
                    details=details,
                )
            # Real dir: migrate children into the store, skipping name
            # collisions so we never clobber weights already in the store.
            # A move across filesystems copies into a temporary name first
            # (#4207), so a same-named entry in the store is never a partial
            # copy; a temporary left by an interrupted run is removed here.
            # Held from here to the end of the moves: the cache as it is now,
            # opened without following a link. Every rename and removal out of
            # it is checked against this descriptor, and removals go through
            # it, so a cache path swapped under the lock (by whoever can write
            # its parent) is never followed into the store (#4287).
            cache_fd = os.open(default_p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                guard = _cache_guard(default_p, cache_fd, still_locked)
                guard()
                _remove_moving_leftovers(store_p, default_p)
                conflicts: list[str] = []
                for child in sorted(default_p.iterdir()):
                    dest = store_p / child.name
                    if os.path.lexists(dest):
                        conflicts.append(child.name)
                        continue
                    _move_into_store(child, dest, cache_fd=cache_fd, guard=guard)
                if not conflicts:
                    guard()
            finally:
                os.close(cache_fd)
            if conflicts:
                # Leave the dir in place rather than orphan it behind a symlink.
                log.warning(
                    "flm.store_link_skipped_nonempty",
                    extra={"path": default, "conflicts": conflicts},
                )
                raise FLMStoreLinkError(
                    _conflict_message(default_p, store_p, conflicts),
                    details={**details, "conflicts": conflicts},
                )
            default_p.rmdir()

        # Path now absent → create the symlink. Another process (doctor
        # perms --fix, a second api) may have made the same link first.
        default_p.parent.mkdir(parents=True, exist_ok=True)
        try:
            default_p.symlink_to(store_p)
        except FileExistsError:
            if not (
                default_p.is_symlink() and os.path.realpath(default_p) == os.path.realpath(store_p)
            ):
                raise
            return store
        log.info("flm.store_link_created", extra={"link": default, "target": store})
    except OSError as exc:
        log.warning(
            "flm.store_link_failed",
            extra={"error": str(exc), "store": store, "default": default},
        )
        raise FLMStoreLinkError(
            f"cannot point flm's cache {default} at the FLM store {store}: {exc}. "
            f"A pull now would land where the NPU slot cannot see it; "
            f"{_FLM_STORE_REPAIR_HINT}.",
            details={**details, "error": str(exc)},
        ) from exc
    return store


# Serialises reconciliation across concurrent pulls in one process: two FLM
# pulls can start at once, and both would see flm's default path unlinked.
_FLM_STORE_LINK_LOCK = threading.Lock()

#: How long a second mover waits for the first before it stops with a message.
#: A move can copy many GB, so it does not wait for the whole of it.
_FLM_STORE_LOCK_WAIT_S = 10.0


@contextlib.contextmanager
def _flm_store_lock(default: str) -> Any:
    """Hold the reconcile lock of flm's cache, in this process and across processes (#4287).

    The move into the store copies to a temporary name, renames it into place
    and removes the source, and each run first clears temporaries whose source
    is still present. A thread lock alone let a second process (two ``doctor
    perms --fix`` runs, or one beside a store-setting change re-pointing the
    link) take a copy in progress for an interrupted one. The lock is held for
    the whole reconcile: cleanup, copy, check, rename and source removal.

    The lock is an ``flock`` on the directory that holds flm's cache link
    (``~/.config/flm``), not on a file in it: a lock file can be unlinked and
    recreated by anyone who can write that directory, and a second mover then
    locks the new file while the first still holds the old one. The directory
    is opened without following a link, refused when other accounts can write
    it, and checked after locking to still be the directory at that path. A
    second mover waits up to :data:`_FLM_STORE_LOCK_WAIT_S`, then raises
    :class:`FLMStoreLinkError`; it never proceeds without the lock.

    For a future root caller: the directory's parents are followed when it is
    opened. At this commit no shipped path takes this lock as root (``doctor
    perms --fix`` drops to the service account before it reconciles).
    """
    import fcntl
    import stat as _stat
    import time

    parent = Path(default).parent
    with _FLM_STORE_LINK_LOCK:
        try:
            parent.mkdir(parents=True, exist_ok=True)
            dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            # Most often the #2446 case (a root-owned ~/.config the service
            # account cannot write), which the reconcile would fail on too:
            # worded as its failure is.
            raise FLMStoreLinkError(
                f"cannot point flm's cache {default} at the FLM store "
                f"{_host_flm_models_dir()}: {parent} cannot be opened to lock the move "
                f"({exc}; it must be a directory, not a link). A pull now would land "
                f"where the NPU slot cannot see it; {_FLM_STORE_REPAIR_HINT}.",
                details={"path": str(parent), "error": str(exc)},
            ) from exc
        try:
            st = os.fstat(dir_fd)
            if st.st_mode & (_stat.S_IWGRP | _stat.S_IWOTH):
                raise FLMStoreLinkError(
                    f"{parent} is writable by other accounts, so the lock that keeps two "
                    f"moves of flm's cache apart cannot be trusted there. Run `sudo hal0 "
                    f"doctor perms --fix`, which sets it to 0755, then retry.",
                    details={"path": str(parent), "mode": oct(st.st_mode & 0o777)},
                )
            deadline = time.monotonic() + _FLM_STORE_LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise FLMStoreLinkError(
                            f"another hal0 process is moving flm's cache {default} into "
                            f"the FLM store; nothing was changed. Retry once it has "
                            f"finished.",
                            details={"path": default, "lock": str(parent)},
                        ) from None
                    time.sleep(0.1)
                except OSError as exc:
                    # Not "held by another": the lock cannot be taken at all
                    # (an fs without flock, say). Typed, so a doctor child and
                    # the re-point report it instead of a traceback.
                    raise FLMStoreLinkError(
                        f"cannot lock {parent} for the move of flm's cache ({exc}); "
                        f"nothing was changed. {_FLM_STORE_REPAIR_HINT}.",
                        details={"path": str(parent), "error": str(exc)},
                    ) from exc
            try:

                def still_locked(what: str) -> None:
                    """Raise unless ``parent`` still names the directory this lock holds."""
                    try:
                        now: os.stat_result | None = os.stat(parent, follow_symlinks=False)
                    except OSError:
                        now = None
                    if now is None or (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
                        raise FLMStoreLinkError(
                            f"{parent} was replaced {what}, so the move of flm's cache was "
                            f"stopped: nothing more was published or removed. Check what "
                            f"replaced it, then run `sudo hal0 doctor perms --fix` again.",
                            details={"path": str(parent)},
                        )

                still_locked("while waiting for the lock on it")
                yield still_locked
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
        finally:
            os.close(dir_fd)


def ensure_host_flm_store_link() -> str:
    """Point flm's hardcoded host cache at the resolved store; return the store.

    Serialised wrapper around :func:`_reconcile_flm_store_link`, which
    documents the behaviour and the :class:`FLMStoreLinkError` cases (#2446).
    Not for the event loop's thread; offload with ``asyncio.to_thread``.
    """
    from hal0.config.paths import default_flm_models_dir

    default = default_flm_models_dir()
    # Resolved once and passed down: a setting changed between deciding to
    # lock and reconciling must not let the move run unlocked (#4287).
    store = _host_flm_models_dir()
    if os.path.normpath(store) == os.path.normpath(default):
        # Nothing to reconcile for this store, so no lock (and no directory
        # made for one).
        return _reconcile_flm_store_link(store)
    with _flm_store_lock(default) as still_locked:
        # Read again now that the lock is held: a store move holds it from its
        # file move to its link re-point and switches the setting inside that,
        # so a store read before the wait can be the one the move just left,
        # and reconciling it would put models back into the old folder (#4316).
        store = _host_flm_models_dir()
        if os.path.normpath(store) == os.path.normpath(default):
            return _reconcile_flm_store_link(store)
        return _reconcile_flm_store_link(store, still_locked=still_locked)


def slot_flm_store(slot_cfg: dict[str, Any]) -> str:
    """The host FLM store a slot mounts: its own ``[_paths].flm_models``, else the shared one.

    The shared one resolves ``HAL0_FLM_MODELS_DIR`` > ``[models].flm_store`` >
    FLM's default HOME cache (:func:`_host_flm_models_dir`). One rule for the
    mount (:meth:`FLMProvider.models_store`) and for an NPU slot's start check
    after a store change (#4174).
    """
    paths = slot_cfg.get("_paths", {}) or {}
    return str(paths.get("flm_models") or _host_flm_models_dir())


def repoint_flm_link_after_store_move(
    old_store: str, new_store: str, *, lock_held: bool = False
) -> dict[str, str]:
    """Point flm's host cache at the FLM store a model store change just moved (#4174).

    The cache (:func:`~hal0.config.paths.default_flm_models_dir`) is a link to
    the FLM store. A change of ``[models].store`` that carries the FLM store
    rewrites ``[models].flm_store``; this follows with the link, and only when
    the link pointed at the FLM store that moved. A link to anything else is
    the operator's, and is left. When the old place still exists (an old copy
    the move could not remove), the rule of :func:`_check_link_target` holds as
    for any re-point: a link that would hide model folders the new store lacks
    is left and the reply names them.

    Returns ``{"link": <outcome>, ...}``: ``repointed``, ``not_a_link`` (a
    directory or nothing; the next pull reconciles it), ``points_elsewhere``,
    ``left`` (with ``reason``) or ``failed`` (with ``error``). Never raises.
    ``lock_held`` is for a caller that already holds :func:`_flm_store_lock`
    (the store move holds it from the file move on, #4316); the lock is not
    reentrant, so it is not taken again. Not for the event loop's thread.
    """
    from hal0.config.paths import default_flm_models_dir

    log = logging.getLogger(__name__)
    default = default_flm_models_dir()
    if os.path.normpath(new_store) == os.path.normpath(default):
        return {"link": "not_a_link"}
    if lock_held:
        return _repoint_locked(default, old_store, new_store)
    try:
        with _flm_store_lock(default):
            return _repoint_locked(default, old_store, new_store)
    except FLMStoreLinkError as exc:
        # The lock could not be taken (another move is running, or the lock's
        # directory is unsafe): the link is left as it is.
        log.warning(
            "flm.store_link_repoint_failed",
            extra={"link": default, "target": new_store, "error": exc.message},
        )
        return {
            "link": "failed",
            "error": f"{exc.message} The new store setting is saved; run `sudo hal0 doctor "
            f"perms --fix` to point flm's cache at it.",
        }


def _repoint_locked(default: str, old_store: str, new_store: str) -> dict[str, str]:
    """The body of :func:`repoint_flm_link_after_store_move`, under the store lock."""
    log = logging.getLogger(__name__)
    default_p = Path(default)
    try:
        if not default_p.is_symlink():
            return {"link": "not_a_link"}
        text = os.readlink(default_p)
        pointed = os.path.normpath(os.path.join(default_p.parent, text))
        old_forms = {os.path.normpath(old_store)}
        with contextlib.suppress(OSError):
            old_forms.add(os.path.realpath(old_store))
        # Both sides as written and with every link followed: a link made
        # through a directory link that leads to the old store points at
        # it as surely as one that names it (#4294).
        pointed_forms = {pointed}
        with contextlib.suppress(OSError):
            pointed_forms.add(os.path.realpath(pointed))
        if not pointed_forms & old_forms:
            return {"link": "points_elsewhere", "target": pointed}
        if os.path.lexists(old_store):
            home = str(default_p.parent.parent.parent)
            try:
                _check_link_target(default, old_store, Path(new_store), home)
            except FLMStoreLinkError as exc:
                return {"link": "left", "reason": exc.message}
        # Replaced in one rename, so the link is never missing.
        staged = default_p.with_name(f".{default_p.name}.hal0-relink")
        with contextlib.suppress(FileNotFoundError):
            staged.unlink()
        os.symlink(new_store, staged)
        os.replace(staged, default_p)
    except OSError as exc:
        log.warning(
            "flm.store_link_repoint_failed",
            extra={"link": default, "target": new_store, "error": str(exc)},
        )
        return {
            "link": "failed",
            "error": f"cannot point {default} at {new_store}: {exc}; {_FLM_STORE_REPAIR_HINT}",
        }
    log.info("flm.store_link_repointed", extra={"link": default, "target": new_store})
    return {"link": "repointed", "target": new_store}


def _service_ids() -> tuple[int, int]:
    """``(uid, gid)`` of the hal0 service user that runs host ``flm`` and hal0-api."""
    import grp
    import pwd

    uid = pwd.getpwnam(_HOST_FLM_USER).pw_uid
    try:
        gid = grp.getgrnam(_HOST_FLM_USER).gr_gid
    except KeyError:
        gid = pwd.getpwnam(_HOST_FLM_USER).pw_gid
    return uid, gid


def _flm_link_paths() -> tuple[str, str, bool]:
    """``(store, default, relocated)`` for the host link audit and repair."""
    from hal0.config.paths import default_flm_models_dir

    store = _host_flm_models_dir()
    default = default_flm_models_dir()
    return store, default, os.path.normpath(store) != os.path.normpath(default)


def _flm_dirs_outside_store(store: str, models: Any) -> list[str]:
    """FLM model dirs at hal0's other known places that are not the FLM store.

    ``<pull_root>/flm/models`` and ``<store>/flm/models`` are where an earlier
    store move or install put FLM models (#3480: on CT143 the store was
    re-pointed and 15 packages stayed under the pull root, with nothing left
    pointing at them). ``models`` is the loaded ``[models]`` table.
    """
    # Compared as written, not resolved: root never walks these paths (the pull
    # root is often a share). A candidate that resolves to the store anyway holds
    # nothing the store lacks, so the count reports nothing for it.
    out: list[str] = []
    store_norm = os.path.normpath(store)
    for root in (models.pull_root, models.store):
        root = (root or "").strip()
        if not root:
            continue
        cand = os.path.normpath(os.path.join(root, "flm", "models"))
        if cand != store_norm and cand not in out:
            out.append(cand)
    return out


def _target_report(other: str, store: str) -> dict[str, Any]:
    """Counts only (no names): ``{state, stranded, store_only, ignored}`` for ``other``.

    ``state`` is ``missing``, ``notdir``, ``empty`` or ``dir``; the counts are those of
    :func:`_compare_with_store` and are zero unless ``state`` is ``dir``.
    Raises ``OSError`` on any other error reaching ``other`` or the store.
    """
    import stat as _stat

    report: dict[str, Any] = {"state": "dir", "stranded": 0, "store_only": 0, "ignored": 0}
    try:
        st = _stat_link_target(other)
    except FileNotFoundError:
        report["state"] = "missing"
        return report
    except NotADirectoryError:
        report["state"] = "notdir"
        return report
    if not _stat.S_ISDIR(st.st_mode):
        report["state"] = "notdir"
        return report
    if not any(True for _ in os.scandir(other)):
        report["state"] = "empty"
        return report
    cmp = _compare_with_store(Path(other), Path(store))
    report.update(
        stranded=len(cmp["stranded"]), store_only=len(cmp["store_only"]), ignored=cmp["ignored"]
    )
    return report


#: The only variables a child run as the service account inherits from its root
#: caller: the ones that decide which store and home hal0 resolves, so the child
#: sees the same paths root does.
_DROP_PASSTHROUGH = ("HAL0_HOME", "HAL0_FLM_MODELS_DIR", "HAL0_FLM_HOME", "HAL0_FLM_USER")


def _service_user_env(uid: int) -> dict[str, str]:
    """The whole environment of a child run as the service account.

    Built from nothing (as ``env -i`` would), then the path variables in
    :data:`_DROP_PASSTHROUGH` that are set. ``HOME`` is the account's own.
    """
    import pwd

    try:
        home = pwd.getpwuid(uid).pw_dir
    except KeyError:
        home = "/"
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8",
        "HOME": home,
    }
    for name in _DROP_PASSTHROUGH:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


#: Most bytes read from each output stream of a child run as the service
#: account; more ends the child (:func:`_bounded_run`).
_DROP_OUTPUT_LIMIT = 64 * 1024


class _DropOutputTooLarge(OSError):
    """A child run as the service account wrote more than :data:`_DROP_OUTPUT_LIMIT`."""


def _bounded_run(argv: list[str], *, timeout: float | None = None, **kwargs: Any) -> Any:
    """``subprocess.run`` for the service-account children, with bounded output.

    Reads standard output and error as they come, ends the child (and raises
    :class:`_DropOutputTooLarge`) once either passes :data:`_DROP_OUTPUT_LIMIT`
    bytes, and ends it and raises ``subprocess.TimeoutExpired`` at ``timeout``.
    ``capture_output``, ``text`` and ``check`` are accepted for the same call
    shape as ``subprocess.run``; output is always captured and never checked.
    """
    import selectors
    import subprocess
    import time

    kwargs.pop("capture_output", None)
    kwargs.pop("check", None)
    text = bool(kwargs.pop("text", False))
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    assert proc.stdout is not None and proc.stderr is not None
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    bufs = {out_fd: bytearray(), err_fd: bytearray()}
    deadline = None if timeout is None else time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    try:
        for fd in bufs:
            sel.register(fd, selectors.EVENT_READ)
        while sel.get_map():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise subprocess.TimeoutExpired(argv, timeout or 0)
            for key, _ in sel.select(left):
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    sel.unregister(key.fd)
                    continue
                buf = bufs[key.fd]
                buf += chunk
                if len(buf) > _DROP_OUTPUT_LIMIT:
                    raise _DropOutputTooLarge(f"more than {_DROP_OUTPUT_LIMIT} bytes of output")
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        returncode = proc.wait(timeout=left)
    except BaseException:
        import contextlib
        import signal

        with contextlib.suppress(OSError):
            if kwargs.get("start_new_session"):
                os.killpg(proc.pid, signal.SIGKILL)  # the child leads its own group
            else:
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        raise
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    out, err = bytes(bufs[out_fd]), bytes(bufs[err_fd])
    if text:
        return subprocess.CompletedProcess(
            argv, returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        )
    return subprocess.CompletedProcess(argv, returncode, out, err)


def _run_as_service_user(
    code: str, args: list[str], uid: int, gid: int, *, run: Any = None, timeout: float | None = None
) -> Any:
    """Run ``code`` as the service account; return the completed process.

    The interpreter is root's own (``sys.executable``) in isolated mode
    (``-I``: no user site, no ``PYTHON*`` variables, no script or working
    directory on the path), with the environment from
    :func:`_service_user_env`, no supplementary groups, standard input from
    ``/dev/null``, a new session (so no controlling terminal, and a timeout or
    an output overrun ends its whole process group), and ``/`` as the working
    directory. Its output is read up to
    :data:`_DROP_OUTPUT_LIMIT` bytes per stream (:func:`_bounded_run`).
    """
    import subprocess
    import sys

    return (run or _bounded_run)(
        [sys.executable, "-I", "-c", code, *args],
        user=uid,
        group=gid,
        extra_groups=[],
        env=_service_user_env(uid),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd="/",
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


_REPORT_STATES = frozenset({"missing", "notdir", "empty", "dir"})


def _valid_report(raw: str, *, link: bool = False) -> dict[str, Any]:
    """Parse and check what a count run as the service account printed.

    Exactly ``state`` (one of :data:`_REPORT_STATES`) and the three counts as
    non-negative integers; anything else raises ``ValueError``.
    """
    import json

    data = json.loads(raw)
    keys = {"state", "stranded", "store_only", "ignored"}
    if link:
        keys |= {"same_as_store", "outside_home"}
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("unexpected answer from the count")
    if link and not all(type(data[k]) is bool for k in ("same_as_store", "outside_home")):
        raise ValueError("unexpected answer from the count")
    if not isinstance(data["state"], str) or data["state"] not in _REPORT_STATES:
        raise ValueError("unexpected answer from the count")
    for key in ("stranded", "store_only", "ignored"):
        value = data[key]
        if type(value) is not int or value < 0:
            raise ValueError("unexpected answer from the count")
    return data


def _link_report(link: str, store: str, home: str) -> dict[str, Any]:
    """:func:`_target_report` for flm's cache link, resolving the link itself.

    Adds ``same_as_store`` and ``outside_home`` (both booleans). The link is
    resolved here, in the child run as the service account, so root never walks
    a path that account chose, which may sit on a share that hangs.
    """
    target = os.path.realpath(link)
    if target == os.path.realpath(store):
        report: dict[str, Any] = {"state": "dir", "stranded": 0, "store_only": 0, "ignored": 0}
        report["same_as_store"] = True
    else:
        report = _target_report(target, store)
        report["same_as_store"] = False
    report["outside_home"] = not _inside(target, home)
    return report


def _target_report_for_audit(
    other: str, store: str, *, run: Any = None, link_home: str | None = None
) -> dict[str, Any]:
    """:func:`_target_report`, run as the service account when the caller is root.

    ``doctor perms`` runs as root, and the link it reads can be re-pointed by
    the service account, so root never lists a directory on that account's
    word: the count runs as that account and returns numbers only. With
    ``link_home``, ``other`` is flm's cache link and :func:`_link_report` runs
    instead (the link is resolved in the child too).
    """

    def _local() -> dict[str, Any]:
        if link_home is not None:
            return _link_report(other, store, link_home)
        return _target_report(other, store)

    if os.geteuid() != 0:
        return _local()  # raises OSError only
    try:
        uid, gid = _service_ids()
    except KeyError:  # no service account to run as (dev box)
        return _local()
    if link_home is not None:
        code = (
            "import json, sys\n"
            "from hal0.providers.flm import _link_report\n"
            "print(json.dumps(_link_report(sys.argv[1], sys.argv[2], sys.argv[3])))\n"
        )
        args = [other, store, link_home]
    else:
        code = (
            "import json, sys\n"
            "from hal0.providers.flm import _target_report\n"
            "print(json.dumps(_target_report(sys.argv[1], sys.argv[2])))\n"
        )
        args = [other, store]
    import subprocess

    try:
        proc = _run_as_service_user(code, args, uid, gid, run=run, timeout=60)
    except subprocess.TimeoutExpired:
        raise OSError("the count took longer than 60 s") from None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise OSError(f"the count could not run ({type(exc).__name__})") from None
    if proc.returncode != 0:
        lines = str(proc.stderr or "").strip().splitlines()
        raise OSError(lines[-1][:200] if lines else f"exit {proc.returncode}")
    try:
        return _valid_report(str(proc.stdout), link=link_home is not None)
    except Exception:  # bad JSON, wrong shape, or nesting deep enough to recurse
        raise OSError("unexpected answer from the count") from None


def _report_detail(
    report: dict[str, Any], other: str, store: str, *, link: str | None = None
) -> str:
    """The audit's words for a populated directory outside the store (counts only).

    ``link`` is flm's cache link when ``other`` is its target: moving the folders
    then leaves an empty directory the link still points at, so the second
    remedy includes removing the link.
    """
    move = f"move them into {store}"
    if link is not None:
        move += f" and remove the link {link}"
    text = (
        f"{report['stranded']} model folder(s) there are not in the FLM store {store} or "
        f"differ from its copies, so the NPU slot cannot use them: set [models].flm_store "
        f"to {other} or {move}"
    )
    if report["store_only"]:
        text += (
            f" ({store} holds {report['store_only']} model folder(s) {other} lacks or "
            f"holds differently, which the first remedy would hide)"
        )
    if report["ignored"]:
        text += f"; {report['ignored']} other entr{'y' if report['ignored'] == 1 else 'ies'} not counted"
    return text


def _container_can_write(st: os.stat_result) -> bool:
    """Whether the FLM container uid can write a dir with this stat.

    The container runs as uid 1000 with only the render group added
    (:meth:`FLMProvider.container_spec`), so the hal0 group's write bit does
    not reach it: owner-write as uid 1000, or other-write.
    """
    return (st.st_uid == _FLM_CONTAINER_UID and st.st_mode & 0o300 == 0o300) or (
        st.st_mode & 0o003 == 0o003
    )


def _writable_by(st: os.stat_result, uid: int, gid: int) -> bool:
    """Whether ``uid``/``gid`` may create entries in a dir with this stat.

    Mode bits only; needs write AND search (``wx``) in the applicable class.
    """
    if st.st_uid == uid:
        return st.st_mode & 0o300 == 0o300
    if st.st_gid == gid:
        return st.st_mode & 0o030 == 0o030
    return st.st_mode & 0o003 == 0o003


def _creatable_by(path: str, uid: int, gid: int) -> bool:
    """Whether ``uid``/``gid`` could ``mkdir -p`` ``path`` (mode bits only)."""
    from pathlib import Path

    for anc in Path(path).parents:
        if anc.exists():
            return _writable_by(anc.stat(), uid, gid)
    return False


def _config_failure(exc: BaseException) -> str:
    """What went wrong reading ``hal0.toml``, by kind and key name only.

    Never the values: a validation error's text quotes every bad value, and
    this goes to doctor output and installer logs.
    """
    cause = exc.__cause__ or exc
    errors = getattr(cause, "errors", None)
    if callable(errors):
        try:
            items = list(errors())
        except Exception:
            items = []
        parts = [
            ".".join(str(p) for p in item.get("loc", ())) + f": {item.get('type', 'invalid')}"
            for item in items[:5]
        ]
        if parts:
            more = f" and {len(items) - 5} more" if len(items) > 5 else ""
            return "invalid settings: " + "; ".join(parts) + more
    if type(cause).__name__ == "TOMLDecodeError":
        return "not valid TOML"
    return type(cause).__name__


def audit_host_flm_store_link(*, run: Any = None) -> list[dict[str, str]]:
    """Audit rows (``{path,label,status,detail}``) for ``hal0 doctor perms`` (#2446).

    Same ``ok``/``drift``/``absent`` vocabulary as the other ``doctor perms``
    sub-checks. With a relocated store it flags every state that keeps host
    ``flm`` (pull and ``flm list``) off the store: flm's default path as a real
    dir (even an empty one, which ``flm list`` reads) or a wrong symlink, a
    HOME-side parent the service user does not own, and a store path the
    service user cannot create. In every case it flags a store the container
    uid cannot write (see :func:`_container_can_write`). Read-only.
    """
    import stat as _stat
    from pathlib import Path

    try:
        from hal0.config.loader import load_hal0_config

        models_cfg = load_hal0_config().models
    except Exception as exc:
        # The store path falls back to a default on the same error, so nothing
        # below would describe this box: say so instead of printing clean rows.
        # "unknown", not "drift": a forced fix must not repair fallback paths.
        return [
            {
                "path": "hal0.toml",
                "label": "FLM stores",
                "status": "unknown",
                "detail": _printable(
                    f"cannot read the config ({_config_failure(exc)}): "
                    f"the FLM stores were not checked"
                ),
            }
        ]

    store, default, relocated = _flm_link_paths()
    store_p, default_p = Path(store), Path(default)
    rows: list[dict[str, str]] = []

    def _row(path: Path, label: str, status: str, detail: str) -> None:
        # The one place every row's text leaves this function: paths come from
        # hal0.toml or a link the service account can write, and reasons from a
        # child's output, so control characters never reach a root terminal.
        rows.append(
            {
                "path": _printable(str(path)),
                "label": _printable(label),
                "status": status,
                "detail": _printable(detail),
            }
        )

    try:
        ids: tuple[int, int] | None = _service_ids()
    except KeyError:  # no hal0 user (dev box): ownership is not checkable
        ids = None

    in_use = store_p.exists() or os.path.lexists(default_p) or default_p.parent.exists()
    if relocated and in_use:
        label = "flm cache → FLM store link"
        if default_p.is_symlink():
            # Root only reads the link text; resolving it (which may walk a share
            # that hangs) happens in the child run as the service account.
            link_text = os.readlink(default_p)
            target = os.path.normpath(os.path.join(str(default_p.parent), link_text))
            home = str(default_p.parent.parent.parent)
            report: dict[str, Any] | None = None
            failure = ""
            if target != os.path.normpath(store):
                try:
                    report = _target_report_for_audit(
                        str(default_p), store, run=run, link_home=home
                    )
                except Exception as exc:  # the helper raises OSError; never crash doctor
                    failure = _printable(str(exc))[:200]
            if target == os.path.normpath(store) or (report and report["same_as_store"]):
                _row(default_p, label, "ok", f"links to {store}")
            else:
                detail = f"links to {_printable(link_text)}, not {store}"
                target = _printable(target)
                if report is None:
                    detail += (
                        f"; cannot read the link's target as {_HOST_FLM_USER} ({failure}):"
                        f" --fix leaves the link"
                    )
                else:
                    if report["state"] in ("missing", "empty") and report["outside_home"]:
                        detail += (
                            f"; the target is {'missing' if report['state'] == 'missing' else 'empty'}"
                            f" now and outside {home} (a share that is not mounted?): --fix"
                            f" leaves the link"
                        )
                    elif report["stranded"]:
                        detail += (
                            "; "
                            + _report_detail(report, target, store, link=str(default_p))
                            + "; --fix leaves the link"
                        )
                _row(default_p, label, "drift", detail)
        elif default_p.is_dir():
            n = sum(1 for _ in default_p.iterdir())
            _row(
                default_p,
                label,
                "drift",
                f"real directory ({n} entries): host flm reads and pulls here, not {store}",
            )
        elif default_p.exists():
            _row(default_p, label, "drift", "a file, not a directory or link")
        else:
            _row(default_p, label, "absent", "created on the next FLM pull")

        for parent in (default_p.parent.parent, default_p.parent):
            if ids is None or not os.path.lexists(parent):
                continue
            if parent.is_symlink() or not parent.is_dir():
                _row(parent, f"{parent.name} owner", "drift", "not a plain directory")
            elif parent.stat().st_uid == ids[0] and _writable_by(parent.stat(), *ids):
                _row(parent, f"{parent.name} owner", "ok", f"owned by {_HOST_FLM_USER}")
            else:
                _row(
                    parent,
                    f"{parent.name} owner",
                    "drift",
                    f"not owned by {_HOST_FLM_USER}: hal0-api cannot relink flm's cache",
                )

        if os.path.lexists(store_p) and not store_p.is_dir():
            _row(store_p, "FLM store", "drift", "configured path is not a directory")
        elif not store_p.exists() and ids is not None and not _creatable_by(store, *ids):
            _row(
                store_p,
                "FLM store",
                "drift",
                f"missing, and {_HOST_FLM_USER} cannot create it: install -d -o "
                f"{_FLM_CONTAINER_UID} -g {_HOST_FLM_USER} -m 2775 {store}",
            )

    for other in _flm_dirs_outside_store(store, models_cfg):
        label = "FLM models outside the store"
        try:
            report = _target_report_for_audit(other, store, run=run)
        except Exception as exc:  # the helper raises OSError; never crash doctor
            _row(
                Path(other),
                label,
                "drift",
                f"cannot read it as {_HOST_FLM_USER} ({exc}): not checked",
            )
            continue
        if report["state"] == "dir" and report["stranded"]:
            _row(Path(other), label, "drift", _report_detail(report, other, store))

    leftovers = _moving_leftovers(store)
    if leftovers:
        _row(
            store_p,
            "FLM store: unfinished moves",
            "drift",
            f"an interrupted move left {len(leftovers)} partial cop(ies) in the store: "
            f"{_names(leftovers)}. `sudo hal0 doctor perms --fix` redoes a move whose "
            f"model is still in flm's cache; for any other, inspect it, then rename it to "
            f"its name without the {_MOVING_PREFIX} prefix if it is whole, or remove it if not",
        )

    if store_p.is_dir():
        st = store_p.stat()
        problems = []
        if not _container_can_write(st):
            problems.append(f"container uid {_FLM_CONTAINER_UID} cannot write")
        blocked, unreadable = _folders_the_container_cannot_write(store)
        if unreadable:
            problems.append(
                f"{unreadable} folder(s) inside could not be listed and were not checked"
            )
        if blocked:
            problems.append(
                f"{blocked} folder(s) inside that container uid {_FLM_CONTAINER_UID} cannot "
                f"write, so an in-slot pull into them fails; `sudo hal0 doctor perms --fix` hands them over"
            )
        if ids is not None and not _writable_by(st, *ids):
            problems.append(f"{_HOST_FLM_USER} cannot write (host flm pull)")
        _row(
            store_p,
            "FLM store",
            "drift" if problems else "ok",
            f"uid {st.st_uid}, mode {oct(_stat.S_IMODE(st.st_mode))}"
            + "".join(f"; {p}" for p in problems),
        )
    return rows


#: Longest the link step may run: it can move multi-GB model folders from
#: flm's own cache into the store across filesystems.
_LINK_STEP_TIMEOUT_S = 4 * 3600


def _link_as_service_user(uid: int, gid: int, *, run: Any = None) -> None:
    """Run :func:`ensure_host_flm_store_link` as the service user, from a root caller.

    The store path comes from ``hal0.toml``, which the service user can edit,
    and flm's default dir is in the service user's HOME. Creating dirs there and
    moving files into the store as root would let that user plant files or
    dirs anywhere root can write. As the service user, the move and the link
    can only reach what that user could already write. The child runs with a
    minimal environment and no terminal (:func:`_run_as_service_user`).
    """
    code = (
        "import sys\n"
        "from hal0.providers.flm import FLMStoreLinkError, ensure_host_flm_store_link\n"
        "try:\n"
        "    ensure_host_flm_store_link()\n"
        "except FLMStoreLinkError as exc:\n"
        "    sys.stderr.write(exc.message)\n"
        "    sys.exit(3)\n"
    )
    import subprocess

    try:
        proc = _run_as_service_user(code, [], uid, gid, run=run, timeout=_LINK_STEP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FLMStoreLinkError(
            f"the FLM link step as {_HOST_FLM_USER} did not finish ({type(exc).__name__}); "
            f"some models may already be in the store. Run `hal0 doctor perms` to see "
            f"where things stand."
        ) from exc
    if proc.returncode != 0:
        detail = str(proc.stderr or "").strip() or f"exit {proc.returncode}"
        detail = detail if proc.returncode == 3 else detail.splitlines()[-1]
        raise FLMStoreLinkError(_printable(detail))


def _own_home_dirs(home: str, uid: int, gid: int, *, fchown: Any) -> list[str]:
    """Create ``home/.config`` and ``home/.config/flm`` and hand them to ``uid:gid``.

    Every step goes through a directory fd opened with ``O_NOFOLLOW``, so a
    symlink planted at either name is refused instead of followed (HOME is
    owned by the service user, who can rename entries in it).
    """
    import contextlib

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    done: list[str] = []
    fds = [os.open(home, flags)]
    try:
        path = home
        for name in (".config", "flm"):
            path = os.path.join(path, name)
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o755, dir_fd=fds[-1])
            try:
                fds.append(os.open(name, flags, dir_fd=fds[-1]))
            except OSError as exc:
                raise FLMStoreLinkError(
                    f"{path} is not a plain directory ({exc.strerror}); refusing to "
                    f"follow it as root. Replace it with a directory, then retry.",
                    details={"path": path},
                ) from exc
            fchown(fds[-1], uid, gid)
            done.append(f"{path} → {_HOST_FLM_USER}")
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return done


def _chown_store_for_container(store: str, uid: int, gid: int, *, fchown: Any) -> str:
    """Give the store ``1000:<group>`` 2775 when the service user owns it.

    Opened ``O_NOFOLLOW`` and checked by ``fstat`` on the same fd, so nothing
    the service user points the configured path at is chowned unless it was
    already theirs. Any other owner, uid 1000 included, is left alone.
    """
    if not os.path.normpath(store).endswith(os.sep + os.path.join("flm", "models")):
        # Only the documented layouts (``$HOME/.config/flm/models`` and the
        # co-located ``<store>/flm/models``): the path is hal0's to choose, and
        # a hal0-owned dir such as /etc/hal0 must never go to uid 1000.
        return (
            f"{store} left alone (not a .../flm/models path); chown it to "
            f"{_FLM_CONTAINER_UID}:{_HOST_FLM_USER} mode 2775 yourself"
        )
    try:
        fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        return f"{store} left alone ({exc.strerror})"
    try:
        st = os.fstat(fd)
        if st.st_uid == _FLM_CONTAINER_UID and st.st_gid == gid:
            return _with_folders(
                f"{store} already uid {_FLM_CONTAINER_UID}:{_HOST_FLM_USER}; left alone",
                _own_model_folders_for_container(fd, uid, gid, fchown=fchown),
            )
        if st.st_uid != uid:
            # Not proof hal0 made it: the path comes from hal0.toml, which the
            # service user can edit, and uid 1000 is often a human's account.
            return (
                f"{store} left alone (owned by uid {st.st_uid}); chown it to "
                f"{_FLM_CONTAINER_UID}:{_HOST_FLM_USER} mode 2775 yourself if the NPU "
                f"container must write it"
            )
        fchown(fd, _FLM_CONTAINER_UID, gid)
        os.fchmod(fd, 0o2775)
        owned = _own_model_folders_for_container(fd, uid, gid, fchown=fchown)
    finally:
        os.close(fd)
    return _with_folders(f"{store} → uid {_FLM_CONTAINER_UID}:{_HOST_FLM_USER} mode 2775", owned)


def _with_folders(action: str, owned: int) -> str:
    if not owned:
        return action
    return (
        f"{action}; {owned} entr{'y' if owned == 1 else 'ies'} inside written by "
        f"{_HOST_FLM_USER} → uid {_FLM_CONTAINER_UID}:{_HOST_FLM_USER}"
    )


def _own_model_folders_for_container(store_fd: int, uid: int, gid: int, *, fchown: Any) -> int:
    """Hand what the service user wrote inside the store to ``1000:<group>`` (#3479).

    A model folder that host ``flm`` (the service user) created is owned by
    that user, and the container uid is not in its group, so an in-slot pull
    into that folder fails with ``EACCES``. Walks the store from ``store_fd``
    without following symlinks and changes only directories and regular files
    the service user owns, each opened ``O_NOFOLLOW`` and re-checked by
    ``fstat`` on the same fd; anything else (uid 1000 already, another owner,
    symlinks, devices, and files with more than one hard link, whose inode is
    shared with a file outside the store) is left alone. Directories also get mode 2775 so the
    service user keeps write access through the group, and files get group
    read and write added to their permission bits, with set-uid, set-gid and
    sticky bits dropped. Safe to re-run: a second pass finds nothing to change.
    Returns how many entries changed.
    """
    import stat as _stat

    changed = 0
    for _dirpath, dirnames, filenames, dirfd in os.fwalk(
        ".", dir_fd=store_fd, follow_symlinks=False
    ):
        for name in (*dirnames, *filenames):
            try:
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            except OSError:
                continue
            is_dir = _stat.S_ISDIR(st.st_mode)
            if st.st_uid != uid or not (is_dir or _stat.S_ISREG(st.st_mode)):
                continue
            if not is_dir and st.st_nlink != 1:
                # A hard link shares its inode with a file elsewhere (say one of the
                # service account's own config files): changing it changes that too.
                continue
            if st.st_uid == _FLM_CONTAINER_UID and st.st_gid == gid:
                # Already the container's (a box whose hal0 account is uid 1000).
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if is_dir:
                flags |= os.O_DIRECTORY
            try:
                fd = os.open(name, flags, dir_fd=dirfd)
            except OSError:
                continue
            try:
                again = os.fstat(fd)
                if (again.st_ino, again.st_dev, again.st_uid) != (st.st_ino, st.st_dev, uid):
                    continue
                if not is_dir and again.st_nlink != 1:
                    continue
                fchown(fd, _FLM_CONTAINER_UID, gid)
                if is_dir:
                    os.fchmod(fd, 0o2775)
                else:
                    # Group read and write, so host flm (the service account, in
                    # the group) can still rewrite the file; set-uid, set-gid and
                    # sticky bits are dropped, never set.
                    os.fchmod(fd, (again.st_mode & 0o777) | 0o060)
                changed += 1
            finally:
                os.close(fd)
    return changed


def _folders_the_container_cannot_write(store: str) -> tuple[int, int]:
    """``(blocked, unreadable)`` directories inside ``store``.

    ``blocked``: ones the FLM container uid cannot create entries in.
    ``unreadable``: ones the walk could not list, which were not checked.
    Walked from the store's own ``O_NOFOLLOW`` descriptor with
    ``os.fwalk(follow_symlinks=False)``, which checks each directory it enters
    against what it listed, so a folder swapped for a link mid-walk is never
    entered. Entries are read with ``lstat`` relative to their directory.
    """
    count = 0
    errors: list[OSError] = []
    try:
        top = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0, 1
    try:
        for _dirpath, dirnames, _files, dirfd in os.fwalk(
            ".", dir_fd=top, follow_symlinks=False, onerror=errors.append
        ):
            for name in dirnames:
                try:
                    st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                except OSError:
                    continue
                if not _container_can_write(st):
                    count += 1
    finally:
        os.close(top)
    return count, len(errors)


def repair_host_flm_store_link(*, fchown: Any = os.fchown, link: Any = None) -> list[str]:
    """Root-side repair for #2446; returns the actions taken.

    The ``hal0 doctor perms --fix`` step (the installer runs it before every
    service start, so upgrades get it too):

      1. creates ``$HOME/.config`` and ``.config/flm`` if needed and hands them
         to the service user, so hal0-api (``User=hal0``) can relink flm's cache
         on a later relocation (no-follow, see :func:`_own_home_dirs`);
      2. as the service user (:func:`_link_as_service_user`), creates the store
         if needed, moves models stranded in flm's default dir into it, and
         replaces that dir with the symlink;
      3. gives the store ``1000:<hal0 group>`` mode 2775 if the service user
         owns it (:func:`_chown_store_for_container`), then does the same for
         the folders and files inside that the service user wrote, so an
         in-slot pull can write into them (:func:`_own_model_folders_for_container`,
         #3479).

    Does nothing when neither the store nor flm's cache (or its parent)
    exists. Raises :class:`FLMStoreLinkError` on a symlinked HOME parent, a
    name present in both dirs, a store the service user cannot create, or a
    link to another directory that holds model folders the store lacks (#3480;
    step 3 still runs first, and the link is left as it was).
    Nothing is deleted. ``fchown`` and ``link`` are injectable so the logic is
    testable unprivileged.
    """
    from pathlib import Path

    store, default, relocated = _flm_link_paths()
    store_p, default_p = Path(store), Path(default)
    if not (store_p.exists() or os.path.lexists(default_p) or default_p.parent.exists()):
        return []

    uid, gid = _service_ids()
    actions: list[str] = []
    if relocated:
        actions += _own_home_dirs(str(default_p.parent.parent.parent), uid, gid, fchown=fchown)
        was_linked = default_p.is_symlink() and os.path.realpath(default_p) == os.path.realpath(
            store_p
        )
        was_real_dir = default_p.is_dir() and not default_p.is_symlink()
        try:
            (link or _link_as_service_user)(uid, gid)
        except FLMStoreLinkError as exc:
            # The store's own ownership does not depend on the link: repair it
            # anyway, then report why the link was left alone.
            link_error = exc
        else:
            link_error = None
            if not was_linked:
                # Only a real directory has its models moved; a link to another
                # directory is re-pointed only when it holds nothing the store lacks.
                moved = " (models found there moved into the store)" if was_real_dir else ""
                actions.append(f"{default} → {store}{moved}")
    else:
        link_error = None
    if store_p.is_dir():
        actions.append(_chown_store_for_container(store, uid, gid, fchown=fchown))
    if link_error is not None:
        if actions:
            # doctor prints only the error, so what this run did goes with it.
            raise FLMStoreLinkError(
                f"{link_error.message} Done in this run: {'; '.join(actions)}.",
                details=getattr(link_error, "details", None),
            ) from link_error
        raise link_error
    return actions


# ── Timeouts ───────────────────────────────────────────────────────────────────
# TIER1: separate health budget from infer budget.
#: The one embeddings model FLM's ``--embed 1`` loads (FLM has no per-role
#: model selection). The embed gate names it explicitly: ``/v1/models`` lists
#: only chat tags, so its ``models[0]`` is a chat model, which on FLM 1.0.x may
#: not be installed and gets pulled on first request (#3023).
FLM_EMBED_TAG = "embed-gemma:300m"

_HEALTH_TIMEOUT = httpx.Timeout(5.0)
# The sentinel completion can take a moment on cold NPU; give it a
# more generous read window than llama-server.
_HEALTH_INFER_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)
_INFER_TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=10.0, pool=10.0)


class FLMHealthError(Hal0Error):
    """FLM health probe failed (typed for the error envelope)."""

    code = "slot.not_ready"
    status = 503


class FLMInferError(Hal0Error):
    """FLM inference call failed."""

    code = "dispatch.upstream_failed"
    status = 502


# ── NPU device nodes ──────────────────────────────────────────────────────────
# Strix Halo defaults, kept as the LAST link of the fallback chain below.
_DEFAULT_NPU_ACCEL_NODE = "/dev/accel/accel0"
_DEFAULT_NPU_RENDER_NODE = "/dev/dri/renderD128"


def _npu_device_nodes() -> list[str]:
    """Device nodes to pass through to the FLM container.

    Fallback chain (documented per the hardware-generalization wave):

      1. hardware.json ``npu.accel_path`` / ``npu.render_path`` — the actual
         nodes ``hal0 config hardware --refresh`` detected on this host (a second accel device or
         a non-renderD128 iGPU node lands here);
      2. the Strix Halo constants ``/dev/accel/accel0`` +
         ``/dev/dri/renderD128`` — today's behaviour, used when the snapshot
         is missing, pre-wave (fields absent/empty), or unreadable.

    Raw-JSON read (no pydantic) so spec builds stay cheap and never raise.
    """
    accel = ""
    render = ""
    try:
        import json as _json

        from hal0.config import paths as _paths

        raw = _json.loads(_paths.hardware_json().read_text())
        npu = raw.get("npu") or {}
        if isinstance(npu, dict):
            accel = str(npu.get("accel_path") or "")
            render = str(npu.get("render_path") or "")
    except Exception:
        pass
    return [accel or _DEFAULT_NPU_ACCEL_NODE, render or _DEFAULT_NPU_RENDER_NODE]


def _flm_shadow_role_args(env: dict[str, str]) -> list[str]:
    """Build the ``--embed`` / ``--asr`` argv tail.

    Shared by :meth:`FLMProvider.start_cmd` (native) and
    :meth:`FLMProvider.container_spec` (primary) so the two paths can never
    drift. FLM's ``--embed`` / ``--asr`` are booleans: each loads FLM's single
    bundled model (embed-gemma / whisper) — there is NO ``--embed-model`` /
    ``--asr-model`` flag, so nothing per-role to emit here.
    """
    args: list[str] = []
    if env.get("HAL0_FLM_LOAD_EMBED") == "1":
        args += ["--embed", "1"]
    if env.get("HAL0_FLM_LOAD_ASR") == "1":
        args += ["--asr", "1"]
    if env.get("HAL0_FLM_DECISION"):
        args += ["--decision", env["HAL0_FLM_DECISION"]]
    return args


def _resolve_render_gid() -> int | None:
    """Look up the ``render`` group's numeric gid on the host.

    Slot containers need this group to read /dev/accel/accel0 and
    /dev/dri/renderD128. The gid varies between hosts (993 on Strix Halo
    LXCs, 109 on some bare-metal Debian, etc.) so we resolve once at
    container-spec build time rather than baking it into the image.

    Returns ``None`` if the group can't be resolved — the slot will still
    launch but device reads may fail; the slot's health probe will catch
    it.
    """
    try:
        import grp

        return grp.getgrnam("render").gr_gid
    except (KeyError, ImportError, OSError):
        return None


class FLMProvider(Provider):
    """Provider for the AMD NPU FLM backend.

    Two-tier readiness (Option A — NPU double-free avoidance):

      * :meth:`health` is the CHEAP liveness probe (non-empty ``/v1/models``).
        It issues NO NPU work and is the ONLY probe safe to run on the hot
        paths — the 2s fail-watcher and the per-request readiness gate. FLM
        serialises the single NPU context and double-frees (SIGABRT, status
        134) when an in-flight completion is cancelled or overlapped, so a
        real-inference probe MUST NOT run on a repeating/concurrent path.
      * :meth:`verify_inference` is the one-shot ``/v1/chat/completions``
        sentinel (max_tokens=1). It runs EXACTLY ONCE at the warm→ready
        promotion (:meth:`SlotManager._await_ready`), where there is no
        contention — the slot is not yet dispatchable, the load lock is held,
        and the warming fail-watcher skips health probes. This preserves the
        Tier-1 "listing models is not the same as being able to infer" check
        (haloai lib/slots.py:899-920) without the polling storm that crashed
        the NPU.
    """

    name = "flm"

    # ── Env / argv ─────────────────────────────────────────────────────────────

    def build_env(
        self,
        slot_cfg: dict[str, Any],
        model_info: dict[str, Any],
    ) -> dict[str, str]:
        """Build HAL0_* env vars for an FLM slot.

        Returned vars are stamped into the slot's EnvironmentFile so the
        rendered docker command can refer to them via ``${HAL0_*}``. Kept
        separate from container_spec so non-container callers (tests,
        debug shells, native systemd fallback) can use them too.
        """
        # ADR-0029: a slot dict still carrying tuning keys was not converted;
        # refuse it (``slot.unconverted``) exactly as the llama launch path
        # does, instead of silently ignoring the keys. ``container_spec``
        # builds its env here, so this covers every FLM entry point.
        from hal0.providers.container import _refuse_unconverted, resolve_slot_profile

        _refuse_unconverted(slot_cfg)
        port = slot_cfg.get("port") or slot_cfg.get("slot", {}).get("port", 8086)
        # ADR-0029: FLM's window is the slot profile's ``ctx_size`` (the
        # conversion writes it explicitly for every FLM slot), else 8192.

        ctx = getattr(resolve_slot_profile(slot_cfg), "ctx_size", None) or 8192
        flm_tag = model_info.get("flm_tag") or model_info.get("_model_key") or "qwen3:0.6b"

        npu_table = slot_cfg.get("npu") or {}
        load_asr = "1" if npu_table.get("asr") else "0"
        load_embed = "1" if npu_table.get("embed") else "0"
        load_chat = "1" if npu_table.get("chat", True) not in (False, "0", 0) else "0"

        return {
            "HAL0_FLM_TAG": str(flm_tag),
            "HAL0_PORT": str(port),
            "HAL0_FLM_CTX": str(ctx),
            "HAL0_FLM_LOAD_ASR": load_asr,
            "HAL0_FLM_LOAD_EMBED": load_embed,
            "HAL0_FLM_LOAD_CHAT": load_chat,
            "HAL0_FLM_DECISION": str(npu_table.get("decision") or ""),
        }

    def start_cmd(self, env: dict[str, str]) -> list[str]:
        """Return argv for the native ``flm serve`` invocation.

        Used by tests and the fallback systemd-without-Docker path. The
        primary deployment path is ``container_spec``. Shares the
        ``--embed`` / ``--asr`` tail with it via :func:`_flm_shadow_role_args`.
        """
        binary = os.environ.get("HAL0_FLM_BINARY", f"{_NATIVE_FLM_ROOT}/bin/flm")
        argv = [binary, "serve"]
        if env.get("HAL0_FLM_LOAD_CHAT", "1") == "1":
            argv += [env["HAL0_FLM_TAG"]]
        argv += [
            "--host",
            "0.0.0.0",
            "--port",
            env["HAL0_PORT"],
            "--ctx-len",
            env["HAL0_FLM_CTX"],
        ]
        argv += _flm_shadow_role_args(env)
        return argv

    # ── Image / container spec ─────────────────────────────────────────────────

    def image_ref(self, slot_cfg: dict[str, Any]) -> str:
        """Return the FLM toolbox image reference.

        Resolution (#2234 — the same tier order as
        :func:`hal0.providers.container._resolve_image_ref`, shared via
        :func:`hal0.providers._image.resolve_family_image`):
        ``slot_cfg["image_pin"]`` (top-level or ``[slot]``-nested, honored
        verbatim) → ``[slots].default_images["flm"]`` (operator family
        default) → the runner registry (``HAL0_RUNNER_IMAGE_FLM`` env
        override → the ``manifest.json`` pin) — see
        :func:`hal0.runners.resolve_runner_image`.
        """
        from hal0.providers._image import resolve_family_image

        return resolve_family_image(slot_cfg, "flm")

    def models_store(self, slot_cfg: dict[str, Any]) -> str:
        """Host FLM store the slot mounts at :data:`_CONTAINER_FLM_MODELS`.

        Per-slot ``[_paths].flm_models`` wins (rare, test/debug shape);
        otherwise the shared resolver: ``HAL0_FLM_MODELS_DIR`` env >
        ``[models].flm_store`` > FLM's default HOME cache. The serving slot and
        the one-shot ``flm pull`` / ``flm list`` containers
        (:func:`hal0.providers.flm_cli.resolve_target`) both mount this, so a
        pull lands where the slot reads.
        """
        return slot_flm_store(slot_cfg)

    def prepare_load(self, slot_cfg: dict[str, Any]) -> None:
        """What only a load does: drop the cached FLM catalog (#3442).

        A load or restart can bring a different runner image or model store,
        and the catalog's tags and ``installed`` flags come from both. Called
        once per load by
        :meth:`hal0.providers.container.ContainerProvider.load_sync`, never
        from :meth:`container_spec`, which status and drift reads call on
        every poll and which would defeat the cache.
        """
        reset_flm_catalog_cache()

    def unit_started(self, slot_cfg: dict[str, Any]) -> None:
        """Drop the FLM catalog again once the load has (re)started the unit.

        A catalog read between :meth:`prepare_load` and the start can still
        ``podman exec`` into the old container and cache its answer; this
        second reset discards it. A read while the new container boots falls
        back to a one-shot container of the slot's image
        (:func:`hal0.providers.flm_cli.flm_list_output`), so it reads the new
        image and store.
        """
        reset_flm_catalog_cache()

    def container_spec(
        self,
        slot_cfg: dict[str, Any],
        model_info: dict[str, Any],
    ) -> RuntimeLaunchPlan:
        """Build a RuntimeLaunchPlan for FLM in the toolbox image.

        The toolbox image is self-contained: FLM is built in and lives at
        /opt/fastflowlm/ (binary, libs, xclbins, share assets). The image
        ENTRYPOINT is ``tini -- /usr/local/bin/flm``, so the command we
        pass becomes the flm subcommand + args — no host bind-mount of
        the binary tree is needed.

        Only the model cache is bind-mounted, so ``flm pull`` downloads
        survive container restarts.

        FLM needs ``/dev/accel/accel0`` for the AMD XDNA2 NPU. ``/dev/dri``
        is included because some FLM model loaders hit iGPU helpers
        during init.
        """
        env = self.build_env(slot_cfg, model_info)
        port = int(env["HAL0_PORT"])

        flm_models = self.models_store(slot_cfg)
        _ensure_flm_models_dir(flm_models)

        # Only the model cache is bind-mounted. FLM hardcodes
        # ~/.config/flm/models internally; map our hal0-managed cache
        # to that path. The toolbox image runs as the non-root ``hal0``
        # user (uid 1000, HOME=/var/lib/hal0), so ~/.config resolves to
        # /var/lib/hal0/.config — NOT /root/.config. Mounting at the
        # wrong HOME would silently drop every pulled model into the
        # container's writable overlay and lose it on exit.
        mounts = [Mount(flm_models, _CONTAINER_FLM_MODELS)]

        # Build the argv passed to the image's ENTRYPOINT. The image runs
        # /usr/local/bin/flm via tini, so what we provide here is the
        # subcommand + flags — NOT a binary path. Passing an absolute
        # binary path here would be treated by flm as a stray positional
        # argument and rejected with "too many positional options".
        command: list[str] = ["serve"]
        # Chat modality is the positional tag. Gate it on HAL0_FLM_LOAD_CHAT so
        # toggling NPU · Chat off actually stops serving chat on the container
        # path (previously the tag was passed unconditionally, so the toggle
        # only worked on the native start_cmd fallback). With chat off, FLM
        # serves only the shadow roles (--embed / --asr) and has no LLM.
        if env.get("HAL0_FLM_LOAD_CHAT", "1") == "1":
            command += [env["HAL0_FLM_TAG"]]
        command += [
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
            "--ctx-len",
            env["HAL0_FLM_CTX"],
        ]
        command += _flm_shadow_role_args(env)

        # render group resolves dynamically at run-time; use the numeric gid
        # so the spec doesn't depend on /etc/group in the container.
        render_gid = _resolve_render_gid()

        return RuntimeLaunchPlan(
            image=self.image_ref(slot_cfg),
            command=command,
            # Image-internal paths (the Dockerfile installs FLM at
            # /opt/fastflowlm and XRT at /opt/xilinx/xrt); see _CONTAINER_FLM_ENV.
            env=dict(_CONTAINER_FLM_ENV),
            mounts=mounts,
            # accel node: XDNA2 NPU. render node: iGPU companion. Probe-recorded
            # paths from hardware.json when present; Strix Halo constants
            # otherwise — see _npu_device_nodes for the fallback chain.
            devices=_npu_device_nodes(),
            cap_add=[],
            # apparmor=unconfined is required in LXC; on bare metal a
            # tailored profile would be tighter but Strix Halo deployments
            # under Proxmox LXC are the primary target.
            # seccomp=unconfined matches the GPU slot rendering so
            # the Quadlet renderer doesn't need special-casing here.
            security_opt=["apparmor=unconfined", "seccomp=unconfined"],
            group_add=[str(render_gid)] if render_gid is not None else [],
            port=port,
            # FLM's /v1/* server needs to be reachable from the dispatcher
            # at 127.0.0.1:<port>. Use port-mapping rather than network=host
            # so multiple slots can coexist with overlapping internal ports.
            # The renderer derives --publish=127.0.0.1:<port>:<port> from
            # spec.port declaratively — no hand-rolled "-p" here.
            network_mode="",
            # NPU model weights are pinned in DMA-locked memory; this is the
            # same limit haloai's systemd unit sets.
            ulimits=["memlock=-1"],
        )

    # ── Health / infer ─────────────────────────────────────────────────────────

    async def health(self, port: int) -> dict[str, Any]:
        """Cheap liveness probe — non-empty ``/v1/models``, NO NPU work.

        This is the ONLY health probe safe to run on the hot paths (the 2s
        fail-watcher and the per-request readiness gate). It deliberately does
        NOT issue a ``/v1/chat/completions`` sentinel: FLM serialises the
        single NPU context and its request-cancel path double-frees (SIGABRT,
        status 134), so a real-inference probe fired repeatedly — and
        overlapping real traffic — crashes the container. Real inferability is
        verified once, out of band, by :meth:`verify_inference` at the
        warm→ready promotion.

        Distinguishes "up but still loading" (``ok=False``,
        ``models_endpoint_empty``) from "up and serving a model"
        (``ok=True``). Transport errors surface as ``ok=False`` /
        ``http_error`` so the manager's strike-based fail-watcher can act; a
        read timeout is ``ok=False`` / ``stalled`` (#3752), which it judges on
        the stall ceiling instead.

        Returns {"ok": bool, "status": str, "model": str|None, ...}.
        """
        models_url = f"http://127.0.0.1:{port}/v1/models"
        try:
            async with async_client(timeout=_HEALTH_TIMEOUT) as client:
                models_resp = await client.get(models_url)
                models_resp.raise_for_status()
                data = models_resp.json()
                models = data.get("data", [])
                if not models:
                    return {
                        "ok": False,
                        "status": "models_endpoint_empty",
                        "detail": "/v1/models returned no entries",
                    }
                model_id = models[0].get("id")
            return {"ok": True, "status": "ready", "model": model_id}
        except httpx.ReadTimeout as exc:
            # #3752: accepted, then no answer. FLM serialises the single NPU
            # context, so a busy container answers late; a dead one refuses.
            # ``stalled`` is judged on the fail-watcher's stall ceiling; ``ok``
            # stays False for the callers that only read it (the ASR gate).
            return {"ok": False, "status": "stalled", "detail": str(exc) or "ReadTimeout"}
        except httpx.HTTPError as exc:
            return {"ok": False, "status": "http_error", "detail": str(exc)}
        except Exception as exc:
            # Do not silently swallow — surface the failure to the fail-watcher.
            return {"ok": False, "status": "exception", "detail": str(exc)}

    async def verify_inference(self, port: int, expected_model: str | None) -> dict[str, Any]:
        """One-shot real-inference gate — a single ``/v1/chat/completions``.

        Run EXACTLY ONCE at the warm→ready promotion (see
        :meth:`SlotManager._await_ready`), never on a repeating/concurrent
        path. This is the Tier-1 check that ``/v1/models`` listing a model is
        not proof the NPU can actually produce a token (haloai
        lib/slots.py:899-920).

        ``expected_model`` is the tag the slot was started with (the one the
        load resolved, which may be an override not yet persisted to TOML).
        The sentinel probes that model and no other. FLM's ``/v1/models``
        lists a catalogue, not just the served model: on 0.9.x every installed
        model, on 1.0.x every model FLM knows, installed or not. A chat request
        naming any other tag makes FLM switch weights mid-gate, which
        deadlocks the in-flight load (#1171), or, on 1.0.x, pull a model nobody
        asked for into the shared store (#3023). So when ``expected_model`` is
        empty or not advertised, the gate fails with a clear status instead of
        probing ``models[0]``.

        The sentinel POST is wrapped in :func:`asyncio.shield`: if the load
        coroutine is cancelled mid-flight we must NOT abort an in-progress NPU
        prefill — that is exactly the cancellation FLM double-frees on. The
        gate runs with no contention (slot not yet dispatchable, load lock
        held, warming fail-watcher skips /health), so draining the shielded
        request costs at most the read timeout.

        Returns {"ok": bool, "status": str, "model": str|None, ...}. Never
        raises; a transport failure resolves to ``ok=False`` so the caller can
        hold the slot in the retryable WARMING state rather than a lying READY.
        """
        models_url = f"http://127.0.0.1:{port}/v1/models"
        chat_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        try:
            async with async_client(timeout=_HEALTH_TIMEOUT) as client:
                models_resp = await client.get(models_url)
                models_resp.raise_for_status()
                data = models_resp.json()
                models = data.get("data", [])
                if not models:
                    return {
                        "ok": False,
                        "status": "models_endpoint_empty",
                        "detail": "/v1/models returned no entries",
                    }
                if not expected_model:
                    return {
                        "ok": False,
                        "status": "expected_model_missing",
                        "detail": "no model tag to probe; the gate never guesses one",
                    }
                ids = [m.get("id") for m in models]
                if expected_model not in ids:
                    return {
                        "ok": False,
                        "status": "expected_model_not_served",
                        "detail": (
                            f"/v1/models does not list {expected_model!r}; refusing "
                            "to probe a different model"
                        ),
                        "model": expected_model,
                    }
                model_id = expected_model

            async with async_client(timeout=_HEALTH_INFER_TIMEOUT) as client:
                probe_body = {
                    "model": model_id,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                    "temperature": 0.0,
                    "stream": False,
                }
                # shield: never hand FLM a cancelled prefill (double-free).
                chat_resp = await asyncio.shield(client.post(chat_url, json=probe_body))
                if chat_resp.status_code != 200:
                    return {
                        "ok": False,
                        "status": f"sentinel_completion_http_{chat_resp.status_code}",
                        "detail": chat_resp.text[:200],
                        "model": model_id,
                    }
                try:
                    body = chat_resp.json()
                except Exception:
                    return {
                        "ok": False,
                        "status": "sentinel_completion_unparseable",
                        "model": model_id,
                    }
                if not body.get("choices"):
                    return {
                        "ok": False,
                        "status": "sentinel_completion_no_choices",
                        "model": model_id,
                    }
            return {"ok": True, "status": "ready", "model": model_id}
        except httpx.HTTPError as exc:
            return {"ok": False, "status": "http_error", "detail": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": "exception", "detail": str(exc)}

    async def verify_embed(self, port: int) -> dict[str, Any]:
        """One-shot embeddings gate — a single ``/v1/embeddings`` call.

        The warm→ready sentinel for FLM slots serving EMBED without CHAT
        (``[npu].chat=false``): :meth:`verify_inference`'s chat completion
        would fail because no chat model is loaded, wedging the slot in
        WARMING forever. This exercises the embed path instead — the actual
        role the slot serves — so an embed-primary slot can promote to READY.

        Mirrors :meth:`verify_inference`: reads ``/v1/models`` as a liveness
        check, then a single shielded ``/v1/embeddings`` POST naming
        :data:`FLM_EMBED_TAG` (shield: never hand FLM a cancelled request →
        NPU double-free). It never names ``models[0]``: that list holds chat
        tags only, and on FLM 1.0.x naming an uninstalled one starts a pull
        (#3023). Never raises; a transport failure resolves to ``ok=False``
        (retryable WARMING).
        """
        models_url = f"http://127.0.0.1:{port}/v1/models"
        embed_url = f"http://127.0.0.1:{port}/v1/embeddings"
        try:
            async with async_client(timeout=_HEALTH_TIMEOUT) as client:
                models_resp = await client.get(models_url)
                models_resp.raise_for_status()
                data = models_resp.json()
                models = data.get("data", [])
                if not models:
                    return {
                        "ok": False,
                        "status": "models_endpoint_empty",
                        "detail": "/v1/models returned no entries",
                    }
                model_id = FLM_EMBED_TAG

            async with async_client(timeout=_HEALTH_INFER_TIMEOUT) as client:
                probe_body = {"model": model_id, "input": "ping"}
                resp = await asyncio.shield(client.post(embed_url, json=probe_body))
                if resp.status_code != 200:
                    return {
                        "ok": False,
                        "status": f"sentinel_embed_http_{resp.status_code}",
                        "detail": resp.text[:200],
                        "model": model_id,
                    }
                try:
                    body = resp.json()
                except Exception:
                    return {"ok": False, "status": "sentinel_embed_unparseable", "model": model_id}
                if not body.get("data"):
                    return {"ok": False, "status": "sentinel_embed_no_data", "model": model_id}
            return {"ok": True, "status": "ready", "model": model_id}
        except httpx.HTTPError as exc:
            return {"ok": False, "status": "http_error", "detail": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": "exception", "detail": str(exc)}

    async def infer(self, port: int, body: dict[str, Any]) -> dict[str, Any]:
        """Passthrough /v1/chat/completions to FLM."""
        url = f"http://127.0.0.1:{port}/v1/chat/completions"
        try:
            async with async_client(timeout=_INFER_TIMEOUT) as client:
                resp = await client.post(url, json=body)
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPStatusError as exc:
            raise FLMInferError(
                f"FLM returned HTTP {exc.response.status_code}",
                details={"port": port, "status_code": exc.response.status_code},
            ) from exc
        except httpx.HTTPError as exc:
            raise FLMInferError(
                f"FLM transport error: {exc}",
                details={"port": port},
            ) from exc


# ── FLM catalog probe ─────────────────────────────────────────────────────────
#
# What FLM can actually serve. Slot picking lives in
# hal0.capabilities.catalog, which calls flm_served_models() to learn
# which model tags the NPU advertises.
#
# reset_flm_catalog_cache() drops the cache on hal0's own events: an FLM model
# pull completing (registry/pull.py), an FLM model removal
# (slots/flm_remove.py), an FLM slot load or restart
# (FLMProvider.prepare_load) and a runner-image pull completing
# (registry/runner_pull.py). The TTL is the only thing standing between a
# change made outside hal0 (a `podman pull` by hand, weights copied into the
# store) and a stale catalog.
_FLM_CATALOG_TTL_S = 3600.0

_FLM_CATALOG_CACHE: list[dict[str, Any]] | None = None
_FLM_CATALOG_CACHED_AT: float = 0.0
#: True while the cached catalog stands in for a probe that gave no answer
#: (#2333). The cache then holds ``[]`` for :func:`flm_served_models`, but
#: :func:`flm_catalog` reports ``None``, so "could not ask" never reads as
#: "FLM serves nothing" to a caller that acts on absence.
_FLM_CATALOG_UNANSWERED: bool = False
#: Monotonic invalidation generation. A reset that races a slow probe must
#: prevent that pre-event answer from being installed after the reset.
_FLM_CATALOG_GENERATION = 0
#: Guards the cache, its timestamp, unanswered flag and generation as one unit,
#: so a reader never pairs one probe's catalog with another probe's state.
#: The probe itself runs outside the lock: a slow ``flm list`` must not block
#: readers.
_FLM_CATALOG_LOCK = threading.Lock()
# Held for the whole cold-cache probe so concurrent callers share one
# ``flm list -j`` instead of each spawning its own.
_FLM_CATALOG_PROBE_LOCK = threading.Lock()
#: hal0 ``<tag>-FLM`` id -> FLM native ``family:size`` tag, filled by
#: :func:`flm_id_to_tag` the first time the catalog resolves an id. The map is
#: a pure naming transform, so it outlives the catalog TTL: a configured but
#: stopped NPU slot then costs no ``flm list`` probe per request. Only hits are
#: stored (an unknown id may appear once FLM lists it). Plain-dict item
#: assignment is atomic, so it takes no lock.
_FLM_ID_TAG_MEMO: dict[str, str] = {}


def _classify_flm_model(entry: dict[str, Any]) -> list[str]:
    """Map an ``flm list -j`` entry to hal0 capability strings.

    Rules, applied in order:

      1. ``label`` contains ``"embeddings"``                → ``["embed"]``
      2. chat-y signal (``"reasoning"`` or ``"tool-calling"`` label) →
         ``["chat"]`` and, if ``asr: true`` is also set, append
         ``"stt"`` (e.g. ``gemma4-it:e2b`` is a multimodal chat + asr
         model).
      3. ``asr: true`` alone, no chat-y labels (e.g. ``whisper-v3:turbo``)
         → ``["stt"]``.
      4. Anything else falls back to ``["chat"]``.

    Returned strings line up with the hal0 capability vocabulary used by
    :mod:`hal0.capabilities.catalog` (``embed``, ``chat``, ``stt``).
    """
    labels = set(entry.get("label", []) or [])
    if "embeddings" in labels:
        return ["embed"]
    has_asr = bool(entry.get("asr"))
    if labels & {"reasoning", "tool-calling"}:
        return ["chat", "stt"] if has_asr else ["chat"]
    if has_asr:
        return ["stt"]
    return ["chat"]


def flm_host_spawn_kwargs() -> dict[str, Any]:
    """``subprocess.run`` kwargs to run host ``flm`` as the hal0 identity.

    Sets ``HOME`` so flm resolves ``~/.config/flm/models`` to the real on-disk
    cache, and drops to the ``hal0`` user/group when we have the privilege
    (hal0-api runs as ``root`` in prod). When already running as a non-root
    user (dev/test), ``user=`` would raise ``PermissionError``, so we skip it
    and rely on the caller already being the model owner.

    SYNC CALLERS ONLY: ``user``/``group`` are Popen kwargs (Python ≥ 3.9) that
    uvloop's ``subprocess_exec`` rejects (``ValueError: unexpected kwargs``),
    and hal0-api serves under uvicorn/uvloop. Only ``flm validate`` and the
    catalogue's host fallback use this, both through ``subprocess.run``.
    """
    import pwd

    kwargs: dict[str, Any] = {"env": {**os.environ, "HOME": _HOST_FLM_HOME}}
    try:
        if os.geteuid() == 0:
            pwd.getpwnam(_HOST_FLM_USER)  # raises KeyError if the user is absent
            kwargs["user"] = _HOST_FLM_USER
            kwargs["group"] = _HOST_FLM_USER
    except (KeyError, OSError, AttributeError):
        # Unknown user, or geteuid unavailable (non-POSIX) — run as-is.
        pass
    return kwargs


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Decode the first top-level JSON object in ``text``.

    ``flm list -j`` normally prints clean JSON, but can prepend ``[WARNING]``
    lines (e.g. a model written by a newer flm). Scan to the first ``{`` and
    decode just that object so a stray preamble (or trailing) line can't null
    the whole catalog.
    """
    import json

    start = text.find("{")
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _parse_flm_list(text: str) -> list[dict[str, Any]] | None:
    """The ``models`` list from ``flm list -j`` output, or ``None`` if unusable."""
    payload = _extract_json_object(text)
    if payload is None:
        return None
    models = payload.get("models")
    return models if isinstance(models, list) else None


def _probe_flm_catalog() -> list[dict[str, Any]] | None:
    """Run ``flm list -j`` in the flm runner image and parse the JSON output.

    Runs where the slot serves (:func:`hal0.providers.flm_cli.flm_list_output`):
    ``podman exec`` into the running FLM slot, else a one-shot container of the
    slot's image with the slot's store mount, so ``installed`` reflects the
    store the slot reads and the tag list is the runner's FastFlowLM version,
    not the host ``.deb``'s (#2993). The host binary answers only when neither
    route can (logged as ``flm.cli_host_fallback``).

    Returns the raw model list (FLM's own shape) or ``None`` on any failure;
    the caller treats ``None`` as "advertise NPU with no served models" so the
    dashboard renders cleanly. ``flm list`` needs no NPU device, so it also
    works while a slot holds the NPU and on hosts without XDNA.
    """
    from hal0.providers.flm_cli import flm_list_output

    return flm_list_output(parse=_parse_flm_list)


def flm_validate() -> bool | None:
    """Run host ``flm validate`` — the upstream NPU-runtime health check.

    Deliberately the HOST binary, unlike ``flm pull`` / ``flm list`` (#2993):
    setup runs it to decide whether to set up the NPU lane at all, before any
    runner image is pulled, and what it checks (amdxdna driver, NPU firmware,
    memlock limit) are host facts the container shares. It writes nothing to
    the model store, so a host/runner version gap cannot put wrong weights
    anywhere.

    Unlike :func:`_probe_flm_catalog` (``flm list``, which never touches the
    NPU), ``flm validate`` exercises the actual XDNA runtime. Returns:

    * ``True``  — validation passed (NPU runtime reachable); rc 0.
    * ``False`` — the binary ran but validation failed (NPU hardware absent
      or ``libxrt-npu2`` mismatched); non-zero rc.
    * ``None``  — could not run at all (flm not installed / OS error /
      timeout), so functional state is unknown.

    This mirrors the installer's ``flm validate`` smoke test but records the
    result into ``hardware.json`` (``npu.validated``) so slots and the FLM
    container spec have an authoritative functional signal, not just node
    presence. Runs as the hal0 identity via :func:`flm_host_spawn_kwargs`.
    """
    import subprocess

    try:
        proc = subprocess.run(
            [_HOST_FLM_BIN, "validate"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60.0,
            **flm_host_spawn_kwargs(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    return proc.returncode == 0


def flm_served_models() -> list[dict[str, Any]]:
    """Return what the FLM toolbox can serve, classified into hal0 capabilities.

    Same cache and shape as :func:`flm_catalog`, but a probe that gave no
    answer reads as an empty list so the catalog still renders. Callers that
    act on a tag's absence (``hal0 capabilities migrate``) must use
    :func:`flm_catalog` instead, which keeps that case distinct.
    """
    catalog = flm_catalog()
    return catalog if catalog is not None else []


def flm_catalog() -> list[dict[str, Any]] | None:
    """Return what the FLM toolbox can serve, or ``None`` if the probe gave no answer.

    Tri-state per tag (#2333): a tag in the list is served, a tag missing from
    a list is not, and ``None`` means ``flm list`` could not be asked (missing
    binary, perms, timeout, non-zero exit, unparseable output), so nothing is
    known either way.

    Each entry is a dict in hal0's shape (NOT FLM's raw JSON)::

        {
            "tag":          "embed-gemma:300m",  # id `flm pull / flm serve` consume
            "capabilities": ["embed"],           # hal0 capability strings
            "installed":    False,               # FLM reports weights on disk
            "size_bytes":   300_000_000,         # FLM's reported model size
            "footprint_gb": 0.62,                # FLM's runtime memory estimate
            "family":       "embed-gemma",       # details.family — useful for grouping
        }

    Cached at module scope with a one-hour backstop TTL
    (:data:`_FLM_CATALOG_TTL_S`);
    subsequent calls inside the window are O(1). A failed probe is cached for
    the same TTL as "no answer" (``None`` here, ``[]`` from
    :func:`flm_served_models`) — call :func:`reset_flm_catalog_cache` to force
    an immediate re-probe.
    """
    with _FLM_CATALOG_LOCK:
        if _flm_catalog_fresh():
            return None if _FLM_CATALOG_UNANSWERED else _FLM_CATALOG_CACHE

    with _FLM_CATALOG_PROBE_LOCK:
        # Another caller may have filled the cache while this one waited.
        with _FLM_CATALOG_LOCK:
            if _flm_catalog_fresh():
                return None if _FLM_CATALOG_UNANSWERED else _FLM_CATALOG_CACHE
        return _probe_and_cache_flm_catalog()


def _probe_and_cache_flm_catalog() -> list[dict[str, Any]] | None:
    """Probe and cache a stable result; caller holds the probe lock."""
    import time

    global _FLM_CATALOG_CACHE, _FLM_CATALOG_CACHED_AT, _FLM_CATALOG_UNANSWERED
    while True:
        with _FLM_CATALOG_LOCK:
            generation = _FLM_CATALOG_GENERATION
        raw = _probe_flm_catalog()
        now = time.monotonic()
        if raw is None:
            out: list[dict[str, Any]] = []
            unanswered = True
        else:
            out = []
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                tag = entry.get("model") or entry.get("name")
                if not isinstance(tag, str) or not tag:
                    continue
                details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
                out.append(
                    {
                        "tag": tag,
                        "capabilities": _classify_flm_model(entry),
                        "installed": bool(entry.get("installed")),
                        "size_bytes": int(entry.get("size") or 0),
                        "footprint_gb": float(entry.get("footprint") or 0.0),
                        "family": str(details.get("family") or ""),
                    }
                )
            # A non-empty reply with no usable entry says nothing about which
            # tags are served: keep it "no answer", not "empty".
            unanswered = bool(raw) and not out

        with _FLM_CATALOG_LOCK:
            if generation != _FLM_CATALOG_GENERATION:
                # An event invalidated this probe. Retry after releasing the
                # cache lock so no pre-event answer becomes visible.
                continue
            _FLM_CATALOG_CACHE = out
            _FLM_CATALOG_CACHED_AT = now
            _FLM_CATALOG_UNANSWERED = unanswered
            return None if unanswered else out


def _flm_catalog_fresh() -> bool:
    """True while a cached catalog (answer or "no answer") is inside its TTL."""
    import time

    return (
        _FLM_CATALOG_CACHE is not None
        and (time.monotonic() - _FLM_CATALOG_CACHED_AT) < _FLM_CATALOG_TTL_S
    )


async def flm_served_models_async() -> list[dict[str, Any]]:
    """:func:`flm_served_models` for async callers: never probes on the event loop.

    A fresh cache answers inline. A cold or expired one runs the blocking
    ``flm list -j`` (up to its 30 s timeout) on a worker thread via
    :func:`asyncio.to_thread`, so a slow ``flm`` slows only the caller, not
    every other request, SSE stream and WebSocket (#2334).

    Async code that reaches the catalog through a sync helper
    (``models_for_capability``, :func:`is_flm_tag`, ``is_resolvable``) awaits
    this first, so the helper's own read is a cache hit.
    """
    if _flm_catalog_fresh():
        return flm_served_models()
    return await asyncio.to_thread(flm_served_models)


def reset_flm_catalog_cache() -> None:
    """Invalidate the catalog after a FLM model/image/lifecycle event.

    The next read probes immediately. A one-hour TTL remains only as a
    backstop for changes made outside hal0's event paths.
    """
    global _FLM_CATALOG_CACHE, _FLM_CATALOG_CACHED_AT
    global _FLM_CATALOG_UNANSWERED, _FLM_CATALOG_GENERATION
    with _FLM_CATALOG_LOCK:
        _FLM_CATALOG_GENERATION += 1
        _FLM_CATALOG_CACHE = None
        _FLM_CATALOG_CACHED_AT = 0.0
        _FLM_CATALOG_UNANSWERED = False
    _FLM_ID_TAG_MEMO.clear()


def is_flm_tag(model_id: str) -> bool:
    """True iff ``model_id`` matches an FLM-served tag.

    Routing helper for the pull endpoint: FLM tags are Ollama-style
    ``family:size`` ids (``qwen3:0.6b``, ``deepseek-r1:8b``, …) and
    don't carry HF coords, so the generic HF pull path can't pull them.
    Looks them up against the cached :func:`flm_served_models` so we
    only treat ids the toolbox actually knows about — a stray ``foo:bar``
    falls through to the HF resolver and gets a proper 422.
    """
    if ":" not in model_id:
        return False
    return any(m["tag"] == model_id for m in flm_served_models())


def is_installed_flm_id(model_id: str) -> bool:
    """True iff ``model_id`` names an INSTALLED FLM model (native tag or ``<tag>-FLM`` id).

    FLM models are host-flm-owned tags and are **never** in hal0's ModelRegistry
    (see docs/internal/brain-redesign/{model,slot}-shapes-audit-2026-06-07.md):
    the registry is the source of truth for GGUF/local models only. So the
    slot-apply registry gate (``routes/slots.py``) wrongly rejects a perfectly
    loadable FLM model — yet the npu.toml ``[model].default`` config path loads
    the same id fine. This lets slot-apply accept an on-disk
    FLM model by *provider-resolvability* instead of registry membership.

    ``model_id`` is either FLM's native tag (``gemma4-it:e4b``, the id the
    ``/api/models`` picker rows carry) or the legacy ``-FLM`` form
    (``gemma4-it-e4b-FLM``) that older slots are still bound to; the latter is
    matched against the forward transform of each installed probe tag.
    """
    if ":" in model_id:
        return any(m.get("installed") and m["tag"] == model_id for m in flm_served_models())
    if not model_id.endswith("-FLM"):
        return False
    return any(
        m.get("installed") and m["tag"].replace(":", "-") + "-FLM" == model_id
        for m in flm_served_models()
    )


def flm_id_to_tag(model_id: str) -> str | None:
    """Resolve a hal0 ``<tag>-FLM`` id back to FLM's native ``family:size`` tag.

    Inverse of the forward map in :func:`is_installed_flm_id`
    (``gemma4-it:e2b`` → ``gemma4-it-e2b-FLM``). FLM's ``serve``/``pull``
    subcommands only accept the colon tag, so any code that hands a hal0
    catalog id straight to FLM (the slot manager's ``flm_tag`` stamp) must
    translate first — otherwise FLM answers ``Model not found``.

    Matches on the served-catalog tag regardless of ``installed`` (the
    transform is a pure naming map). Returns the colon tag, or ``None`` when
    ``model_id`` isn't a recognised FLM id or the catalog probe is empty —
    the caller then falls back to the raw id.
    """
    if not model_id.endswith("-FLM"):
        return None
    known = _FLM_ID_TAG_MEMO.get(model_id)
    if known is not None:
        return known
    for m in flm_served_models():
        tag = m.get("tag")
        if isinstance(tag, str) and tag.replace(":", "-") + "-FLM" == model_id:
            # The id -> tag map is a pure naming transform: once resolved it
            # cannot change, so remember it and never ask the catalog again.
            _FLM_ID_TAG_MEMO[model_id] = tag
            return tag
    return None


async def flm_id_to_tag_async(model_id: str) -> str | None:
    """:func:`flm_id_to_tag` for async callers: the catalog read never blocks the loop.

    Only an unresolved ``-FLM`` id reads the catalog; that read goes through
    :func:`flm_served_models_async` first, so a cold cache is probed on a
    worker thread (#2334). A memoized id answers without touching the
    catalog, so a configured-but-stopped NPU slot costs no probe per request.
    """
    if model_id.endswith("-FLM") and model_id not in _FLM_ID_TAG_MEMO:
        await flm_served_models_async()
    return flm_id_to_tag(model_id)


def flm_pull_command(tag: str) -> tuple[list[str], str]:
    """Return ``(argv, store)`` for ``flm pull <tag>`` inside the flm runner image.

    A one-shot ``podman run --rm`` of the FLM slot's image (honouring its
    ``image_pin`` and the runner pin table) with the slot's store mounted where
    the slot mounts it, through the ``hal0-flmctl`` seam
    (:func:`hal0.providers.flm_cli.flm_pull_invocation`, #2993). ``store`` is
    that mount source, which the caller polls for progress and records in the
    registry: the same directory the slot serves from.

    Creates the store first if it does not exist (:func:`require_flm_store`),
    as the host pull path did, so a fresh or relocated store does not fail the
    seam's existence check. Raises :class:`FLMStoreLinkError` when it cannot be
    created, and :class:`~hal0.providers.flm_cli.FLMRunnerUnavailableError`
    when this process cannot reach the image. There is no host-binary fallback.
    """
    from hal0.providers.flm_cli import flm_pull_invocation

    invocation, store = flm_pull_invocation(tag)
    require_flm_store(store)
    return invocation.argv, store


def flm_pull_stop_command(tag: str) -> list[str] | None:
    """argv that removes ``tag``'s pull container, or ``None`` with no seam route.

    The cancel path's last step (:func:`hal0.registry.pull.run_flm_pull`): if
    the pull process has to be killed, podman cannot forward SIGKILL, so the
    container is removed by name through the seam's ``stop-pull`` verb.
    """
    from hal0.providers.flm_cli import flm_pull_stop_argv

    return flm_pull_stop_argv(tag)


_FLM_PROGRESS_RE = re.compile(
    r"Downloading:\s*([0-9.]+)%\s*\(([0-9.]+)\s*([KMGT]?)B\s*/\s*([0-9.]+)\s*([KMGT]?)B\)"
)


def parse_flm_progress(line: str) -> tuple[int, int] | None:
    """Extract ``(bytes_downloaded, bytes_total)`` from a ``flm pull`` line.

    FLM emits progress like::

        [FLM]  Downloading: 38.8% (253.0MB / 652.1MB)

    Returns ``None`` on lines that don't match (status, hash check,
    blank, etc.) so the caller can skip them without branching.
    """
    m = _FLM_PROGRESS_RE.search(line)
    if not m:
        return None
    _pct, cur, cur_unit, tot, tot_unit = m.groups()
    units = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    try:
        bytes_downloaded = int(float(cur) * units[cur_unit])
        bytes_total = int(float(tot) * units[tot_unit])
    except (KeyError, ValueError):
        return None
    return bytes_downloaded, bytes_total
