"""The dashboard's import catalog (``hal0.profiles.addon_catalog``).

No test here opens a socket: the published index is a dict of URL -> bytes
handed to ``load_catalog`` as its ``fetch``, and the HTTP fetch itself runs
over an ``httpx.MockTransport``. Every body a test serves is finite, so a
broken size cap or deadline makes a test fail, never hang or fill memory.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

from hal0.profiles import addon_catalog
from hal0.profiles.addon_catalog import CatalogError, load_catalog, release_too_old
from hal0.profiles.addons import ADDON_PROFILES, build_envelopes, build_index
from hal0.profiles.portable import _checksum

URL = "https://catalog.example/profiles/index.json"
BASE = "https://catalog.example/profiles/"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(addon_catalog.INDEX_URL_ENV, URL)
    addon_catalog.clear_cache()
    yield
    addon_catalog.clear_cache()


class Site:
    """A published catalog: the index and its envelope files, by URL."""

    def __init__(self) -> None:
        self.envelopes: dict[str, dict[str, Any]] = copy.deepcopy(build_envelopes())
        self.index: dict[str, Any] = build_index(self.envelopes)
        self.raw: dict[str, bytes] = {}
        self.down = False
        self.calls: list[str] = []
        self.limits: dict[str, int] = {}

    def row(self, name: str) -> dict[str, Any]:
        return next(r for r in self.index["addons"] if r["name"] == name)

    def republish(self, name: str, body: dict[str, Any]) -> None:
        """Replace one envelope's profile and keep both checksums honest."""
        self.envelopes[name]["profile"] = body
        self.envelopes[name]["checksum"] = _checksum(body)
        self.row(name)["checksum"] = self.envelopes[name]["checksum"]

    async def fetch(self, url: str, limit: int) -> bytes:
        self.calls.append(url)
        self.limits[url] = limit
        if self.down:
            raise CatalogError(f"could not reach {url}: ConnectError")
        if url in self.raw:
            return self.raw[url]
        if url == URL:
            return json.dumps(self.index).encode()
        name = url.removeprefix(BASE).removesuffix(".hal0profile.json")
        if url.startswith(BASE) and name in self.envelopes:
            return json.dumps(self.envelopes[name]).encode()
        raise CatalogError(f"{url} answered HTTP 404")


async def _load(site: Site, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("installed", set())
    kwargs.setdefault("running_version", "1.9.0")
    return await load_catalog(fetch=site.fetch, **kwargs)


def _by_name(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in catalog["addons"]}


async def test_published_index_becomes_importable_rows() -> None:
    site = Site()
    catalog = await _load(site)

    assert catalog["source"] == "remote"
    assert catalog["url"] == URL
    assert catalog["error"] is None
    rows = _by_name(catalog)
    assert sorted(rows) == sorted(ADDON_PROFILES)
    dense = rows["dense"]
    assert dense["blocked"] is None
    assert dense["envelope"] == site.envelopes["dense"]
    assert dense["profile"]["ctx_size"] == 131072
    assert dense["runtime_family"] == "llama-server"
    assert dense["installed"] is False
    assert dense["title"] == "Generic dense workload"


async def test_unreachable_index_falls_back_to_the_bundled_addons() -> None:
    site = Site()
    site.down = True
    catalog = await _load(site)

    assert catalog["source"] == "bundled"
    assert catalog["url"] == URL
    assert "could not reach" in catalog["error"]
    rows = _by_name(catalog)
    assert sorted(rows) == sorted(ADDON_PROFILES)
    assert all(row["blocked"] is None and row["envelope"] for row in rows.values())


async def test_fetch_switched_off_serves_bundled_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(addon_catalog.INDEX_URL_ENV, "off")
    site = Site()
    catalog = await _load(site)

    assert site.calls == []
    assert catalog["source"] == "bundled"
    assert catalog["url"] is None
    assert catalog["error"] is None


async def test_fetched_catalog_is_cached_until_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site()
    clock = [1000.0]
    monkeypatch.setattr(addon_catalog.time, "monotonic", lambda: clock[0])
    await _load(site)
    first = len(site.calls)
    clock[0] += addon_catalog.CACHE_TTL_S - 1
    await _load(site)
    assert len(site.calls) == first

    await _load(site, refresh=True)
    assert len(site.calls) == 2 * first


async def test_refresh_is_honoured_at_most_once_per_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route is open to the network, so a refresh loop must not become a fetch loop."""
    site = Site()
    clock = [1000.0]
    monkeypatch.setattr(addon_catalog.time, "monotonic", lambda: clock[0])
    await _load(site)
    first = len(site.calls)

    for _ in range(5):
        await _load(site, refresh=True)
    assert len(site.calls) == first

    clock[0] += addon_catalog.MIN_REFRESH_INTERVAL_S
    await _load(site, refresh=True)
    assert len(site.calls) == 2 * first


async def test_failure_is_cached_briefly_then_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site()
    site.down = True
    clock = [1000.0]
    monkeypatch.setattr(addon_catalog.time, "monotonic", lambda: clock[0])

    assert (await _load(site))["source"] == "bundled"
    calls = len(site.calls)
    site.down = False
    assert (await _load(site))["source"] == "bundled"
    assert len(site.calls) == calls

    clock[0] += addon_catalog.FAILURE_TTL_S + 1
    assert (await _load(site))["source"] == "remote"


async def test_installed_name_is_marked() -> None:
    rows = _by_name(await _load(Site(), installed={"dense", "agent"}))
    assert rows["dense"]["installed"] is True
    assert rows["moe"]["installed"] is False


async def test_tampered_envelope_is_listed_but_not_offered() -> None:
    site = Site()
    site.envelopes["dense"]["profile"]["flags"] = "-fa auto --temp 2"
    row = _by_name(await _load(site))["dense"]

    assert row["blocked"]["code"] == "profiles.checksum_mismatch"
    assert row["envelope"] is None


async def test_envelope_that_differs_from_the_index_checksum_is_blocked() -> None:
    """Internally consistent file, but not the one the index was published with."""
    site = Site()
    body = site.envelopes["dense"]["profile"]
    body["ctx_size"] = 65536
    site.envelopes["dense"]["checksum"] = _checksum(body)
    row = _by_name(await _load(site))["dense"]

    assert row["blocked"]["code"] == "profiles.checksum_mismatch"
    assert row["envelope"] is None


async def test_envelope_carrying_a_refused_flag_is_blocked() -> None:
    site = Site()
    body = site.envelopes["moe"]["profile"]
    body["flags"] = "-ngl 99 -fa auto"
    site.republish("moe", body)
    row = _by_name(await _load(site))["moe"]

    assert row["blocked"]["code"] == "slot.hardware_flag_denied"
    assert row["envelope"] is None
    assert row["profile"]["flags"] == "-ngl 99 -fa auto"


async def test_row_needing_a_newer_release_is_blocked() -> None:
    site = Site()
    site.row("thinking")["min_hal0_version"] = "9.0.0"
    row = _by_name(await _load(site, running_version="1.9.0"))["thinking"]

    assert row["blocked"]["code"] == "addons.needs_newer_hal0"
    assert "9.0.0" in row["blocked"]["message"]
    assert row["envelope"] is None


async def test_missing_envelope_file_blocks_only_that_row() -> None:
    site = Site()
    del site.envelopes["moe"]
    rows = _by_name(await _load(site))

    assert rows["moe"]["blocked"]["code"] == "addons.envelope_unavailable"
    assert rows["dense"]["blocked"] is None


async def test_envelope_named_differently_from_its_row_is_blocked() -> None:
    site = Site()
    site.envelopes["moe"]["name"] = "something-else"
    row = _by_name(await _load(site))["moe"]
    assert row["blocked"]["code"] == "addons.name_mismatch"


@pytest.mark.parametrize(
    "file",
    [
        "https://evil.example/dense.hal0profile.json",
        "//evil.example/dense.hal0profile.json",
        "../dense.hal0profile.json",
        "sub/dense.hal0profile.json",
        "dense.json",
    ],
)
async def test_index_cannot_point_the_box_at_another_path_or_origin(file: str) -> None:
    site = Site()
    site.row("dense")["file"] = file
    row = _by_name(await _load(site))["dense"]

    assert row["blocked"]["code"] == "addons.envelope_unavailable"
    assert all(call.startswith(BASE) for call in site.calls)
    assert BASE + "dense.hal0profile.json" not in site.calls


@pytest.mark.parametrize(
    "index",
    [
        b"not json",
        b'{"kind": "something.else", "schema_version": 1, "addons": []}',
        b'{"kind": "hal0.addon-index", "schema_version": 2, "addons": []}',
        b'{"kind": "hal0.addon-index", "schema_version": 1}',
        b"x" * (addon_catalog.MAX_INDEX_BYTES + 1),
    ],
)
async def test_unusable_index_falls_back_with_the_reason(index: bytes) -> None:
    site = Site()
    site.raw[URL] = index
    catalog = await _load(site)

    assert catalog["source"] == "bundled"
    assert catalog["error"]


async def test_publisher_extras_pass_through_typed_and_unknown_keys_drop() -> None:
    site = Site()
    site.row("dense").update(
        {
            "category": "chat",
            "summary": "A dense tune.",
            "version": 3,
            "first_party": True,
            "author": 7,
            "tracking": "x",
        }
    )
    row = _by_name(await _load(site))["dense"]

    assert row["category"] == "chat"
    assert row["summary"] == "A dense tune."
    assert row["version"] == 3
    assert row["first_party"] is True
    assert "author" not in row
    assert "tracking" not in row


async def test_non_https_index_url_is_refused_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(addon_catalog.INDEX_URL_ENV, "http://catalog.example/index.json")
    catalog = await load_catalog(installed=set())

    assert catalog["source"] == "bundled"
    assert "non-HTTPS" in catalog["error"]


@pytest.mark.parametrize(
    ("running", "minimum", "expected"),
    [
        ("1.8.3", "1.5.0", False),
        ("1.4.9", "1.5.0", True),
        ("1.5.0", "1.5.0", False),
        ("1.5", "1.5.0", False),
        ("1.9.0-nightly.20261128", "1.9.0", False),
        ("1.8.2rc1", "1.8.3", True),
        ("0.0.0+source", "1.5.0", False),
        ("garbage", "1.5.0", False),
        ("1.8.3", "", False),
    ],
)
def test_release_too_old(running: str, minimum: str, expected: bool) -> None:
    assert release_too_old(running, minimum) is expected


# ── the checks the import's write runs, beyond the flag screen ──────────────


async def test_halogen_profile_asking_for_ngram_speculation_is_blocked() -> None:
    """Import would refuse it (``screen_profile_speculation``), so it is not offered."""
    site = Site()
    site.republish("moe", {"runner": "halogen", "speculation": "ngram", "intent": "Halogen tune"})
    row = _by_name(await _load(site))["moe"]

    assert row["blocked"]["code"] == "profiles.speculation_unsupported"
    assert row["envelope"] is None
    assert row["runtime_family"] == "halogen"


async def test_halogen_context_past_its_native_window_is_blocked() -> None:
    """Import would refuse it (``screen_profile_context``), so it is not offered."""
    site = Site()
    site.republish("moe", {"runner": "halogen", "ctx_size": 524288, "intent": "Halogen tune"})
    row = _by_name(await _load(site))["moe"]

    assert row["blocked"]["code"] == "profiles.halogen_flag_out_of_range"
    assert row["envelope"] is None


@pytest.mark.parametrize("name", ["Dense Tune", "dense\n"])
async def test_row_whose_name_the_import_refuses_is_blocked(name: str) -> None:
    """Import checks the name first (``profiles.invalid_name``); so does the catalog."""
    site = Site()
    site.row("dense")["name"] = name
    site.envelopes["dense"]["name"] = name
    row = _by_name(await _load(site))[name]

    assert row["blocked"]["code"] == "profiles.invalid_name"
    assert row["envelope"] is None


async def test_index_listing_a_name_twice_falls_back_to_bundled() -> None:
    site = Site()
    site.index["addons"].append(dict(site.row("dense")))
    catalog = await _load(site)

    assert catalog["source"] == "bundled"
    assert "'dense'" in catalog["error"]
    assert "more than once" in catalog["error"]


async def test_each_download_is_asked_for_with_its_own_size_cap() -> None:
    site = Site()
    await _load(site)

    assert site.limits[URL] == addon_catalog.MAX_INDEX_BYTES
    assert site.limits[BASE + "dense.hal0profile.json"] == addon_catalog.MAX_ENVELOPE_BYTES


async def test_catalog_that_takes_too_long_falls_back_to_bundled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(addon_catalog, "CATALOG_DEADLINE_S", 0.05)
    site = Site()

    async def slow(url: str, limit: int) -> bytes:
        await asyncio.sleep(0.5)
        return await site.fetch(url, limit)

    catalog = await load_catalog(installed=set(), fetch=slow, running_version="1.9.0")

    assert catalog["source"] == "bundled"
    assert "longer than" in catalog["error"]


async def test_a_viewer_is_not_held_up_while_a_refresh_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A good copy is served without touching the lock a download holds."""
    site = Site()
    await _load(site)
    monkeypatch.setattr(addon_catalog, "MIN_REFRESH_INTERVAL_S", 0.0)
    gate = asyncio.Event()

    async def held(url: str, limit: int) -> bytes:
        await gate.wait()
        return await site.fetch(url, limit)

    refresh = asyncio.create_task(
        load_catalog(installed=set(), refresh=True, fetch=held, running_version="1.9.0")
    )
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert addon_catalog._cache_lock.locked()
        catalog = await asyncio.wait_for(_load(site), timeout=1.0)
        assert catalog["source"] == "remote"
    finally:
        gate.set()
        await refresh


async def test_an_expired_copy_is_served_while_another_viewer_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a viewer with no copy at all waits for the download."""
    monkeypatch.setattr(addon_catalog, "CACHE_TTL_S", 0.0)
    site = Site()
    await _load(site)
    gate = asyncio.Event()

    async def held(url: str, limit: int) -> bytes:
        await gate.wait()
        return await site.fetch(url, limit)

    first = asyncio.create_task(load_catalog(installed=set(), fetch=held, running_version="1.9.0"))
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert addon_catalog._cache_lock.locked()
        catalog = await asyncio.wait_for(_load(site), timeout=1.0)
        assert catalog["source"] == "remote"
    finally:
        gate.set()
        await first


# ── the HTTP fetch itself ────────────────────────────────────────────────────


class Chunks(httpx.AsyncByteStream):
    """A finite body served 1 KiB at a time, counting how much was read."""

    def __init__(self, chunks: int, *, delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay
        self.read = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.chunks):
            if self.delay:
                await asyncio.sleep(self.delay)
            self.read += 1
            yield b"x" * 1024

    async def aclose(self) -> None:
        return None


class Payload(httpx.AsyncByteStream):
    """One fixed body, counting whether it was read."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.read = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read += 1
        yield self.data

    async def aclose(self) -> None:
        return None


def _serve(
    body: httpx.AsyncByteStream, *, status: int = 200, **headers: str
) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, headers=headers, stream=body))


async def test_body_within_its_cap_comes_back_whole() -> None:
    body = Chunks(3)
    assert await addon_catalog._http_fetch(URL, 4096, transport=_serve(body)) == b"x" * 3072


async def test_download_stops_as_soon_as_it_passes_its_cap() -> None:
    body = Chunks(64)
    with pytest.raises(CatalogError, match="larger than 4096 bytes"):
        await addon_catalog._http_fetch(URL, 4096, transport=_serve(body))
    assert body.read < 10


async def test_declared_length_past_the_cap_is_refused_before_reading() -> None:
    body = Chunks(8)
    transport = _serve(body, **{"Content-Length": "8192"})
    with pytest.raises(CatalogError, match="larger than 4096 bytes"):
        await addon_catalog._http_fetch(URL, 4096, transport=transport)
    assert body.read == 0


async def test_slow_body_is_cut_off_at_the_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(addon_catalog, "FETCH_TIMEOUT_S", 0.05)
    body = Chunks(4, delay=0.5)
    with pytest.raises(CatalogError, match="took longer than"):
        await addon_catalog._http_fetch(URL, 4096, transport=_serve(body))
    assert body.read == 0


async def test_redirect_is_not_followed() -> None:
    body = Chunks(1)
    transport = _serve(body, status=302, Location="https://elsewhere.example/index.json")
    with pytest.raises(CatalogError, match="HTTP 302"):
        await addon_catalog._http_fetch(URL, 4096, transport=transport)


async def test_non_https_url_is_refused_by_the_fetch_itself() -> None:
    with pytest.raises(CatalogError, match="non-HTTPS"):
        await addon_catalog._http_fetch("http://catalog.example/index.json", 4096)


async def test_the_fetch_asks_for_an_uncompressed_answer() -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept-encoding"] = request.headers.get("accept-encoding")
        return httpx.Response(200, stream=Chunks(1))

    await addon_catalog._http_fetch(URL, 4096, transport=httpx.MockTransport(handler))
    assert seen["accept-encoding"] == "identity"


async def test_compressed_answer_is_refused_unread() -> None:
    """A few hundred packed bytes could unpack far past the cap; none is unpacked."""
    body = Payload(gzip.compress(b"\0" * 262144))
    transport = _serve(body, **{"Content-Encoding": "gzip"})
    with pytest.raises(CatalogError, match="compressed"):
        await addon_catalog._http_fetch(URL, 4096, transport=transport)
    assert body.read == 0


async def test_explicit_identity_encoding_is_read() -> None:
    body = Chunks(2)
    transport = _serve(body, **{"Content-Encoding": "identity"})
    assert await addon_catalog._http_fetch(URL, 4096, transport=transport) == b"x" * 2048
