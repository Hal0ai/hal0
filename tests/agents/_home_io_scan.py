"""An AST scan for path-based file operations under HERMES_HOME (#4179).

Shared by ``test_agent_home_path_io_scan.py`` (the real scan of ``src/hal0``)
and ``test_agent_home_path_io_scan_examples.py`` (planted examples that pin
what it catches and what it cannot). See the second file for the exact
catch/miss list.

A name is *tainted* when it is:

* a name or attribute matching ``hermes_home`` (any case), an attribute named
  ``home`` or ``*_home`` (``self.home``, ``self.agent_home``), or a parameter
  named ``home``, ``*_home``, ``config_path``, ``agent_dir`` or ``profile_dir``;
* the literal ``".hermes"`` or ``"HERMES_HOME"``, or a string literal with a
  ``.hermes`` path component, in an expression;
* assigned (``=``, ``:=``, ``for``, ``with ... as``, comprehension) from an
  expression that mentions a tainted name, followed to a fixed point.

A *hit* is a path-based operation on an expression that mentions a tainted
name:

* the ``Path`` methods in :data:`PATH_METHODS`;
* ``open(...)``, ``glob.glob``/``glob.iglob`` and the ``os``/``os.path``/``shutil`` functions in
  :data:`OS_FUNCS` / :data:`OS_PATH_FUNCS` / :data:`SHUTIL_FUNCS`, on any
  positional argument that is not a descriptor (a name ending in ``fd``),
  unless the call passes ``dir_fd=`` (descriptor-relative), or is an
  ``os.open`` with an ``O_NOFOLLOW`` flag (the start of a descriptor walk);
* one level of calls into a function defined in the same module whose
  parameter, at the position the tainted argument is passed, reaches a hit in
  that function.

Module-level statements are scanned as one pseudo-function, ``<module>``.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable

PATH_METHODS = frozenset(
    {
        "read_text",
        "read_bytes",
        "write_text",
        "write_bytes",
        "open",
        "exists",
        "is_file",
        "stat",
        "glob",
        "iterdir",
        "unlink",
        "mkdir",
        "rename",
        "replace",
        "touch",
        "is_symlink",
        "resolve",
        "readlink",
        "rmdir",
    }
)
OS_FUNCS = frozenset(
    {
        "open",
        "stat",
        "lstat",
        "listdir",
        "scandir",
        "remove",
        "unlink",
        "rename",
        "replace",
        "mkdir",
        "makedirs",
        "rmdir",
        "chmod",
        "chown",
        "lchown",
        "symlink",
        "link",
        "readlink",
        "walk",
        "truncate",
        "utime",
        "access",
    }
)
OS_PATH_FUNCS = frozenset(
    {"exists", "lexists", "isfile", "isdir", "islink", "getsize", "getmtime", "realpath"}
)
SHUTIL_FUNCS = frozenset(
    {"copy", "copy2", "copyfile", "copymode", "copystat", "copytree", "rmtree", "move", "chown"}
)

_TAINT = re.compile(r"hermes_home", re.IGNORECASE)
_TAINT_LITERALS = frozenset({"HERMES_HOME", ".hermes"})
_PARAM_TAINT = re.compile(r"^(home|.+_home|config_path|agent_dir|profile_dir)$")
_ATTR_TAINT = re.compile(r"^(home|.+_home)$")

Fn = ast.FunctionDef | ast.AsyncFunctionDef


def _tainted_literal(value: str) -> bool:
    return (
        value in _TAINT_LITERALS
        or "/.hermes/" in value
        or value.endswith("/.hermes")
        or value.startswith(".hermes/")
    )


def _is_tainted_name(name: str, tainted: set[str]) -> bool:
    return name in tainted or bool(_TAINT.search(name))


def mentions(node: ast.AST, tainted: set[str]) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and _is_tainted_name(n.id, tainted):
            return True
        if isinstance(n, ast.Attribute) and (_TAINT.search(n.attr) or _ATTR_TAINT.match(n.attr)):
            return True
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _tainted_literal(n.value):
            return True
    return False


def _assignments(nodes: Iterable[ast.AST]) -> list[tuple[list[ast.expr], ast.expr]]:
    out: list[tuple[list[ast.expr], ast.expr]] = []
    for root in nodes:
        for n in ast.walk(root):
            if isinstance(n, ast.Assign):
                out.append((n.targets, n.value))
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign)) and n.value is not None:
                out.append(([n.target], n.value))
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                out.append(([n.target], n.iter))
            elif isinstance(n, ast.withitem) and n.optional_vars is not None:
                out.append(([n.optional_vars], n.context_expr))
            elif isinstance(n, ast.NamedExpr):
                out.append(([n.target], n.value))
    return out


def _params(fn: Fn) -> list[str]:
    a = fn.args
    return [p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)]


def propagate(seed: set[str], body: Iterable[ast.AST]) -> set[str]:
    tainted = set(seed)
    pairs = _assignments(body)
    changed = True
    while changed:
        changed = False
        for targets, value in pairs:
            if not mentions(value, tainted):
                continue
            for target in targets:
                for n in ast.walk(target):
                    if isinstance(n, ast.Name) and n.id not in tainted:
                        tainted.add(n.id)
                        changed = True
    return tainted


def _dotted(func: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
        return ".".join(reversed(parts))
    return None


def _is_fd(node: ast.expr) -> bool:
    """A descriptor argument (a name or attribute ending in ``fd``), not a path."""
    name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")
    return isinstance(name, str) and (name == "fd" or name.endswith("_fd"))


def _nofollow_flags(call: ast.Call) -> bool:
    return any(
        isinstance(n, (ast.Name, ast.Attribute))
        and "NOFOLLOW" in (n.id if isinstance(n, ast.Name) else n.attr)
        for a in call.args[1:]
        for n in ast.walk(a)
    )


def _direct_op(call: ast.Call, tainted: set[str]) -> str | None:
    """The operation name when ``call`` is a path-based op on a tainted path."""
    func = call.func
    if any(k.arg == "dir_fd" for k in call.keywords):
        return None
    dotted = _dotted(func)
    if dotted == "os.open" and _nofollow_flags(call):
        return None  # opened O_NOFOLLOW: the start of a descriptor walk
    args = [
        a
        for a in (*call.args, *(k.value for k in call.keywords if k.arg in ("path", "src", "dst")))
        if not _is_fd(a)
    ]
    if dotted is not None:
        head, _, tail = dotted.rpartition(".")
        if (
            (dotted in ("open", "glob.glob", "glob.iglob") or (head == "os" and tail in OS_FUNCS))
            or (head == "os.path" and tail in OS_PATH_FUNCS)
            or (head == "shutil" and tail in SHUTIL_FUNCS)
        ):
            if any(mentions(a, tainted) for a in args):
                return dotted
            return None
    if isinstance(func, ast.Attribute) and func.attr in PATH_METHODS:
        if func.attr in ("replace", "rename") and len(call.args) != 1:
            return None  # str.replace takes two arguments; Path.replace one
        value = func.value
        # os.<x>/shutil.<x> handled above; a module attribute is not a path.
        if isinstance(value, ast.Name) and value.id in ("os", "shutil"):
            return None
        if mentions(value, tainted):
            return func.attr
    return None


def _calls(nodes: Iterable[ast.AST]) -> Iterable[ast.Call]:
    for root in nodes:
        for n in ast.walk(root):
            if isinstance(n, ast.Call):
                yield n


def _local_sinks(functions: dict[str, Fn]) -> dict[str, set[int]]:
    """For each local function, the positional parameter indexes that reach a
    direct hit when that parameter alone is tainted."""
    sinks: dict[str, set[int]] = {}
    for name, fn in functions.items():
        params = [p.arg for p in (*fn.args.posonlyargs, *fn.args.args)]
        idx: set[int] = set()
        for i, param in enumerate(params):
            tainted = propagate({param}, fn.body)
            if any(_direct_op(c, tainted) for c in _calls(fn.body)):
                idx.add(i)
        sinks[name] = idx
    return sinks


def scan_source(text: str, filename: str = "<src>") -> list[tuple[str, int, str]]:
    """``(function, line, op)`` for every hit in ``text``."""
    tree = ast.parse(text, filename=filename)
    functions: dict[str, Fn] = {
        n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    sinks = _local_sinks(functions)
    found: list[tuple[str, int, str]] = []

    def check(name: str, body: list[ast.AST], seed: set[str]) -> None:
        tainted = propagate(seed, body)
        for call in _calls(body):
            op = _direct_op(call, tainted)
            if op is not None:
                found.append((name, call.lineno, op))
                continue
            callee = call.func.id if isinstance(call.func, ast.Name) else None
            if callee is None and isinstance(call.func, ast.Attribute):
                callee = (
                    call.func.attr
                    if isinstance(call.func.value, ast.Name) and call.func.value.id == "self"
                    else None
                )
            if callee in sinks and callee != name:
                for i in sinks[callee]:
                    if i < len(call.args) and mentions(call.args[i], tainted):
                        found.append((name, call.lineno, f"via {callee}()"))
                        break

    for name, fn in functions.items():
        seed = {p for p in _params(fn) if _PARAM_TAINT.match(p)}
        check(name, list(fn.body), seed)
    module_body = [
        s
        for s in tree.body
        if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    check("<module>", module_body, set())
    return found
