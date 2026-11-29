"""Tests for scripts/docs_discourse_sync/index_topics.py."""

from __future__ import annotations

from pathlib import Path

from scripts.docs_discourse_sync.discovery import Doc
from scripts.docs_discourse_sync.index_topics import build_index_topics


def _doc(section: str, subsection: str | None, slug: str, title: str, order: float) -> Doc:
    key = "/".join([p for p in (section, subsection, slug) if p])
    return Doc(
        source_path=Path(__file__),  # unused by index_topics
        section=section,
        subsection=subsection,
        slug=slug,
        title=title,
        short_title=title,
        external_id="--".join(["hal0-docs", *key.split("/")]),
        rel_key=key,
        body_md="",
        sidebar_order=order,
        applies_to_version=None,
        site_path=f"/docs/{key}/",
    )


def test_one_index_topic_per_section_present_in_docs() -> None:
    docs = [
        _doc("getting-started", None, "install", "Install hal0", 10),
        _doc("concepts", None, "slots", "Slots", 20),
    ]
    url_map = {
        "getting-started/install": "https://forum.hal0.dev/t/install/1",
        "concepts/slots": "https://forum.hal0.dev/t/slots/2",
    }
    topics = build_index_topics(docs, url_map)
    assert {t.external_id for t in topics} == {
        # Re-keyed by INDEX_ID_OVERRIDES (#4151).
        "hal0-docs--index--getting-started--2",
        "hal0-docs--index--concepts",
    }
    assert all("/" not in t.external_id for t in topics)
    # A section with no docs (guides/operate/reference here) gets no topic.
    assert "hal0-docs--index--guides" not in {t.external_id for t in topics}


def test_bullets_in_sidebar_order() -> None:
    docs = [
        _doc("guides", None, "b", "Bravo Guide", 20),
        _doc("guides", None, "a", "Alpha Guide", 10),
    ]
    url_map = {
        "guides/a": "https://forum.hal0.dev/t/a/1",
        "guides/b": "https://forum.hal0.dev/t/b/2",
    }
    [topic] = build_index_topics(docs, url_map)
    lines = [line for line in topic.body_md.splitlines() if line.startswith("- ")]
    assert lines == [
        "- Alpha Guide: https://forum.hal0.dev/t/a/1",
        "- Bravo Guide: https://forum.hal0.dev/t/b/2",
    ]


def test_subsection_gets_its_own_heading() -> None:
    docs = [
        _doc("reference", None, "cli", "CLI reference", 10),
        _doc("reference", "api", "rest-api", "REST API index", 100),
    ]
    url_map = {
        "reference/cli": "https://forum.hal0.dev/t/cli/1",
        "reference/api/rest-api": "https://forum.hal0.dev/t/rest-api/2",
    }
    [topic] = build_index_topics(docs, url_map)
    assert topic.body_md.startswith("# Reference\n")
    assert "\n## API\n" in topic.body_md
    assert topic.body_md.index("- CLI reference:") < topic.body_md.index("## API")
    assert "- REST API index: https://forum.hal0.dev/t/rest-api/2" in topic.body_md


def test_unresolved_doc_shows_placeholder_not_a_crash() -> None:
    docs = [_doc("guides", None, "a", "Alpha", 10)]
    [topic] = build_index_topics(docs, url_map={})
    assert "unresolved" in topic.body_md


def test_the_getting_started_index_is_re_keyed_and_the_others_are_not() -> None:
    """#4151: the old Getting started index id is held by a topic removed on
    the forum, so that one section's index is keyed under a new id."""
    from scripts.docs_discourse_sync.index_topics import INDEX_ID_OVERRIDES, index_external_id

    assert index_external_id("getting-started") == "hal0-docs--index--getting-started--2"
    for section in ("concepts", "guides", "operate", "reference"):
        assert index_external_id(section) == f"hal0-docs--index--{section}"
    assert set(INDEX_ID_OVERRIDES) == {"getting-started"}
    # Within Discourse's external_id rules: no "/", at most 50 characters.
    assert all("/" not in v and len(v) <= 50 for v in INDEX_ID_OVERRIDES.values())
