"""Who owns hal0's entries in a Pi profile, and the repair of root-owned ones (#4293).

A Pi profile an earlier hal0 installed as root can hold root-owned entries in
the operator's home, which the home's owner (whom every write now runs as)
cannot replace. Two parts share one walk over exactly the entries hal0
manages there:

* :func:`foreign_entries`, run as the home's owner (inside
  :func:`hal0.system.owner_fs.as_owner`, under its time limit): the managed
  entries that owner does not own and cannot replace, the directories it
  cannot look into, and anything on another filesystem. Read-only.
* :func:`plan_repair` and :func:`apply_repair`, run as root by
  ``hal0 agent repair pi``: give root-owned managed regular files and
  directories to the home's owner. Each is reached from the home by
  descriptor, every component opened ``O_NOFOLLOW``, and changed with
  ``fchown`` on a descriptor opened without following a link, after checking
  on that descriptor that it is the entry that was approved. A link is never
  re-owned: once its directory belongs to the account, the account (and
  hal0's own writes, which replace by rename) can replace it. The apply
  changes only the entries of the plan the operator approved, each known by
  its path, device and inode, and stops at anything else.

A managed path reached through a link (``.pi``, ``.pi/agent``, ``themes`` or
``extensions`` linked into a dotfiles directory) is checked, not skipped. Detection, which is
read-only and runs as the owner, follows such a link when its target is a
directory inside the home on the home's filesystem, and names the link
otherwise. The repair runs as root and never follows a link an account
controls: it refuses, naming the link. A link at the end of a managed path, an
extension tree's root included, is not followed: the install removes the link
itself and writes a real directory, so it is judged as any link is.

The walk does not leave the home's filesystem and is bounded: at most
:data:`MAX_DEPTH` components below the home and :data:`MAX_ENTRIES` entries,
past which it stops with :class:`ProfileWalkRefused`.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

#: The directories hal0 creates for the profile, relative to the home.
MANAGED_DIRS = (".pi", ".pi/agent", ".pi/agent/themes", ".pi/agent/extensions")
#: The files hal0 writes there.
MANAGED_FILES = (".pi/agent/settings.json", ".pi/agent/mcp.json", ".pi/agent/themes/hal0.json")
#: The extension trees hal0 deploys; everything under them is hal0's.
MANAGED_TREES = (".pi/agent/extensions/hal0-provider", ".pi/agent/extensions/hindsight")

#: The deepest entry the walk goes to, in path components below the home.
MAX_DEPTH = 40
#: The most entries the walk looks at.
MAX_ENTRIES = 50_000

#: The uid the repair gives entries back from. A module-level seam for tests,
#: which cannot create root-owned files.
_ROOT_UID = 0

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
#: A descriptor that only names a directory (no read permission needed), enough
#: to ``fstat`` it and to open ``..`` from it, which needs search permission.
_DIR_PATH = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC

#: Why an entry was not looked into.
CANNOT_LOOK = "cannot be looked into"
OTHER_FILESYSTEM = "is on another filesystem; not entered"
#: Why a link on the way to a managed entry was not followed.
LINK_NOT_FOLLOWED = (
    "is a link to a directory; hal0 does not change owners through a link. Replace the link "
    "with a real directory, or change the owners behind it yourself"
)
LINK_LEAVES_HOME = "is a link that does not stay inside the home's filesystem; not entered"
LINK_NO_DIRECTORY = "is a link that does not lead to a directory; not entered"

#: Parent steps taken to find whether a link's target is inside the home.
_CLIMB_LIMIT = 4096
_DIR_VIA_LINK = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


class ProfileWalkRefused(OSError):
    """The walk stopped: the profile is deeper or larger than hal0 manages."""


class RepairStopped(OSError):
    """The apply met something the approved plan did not hold; ``done`` is
    what it had already changed."""

    def __init__(self, message: str, done: list[str]) -> None:
        super().__init__(errno.EAGAIN, message)
        self.done = done


def _stat_at(name: str, dir_fd: int) -> os.stat_result:
    """``lstat`` of ``name`` in ``dir_fd``. A module-level seam for tests."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


@dataclass(frozen=True)
class Seen:
    """One managed entry the walk reached: its parent's descriptor (valid only
    while the walk is at it), its name there, its path relative to the home,
    its ``lstat``, its parent's owner, and ``note`` when it was not looked
    into (:data:`CANNOT_LOOK`, :data:`OTHER_FILESYSTEM`)."""

    parent_fd: int
    name: str
    rel: str
    st: os.stat_result
    parent_uid: int
    note: str | None = None


class _Walk:
    def __init__(self, home_fd: int, follow_links: bool) -> None:
        self.home_fd = home_fd
        self.follow_links = follow_links
        home_st = os.fstat(home_fd)
        self.dev = home_st.st_dev
        self.home_id = (home_st.st_dev, home_st.st_ino)
        self.noted: set[str] = set()
        self.home_uid = home_st.st_uid
        self.seen: set[str] = set()
        self.count = 0
        self.opened: list[int] = []

    def _names(self, fd: int) -> Iterator[str]:
        """The sorted names in directory ``fd``, read only as far as the entries
        still allowed: a directory with more than that is refused as the count
        refuses it, before its names are all buffered."""
        left = MAX_ENTRIES - self.count
        names: list[str] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                names.append(entry.name)
                if len(names) > left:
                    raise self._too_many()
        return iter(sorted(names))

    @staticmethod
    def _too_many() -> ProfileWalkRefused:
        return ProfileWalkRefused(
            errno.E2BIG, f"pi's profile holds more than {MAX_ENTRIES} entries; not walked"
        )

    def _counted(self, rel: str) -> bool:
        """Whether ``rel`` is new; counts it, and stops past the bounds."""
        if rel in self.seen:
            return False
        self.seen.add(rel)
        self.count += 1
        if self.count > MAX_ENTRIES:
            raise self._too_many()
        if rel.count("/") + 1 > MAX_DEPTH:
            raise ProfileWalkRefused(
                errno.E2BIG, f"{rel!r} is deeper than {MAX_DEPTH} levels; not walked"
            )
        return True

    def _dev_note(self, st: os.stat_result) -> str | None:
        """:data:`OTHER_FILESYSTEM` for an entry not on the home's filesystem
        (a mount on a file as well as on a directory), else ``None``."""
        return OTHER_FILESYSTEM if st.st_dev != self.dev else None

    def _enter(self, dfd: int, name: str, st: os.stat_result) -> tuple[int | None, str | None]:
        """Open the directory ``name`` in ``dfd`` that ``st`` described, or say
        why not. The descriptor is checked to be that same directory."""
        if st.st_dev != self.dev:
            return None, OTHER_FILESYSTEM
        if not os.access(name, os.R_OK | os.X_OK, dir_fd=dfd, follow_symlinks=False):
            return None, CANNOT_LOOK
        try:
            fd = os.open(name, _DIR, dir_fd=dfd)
        except PermissionError:
            return None, CANNOT_LOOK
        got = os.fstat(fd)
        if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
            os.close(fd)
            raise OSError(errno.ESTALE, f"{name!r} changed while it was looked at; not walked")
        return fd, None

    def _inside_home(self, fd: int) -> bool:
        """Whether the directory ``fd`` is the home or below it, by climbing
        ``..`` from the descriptor until the home or the filesystem's root."""
        cur = os.dup(fd)
        try:
            for _ in range(_CLIMB_LIMIT):
                st = os.fstat(cur)
                if (st.st_dev, st.st_ino) == self.home_id:
                    return True
                if st.st_dev != self.dev:
                    return False
                up = os.open("..", _DIR_PATH, dir_fd=cur)
                up_st = os.fstat(up)
                os.close(cur)
                cur = up
                if (up_st.st_dev, up_st.st_ino) == (st.st_dev, st.st_ino):
                    return False  # the root: ``..`` is itself
            return False
        except PermissionError:
            return False
        finally:
            os.close(cur)

    def _follow(self, dfd: int, name: str) -> tuple[int | None, str | None]:
        """Open the directory the link ``name`` in ``dfd`` leads to, or say
        why not: it must be a directory inside the home, on its filesystem,
        that can be looked into. What was opened is what is checked."""
        try:
            fd = os.open(name, _DIR_VIA_LINK, dir_fd=dfd)
        except PermissionError:
            return None, CANNOT_LOOK
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR):
                return None, LINK_NO_DIRECTORY
            raise
        try:
            if (
                os.fstat(fd).st_dev != self.dev
                or not os.access(".", os.R_OK | os.X_OK, dir_fd=fd)
                or not self._inside_home(fd)
            ):
                os.close(fd)
                return None, LINK_LEAVES_HOME
        except BaseException:
            os.close(fd)
            raise
        return fd, None

    def path(self, rel: str, whole_tree: bool) -> Iterator[Seen]:
        parts = rel.split("/")
        fd, parent_uid = self.home_fd, self.home_uid
        for i, part in enumerate(parts):
            here = "/".join(parts[: i + 1])
            try:
                st = _stat_at(part, fd)
            except FileNotFoundError:
                return
            last = i == len(parts) - 1
            descend = not last or whole_tree
            # Only a link on the way to a managed entry is followed. The link at
            # the end of a path, a tree root included, is never written through:
            # the install removes the link itself and writes a real directory.
            if not last and stat.S_ISLNK(st.st_mode):
                if self._counted(here):
                    yield Seen(fd, part, here, st, parent_uid, self._dev_note(st))
                lfd, why = (
                    self._follow(fd, part) if self.follow_links else (None, LINK_NOT_FOLLOWED)
                )
                if lfd is None:
                    if here not in self.noted:
                        self.noted.add(here)
                        yield Seen(fd, part, here, st, parent_uid, why)
                    return
                self.opened.append(lfd)
                # Judge the directory really there, not only the link to it
                # (already counted: the same path, so one entry).
                yield Seen(fd, part, here, _stat_at(".", lfd), parent_uid, None)
                fd, parent_uid = lfd, os.fstat(lfd).st_uid
                continue
            if not (descend and stat.S_ISDIR(st.st_mode)):
                if self._counted(here):
                    yield Seen(fd, part, here, st, parent_uid, self._dev_note(st))
                return
            nfd, note = self._enter(fd, part, st)
            if nfd is not None:
                self.opened.append(nfd)
            if self._counted(here):
                yield Seen(fd, part, here, st, parent_uid, note)
            if nfd is None:
                return
            fd, parent_uid = nfd, st.st_uid
        if whole_tree:
            yield from self.tree(fd, rel, parent_uid)

    def tree(self, top_fd: int, top_rel: str, top_uid: int) -> Iterator[Seen]:
        """Everything under ``top_fd``, parents before children, iteratively.
        A directory's descriptor is closed once its entries are done, so the
        walk holds at most one per level."""
        stack: list[tuple[int, str, int, Iterator[str]]] = [
            (top_fd, top_rel, top_uid, self._names(top_fd))
        ]
        try:
            yield from self._tree(stack)
        finally:
            for dfd, *_ in stack[1:]:
                with contextlib.suppress(OSError):
                    os.close(dfd)

    def _tree(self, stack: list[tuple[int, str, int, Iterator[str]]]) -> Iterator[Seen]:
        while stack:
            dfd, drel, duid, names = stack[-1]
            name = next(names, None)
            if name is None:
                stack.pop()
                if stack:  # the top is the caller's
                    os.close(dfd)
                continue
            here = f"{drel}/{name}"
            try:
                st = _stat_at(name, dfd)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                if self._counted(here):
                    yield Seen(dfd, name, here, st, duid, self._dev_note(st))
                continue
            if not self._counted(here):
                continue
            nfd, note = self._enter(dfd, name, st)
            if nfd is not None:
                try:
                    names_in = self._names(nfd)
                except BaseException:
                    os.close(nfd)
                    raise
                stack.append((nfd, here, st.st_uid, names_in))
            yield Seen(dfd, name, here, st, duid, note)

    def close(self) -> None:
        for fd in reversed(self.opened):
            with contextlib.suppress(OSError):
                os.close(fd)
        self.opened.clear()


def _walk(home_fd: int, *, follow_links: bool) -> Iterator[Seen]:
    """Every managed entry under the home's descriptor, each once, without
    leaving the home's filesystem, within the bounds. A link on the way to a
    managed entry is followed only with ``follow_links`` (detection, as the
    owner) and only to a directory inside the home; otherwise the walk stops
    there with a note. Only ``os`` functions: it may run in a forked child."""
    walk = _Walk(home_fd, follow_links)
    try:
        for rel in (*MANAGED_DIRS, *MANAGED_FILES, *MANAGED_TREES):
            yield from walk.path(rel, rel in MANAGED_TREES)
    finally:
        walk.close()


# ── detection, as the home's owner ────────────────────────────────────────────


def _blocks(s: Seen, uid: int) -> bool:
    """Whether ``s`` keeps ``uid`` from replacing hal0's entries: not looked
    into, or not its own, unless it is a link in a directory it owns."""
    if s.note is not None:
        return True
    if s.st.st_uid == uid:
        return False
    return not (stat.S_ISLNK(s.st.st_mode) and s.parent_uid == uid)


def foreign_entries(home_target: Path, uid: int) -> list[str]:
    """The managed entries under ``home_target`` (the home, resolved) that
    ``uid`` cannot replace, as paths relative to the home: one it does not
    own, except a link in a directory it owns (it can replace that itself);
    a directory it cannot look into; and anything on another filesystem.
    Meant to run inside :func:`hal0.system.owner_fs.as_owner` as the home's
    owner. Read-only."""
    try:
        hfd = os.open(home_target, _DIR)
    except FileNotFoundError:
        return []
    try:
        # A link that is itself unreplaceable and not followable is seen twice.
        return list(dict.fromkeys(s.rel for s in _walk(hfd, follow_links=True) if _blocks(s, uid)))
    finally:
        os.close(hfd)


# ── repair, as root ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Entry:
    """An approved change: the entry's path relative to the home, and the
    device and inode it had when it was listed."""

    rel: str
    dev: int
    ino: int


@dataclass
class RepairPlan:
    """What :func:`apply_repair` would change, the root-owned links it leaves
    as they are, and what it refuses."""

    home: Path
    uid: int
    gid: int
    changes: list[Entry] = field(default_factory=list)
    links_left: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)


_CHANGE, _LINK = "change", "link"


def _judge(s: Seen, uid: int) -> str | None:
    """:data:`_CHANGE`, :data:`_LINK` (a root-owned link, left as it is),
    ``None`` (nothing to do), or a refusal reason."""
    if s.note is not None:
        return s.note
    owner = s.st.st_uid
    if owner not in (_ROOT_UID, uid):
        return f"owned by uid {owner}, neither root nor the home's owner"
    if owner == uid:
        return None
    mode = s.st.st_mode
    if stat.S_ISLNK(mode):
        return _LINK
    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
        return "not a regular file, a directory or a link"
    if stat.S_ISREG(mode) and s.st.st_nlink > 1:
        return f"a regular file with {s.st.st_nlink} links"
    return _CHANGE


def _open_home(home: Path, uid: int) -> int:
    """The home by descriptor (:func:`hal0.security.nofollow.open_dir`),
    checked on that descriptor to be owned by ``uid``."""
    from hal0.security import nofollow

    hfd = nofollow.open_dir(home)
    owner = os.fstat(hfd).st_uid
    if owner != uid:
        os.close(hfd)
        raise OSError(errno.EPERM, f"the home is owned by uid {owner}, not uid {uid}; not repaired")
    return hfd


def plan_repair(home: Path, uid: int, gid: int) -> RepairPlan:
    """The repair for ``home``'s Pi profile, without changing anything.

    ``home``, ``uid`` and ``gid`` come from the account database entry of the
    account being repaired. Run as root."""
    plan = RepairPlan(home=home, uid=uid, gid=gid)
    hfd = _open_home(home, uid)
    try:
        for s in _walk(hfd, follow_links=False):
            verdict = _judge(s, uid)
            if verdict == _CHANGE:
                plan.changes.append(Entry(s.rel, s.st.st_dev, s.st.st_ino))
            elif verdict == _LINK:
                plan.links_left.append(s.rel)
            elif verdict is not None:
                plan.refusals.append(f"{s.rel}: {verdict}")
    finally:
        os.close(hfd)
    return plan


def _fchown_entry(s: Seen, uid: int, gid: int) -> None:
    """Re-own one regular file or directory through its own descriptor,
    checked on that descriptor to be the entry that was judged."""
    if not (stat.S_ISREG(s.st.st_mode) or stat.S_ISDIR(s.st.st_mode)):
        raise OSError(errno.EINVAL, f"{s.rel} is not a regular file or a directory; not re-owned")
    flags = _DIR if stat.S_ISDIR(s.st.st_mode) else _FILE
    fd = os.open(s.name, flags, dir_fd=s.parent_fd)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (s.st.st_dev, s.st.st_ino) or st.st_uid != _ROOT_UID:
            raise OSError(errno.ESTALE, f"{s.rel} changed while it was repaired; not re-owned")
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            raise OSError(errno.EMLINK, f"{s.rel} gained a link while it was repaired")
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


def apply_repair(
    plan: RepairPlan,
    *,
    fchown_entry: Callable[[Seen, int, int], None] = _fchown_entry,
) -> list[str]:
    """Re-own exactly the entries of the approved ``plan``; the entries
    changed, in order. Run as root.

    The walk is made again. An entry to change that is not in the plan with
    the same path, device and inode (one that appeared since, or was
    replaced), and any refusal met, stops it with :class:`RepairStopped`,
    which carries what was already changed. ``fchown_entry`` is a seam for
    tests."""
    if plan.refusals:
        raise OSError(errno.EPERM, "refused: " + "; ".join(plan.refusals))
    approved = set(plan.changes)
    done: list[str] = []
    hfd = _open_home(plan.home, plan.uid)
    try:
        for s in _walk(hfd, follow_links=False):
            verdict = _judge(s, plan.uid)
            if verdict is None or verdict == _LINK:
                continue
            if verdict != _CHANGE:
                raise RepairStopped(f"{s.rel}: {verdict}", done)
            if Entry(s.rel, s.st.st_dev, s.st.st_ino) not in approved:
                raise RepairStopped(
                    f"{s.rel} changed since the listing; nothing more was changed. "
                    "Run the command again.",
                    done,
                )
            try:
                fchown_entry(s, plan.uid, plan.gid)
            except OSError as exc:
                # The entry changed under the re-own itself (another identity,
                # a new link) or could not be opened: what was already done
                # is reported with the stop.
                raise RepairStopped(
                    f"{s.rel}: {exc.strerror or exc}; nothing more was changed. "
                    "Run the command again.",
                    done,
                ) from exc
            done.append(s.rel)
    except RepairStopped:
        raise
    except OSError as exc:
        # A directory can be replaced after earlier entries were changed.
        # Preserve the partial result so the caller can tell the operator what
        # happened before the walk stopped.
        raise RepairStopped(
            f"{exc.strerror or exc}; nothing more was changed. Run the command again.",
            done,
        ) from exc
    finally:
        os.close(hfd)
    return done
