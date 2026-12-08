"""A read-only listing of the files under a registered project folder.

The listing exists so a chat can offer the folder's files for an @mention. It names files, never
reads them. Three limits keep it from becoming a way out of the folder:

* a symbolic link is never followed and never listed, so a link inside the folder cannot name a
  file or a directory outside it;
* every entry is checked to resolve under the folder before it is listed;
* the answer holds at most ``MAX_FILES`` names and says when it stopped early.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MAX_FILES = 2000
MAX_DEPTH = 8
#: Folders that hold tooling state or downloads, not the project's own files.
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})


@dataclass(frozen=True)
class FileListing:
    files: list[dict[str, object]]
    truncated: bool


def list_project_files(root: Path, *, limit: int = MAX_FILES) -> FileListing:
    """Files under ``root`` as ``{path, size}``, paths relative to ``root`` and sorted."""
    base = root.resolve()
    found: list[dict[str, object]] = []
    truncated = False
    for here, dirs, names in os.walk(base, followlinks=False):
        here_path = Path(here)
        depth = len(here_path.relative_to(base).parts)
        # Prune in place: a symlinked directory shows up in `dirs` but is never entered.
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in SKIP_DIRS and depth < MAX_DEPTH and not (here_path / d).is_symlink()
        )
        for name in sorted(names):
            entry = here_path / name
            if entry.is_symlink():
                continue
            try:
                inside = entry.resolve().is_relative_to(base)
                size = entry.stat().st_size
            except OSError:
                continue
            if not inside or not entry.is_file():
                continue
            if len(found) >= limit:
                truncated = True
                break
            found.append({"path": entry.relative_to(base).as_posix(), "size": size})
        if truncated:
            break
    found.sort(key=lambda f: str(f["path"]))
    return FileListing(found, truncated)


MAX_NAMED_FILES = 20
MAX_NAME_LEN = 400


def resolve_project_files(root: Path, names: list[str]) -> list[str]:
    """Check project-relative ``names`` and return them as clean relative posix paths.

    A name must be a plain relative path to an existing regular file that resolves under
    ``root``. A symbolic link anywhere on the way, an absolute path, ``..``, a control
    character or a name that is not a file refuses the whole list.
    """
    from hal0.errors import BadRequest

    if len(names) > MAX_NAMED_FILES:
        raise BadRequest(f"at most {MAX_NAMED_FILES} files", code="run.files_too_many")
    base = root.resolve()
    clean: list[str] = []
    for raw in names:
        parts = raw.replace("\\", "/").split("/")
        if (
            not raw
            or len(raw) > MAX_NAME_LEN
            or any(ord(c) < 32 for c in raw)
            or raw.startswith("/")
            or any(p in ("", ".", "..") for p in parts)
        ):
            raise BadRequest("a file must be a path inside the project", code="run.files_path")
        here = base
        for part in parts:
            here = here / part
            if here.is_symlink():
                raise BadRequest("a file must be a path inside the project", code="run.files_path")
        try:
            resolved = here.resolve(strict=True)
        except OSError:
            raise BadRequest(
                f"no such file in the project: {raw}", code="run.files_missing"
            ) from None
        if base not in resolved.parents or not resolved.is_file():
            raise BadRequest("a file must be a path inside the project", code="run.files_path")
        clean.append("/".join(parts))
    return clean
