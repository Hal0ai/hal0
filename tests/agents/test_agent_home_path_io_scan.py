"""No path-based read or write of a file under HERMES_HOME in src/hal0 (#4179).

ADR-0065 section 3: hal0 reads the agent's files through
:mod:`hal0.agents.agent_files` (by descriptor, one link, capped) and writes
them by descriptor with atomic replace. This scan fails on a
``.read_text(``, ``.read_bytes(``, ``.write_text(``, ``.write_bytes(``,
``.open(`` or ``open(`` whose path is built from a ``hermes_home`` /
``HERMES_HOME`` name or a ``".hermes"`` literal, followed through the
assignments in the same function. It is an AST scan of the source only.
"""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "hal0"

#: Code that runs inside the agent's own process, as the agent: not hal0's reads.
EXCLUDED_DIRS = ("agents/hermes/plugins",)

#: ``(path under src/hal0, function)`` pairs left as they are.
ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        # owned by another change
        ("agents/hermes_release.py", "_lazy_installs_disabled"),
    }
)

_TAINT = re.compile(r"hermes_home", re.IGNORECASE)
_TAINT_LITERALS = frozenset({"HERMES_HOME", ".hermes"})
_PATH_IO = frozenset({"read_text", "read_bytes", "write_text", "write_bytes", "open"})


def _mentions(node: ast.AST, tainted: set[str]) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and (_TAINT.search(n.id) or n.id in tainted):
            return True
        if isinstance(n, ast.Attribute) and _TAINT.search(n.attr):
            return True
        if isinstance(n, ast.Constant) and n.value in _TAINT_LITERALS:
            return True
    return False


def _assignments(fn: ast.AST) -> list[tuple[list[ast.expr], ast.expr]]:
    out: list[tuple[list[ast.expr], ast.expr]] = []
    for n in ast.walk(fn):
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


def _tainted_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = fn.args
    tainted = {
        a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs) if _TAINT.search(a.arg)
    }
    pairs = _assignments(fn)
    changed = True
    while changed:
        changed = False
        for targets, value in pairs:
            if not _mentions(value, tainted):
                continue
            for target in targets:
                for n in ast.walk(target):
                    if isinstance(n, ast.Name) and n.id not in tainted:
                        tainted.add(n.id)
                        changed = True
    return tainted


def _hits(path: Path) -> list[tuple[str, int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int, str]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        tainted = _tainted_names(fn)
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            func = call.func
            if isinstance(func, ast.Attribute) and func.attr in _PATH_IO:
                if _mentions(func.value, tainted):
                    found.append((fn.name, call.lineno, func.attr))
            elif (
                isinstance(func, ast.Name)
                and func.id == "open"
                and call.args
                and _mentions(call.args[0], tainted)
            ):
                found.append((fn.name, call.lineno, "open"))
    return found


@functools.cache
def _scan() -> dict[tuple[str, str], list[str]]:
    hits: dict[tuple[str, str], list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if any(rel.startswith(d + "/") for d in EXCLUDED_DIRS):
            continue
        for fn, line, op in _hits(path):
            hits.setdefault((rel, fn), []).append(f"{rel}:{line} {fn}() {op}")
    return hits


def test_no_path_based_io_under_hermes_home() -> None:
    hits = _scan()
    unexpected = sorted(loc for key, locs in hits.items() if key not in ALLOWED for loc in locs)
    assert not unexpected, (
        "path-based reads or writes under HERMES_HOME; use hal0.agents.agent_files "
        "(reads) or hal0.security.nofollow / owner_fs (writes):\n" + "\n".join(unexpected)
    )


def test_allow_list_has_no_stale_entries() -> None:
    hits = _scan()
    stale = sorted(f"{rel} {fn}()" for rel, fn in ALLOWED if (rel, fn) not in hits)
    assert not stale, "allow-list entries that no longer match; remove them:\n" + "\n".join(stale)


def test_scan_catches_a_path_built_from_hermes_home(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "from pathlib import Path\n"
        "def f(hermes_home):\n"
        "    cfg = Path(hermes_home) / 'config.yaml'\n"
        "    other = cfg\n"
        "    return other.read_text()\n"
        "def g():\n"
        "    p = Path('/var/lib/hal0') / '.hermes' / '.env'\n"
        "    with open(p) as fh:\n"
        "        return fh.read()\n"
        "def h(path):\n"
        "    return path.read_text()\n",
        encoding="utf-8",
    )
    assert [(fn, op) for fn, _line, op in _hits(sample)] == [("f", "read_text"), ("g", "open")]
