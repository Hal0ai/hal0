"""Client-side helpers for hal0's engine-compatible memory endpoint.

``/api/memory/compat`` (:mod:`hal0.api.routes.memory_compat`, ADR-0058
decision 4b) is where hal0 points a Hindsight coding-agents client: the Pi
driver (``harnesses.pi`` in ``~/.hindsight/coding-agent.json``) and
``hal0 memory agents install`` (``harnesses.<harness>``). Both write the
address from :func:`compat_url` and write the shared file through
:func:`write_client_config`.

Whether a stored key is still good is decided against the bridge store, never
from an HTTP answer: hal0-api also answers 401 for a valid key when it cannot
read ``bridge.db``, or when ``[bridge] enabled`` was switched on after it
started. :func:`compat_accepts` is therefore advisory: ``False`` may only stop
a caller from writing a key it was handed, never make one replace a key.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hal0.system import owner_fs
from hal0.system.owner_fs import UnsafePath

#: The endpoint's prefix on hal0-api.
COMPAT_PATH = "/api/memory/compat"


def compat_url(api_base: str) -> str:
    """The ``apiUrl`` a client uses: hal0-api's origin plus :data:`COMPAT_PATH`."""
    return f"{api_base.rstrip('/')}{COMPAT_PATH}"


def compat_accepts(url: str, token: str, *, timeout: float = 5.0) -> bool | None:
    """Whether the endpoint at ``url`` accepts ``token`` as a memory client.

    ``True`` on a 200 from ``<url>/health`` (the route is BRIDGE class: it
    needs a bridge key with the ``memory`` scope, or the admin credential),
    ``False`` on 401 or 403, ``None`` when that cannot be told (hal0-api or
    the engine down, any other answer). A 401 is not proof the key is dead
    (see the module docstring), so no caller rotates a key on ``False``.
    """
    import httpx

    try:
        resp = httpx.get(
            f"{url}/health", headers={"Authorization": f"Bearer {token}"}, timeout=timeout
        )
    except httpx.HTTPError:
        return None
    if resp.status_code == 200:
        return True
    if resp.status_code in (401, 403):
        return False
    return None


def is_managed_section(section: dict[str, Any], client: str) -> bool:
    """Whether hal0 may rewrite this ``harnesses.<harness>`` section: its
    ``apiUrl`` is absent or hal0's endpoint, and its ``apiToken`` is absent or
    a key of bridge client ``client`` (:func:`hal0.bridge.keys.name_of`).
    Anything else was set by someone else and is left alone."""
    from hal0.bridge.keys import name_of

    url = section.get("apiUrl")
    token = section.get("apiToken")
    return (
        url in (None, "") or (isinstance(url, str) and url.rstrip("/").endswith(COMPAT_PATH))
    ) and (token in (None, "") or (isinstance(token, str) and name_of(token) == client))


def _allowed_owners(home: Path) -> set[int]:
    owners = {os.geteuid()}
    with contextlib.suppress(OSError):
        owners.add(os.stat(home).st_uid)
    return owners


def checked_config_path(path: Path, home: Path, *, doing: str = "written") -> Path:
    """``path`` resolved, refused (:class:`UnsafePath`) when unsafe to write
    (or, with ``doing="read"``, to read: the word the refusal ends with).

    The resolved file must lie under ``home`` (a symlink into a dotfiles
    checkout in the home is fine; one leaving it is not) and, when it exists,
    be a regular file owned by this process's euid or by the home's owner.
    This check alone does not stop a home's owner from swapping a directory
    for a symlink after it ran, so a root process never acts on its answer in
    a home it does not own: :func:`write_client_config` and
    :func:`read_client_config` do that work as the home's owner instead.
    """
    home_r = home.resolve()
    target = path.resolve()
    if not target.is_relative_to(home_r):
        raise UnsafePath(f"{path} resolves to {target}, outside {home_r}; not {doing}")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return target
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePath(f"{target} is not a regular file; not {doing}")
    if st.st_uid not in _allowed_owners(home):
        raise UnsafePath(
            f"{target} belongs to uid {st.st_uid}, not this user or the home's owner; not {doing}"
        )
    return target


# ── root in another user's home ────────────────────────────────────────────
#
# Root never acts on checked_config_path's answer in a home it does not own:
# the read or write runs through hal0.system.owner_fs.as_owner, as the home's
# owner in someone else's home, and in a root-owned home only along a path
# nobody but root can change (#3613).


def _as_home_owner(home: Path, path: Path, fn: Callable[[], bytes]) -> bytes:
    """``fn()`` through :func:`hal0.system.owner_fs.as_owner`, with the
    client config's own target check."""
    return owner_fs.as_owner(home, path, fn, check=lambda p: checked_config_path(p, home))


def _write_here(path: Path, home: Path, body: bytes, max_mode: int | None) -> bytes:
    """The write itself, as whoever this process is. See :func:`write_client_config`."""
    target = checked_config_path(path, home)
    try:
        st: os.stat_result | None = os.stat(target)
    except FileNotFoundError:
        st = None
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    try:
        tst = os.lstat(tmp)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(tst.st_mode) or tst.st_uid not in _allowed_owners(home):
            raise UnsafePath(f"{tmp} is in the way and is not ours to remove; not written")
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(body)
        while view:
            view = view[os.write(fd, view) :]
        if st is None:
            os.fchmod(fd, 0o600)
        else:
            mode = stat.S_IMODE(st.st_mode)
            os.fchmod(fd, mode & max_mode if max_mode is not None else mode)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.close(fd)
    os.replace(tmp, target)
    with contextlib.suppress(OSError):
        dfd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    return b""


def write_client_config(
    path: Path, data: dict[str, Any], *, home: Path, max_mode: int | None = None
) -> None:
    """Write the shared client config atomically. Raises ``OSError``.

    The target is :func:`checked_config_path`; a symlink is written through
    (the link stays); root in its own home follows only links it owns, in directories only it can write. The temporary file beside it is created with
    ``O_CREAT | O_EXCL | O_NOFOLLOW`` at 0600 and fsynced before the rename,
    after removing a stale one only when it is a regular file of an allowed
    owner. An existing file keeps its mode (narrowed to ``max_mode`` when
    given, never widened); a new one is 0600.

    Root writes only in a home it owns, with a root-only directory tree; in
    anyone else's home the whole write runs as the home's owner
    (:func:`_as_home_owner`), so a new file is theirs. Keys keep their order:
    the file is shared and is not reordered.
    """
    body = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    _as_home_owner(home, path, lambda: _write_here(path, home, body, max_mode))


def _read_here(path: Path, home: Path) -> bytes:
    target = checked_config_path(path, home, doing="read")
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath(f"{target} is not a regular file; not read")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


#: The first byte of :func:`_probe_here`'s answer.
_ABSENT, _PRESENT = b"A", b"P"


def _probe_here(path: Path, home: Path) -> bytes:
    """Whether anything is at ``path`` (``lstat``, so a link counts as there
    even when it leads nowhere), and the file's bytes when it is. As whoever
    this process is; see :func:`read_client_config_for_check`."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return _ABSENT
    except NotADirectoryError:
        # Something other than a directory is where the config's directory
        # should be: name that, not the file that cannot be under it.
        raise owner_fs.UnsafePath(f"{path.parent} is not a directory; not read") from None
    return _PRESENT + _read_here(path, home)


def read_client_config_for_check(path: Path, home: Path) -> dict[str, Any] | None:
    """The client config at ``path`` for a check that must not take an
    unreadable file for an absent one: ``None`` only when nothing is there.

    The look and the read are one piece of work as the home's owner, so root
    never looks at a path in another account's home itself, and both are
    under the owner helper's time limit. Raises ``OSError`` (an
    :class:`~hal0.system.owner_fs.UnsafePath` for a link out of the home or
    something that is not a regular file) or ``ValueError`` (not JSON, or
    not a JSON object) for a file that is there and cannot be used, and
    :class:`~hal0.system.owner_fs.OwnerWorkTimeout` when the work stopped."""
    answer = _as_home_owner(home, path, lambda: _probe_here(path, home))
    if answer[:1] == _ABSENT:
        return None
    try:
        data = json.loads(answer[1:].decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8 text") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc.msg})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} holds a JSON {type(data).__name__}, not an object")
    return data


def read_client_config(path: Path, home: Path) -> dict[str, Any] | None:
    """The client config at ``path`` as an object, or ``None`` when it is
    missing, unreadable, not a JSON object, or fails :func:`checked_config_path`.
    Read as the home's owner when root is in someone else's home."""
    try:
        raw = _as_home_owner(home, path, lambda: _read_here(path, home))
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
