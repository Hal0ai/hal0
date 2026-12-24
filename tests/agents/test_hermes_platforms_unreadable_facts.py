"""A file or path under the agent's home that hal0 cannot use never stops
``hal0 update`` (#4240, #4241): ``facts.json`` and the generation path it
names are treated as unreadable, so no generation is reported."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hal0.agents import hermes_platforms as hpl


def _state(home: Path, src: Path) -> Path:
    state = home / "installs" / hpl.install_key(src)
    state.mkdir(parents=True)
    return state


def test_a_deeply_nested_facts_json_is_unreadable_not_fatal(tmp_path: Path) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    state = _state(home, src)
    # Under the read cap, and deep enough that the parser cannot finish.
    depth = (hpl.FACTS_CAP // 2) - 16
    (state / "facts.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
    assert hpl.committed_generation(home, src) is None
    assert hpl.generation_extras(home, src) == ()


def test_a_generation_path_in_a_link_loop_is_unreadable_not_fatal(tmp_path: Path) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    state = _state(home, src)
    loop_a, loop_b = state / "environments" / "a", state / "environments" / "b"
    loop_a.parent.mkdir()
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    facts = {"packages": {"venv": {"environment": str(loop_a / "venv"), "extras": ["x"]}}}
    (state / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
    assert hpl.committed_generation(home, src) is None
    assert hpl.generation_extras(home, src) == ()


@pytest.mark.parametrize("error", [RuntimeError, RecursionError, ValueError, OSError])
def test_any_failure_to_resolve_the_generation_path_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    state = _state(home, src)
    env = state / "environments" / "g1"
    env.mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    facts = {"packages": {"venv": {"environment": str(env)}}}
    (state / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
    assert hpl.committed_generation(home, src) == env

    real_resolve = Path.resolve

    def boom(self: Path, *a: object, **k: object) -> Path:
        if self == env:
            raise error("cannot resolve")
        return real_resolve(self, *a, **k)

    monkeypatch.setattr(Path, "resolve", boom)
    assert hpl.committed_generation(home, src) is None


@pytest.mark.parametrize("error", [RuntimeError, RecursionError, ValueError, OSError])
def test_a_release_checkout_that_cannot_be_resolved_is_no_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    real_resolve = Path.resolve

    def boom(self: Path, *a: object, **k: object) -> Path:
        if self == src:
            raise error("cannot resolve")
        return real_resolve(self, *a, **k)

    monkeypatch.setattr(Path, "resolve", boom)
    assert hpl.committed_generation(home, src) is None
    assert hpl.generation_extras(home, src) == ()


def test_facts_read_problem_returns_none_when_absent(tmp_path: Path) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    _state(home, src)
    assert hpl.facts_read_problem(home, src) is None


def test_facts_read_problem_accepts_a_record_without_a_generation(tmp_path: Path) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    state = _state(home, src)
    facts = state / "facts.json"
    facts.write_text(json.dumps({"packages": {}}), encoding="utf-8")
    assert hpl.facts_read_problem(home, src) is None
    facts.write_text(json.dumps({"packages": {"venv": {"stamp": "stale"}}}), encoding="utf-8")
    assert hpl.facts_read_problem(home, src) is None


def test_facts_read_problem_names_unreadable_or_refused_facts(tmp_path: Path) -> None:
    home, src = tmp_path / "home", tmp_path / "src"
    src.mkdir()
    state = _state(home, src)
    facts = state / "facts.json"
    facts.write_text("{not json", encoding="utf-8")
    problem = hpl.facts_read_problem(home, src)
    assert problem is not None and problem[0] == facts
    assert problem[1] == "not valid JSON"

    facts.unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    facts.symlink_to(target)
    problem = hpl.facts_read_problem(home, src)
    assert problem is not None and problem[0] == facts
    assert problem[1].startswith("refused: ")
