"""Reads of files the agent account can write (ADR-0065 section 3, #4179).

Everything under ``HERMES_HOME`` is untrusted input to hal0 and to root. Each
read here:

* walks to the file's directory by descriptor (:func:`hal0.security.nofollow.open_dir`)
  and opens the file relative to it with ``O_NOFOLLOW|O_NONBLOCK|O_NOCTTY``,
  so no link is followed and a FIFO cannot block;
* accepts only a regular file with exactly one link;
* refuses a file larger than its cap: :data:`CONFIG_CAP` for ``config.yaml``,
  :data:`ENV_CAP` for a ``.env`` file, and a per-call cap of at most
  :data:`STATE_CAP_MAX` for anything else.

A refused file raises :class:`RefusedFile`, an ``OSError``, so a caller that
treats an unreadable file as absent treats a refused one the same way. Each
refusal is logged once per path and reason.

Parsing is as strict. :func:`load_yaml` is ``yaml.SafeLoader`` with a bound:
anchors and aliases load as usual, but the document may hold at most
:data:`YAML_NODE_BUDGET` nodes counted with multiplicity (an aliased node
counts each time it is reached), hold at most ``max_bytes`` (the file's cap) of
scalar values once aliases are expanded, and nest at most
:data:`YAML_MAX_DEPTH` deep; past any of these, or for a recursive alias, it
raises :class:`UntrustedYAMLError`. :func:`dump_yaml` writes no anchors or
aliases, and refuses (:class:`OversizedYAMLError`) output over the file's cap. :func:`parse_dotenv` reads
``KEY=value`` lines with no variable expansion and no command substitution, and
drops a value that holds a control character other than tab. Nothing here runs
a shell.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any

import structlog
import yaml

from hal0.security import nofollow
from hal0.system.owner_fs import UnsafePath

__all__ = [
    "CONFIG_CAP",
    "ENV_CAP",
    "NOT_A_MAPPING",
    "REFUSED_ERRORS",
    "STATE_CAP_MAX",
    "YAML_MAX_DEPTH",
    "YAML_NODE_BUDGET",
    "NotAMappingYAMLError",
    "OversizedYAMLError",
    "RefusedFile",
    "UntrustedYAMLError",
    "cap_for",
    "dotenv_get",
    "dotenv_refusal",
    "dump_yaml",
    "ensure_dir",
    "has_control_char",
    "is_link",
    "is_real_dir",
    "is_regular",
    "lexists",
    "list_dir",
    "load_yaml",
    "load_yaml_mapping",
    "parse_dotenv",
    "read_untrusted",
    "read_untrusted_text",
    "refusal_reason",
    "subdirs",
]

log = structlog.get_logger(__name__)

#: Cap on ``config.yaml``.
CONFIG_CAP = 256 * 1024
#: Cap on a ``.env`` file.
ENV_CAP = 16 * 1024
#: Largest cap any other file read here may be given.
STATE_CAP_MAX = 1024 * 1024

_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


class RefusedFile(UnsafePath):
    """A file in the agent's home that is not read: a link, not a regular
    file, more than one link, over its cap, or not UTF-8."""


class UntrustedYAMLError(yaml.YAMLError):
    """YAML over :data:`YAML_NODE_BUDGET` or :data:`YAML_MAX_DEPTH`, or with a
    recursive alias."""


#: Most nodes a YAML document may hold, each aliased node counted every time
#: it is reached.
YAML_NODE_BUDGET = 100_000
#: Deepest nesting a YAML document may have, through aliases too.
YAML_MAX_DEPTH = 64


#: What a caller catches for "hal0 does not read this file": a file refused by
#: :func:`read_untrusted` or YAML refused by :func:`load_yaml`.
REFUSED_ERRORS: tuple[type[Exception], ...] = (RefusedFile, UntrustedYAMLError)


def refusal_reason(exc: BaseException) -> str:
    """A short reason for a refusal in :data:`REFUSED_ERRORS`, for logs and doctor rows."""
    if isinstance(exc, RefusedFile):
        return getattr(exc, "reason", None) or str(exc)
    return str(exc)


# ── logging, once per path and reason ───────────────────────────────────────

_LOGGED_MAX = 512
_logged: set[tuple[str, str]] = set()
_logged_lock = threading.Lock()


def _log_once(path: Path, reason: str) -> None:
    key = (str(path), reason)
    with _logged_lock:
        if key in _logged:
            return
        if len(_logged) >= _LOGGED_MAX:
            _logged.clear()
        _logged.add(key)
    log.warning("agent_files.refused", path=str(path), reason=reason)


def _refuse(path: Path, reason: str) -> RefusedFile:
    _log_once(path, reason)
    exc = RefusedFile(f"{path}: {reason}; not read")
    exc.reason = reason  # type: ignore[attr-defined]
    return exc


# ── reads ───────────────────────────────────────────────────────────────────


def cap_for(path: Path | str) -> int:
    """The cap for ``path`` by its name: :data:`CONFIG_CAP` for ``config.yaml``,
    :data:`ENV_CAP` for ``.env`` or ``*.env``, else :data:`STATE_CAP_MAX`."""
    name = Path(path).name
    if name == "config.yaml":
        return CONFIG_CAP
    if name == ".env" or name.endswith(".env"):
        return ENV_CAP
    return STATE_CAP_MAX


def read_untrusted(path: Path | str, *, limit: int | None = None) -> bytes:
    """``path``'s bytes, read under the rules in the module docstring.

    ``limit`` narrows the cap :func:`cap_for` gives ``path``; it never widens
    it. Raises ``FileNotFoundError`` when the file or a directory on the way is
    missing, and :class:`RefusedFile` when the file is refused, a directory on
    the way that is a link in a directory another account can write included
    ("a directory on the way is a symlink")."""
    path = Path(path)
    cap = cap_for(path)
    if limit is not None:
        cap = max(0, min(cap, limit))
    try:
        dfd = nofollow.open_dir(path.parent)
    except nofollow.UnsafePathError:
        raise _refuse(path, "a directory on the way is a symlink") from None
    try:
        try:
            fd = os.open(path.name, _FILE_FLAGS, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _refuse(path, "a symlink") from None
            raise
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _refuse(path, "not a regular file")
        if st.st_nlink != 1:
            raise _refuse(path, "more than one link")
        if st.st_size > cap:
            raise _refuse(path, f"larger than {cap} bytes")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, min(65536, cap + 1 - size)):
            size += len(chunk)
            if size > cap:
                raise _refuse(path, f"larger than {cap} bytes")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def read_untrusted_text(path: Path | str, *, limit: int | None = None) -> str:
    """:func:`read_untrusted` decoded as UTF-8; text that is not UTF-8 is
    refused (:class:`RefusedFile`)."""
    data = read_untrusted(path, limit=limit)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _refuse(Path(path), "not UTF-8") from None


# ── metadata and directories, by descriptor ─────────────────────────────────


def _lstat(path: Path) -> os.stat_result:
    dfd = nofollow.open_dir(path.parent)
    try:
        return os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
    finally:
        os.close(dfd)


def lexists(path: Path | str) -> bool:
    """Whether ``path`` exists, looked at without following a link: its
    directory is walked by descriptor and the entry itself is ``lstat``-ed.

    A link (at the end, or a directory on the way that
    :func:`hal0.security.nofollow.open_dir` refuses) counts as existing, so the
    read that follows refuses it instead of treating it as absent."""
    try:
        _lstat(Path(path))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except nofollow.UnsafePathError:
        return True
    return True


def mtime(path: Path | str) -> float | None:
    """The modification time of ``path`` itself, looked at by descriptor without following
    a link; ``None`` when it is absent or sits under a link that is refused."""
    try:
        return _lstat(Path(path)).st_mtime
    except (OSError, nofollow.UnsafePathError):
        return None


def is_link(path: Path | str) -> bool:
    """Whether ``path`` itself is a symlink, or sits under a directory link that
    :func:`hal0.security.nofollow.open_dir` refuses."""
    try:
        return stat.S_ISLNK(_lstat(Path(path)).st_mode)
    except nofollow.UnsafePathError:
        return True
    except OSError:
        return False


def is_real_dir(path: Path | str) -> bool:
    """Whether ``path`` itself is a directory, not a link to one, looked at by
    descriptor without following it."""
    try:
        return stat.S_ISDIR(_lstat(Path(path)).st_mode)
    except (OSError, nofollow.UnsafePathError):
        return False


def is_regular(path: Path | str) -> bool:
    """Whether ``path`` is a regular file itself (not a link to one)."""
    try:
        return stat.S_ISREG(_lstat(Path(path)).st_mode)
    except (OSError, nofollow.UnsafePathError):
        return False


def list_dir(path: Path | str) -> list[str]:
    """Sorted entry names of directory ``path``, opened by descriptor without
    following a link at the end; ``[]`` when it is absent. Raises
    :class:`RefusedFile` when ``path`` is a link or not a directory."""
    path = Path(path)
    try:
        pfd = nofollow.open_dir(path.parent)
    except FileNotFoundError:
        return []
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
        except FileNotFoundError:
            return []
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _refuse(path, "a symlink or not a directory") from None
            raise
    finally:
        os.close(pfd)
    try:
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def subdirs(path: Path | str) -> list[str]:
    """Sorted names of the real directories (not links) directly in ``path``;
    ``[]`` when it is absent or refused."""
    path = Path(path)
    try:
        names = list_dir(path)
    except OSError:
        return []
    out: list[str] = []
    for name in names:
        try:
            if stat.S_ISDIR(_lstat(path / name).st_mode):
                out.append(name)
        except (OSError, nofollow.UnsafePathError):
            continue
    return out


def ensure_dir(path: Path | str) -> None:
    """Make directory ``path`` (and missing parents) by descriptor; a link on
    the way in a directory another account can write is refused."""
    os.close(nofollow.open_dir(path, create=True))


# ── YAML ────────────────────────────────────────────────────────────────────


class _BoundedLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` whose composer stops past :data:`YAML_MAX_DEPTH`."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        self._depth += 1
        try:
            if self._depth > YAML_MAX_DEPTH:
                mark = self.peek_event().start_mark
                raise UntrustedYAMLError(
                    f"nested deeper than {YAML_MAX_DEPTH} levels (line {mark.line + 1})"
                )
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.SequenceNode):
        return list(node.value)
    if isinstance(node, yaml.MappingNode):
        return [n for pair in node.value for n in pair]
    return []


def _scalar_bytes(node: yaml.Node) -> int:
    if isinstance(node, yaml.ScalarNode):
        value = node.value
        return len(value.encode("utf-8")) if isinstance(value, str) else 0
    return 0


def _check_bounds(root: yaml.Node, *, max_bytes: int) -> None:
    """Refuse a composed graph over the node budget, the expanded-size budget or
    the depth limit.

    Sizes, scalar bytes and depths are memoised per node, so the walk is linear
    in the distinct nodes while the totals count an aliased node every time it
    is reached. A node reached again while it is still being walked is a
    recursive alias, refused."""
    size: dict[int, int] = {}
    nbytes: dict[int, int] = {}
    depth: dict[int, int] = {}
    active: set[int] = set()
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, done = stack.pop()
        key = id(node)
        if done:
            kids = _children(node)
            size[key] = 1 + sum(size[id(k)] for k in kids)
            nbytes[key] = _scalar_bytes(node) + sum(nbytes[id(k)] for k in kids)
            depth[key] = 1 + max((depth[id(k)] for k in kids), default=0)
            active.discard(key)
            if size[key] > YAML_NODE_BUDGET:
                raise UntrustedYAMLError(f"more than {YAML_NODE_BUDGET} nodes, aliases counted")
            if nbytes[key] > max_bytes:
                raise UntrustedYAMLError(
                    f"more than {max_bytes} bytes of values once aliases are expanded"
                )
            if depth[key] > YAML_MAX_DEPTH:
                raise UntrustedYAMLError(f"nested deeper than {YAML_MAX_DEPTH} levels")
            continue
        if key in size:
            continue
        if key in active:
            raise UntrustedYAMLError("a recursive alias")
        active.add(key)
        stack.append((node, True))
        for kid in _children(node):
            kid_key = id(kid)
            if kid_key in active:
                raise UntrustedYAMLError("a recursive alias")
            if kid_key not in size:
                stack.append((kid, False))


def load_yaml(text: str | bytes, *, max_bytes: int = CONFIG_CAP) -> Any:
    """``text`` parsed as YAML with ``yaml.SafeLoader`` under the bounds in the
    module docstring. ``max_bytes`` caps the scalar bytes once aliases are
    expanded, counted with multiplicity; it defaults to :data:`CONFIG_CAP`,
    the cap on the file itself. Raises a ``yaml.YAMLError``:
    :class:`UntrustedYAMLError` past a budget or the depth limit, for a
    recursive alias, for text that is not valid (a lone surrogate from an
    escape such as ``"\\ud800"``), or for a value a constructor cannot build
    (a date such as ``2024-13-45``); nothing but a ``yaml.YAMLError`` (and
    ``MemoryError``) comes out for well-formed input."""
    loader = _BoundedLoader(text)
    try:
        try:
            node = loader.get_single_node()
            if node is None:
                return None
            _check_bounds(node, max_bytes=max_bytes)
            return loader.construct_document(node)
        except RecursionError:
            raise UntrustedYAMLError(f"nested deeper than {YAML_MAX_DEPTH} levels") from None
        except UnicodeError:
            raise UntrustedYAMLError("not valid text") from None
        except (yaml.YAMLError, MemoryError):
            raise
        except Exception as exc:
            # A well-formed scalar a constructor cannot build (a date such as
            # 2024-13-45, an !!int or !!bool it cannot parse): the caller gets
            # one error type. The message names the type only, never the text.
            raise UntrustedYAMLError(
                f"a value that cannot be read ({type(exc).__name__})"
            ) from None
    finally:
        loader.dispose()


class _NoAliasDumper(yaml.SafeDumper):
    """``yaml.SafeDumper`` that writes a repeated object out in full each time."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


#: The reason a document that is not a mapping at the top is refused with,
#: the same text in the doctor and in the activation's error.
NOT_A_MAPPING = "not a mapping"


class NotAMappingYAMLError(UntrustedYAMLError):
    """A config document whose top level is not a mapping (a list, a scalar,
    ``false``); an empty document is an empty mapping."""

    def __init__(self) -> None:
        super().__init__(NOT_A_MAPPING)


def load_yaml_mapping(text: str | bytes, *, max_bytes: int = CONFIG_CAP) -> dict[str, Any]:
    """:func:`load_yaml` for a config file: an empty document is ``{}``, and a
    top level that is not a mapping raises :class:`NotAMappingYAMLError`."""
    data = load_yaml(text, max_bytes=max_bytes)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise NotAMappingYAMLError()
    return data


class OversizedYAMLError(UntrustedYAMLError):
    """:func:`dump_yaml` output that would be larger than its cap."""


class _CappedStream:
    """A text sink that raises :class:`OversizedYAMLError` once it holds more
    than ``cap`` bytes, so an expanding dump stops early."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.size = 0
        self.parts: list[str] = []

    def write(self, chunk: str) -> None:
        self.size += len(chunk.encode("utf-8"))
        if self.size > self.cap:
            raise OversizedYAMLError(f"the YAML hal0 would write is larger than {self.cap} bytes")
        self.parts.append(chunk)

    def flush(self) -> None:
        return None


def dump_yaml(data: Any, *, cap: int = CONFIG_CAP, path: Path | str | None = None) -> str:
    """``data`` as block YAML in key order, with no anchors or aliases, that
    :func:`load_yaml` reads back as ``data`` exactly.

    Non-ASCII text is written as is (not escaped); when that form does not read
    back the same (U+0085, for one), the escaped form is used, and when neither
    does, or ``data`` holds text that is not valid (a lone surrogate), it raises
    :class:`UntrustedYAMLError`. It raises :class:`OversizedYAMLError` (an
    :class:`UntrustedYAMLError`) as soon as the output passes ``cap`` bytes,
    :data:`CONFIG_CAP` by default. Nothing is returned on a refusal, so the
    caller writes nothing. ``path`` names the file in the log line.

    The read-back is skipped for data of plain types and printable-ASCII text
    only (:func:`_plain`). The read-back check, and the dumper before it, refuse ``!!omap`` and
    ``!!pairs`` values and tuples in hal0-built data, because they do not read
    back as the same data; any other value the dumper cannot write raises
    :class:`UntrustedYAMLError` too."""
    try:
        out = _dump_capped(data, cap, allow_unicode=True)
        if not _plain(data) and not _reads_back(out, data):
            # A character PyYAML writes raw but reads back as something else
            # (U+0085 inside a quoted scalar folds to a space): the escaped form.
            out = _dump_capped(data, cap, allow_unicode=False)
            if not _reads_back(out, data):
                raise UntrustedYAMLError("hal0 cannot write this data so it reads back the same")
    except UntrustedYAMLError as exc:
        if path is not None:
            _log_once(Path(path), str(exc))
        raise
    return out


def _require_valid_text(data: Any) -> None:
    """Raise :class:`UntrustedYAMLError` when a key or value in ``data`` is
    text that cannot be written as UTF-8 (a lone surrogate)."""
    stack = [data]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeError:
                raise UntrustedYAMLError("not valid text") from None
        elif isinstance(item, (dict, list, set, tuple)) and id(item) not in seen:
            seen.add(id(item))
            if isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            else:
                stack.extend(item)


def _dump_capped(data: Any, cap: int, *, allow_unicode: bool) -> str:
    _require_valid_text(data)
    sink = _CappedStream(cap)
    try:
        yaml.dump(
            data,
            sink,
            Dumper=_NoAliasDumper,
            sort_keys=False,
            default_flow_style=False,
            allow_unicode=allow_unicode,
        )
    except UnicodeError:
        raise UntrustedYAMLError("not valid text") from None
    except (UntrustedYAMLError, MemoryError):
        raise
    except Exception as exc:
        # A value the dumper cannot write (a tuple, an int too long for str):
        # one error type for the caller, naming the type only.
        raise UntrustedYAMLError(f"a value that cannot be written ({type(exc).__name__})") from None
    return "".join(sink.parts)


_PLAIN_TEXT = re.compile(r"[\x20-\x7e]*")
_PLAIN_SCALARS = (str, int, float, bool, type(None))


def _plain(data: Any) -> bool:
    """Whether ``data`` holds only dicts, lists, ints, floats, bools, ``None``
    and strings of printable ASCII (space to ``~``). SafeDumper writes such
    data in a form that reads back the same, so :func:`dump_yaml` skips the
    read-back for it; anything else is checked."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if not _PLAIN_TEXT.fullmatch(item):
                return False
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif type(item) not in _PLAIN_SCALARS:
            return False
    return True


def _reads_back(out: str, data: Any) -> bool:
    """Whether :func:`load_yaml` reads ``out`` back as ``data`` exactly."""
    try:
        return bool(load_yaml(out) == data)
    except yaml.YAMLError:
        return False


# ── .env ────────────────────────────────────────────────────────────────────

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def strip_inline_comment(value: str) -> str:
    """Hermes's rule (``agent/secret_scope.py:271-292``): a quoted value scans
    to its closing quote (backslash-aware for double quotes) and drops a
    trailing ``# ...``; an unquoted one is cut at a ``#`` preceded by whitespace."""
    value = value.strip()
    if not value:
        return value
    quote = value[0]
    if quote in ("'", '"'):
        i = 1
        while i < len(value):
            ch = value[i]
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                return value[: i + 1] if value[i + 1 :].lstrip().startswith("#") else value
            i += 1
        return value
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def parse_env_value(raw: str) -> str:
    """Hermes's rule (``agent/secret_scope.py:294-304``): bare, ``'single'`` or
    ``"double"`` with ``\\"`` / ``\\\\`` escapes. ``$VAR``, ``${VAR}`` and
    ``$(...)`` stay literal text."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        quoted = value[1:-1]
        parsed: list[str] = []
        i = 0
        while i < len(quoted):
            escaped = quoted[i] == "\\" and quoted[i + 1 : i + 2] in ('"', "\\")
            parsed.append(quoted[i + 1] if escaped else quoted[i])
            i += 2 if escaped else 1
        return "".join(parsed)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def parse_dotenv(text: str, *, path: Path | str | None = None) -> dict[str, str]:
    """``KEY=value`` pairs of a ``.env`` body; the last assignment of a key wins.

    An ``export`` prefix is accepted, comments and blank lines skipped, and a
    line whose key is not a shell identifier ignored. Values are literal text:
    no expansion and no command substitution. A value holding NUL or another
    control character (tab allowed) is refused: the key is dropped, an earlier
    assignment of it included, and the refusal is logged once, naming
    ``path`` (the file the text came from) when given."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("export "):
            s = s[len("export ") :].strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        parsed = parse_env_value(strip_inline_comment(value))
        if has_control_char(parsed):
            out.pop(key, None)
            _log_once(
                Path(path) if path is not None else Path("(.env text)"),
                f"{key}: a control character in the value",
            )
            continue
        out[key] = parsed
    return out


_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def has_control_char(value: str) -> bool:
    """True when ``value`` holds NUL or another C0 control character or DEL;
    tab is allowed."""
    return _CONTROL_RE.search(value) is not None


def dotenv_get(path: Path | str, name: str) -> str | None:
    """``name`` from the ``.env`` file at ``path``, read with
    :func:`read_untrusted_text`; ``None`` when the file is absent or unreadable
    or has no such key.

    A file that is refused (a link, not a regular file, more than one link,
    over :data:`ENV_CAP`, not UTF-8) raises :class:`RefusedFile`, so a caller
    can tell "refused" from "no key"; :func:`dotenv_refusal` gives the reason."""
    try:
        text = read_untrusted_text(path)
    except RefusedFile:
        raise
    except OSError:
        return None
    return parse_dotenv(text, path=path).get(name)


def dotenv_refusal(path: Path | str) -> str | None:
    """Why the ``.env`` file at ``path`` is refused, or ``None`` when it is not
    (read fine, absent or unreadable)."""
    try:
        read_untrusted_text(path)
    except RefusedFile as exc:
        return refusal_reason(exc)
    except OSError:
        return None
    return None
