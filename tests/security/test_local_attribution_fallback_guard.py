"""The test suite's attribution fallback cannot reach production (#4184).

``tests/conftest.py`` gives a request with no accept-time record a stand-in
record, so tests with a loopback peer behave as a caller at the console. That
stand-in must stay in ``tests/``: nothing under ``src/`` may name it, import
test code, reassign the policy, or read an environment variable near it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from hal0.api import local_attribution as la

SRC = Path(__file__).resolve().parents[2] / "src"
MODULE = SRC / "hal0" / "api" / "local_attribution.py"


def _sources() -> list[tuple[Path, str]]:
    return [(p, p.read_text(encoding="utf-8")) for p in sorted(SRC.rglob("*.py"))]


def test_src_never_names_the_test_fallback() -> None:
    offenders = [
        str(p.relative_to(SRC))
        for p, text in _sources()
        if "_test_only_absent_record_policy" in text
        or "_local_attribution_trusts_test_peers" in text
        or "test-fallback" in text
    ]
    assert offenders == []


def test_src_never_reassigns_the_absent_record_policy() -> None:
    """Exactly one binding of the policy in src/: the module default."""
    bindings: list[str] = []
    for path, text in _sources():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Global) and "_absent_record_policy" in node.names:
                bindings.append(f"{path.name}: global")
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign | ast.AugAssign):
                targets = [node.target]
            for target in targets:
                name = getattr(target, "id", None) or getattr(target, "attr", None)
                if name == "_absent_record_policy":
                    bindings.append(f"{path.name}:{node.lineno}")
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", "") == "setattr"
                and any(
                    isinstance(a, ast.Constant) and a.value == "_absent_record_policy"
                    for a in node.args
                )
            ):
                bindings.append(f"{path.name}:{node.lineno} setattr")
    assert bindings == ["local_attribution.py:" + str(_default_binding_line())]


def _default_binding_line() -> int:
    for node in ast.walk(ast.parse(MODULE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == (
            "_absent_record_policy"
        ):
            assert isinstance(node.value, ast.Name)
            assert node.value.id == "_production_absent_record_policy"
            return node.lineno
    raise AssertionError("the policy's default binding is missing")


def test_reading_a_record_reads_no_environment() -> None:
    """No environment variable can select a policy: the readers never touch os."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    readers = {"from_scope", "_production_absent_record_policy"}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in readers:
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
            assert "os" not in names, node.name
            assert not {"environ", "getenv"} & attrs, node.name


def test_src_never_imports_test_code() -> None:
    offenders = []
    for path, text in _sources():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import | ast.ImportFrom):
                mods = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                if any(m == "tests" or m.startswith(("tests.", "conftest")) for m in mods):
                    offenders.append(str(path.relative_to(SRC)))
    assert offenders == []


def test_production_answer_for_a_missing_record_is_unattributed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(la, "_absent_record_policy", la._production_absent_record_policy)
    monkeypatch.setenv("HAL0_LOCAL_ATTRIBUTION", "trust")  # no such switch exists
    for client in (("127.0.0.1", 1), ("::1", 1), ("192.0.2.40", 1), None):
        record = la.from_scope({"type": "http", "client": client})
        assert record == la.NO_RECORD
        assert record.uid is None
