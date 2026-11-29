"""Tests for scripts/docs_discourse_sync/sync.py — the two-pass planning
engine. All HTTP is mocked (``httpx.MockTransport``); nothing here ever
touches a real network, matching the task's "no live forum" constraint.

``FakeForum`` is a small in-memory stand-in for a Discourse instance: it
tracks created/edited topics by external_id so a *second* ``sync_docs``
call against the same state is a genuine idempotency check, not just a
second blind run.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from scripts.docs_discourse_sync.discourse_client import DiscourseAPIError, DiscourseClient
from scripts.docs_discourse_sync.discovery import Doc
from scripts.docs_discourse_sync.sync import (
    TopicSyncError,
    prettified_title,
    sync_docs,
    title_matches,
)


def _doc(key: str, title: str, body_md: str, *, order: float = 10.0) -> Doc:
    """*key* is the "/"-joined rel_key, e.g. "guides/a" or "guides/a/b"
    (subsection) or just "guides" (a section root/index doc)."""
    parts = key.split("/")
    section = parts[0]
    if len(parts) == 3:
        subsection, slug = parts[1], parts[2]
    elif len(parts) == 2:
        subsection, slug = None, parts[1]
    else:
        subsection, slug = None, ""
    return Doc(
        source_path=Path(f"docs/{key}.mdx"),
        section=section,
        subsection=subsection,
        slug=slug,
        title=title,
        short_title=title,
        external_id="--".join(["hal0-docs", *parts]),
        rel_key=key,
        body_md=body_md,
        sidebar_order=order,
        applies_to_version=None,
        site_path=f"/docs/{key}/",
    )


class FakeForum:
    """Enough of the Discourse admin API for the sync engine's own calls:
    GET resolve-by-external_id, POST create, PUT edit, POST upload."""

    def __init__(self) -> None:
        self.topics: dict[str, dict] = {}  # external_id -> topic state
        self._next_id = 100
        self.request_log: list[tuple[str, str]] = []
        # Category tree as /site.json reports it. Empty by default: a forum
        # whose Docs category has no subcategories, which is what every
        # pre-existing test in this file assumes.
        self.categories: list[dict] = []

    def add_subcategory(self, slug: str, category_id: int, *, parent_id: int) -> None:
        self.categories.append({"id": category_id, "slug": slug, "parent_category_id": parent_id})

    def _alloc(self) -> int:
        self._next_id += 1
        return self._next_id

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.request_log.append((request.method, request.url.path))

        if request.method == "GET" and request.url.path.startswith("/t/external_id/"):
            external_id = request.url.path.removeprefix("/t/external_id/").removesuffix(".json")
            topic = self.topics.get(external_id)
            if topic is None:
                return httpx.Response(404, json={"error_type": "not_found"})
            # Real Discourse never answers this lookup directly — it 301s
            # to the canonical /t/<slug>/<id>.json (found on the live
            # pilot's second sync; TopicsController#show_by_external_id
            # always redirect_to_correct_topic, verified against source).
            location = f"/t/{topic['slug']}/{topic['topic_id']}.json?include_raw=true"
            return httpx.Response(301, headers={"Location": location})

        if request.method == "GET" and re.match(r"^/t/[^/]+/\d+\.json$", request.url.path):
            topic_id = int(request.url.path.rsplit("/", 1)[-1].removesuffix(".json"))
            topic = next((t for t in self.topics.values() if t["topic_id"] == topic_id), None)
            if topic is None:
                return httpx.Response(404, json={"error_type": "not_found"})
            return httpx.Response(
                200,
                json={
                    "id": topic["topic_id"],
                    "slug": topic["slug"],
                    "title": topic["title"],
                    "category_id": topic["category_id"],
                    "post_stream": {"posts": [{"id": topic["post_id"], "raw": topic["raw"]}]},
                },
            )

        if request.method == "POST" and request.url.path == "/posts.json":
            payload = json.loads(request.content)
            topic_id, post_id = self._alloc(), self._alloc()
            slug = payload["external_id"].rsplit("--", 1)[-1]
            self.topics[payload["external_id"]] = {
                "topic_id": topic_id,
                "post_id": post_id,
                "slug": slug,
                "title": payload["title"],
                "raw": payload["raw"],
                "category_id": payload["category"],
            }
            return httpx.Response(
                200, json={"id": post_id, "topic_id": topic_id, "topic_slug": slug}
            )

        if request.method == "PUT" and request.url.path.startswith("/posts/"):
            post_id = int(request.url.path.removeprefix("/posts/").removesuffix(".json"))
            payload = json.loads(request.content)
            for topic in self.topics.values():
                if topic["post_id"] == post_id:
                    topic["raw"] = payload["post"]["raw"]
                    topic["title"] = payload["title"]
                    # category_id is nested under "post" on the real
                    # PostsController#update — a top-level "category" (the
                    # create-only field name) is silently ignored there.
                    topic["category_id"] = payload["post"]["category_id"]
                    return httpx.Response(200, json={})
            return httpx.Response(404, json={"error_type": "not_found"})

        if request.method == "GET" and request.url.path == "/site.json":
            # Only the shape resolve_section_categories reads: a flat
            # category list carrying parent_category_id.
            return httpx.Response(200, json={"categories": self.categories})

        if request.method == "POST" and request.url.path == "/uploads.json":
            return httpx.Response(200, json={"short_url": "upload://fake-upload"})

        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")


def _client(forum: FakeForum, **kwargs) -> DiscourseClient:
    return DiscourseClient(
        base_url="https://forum.hal0.dev",
        api_key="k",
        api_username="u",
        transport=httpx.MockTransport(forum.handler),
        requests_per_minute=1_000_000,
        **kwargs,
    )


def test_first_sync_creates_every_topic_and_index() -> None:
    docs = [
        _doc("guides/a", "Alpha", "Alpha body.", order=10),
        _doc("guides/b", "Bravo", "Bravo body, see [Alpha](/docs/guides/a).", order=20),
    ]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    kinds = [a.kind for a in report.actions]
    assert kinds.count("create") == 2
    assert kinds.count("index-create") == 1
    assert "hal0-docs--guides--a" in forum.topics
    assert "hal0-docs--guides--b" in forum.topics
    assert "hal0-docs--index--guides" in forum.topics
    assert all("/" not in ext_id for ext_id in forum.topics)


def test_pass_two_rewrites_cross_link_after_pass_one_creates_both_topics() -> None:
    docs = [
        _doc("guides/a", "Alpha", "Alpha body.", order=10),
        _doc("guides/b", "Bravo", "See [Alpha](/docs/guides/a).", order=20),
    ]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    alpha_url = report.url_map["guides/a"]
    assert alpha_url in forum.topics["hal0-docs--guides--b"]["raw"]
    assert "/docs/guides/a" not in forum.topics["hal0-docs--guides--b"]["raw"]
    link_rewrites = [a for a in report.actions if a.kind == "link-rewrite"]
    assert {a.external_id for a in link_rewrites} == {"hal0-docs--guides--b"}


def test_relative_link_from_a_section_index_resolves_to_its_sibling() -> None:
    """Regression: a relative link written inside a section's index doc
    (rel_key == just the section name, e.g. "guides") used to resolve one
    directory too high, because current_dir was derived by taking
    .parent of that already-slug-dropped rel_key. sync.py now passes
    Doc.source_dir_key instead, which is "guides" for both the index doc
    and its sibling — not "guides".parent == ".".
    """
    docs = [
        _doc("guides", "Guides overview", "See [Sibling](./sibling.mdx)."),
        _doc("guides/sibling", "Sibling", "Sibling body."),
    ]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    assert not any("unresolved link" in w for w in report.warnings)
    sibling_url = report.url_map["guides/sibling"]
    assert sibling_url in forum.topics["hal0-docs--guides"]["raw"]


def test_out_of_scope_docs_link_rewrites_to_github_blob() -> None:
    docs = [
        _doc(
            "guides/voice-stt-tts",
            "Voice",
            "See [ADR-0001](/docs/adr/0001-moonshine-cpu-stt-reinstatement/).",
        )
    ]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    raw = forum.topics["hal0-docs--guides--voice-stt-tts"]["raw"]
    assert (
        "https://github.com/Hal0ai/hal0/blob/main/docs/adr/0001-moonshine-cpu-stt-reinstatement.md"
        in raw
    )
    # The un-rewritten root-relative form (which would 404 on the forum,
    # since forum.hal0.dev knows nothing about /docs/) is gone — not just
    # "the substring /docs/adr/ is absent", which the blob URL itself
    # legitimately still contains.
    assert "](/docs/adr/" not in raw
    assert not any("unresolved link" in w for w in report.warnings)


def test_second_sync_with_no_changes_is_all_noop() -> None:
    docs = [
        _doc("guides/a", "Alpha", "Alpha body.", order=10),
        _doc("guides/b", "Bravo", "See [Alpha](/docs/guides/a).", order=20),
    ]
    forum = FakeForum()
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=7)

    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    kinds = {a.kind for a in report.actions}
    assert kinds == {"noop", "index-noop"}
    assert report.count("create") == 0
    assert report.count("update") == 0
    assert report.count("link-rewrite") == 0


def test_changed_doc_triggers_update_on_second_sync() -> None:
    docs = [_doc("guides/a", "Alpha", "Alpha body v1.", order=10)]
    forum = FakeForum()
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=7)

    docs[0].body_md = "Alpha body v2, changed."
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    assert report.count("update") == 1
    assert forum.topics["hal0-docs--guides--a"]["raw"] == "Alpha body v2, changed."


def test_category_change_triggers_update() -> None:
    """A topic that drifted into (or was synced into) the wrong category
    must be corrected even when title/body are unchanged — category_id is
    part of the change-detection predicate, not just logged separately."""
    docs = [_doc("guides/a", "Alpha", "Alpha body.", order=10)]
    forum = FakeForum()
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=7)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 7

    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=9)  # same content, new category

    assert report.count("update") == 1
    assert report.count("noop") == 0
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 9


def test_dry_run_never_mutates() -> None:
    docs = [_doc("guides/a", "Alpha", "Alpha body.", order=10)]
    forum = FakeForum()
    with _client(forum, dry_run=True) as client:
        report = sync_docs(docs, client=client, category_id=7)

    assert report.count("create") == 1
    assert "hal0-docs--guides--a" not in forum.topics  # nothing was actually created
    methods_used = {method for method, _ in forum.request_log}
    assert methods_used == {"GET"}  # only read-only resolve calls happened


def test_dry_run_does_not_perpetually_report_image_bearing_doc_as_changed(tmp_path: Path) -> None:
    """Regression: a real sync's upload gets a real upload://<token>
    Discourse assigned; a --dry-run's *planning* draft carries a synthetic
    upload://dry-run-<name> placeholder (no real upload happens under
    dry_run). Diffed literally, that mismatch alone used to make every
    image-bearing doc report "would update" on every single --dry-run,
    even with zero real changes.
    """
    assets_root = tmp_path / "assets"
    (assets_root / "screenshots").mkdir(parents=True)
    (assets_root / "screenshots" / "foo.png").write_bytes(b"fake png")
    docs = [_doc("guides/a", "Alpha", "![shot](/screenshots/foo.png)", order=10)]

    forum = FakeForum()
    with _client(forum) as client:  # a real sync — actually uploads
        sync_docs(docs, client=client, category_id=7, assets_root=assets_root)
    assert forum.topics["hal0-docs--guides--a"]["raw"] == "![shot](upload://fake-upload)"

    with _client(forum, dry_run=True) as client:  # same doc, unchanged, planned only
        report = sync_docs(docs, client=client, category_id=7, assets_root=assets_root)

    update_actions = [a for a in report.actions if a.external_id == "hal0-docs--guides--a"]
    assert [a.kind for a in update_actions] == ["noop"]


def test_redirect_map_only_covers_content_docs_not_index_topics() -> None:
    docs = [_doc("guides/a", "Alpha", "Alpha body.", order=10)]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7)

    assert report.redirect_map == {"/docs/guides/a/": report.url_map["guides/a"]}


def test_unresolved_image_falls_back_and_is_warned() -> None:
    docs = [_doc("guides/a", "Alpha", "![shot](/screenshots/missing.png)", order=10)]
    forum = FakeForum()
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=7, assets_root=None)

    assert "https://hal0.dev/screenshots/missing.png" in forum.topics["hal0-docs--guides--a"]["raw"]
    assert any("missing.png" in w for w in report.warnings)


# --- section subcategories --------------------------------------------------
#
# The Docs category renders as cards only when its sections exist as real
# subcategories (that is what the knowledge base does). These cover the
# routing that puts each doc in its section, and the fallback that keeps a
# forum without subcategories working exactly as before.


def test_docs_go_to_the_parent_when_no_subcategories_exist() -> None:
    forum = FakeForum()
    docs = [_doc("guides/a", "A", "body a"), _doc("concepts/b", "B", "body b")]
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=11)
    assert {t["category_id"] for t in forum.topics.values()} == {11}


def test_each_doc_lands_in_its_section_subcategory() -> None:
    forum = FakeForum()
    forum.add_subcategory("docs-guides", 21, parent_id=11)
    forum.add_subcategory("docs-concepts", 22, parent_id=11)
    docs = [_doc("guides/a", "A", "body a"), _doc("concepts/b", "B", "body b")]
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=11)

    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 21
    assert forum.topics["hal0-docs--concepts--b"]["category_id"] == 22
    # A section index topic follows its section: that is what the
    # doc-categories plugin binds as the subcategory index, and what
    # Discourse features on the section card.
    assert forum.topics["hal0-docs--index--guides"]["category_id"] == 21
    assert forum.topics["hal0-docs--index--concepts"]["category_id"] == 22


def test_a_bare_section_slug_is_accepted_too() -> None:
    forum = FakeForum()
    forum.add_subcategory("guides", 31, parent_id=11)
    with _client(forum) as client:
        sync_docs([_doc("guides/a", "A", "body a")], client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 31


def test_sections_without_a_subcategory_still_fall_back_to_the_parent() -> None:
    forum = FakeForum()
    forum.add_subcategory("docs-guides", 21, parent_id=11)
    docs = [_doc("guides/a", "A", "body a"), _doc("operate/c", "C", "body c")]
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 21
    assert forum.topics["hal0-docs--operate--c"]["category_id"] == 11


def test_subcategories_of_other_parents_are_ignored() -> None:
    forum = FakeForum()
    forum.add_subcategory("docs-guides", 99, parent_id=12)  # a KB child, not ours
    with _client(forum) as client:
        sync_docs([_doc("guides/a", "A", "body a")], client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 11


def test_an_existing_topic_is_moved_into_its_new_subcategory() -> None:
    """The restructure itself: docs already in the parent get pulled into
    their section the first time the sync runs after the subcategories
    exist -- the same category-drift correction that would otherwise pull
    them back out."""
    forum = FakeForum()
    docs = [_doc("guides/a", "A", "body a")]
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 11

    forum.add_subcategory("docs-guides", 21, parent_id=11)
    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 21
    assert report.count("update") == 1


def test_a_site_json_failure_does_not_fail_the_sync() -> None:
    """Grouping is cosmetic; losing the lookup must not stop docs syncing."""

    class Broken(FakeForum):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/site.json":
                return httpx.Response(500, text="boom")
            return super().handler(request)

    forum = Broken()
    with _client(forum) as client:
        sync_docs([_doc("guides/a", "A", "body a")], client=client, category_id=11)
    assert forum.topics["hal0-docs--guides--a"]["category_id"] == 11


# --- title_prettify round-trip ----------------------------------------------
#
# forum.hal0.dev runs with `title_prettify` on, so Discourse rewrites a title
# when it saves it. Comparing titles verbatim made the sync see those topics
# as changed on every run, rewrite them, and see them changed again -- seven
# topics stuck in that loop against a rate-limited forum.


def test_prettified_title_matches_discourses_own_rules() -> None:
    # capitalize the first letter, but only when the whole first word is
    # lowercase -- which is what keeps "CLI" intact
    assert prettified_title("hal0 docs: Start here") == "Hal0 docs: Start here"
    assert prettified_title("hal0 CLI reference") == "Hal0 CLI reference"
    assert prettified_title("Install hal0") == "Install hal0"
    # all-caps is downcased whole, then first-letter capitalized
    assert prettified_title("ALL CAPS TITLE") == "All caps title"
    # trailing periods and doubled punctuation go
    assert prettified_title("trailing period.") == "Trailing period"
    assert prettified_title("really?!!!") == "Really?!"
    # whitespace is tidied
    assert prettified_title("  spaced   out  ") == "Spaced out"


def test_title_matches_accepts_the_servers_prettified_form() -> None:
    assert title_matches("Hal0 docs: Start here", "hal0 docs: Start here")
    assert title_matches("Install hal0", "Install hal0")


def test_title_matches_still_sees_a_real_rename() -> None:
    assert not title_matches("Hal0 docs: Start here", "hal0 docs: Getting going")
    assert not title_matches("Install hal0", "Install hal0 on Proxmox")


def test_a_prettified_title_does_not_trigger_an_update_every_run() -> None:
    """The regression itself: sync, let the server prettify the title, sync
    again -- the second run must report no change."""
    forum = FakeForum()
    docs = [_doc("guides/a", "hal0 guide to a", "body a")]
    with _client(forum) as client:
        sync_docs(docs, client=client, category_id=11)

    # Discourse capitalizes on save; emulate that on the stored state.
    stored = forum.topics["hal0-docs--guides--a"]
    stored["title"] = "Hal0 guide to a"

    with _client(forum) as client:
        report = sync_docs(docs, client=client, category_id=11)

    assert report.count("update") == 0, "a prettified title must not look changed"
    assert report.count("noop") == 1
    assert forum.topics["hal0-docs--guides--a"]["title"] == "Hal0 guide to a"


# ── A failed forum call names its topic (#4151) ─────────────────────────────


class RefusingForum(FakeForum):
    """A forum that answers 500 to one kind of call for one external id."""

    def __init__(self, *, refuse: str, external_id: str) -> None:
        super().__init__()
        self.refuse = refuse  # "create" | "lookup" | "update"
        self.refused_id = external_id

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self._refused(request):
            return httpx.Response(500, json={"status": 500, "error": "Internal Server Error"})
        return super().handler(request)

    def _refused(self, request: httpx.Request) -> bool:
        path = request.url.path
        if self.refuse == "create":
            return (
                request.method == "POST"
                and path == "/posts.json"
                and json.loads(request.content)["external_id"] == self.refused_id
            )
        if self.refuse == "lookup":
            return path == f"/t/external_id/{self.refused_id}.json"
        topic = self.topics.get(self.refused_id)
        return request.method == "PUT" and bool(topic) and path == f"/posts/{topic['post_id']}.json"


def _two_docs() -> list[Doc]:
    return [
        _doc("getting-started/a", "Alpha", "Alpha body.", order=10),
        _doc("guides/b", "Bravo", "Bravo body.", order=20),
    ]


@pytest.mark.parametrize(
    ("external_id", "step"),
    [
        # The case of #4151: every page synced, then one section's index topic failed.
        ("hal0-docs--index--getting-started--2", "create"),
        ("hal0-docs--guides--b", "create"),
        ("hal0-docs--guides--b", "lookup"),
        ("hal0-docs--index--guides", "lookup"),
    ],
)
def test_a_refused_call_names_the_topic_and_the_step(external_id: str, step: str) -> None:
    forum = RefusingForum(refuse=step, external_id=external_id)
    with _client(forum) as client, pytest.raises(TopicSyncError) as caught:
        sync_docs(_two_docs(), client=client, category_id=7)

    err = caught.value
    assert err.external_id == external_id
    assert err.step == step
    assert isinstance(err.error, DiscourseAPIError)
    assert err.__cause__ is err.error
    assert err.error.status_code == 500
    message = str(err)
    assert message.startswith(f"topic {external_id}: {step} failed: ")
    assert "-> 500" in message


@pytest.mark.parametrize(
    ("external_id", "step"),
    [
        ("hal0-docs--guides--b", "update"),
        ("hal0-docs--index--guides", "update"),
    ],
)
def test_a_refused_update_names_the_topic(external_id: str, step: str) -> None:
    forum = FakeForum()
    with _client(forum) as client:
        sync_docs(_two_docs(), client=client, category_id=7)

    changed = [
        _doc("getting-started/a", "Alpha", "Alpha body.", order=10),
        # A new title changes both the page and its section index.
        _doc("guides/b", "Bravo renamed", "Bravo body, changed.", order=20),
    ]
    refusing = RefusingForum(refuse=step, external_id=external_id)
    refusing.topics = forum.topics
    refusing._next_id = forum._next_id
    with _client(refusing) as client, pytest.raises(TopicSyncError) as caught:
        sync_docs(changed, client=client, category_id=7)

    assert caught.value.external_id == external_id
    assert caught.value.step == step


def test_the_command_line_prints_the_topic_that_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.docs_discourse_sync import cli

    def refused(*_a: object, **_k: object) -> None:
        response = httpx.Response(
            500, text='{"status":500}', request=httpx.Request("POST", "https://f/posts.json")
        )
        error = DiscourseAPIError("POST", "/posts.json", response)
        raise TopicSyncError("hal0-docs--index--getting-started", "create", error) from error

    monkeypatch.setattr(cli, "sync_docs", refused)
    monkeypatch.setattr(cli, "_discover_or_die", lambda _d: [])
    with pytest.raises(TopicSyncError):
        cli.main(
            [
                "--discourse-url",
                "https://forum.example",
                "--api-key",
                "k",
                "--api-username",
                "u",
                "--category-id",
                "7",
            ]
        )
    err = capsys.readouterr().err
    assert (
        "docs-discourse-sync: topic hal0-docs--index--getting-started: create failed: POST /posts.json -> 500"
        in err
    )
