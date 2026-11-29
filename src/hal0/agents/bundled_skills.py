"""Bundled agent skills hal0 used to ship and no longer does.

``install.sh`` copies ``installer/agent-skills/*`` to
``/usr/share/hal0/skills`` with ``cp -rf`` and the Hermes provisioner links
each entry into ``/etc/hal0/agent-skills``. Neither step removes a skill that
a later release stopped shipping, so it would stay on the box and keep being
offered to the agent. :data:`RETIRED_BUNDLED_SKILLS` names every such skill
explicitly; :func:`prune_retired_skills` removes them from those two
hal0-owned locations only. The operator's drop-in directory
(``/var/lib/hal0/skills``) and any skill name hal0 never shipped are never
touched.

Called by ``install.sh`` (as root, after copying the shipped set) and by
:func:`hal0.updater.updater.run_post_activation_migrations` (best-effort, as
the hal0 user: it unlinks the mirror links). The provisioner never re-links a
retired name.

:func:`ship_bundled_skills` is the update's copy of the installer's step
(#4091): as root, through the ``refresh-agent-skills`` verb of the update seam,
it copies the activated release's ``installer/agent-skills`` into the ship root
and then prunes the retired set, so an updated box reads the skills its release
ships instead of those of the last installer run.
"""

from __future__ import annotations

import argparse
import errno
import logging
import os
import shutil
import stat
import sys
from collections.abc import Iterable
from pathlib import Path

log = logging.getLogger(__name__)

#: Skills a hal0 release shipped and a later one removed. Add a name here in
#: the same change that deletes it from ``installer/agent-skills/``.
RETIRED_BUNDLED_SKILLS: frozenset[str] = frozenset(
    {
        # ROCmFPX quantization toolchain; the quants it produced are no longer
        # loadable by any hal0 runner (ADR-0028).
        "hal0-quantize",
    }
)

#: Single files a shipped skill used to carry and no longer does, relative to the
#: ship root. ``cp -rf`` leaves them in place inside a skill that is still shipped.
RETIRED_BUNDLED_FILES: frozenset[str] = frozenset(
    {
        # Assumed user units and printed parts of tokens (#4013).
        "hal0-service-management/scripts/check-service-env.sh",
    }
)

SHIP_ROOT = Path("/usr/share/hal0/skills")


def mirror_root() -> Path:
    """The provisioner's skill mirror (``/etc/hal0/agent-skills``, HAL0_HOME-aware)."""
    from hal0.config import paths

    return paths.etc() / "agent-skills"


def prune_retired_skills(
    *,
    ship_root: Path | None = SHIP_ROOT,
    mirror: Path | None = None,
    shipped: Iterable[str] = (),
    prune_mirror: bool = True,
) -> list[str]:
    """Remove retired bundled skills; return the paths removed.

    ``prune_mirror=False`` leaves the mirror alone entirely (``mirror=None``
    means "the default mirror", not "none"). The root ship
    (:func:`ship_bundled_skills`) passes it: the mirror is the service
    account's directory, and its links are removed by the unprivileged
    post-activation step, as that account.

    A name still in ``shipped`` (the set this build ships) is never removed,
    so re-adding a skill only needs it taken off the retired list. In the
    mirror only symlinks are removed (the provisioner creates nothing else
    there); in the ship root only directories, plus the single files in
    :data:`RETIRED_BUNDLED_FILES` (a regular file only, and only when its
    resolved parent directory lies inside the resolved ship root). ``ship_root=None`` leaves the
    copies alone (they are root-owned; callers running as the hal0 user only
    unlink the mirror). A path that cannot be removed is logged and skipped.
    """
    keep = set(shipped)
    links_root = mirror if mirror is not None else mirror_root()
    removed: list[str] = []
    for name in sorted(RETIRED_BUNDLED_SKILLS - keep):
        link = links_root / name
        if prune_mirror and link.is_symlink():
            try:
                link.unlink()
                removed.append(str(link))
            except OSError as exc:
                log.warning("skills.retired_unlink_failed path=%s error=%s", link, exc)
        if ship_root is None:
            continue
        copy = ship_root / name
        if copy.is_dir() and not copy.is_symlink():
            try:
                shutil.rmtree(copy)
                removed.append(str(copy))
            except OSError as exc:
                log.warning("skills.retired_remove_failed path=%s error=%s", copy, exc)
    if ship_root is not None:
        resolved_root = ship_root.resolve()
        for rel in sorted(RETIRED_BUNDLED_FILES):
            stale = ship_root / rel
            # Cannot tell an operator-edited copy from the shipped one; that only
            # matters to someone editing the read-only ship root.
            if stale.is_file() and not stale.is_symlink():
                if not stale.parent.resolve().is_relative_to(resolved_root):
                    log.warning(
                        "skills.retired_file_outside_ship_root path=%s root=%s",
                        stale,
                        resolved_root,
                    )
                    continue
                try:
                    stale.unlink()
                    removed.append(str(stale))
                except OSError as exc:
                    log.warning("skills.retired_remove_failed path=%s error=%s", stale, exc)
    for path in removed:
        log.info("skills.retired_removed path=%s", path)
    return removed


#: Where a release keeps the skills it ships, relative to the release tree.
SKILLS_SOURCE = Path("installer") / "agent-skills"

#: Largest single file and largest whole tree the ship reads. The skills are a
#: few dozen small text files; these only stop a packaging fault from making
#: the root helper read a large tree into memory.
MAX_SKILL_FILE_BYTES = 1 << 20  # 1 MiB
MAX_SKILLS_TOTAL_BYTES = 16 << 20  # 16 MiB

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


def _safe_name(name: str) -> bool:
    return name not in ("", ".", "..") and "/" not in name and "\x00" not in name


def _source_files(source: Path) -> list[tuple[tuple[str, ...], bytes, int]]:
    """Every regular file under ``source``: (relative parts, content, mode).

    Walked by descriptor, never followed: a symlink anywhere in the source
    (a directory or a file), or anything that is neither a directory nor a
    regular file, refuses the whole ship with :class:`UnsafePathError`. The
    source is a root-owned release tree the caller has already checked, so a
    link there is a packaging fault, not something to copy around.
    """
    from hal0.security.nofollow import UnsafePathError, open_dir

    out: list[tuple[tuple[str, ...], bytes, int]] = []
    total = 0
    top = open_dir(source)
    try:
        for dirpath, dirnames, filenames, dirfd in os.fwalk(".", dir_fd=top, follow_symlinks=False):
            rel = tuple(part for part in Path(dirpath).parts if part != ".")
            for name in (*dirnames, *filenames):
                if not _safe_name(name):
                    raise UnsafePathError(source.joinpath(*rel, name), "not a plain name")
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise UnsafePathError(source.joinpath(*rel, name), "a symlink in the source")
                if name in dirnames:
                    if not stat.S_ISDIR(st.st_mode):  # pragma: no cover - fwalk sorted it
                        raise UnsafePathError(source.joinpath(*rel, name), "not a directory")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    raise UnsafePathError(source.joinpath(*rel, name), "not a regular file")
                fd = os.open(name, _READ_FLAGS, dir_fd=dirfd)
                with os.fdopen(fd, "rb") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        raise UnsafePathError(source.joinpath(*rel, name), "replaced while read")
                    # One byte past the cap tells "at the cap" from "over it".
                    data = fh.read(MAX_SKILL_FILE_BYTES + 1)
                if len(data) > MAX_SKILL_FILE_BYTES:
                    raise UnsafePathError(
                        source.joinpath(*rel, name), f"larger than {MAX_SKILL_FILE_BYTES} bytes"
                    )
                total += len(data)
                if total > MAX_SKILLS_TOTAL_BYTES:
                    raise UnsafePathError(
                        source, f"more than {MAX_SKILLS_TOTAL_BYTES} bytes in all"
                    )
                out.append(((*rel, name), data, stat.S_IMODE(st.st_mode)))
    finally:
        os.close(top)
    return out


def _refuse_links_on_the_way(ship_root: Path, parts: tuple[str, ...]) -> None:
    """Refuse a symlink at any component below ``ship_root``, the file's own included.

    ``nofollow`` follows a link inside a root-owned directory (only root could
    have put it there); the ship refuses it anyway, so nothing it writes can
    land outside the ship root through a link, whoever made it.
    """
    from hal0.security.nofollow import UnsafePathError, open_dir

    fd = open_dir(ship_root, require_trusted_dir=True)
    try:
        walked = ship_root
        for index, name in enumerate(parts):
            walked = walked / name
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return  # created below by write_file, through descriptors
            if stat.S_ISLNK(st.st_mode):
                raise UnsafePathError(walked, "a symlink in the ship root")
            if index == len(parts) - 1:
                if not stat.S_ISREG(st.st_mode):
                    raise UnsafePathError(walked, "not a regular file")
                return
            try:
                nfd = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise UnsafePathError(walked, "a symlink or not a directory") from exc
                raise
            os.close(fd)
            fd = nfd
    finally:
        os.close(fd)


def ship_bundled_skills(
    release: Path,
    *,
    ship_root: Path = SHIP_ROOT,
) -> dict[str, object]:
    """Copy ``release``'s bundled skills into ``ship_root``, then prune the retired set.

    The installer's ``cp -rf installer/agent-skills/* /usr/share/hal0/skills/``
    plus :func:`prune_retired_skills`, done so that it cannot be steered:

    * The source is read by descriptor and refuses any link (:func:`_source_files`).
    * ``ship_root`` must be a directory only root can write
      (``require_trusted_dir``); it is created ``0755`` when missing.
    * Every destination is ``ship_root`` joined with the source's plain names,
      so it cannot leave the ship root, and a symlink at any component below
      the ship root, the file included, refuses the ship
      (:func:`_refuse_links_on_the_way`).
    * Files are written with :func:`hal0.security.nofollow.write_file`
      (temp file, ``fchmod``/``fchown`` on its descriptor, rename): owner
      ``root:root``, mode the source's mode limited to ``0755`` and at least
      ``0444``. Nothing is changed by pathname.
    * Like ``cp -rf``, a file the release no longer ships is left alone, except
      what :func:`prune_retired_skills` removes: only names on the retired lists.
    * It touches nothing outside the ship root. The skill mirror
      (``/etc/hal0/agent-skills``) belongs to the service account, so the prune
      runs with ``prune_mirror=False``; the mirror's retired links are removed by
      the unprivileged post-activation step, as that account.
    * The source is capped: :data:`MAX_SKILL_FILE_BYTES` per file and
      :data:`MAX_SKILLS_TOTAL_BYTES` in all; past either the ship is refused.

    Root only (the caller is the update seam). Returns
    ``{"status": "shipped", "skills": [...], "files": n, "pruned": [...]}``,
    ``{"status": "no-source"}`` when the release ships no skills, and raises
    :class:`hal0.security.nofollow.UnsafePathError` or ``OSError`` otherwise.
    """
    from hal0.security.nofollow import open_dir, write_file

    source = release / SKILLS_SOURCE
    if not source.is_dir() or source.is_symlink():
        return {"status": "no-source"}
    files = _source_files(source)
    os.close(open_dir(ship_root, create=True, mkdir_mode=0o755, require_trusted_dir=True))
    for parts, data, mode in files:
        _refuse_links_on_the_way(ship_root, parts)
        write_file(
            ship_root.joinpath(*parts),
            data,
            mode=(mode & 0o755) | 0o444,
            owner=(0, 0),
            create_dirs=True,
            mkdir_mode=0o755,
            require_trusted_dir=True,
        )
    shipped = sorted({parts[0] for parts, _data, _mode in files if len(parts) > 1})
    pruned = prune_retired_skills(ship_root=ship_root, shipped=shipped, prune_mirror=False)
    log.info("skills.shipped skills=%d files=%d pruned=%d", len(shipped), len(files), len(pruned))
    return {"status": "shipped", "skills": shipped, "files": len(files), "pruned": pruned}


def main(argv: list[str] | None = None) -> int:
    """``python -m hal0.agents.bundled_skills`` — install.sh's prune step."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ship-root", type=Path, default=SHIP_ROOT)
    parser.add_argument("--mirror-root", type=Path, default=None)
    parser.add_argument(
        "--shipped-from",
        type=Path,
        default=None,
        help="directory holding the skills this build ships (installer/agent-skills)",
    )
    args = parser.parse_args(argv)
    shipped: list[str] = []
    if args.shipped_from is not None and args.shipped_from.is_dir():
        shipped = [p.name for p in args.shipped_from.iterdir() if p.is_dir()]
    for path in prune_retired_skills(
        ship_root=args.ship_root, mirror=args.mirror_root, shipped=shipped
    ):
        print(f"removed retired skill {path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())


__all__ = [
    "MAX_SKILLS_TOTAL_BYTES",
    "MAX_SKILL_FILE_BYTES",
    "RETIRED_BUNDLED_FILES",
    "RETIRED_BUNDLED_SKILLS",
    "SHIP_ROOT",
    "SKILLS_SOURCE",
    "main",
    "mirror_root",
    "prune_retired_skills",
    "ship_bundled_skills",
]
