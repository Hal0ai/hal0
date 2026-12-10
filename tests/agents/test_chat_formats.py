"""The chat-formats section of a profile's instructions: added once, never over the operator's text."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hal0.agents import chat_formats as cf
from hal0.agents import hermes_profile_create
from tests.agents.test_hermes_profile_create import box  # noqa: F401  (the fixture)


def test_section_is_appended_after_the_operators_text() -> None:
    out = cf.with_section("Always answer in French.\n")
    assert out.startswith("Always answer in French.\n\n")
    assert out.endswith(cf.SECTION)


def test_adding_twice_changes_nothing() -> None:
    once = cf.with_section("Be brief.\n")
    assert cf.with_section(once) == once
    assert once.count(cf.BEGIN) == 1


def test_an_old_section_is_replaced_in_place_and_text_around_it_is_kept() -> None:
    old = f"before\n\n{cf.BEGIN}\nold wording\n{cf.END}\n\nafter\n"
    out = cf.with_section(old)
    assert out.startswith("before\n\n") and out.endswith("\n\nafter\n")
    assert "old wording" not in out and cf.BODY in out


def test_an_unclosed_marker_is_not_taken_for_a_section() -> None:
    out = cf.with_section(f"keep me {cf.BEGIN} never closed\n")
    assert "keep me" in out and out.endswith(cf.SECTION)


def test_ensure_section_writes_once_and_skips_absent_and_oversize(tmp_path: Path) -> None:
    soul = tmp_path / "SOUL.md"
    assert cf.ensure_section(soul) is False and not soul.exists()  # Hermes seeds it, not us
    soul.write_text("mine\n")
    soul.chmod(0o640)
    assert cf.ensure_section(soul) is True
    assert soul.read_text().startswith("mine\n") and soul.stat().st_mode & 0o777 == 0o640
    assert cf.ensure_section(soul) is False
    big = tmp_path / "BIG.md"
    big.write_text("x" * 100)
    assert cf.ensure_section(big, cap=120) is False and big.read_text() == "x" * 100


def test_the_section_names_the_formats_and_stays_short() -> None:
    for word in ("Table", "Code block", "Callout", "[!WARNING]"):
        assert word in cf.BODY
    assert len(cf.SECTION.encode()) < 1200
    assert "<script" not in cf.SECTION


def test_a_new_profile_gets_the_section(box: dict[str, Any]) -> None:  # noqa: F811
    hermes_profile_create.create_profile(box["store"], "writer", "agent", home=box["home"])
    soul = (box["home"] / "profiles" / "writer" / "SOUL.md").read_text()
    assert soul.count(cf.BEGIN) == 1 and cf.BODY in soul
