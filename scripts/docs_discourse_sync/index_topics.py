"""Build the per-section index topics the discourse-doc-categories sidebar
reads: one synthetic topic per published section, headed by the section
name with a nested heading per subsection (only ``reference/api`` today),
bulleting every doc's short title and topic URL in Starlight sidebar
order (``sidebar.order`` ascending, then title).

These are distinct from a section's own ``index.mdx`` overview doc (e.g.
``docs/getting-started/index.mdx``, which syncs like any other page under
its own ``hal0-docs--getting-started`` external_id) — the topics built
here are synthetic navigation aids with no source file, keyed
``hal0-docs--index--<section>`` (``make_external_id("index", section)``).
``index`` is not a docs section, so no real doc's id can take that form.
One section is keyed differently, see :data:`INDEX_ID_OVERRIDES`.
"""

from __future__ import annotations

from dataclasses import dataclass

from .discovery import SECTION_TITLES, SECTIONS, Doc, make_external_id

#: Sections whose index topic is keyed under another external id than
#: ``make_external_id("index", section)``.
#:
#: ``getting-started`` (#4151): the forum topic keyed
#: ``hal0-docs--index--getting-started`` was removed on the forum on
#: 2026-11-28. A lookup of that id answers 404 and creating a topic with it
#: answers 500, most likely because the removed topic still holds the id, and
#: the sync stops there on every docs push. Keying the index under a new id lets
#: the sync create a fresh topic without a forum admin. The old topic is left
#: as it is on the forum; if it is ever restored it is a stale duplicate the
#: sync no longer updates. Remove this entry only together with deleting the
#: ``--2`` topic on the forum.
INDEX_ID_OVERRIDES: dict[str, str] = {
    "getting-started": make_external_id("index", "getting-started", "2"),
}


def index_external_id(section: str) -> str:
    """The external id of ``section``'s index topic."""
    return INDEX_ID_OVERRIDES.get(section) or make_external_id("index", section)


@dataclass(slots=True)
class IndexTopic:
    external_id: str
    title: str
    body_md: str
    # Which docs section this indexes. Carried so the sync can publish the
    # topic into that section's subcategory, where the doc-categories
    # plugin can bind it as the subcategory's index and Discourse can
    # feature it on the section's card. ``None`` would mean an index that
    # spans sections (the master index), which this builder does not emit.
    section: str


def _subsection_heading(name: str) -> str:
    return name.upper() if len(name) <= 3 else name.replace("-", " ").title()


def _bullet(doc: Doc, url_map: dict[str, str]) -> str:
    url = url_map.get(doc.rel_key, "(unresolved — sync this doc first)")
    return f"- {doc.short_title}: {url}"


def build_index_topics(docs: list[Doc], url_map: dict[str, str]) -> list[IndexTopic]:
    topics: list[IndexTopic] = []
    for section in SECTIONS:
        section_docs = [d for d in docs if d.section == section]
        if not section_docs:
            continue

        lines = [f"# {SECTION_TITLES[section]}", ""]
        top_level = sorted(
            (d for d in section_docs if d.subsection is None),
            key=lambda d: (d.sidebar_order, d.title),
        )
        lines.extend(_bullet(d, url_map) for d in top_level)

        subsections = sorted({d.subsection for d in section_docs if d.subsection})
        for sub in subsections:
            sub_docs = sorted(
                (d for d in section_docs if d.subsection == sub),
                key=lambda d: (d.sidebar_order, d.title),
            )
            lines.append("")
            lines.append(f"## {_subsection_heading(sub)}")
            lines.append("")
            lines.extend(_bullet(d, url_map) for d in sub_docs)

        topics.append(
            IndexTopic(
                external_id=index_external_id(section),
                title=f"hal0 docs: {SECTION_TITLES[section]}",
                body_md="\n".join(lines).strip("\n") + "\n",
                section=section,
            )
        )
    return topics
