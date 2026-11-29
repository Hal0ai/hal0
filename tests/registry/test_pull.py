"""Tests for the HF streaming pull engine.

Uses ``httpx.MockTransport`` to stub HuggingFace without touching the
network. The same transport handler verifies authorization headers,
redirect handling, and partial downloads / cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hal0.registry.pull import (
    _CHUNK_BYTES,
    PullFile,
    PullJob,
    _download_one,
    _pull_root,
    _register_flm_pulled,
    _register_pulled,
    _sanitise_id,
    _tmp_dir,
    hf_download_url,
    make_job,
    pull_job_file,
    run_pull,
    sweep_orphaned_partials,
    worker_process_is_alive,
)
from hal0.registry.store import ModelRegistry

# ── helpers ──────────────────────────────────────────────────────────────────


def _payload(size: int = 2048) -> bytes:
    """Deterministic fake-GGUF bytes so SHA-256 assertions are reproducible."""
    return (b"GGUF" + b"\x00" * 4 + os.urandom(0)) + (b"a" * (size - 8))


def _ok_handler(body: bytes, *, content_length: bool = True) -> httpx.MockTransport:
    """Mock transport that returns ``body`` with optional Content-Length."""

    def handler(req: httpx.Request) -> httpx.Response:
        headers: dict[str, str] = {}
        if content_length:
            headers["Content-Length"] = str(len(body))
        return httpx.Response(200, content=body, headers=headers)

    return httpx.MockTransport(handler)


def _status_handler(status: int) -> httpx.MockTransport:
    return httpx.MockTransport(lambda req: httpx.Response(status, content=b""))


# ── URL builder ──────────────────────────────────────────────────────────────


def test_hf_download_url_uses_resolve_main() -> None:
    """resolve/main is the LFS-aware HF path; raw/main returns text-only."""
    url = hf_download_url("Qwen/Qwen3-4B-Instruct-GGUF", "qwen3-4b.gguf")
    assert url == "https://huggingface.co/Qwen/Qwen3-4B-Instruct-GGUF/resolve/main/qwen3-4b.gguf"


def test_hf_download_url_strips_extraneous_slashes() -> None:
    assert hf_download_url("/foo/bar/", "/baz.gguf") == (
        "https://huggingface.co/foo/bar/resolve/main/baz.gguf"
    )


# ── path sanitiser ───────────────────────────────────────────────────────────


def test_sanitise_id_blocks_path_traversal() -> None:
    """'..' and '/' must be stripped so a model id can't escape the tree."""
    assert _sanitise_id("../../etc/passwd") == "etc-passwd"
    assert _sanitise_id("normal-id_v1.gguf") == "normal-id_v1.gguf"
    assert _sanitise_id("") == "model"
    assert _sanitise_id("/") == "model"


# ── run_pull: happy path ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_pull_happy_path_writes_file_and_registers(
    tmp_hal0_home: str,
) -> None:
    body = _payload(4096)
    digest = hashlib.sha256(body).hexdigest()

    job = make_job("qwen3-4b")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Qwen/Qwen3-4B-Instruct-GGUF",
            hf_file="qwen3-4b.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.sha256 == digest
    assert job.bytes_downloaded == len(body)
    assert job.bytes_total == len(body)
    assert job.path is not None
    final = Path(job.path)
    assert final.exists()
    assert final.read_bytes() == body
    # Registry entry is now wired up.
    entry = registry.get("qwen3-4b")
    assert entry.path == str(final)
    assert entry.size_bytes == len(body)
    assert entry.hf_repo == "Qwen/Qwen3-4B-Instruct-GGUF"
    assert entry.metadata.get("sha256") == digest


# ── curated chat-template stamping ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_pull_stamps_curated_chat_template(tmp_hal0_home: str) -> None:
    """A curated entry naming a bundled template lands in Model.chat_template.

    hal0-brain-sft's GGUF-embedded template uses the ``|min`` filter, which
    llama-server's minja lacks — every tool-bearing request 500s. The curated
    row therefore names the bundled ``hal0-brain-sft`` template, and the pull
    layer must stamp it so launches pass ``--chat-template-file`` instead of
    trusting the embedded one.
    """
    body = _payload(4096)
    job = make_job("hal0-brain-sft-f16")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-brain-sft-ROCmFPX-GGUF",
            hf_file="hal0-brain-sft-F16.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    entry = registry.get("hal0-brain-sft-f16")
    assert entry.chat_template == "hal0-brain-sft"


@pytest.mark.asyncio
async def test_run_pull_keeps_operator_chat_template(tmp_hal0_home: str) -> None:
    """A re-pull never clobbers a chat_template the operator already set."""
    from hal0.registry.model import Model

    body = _payload(4096)
    registry = ModelRegistry()
    registry.add(
        Model(
            id="hal0-brain-sft-f16",
            name="hal0-brain-sft-f16",
            path="/nonexistent/model.gguf",
            size_bytes=1,
            chat_template="operator-own",
        )
    )
    job = make_job("hal0-brain-sft-f16")
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-brain-sft-ROCmFPX-GGUF",
            hf_file="hal0-brain-sft-F16.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    entry = registry.get("hal0-brain-sft-f16")
    assert entry.chat_template == "operator-own"


@pytest.mark.asyncio
async def test_run_pull_uncurated_model_gets_no_template_default(
    tmp_hal0_home: str,
) -> None:
    """A non-curated pull (custom HF coords) stamps no chat-template default.

    The only fact it records is the tokenizer repo, which the pull path
    defaults from the source HF repo (#1773)."""
    body = _payload(4096)
    job = make_job("some-random-gguf")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="org/random-GGUF",
            hf_file="random.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    row = registry.get("some-random-gguf")
    assert row.chat_template is None
    assert row.tokenizer_repo == "org/random-GGUF"


# ── context-length + capability stamping at pull time ────────────────────────
#
# The fresh-install path registers pulled models HERE — nothing else runs
# detection on them. Without a context_length the 1.0 launch resolver falls to
# the 8192 safe fallback, which is fatal for the brain steward (its system
# prompt alone is ~7.3k tokens): the measured live shape was every second turn
# 400ing with exceed_context. Same story for capability_flags.tool_calling:
# null derives False, so the omni-router ships a natively tool-capable brain
# model no tools at all.


def _gguf_payload(context_length: int = 131072) -> bytes:
    """A minimal REAL GGUF header (llama arch + context_length), as a pull body."""
    import struct

    def enc_str(s: str) -> bytes:
        raw = s.encode("utf-8")
        return struct.pack("<Q", len(raw)) + raw

    kvs = [
        ("general.architecture", 8, enc_str("llama")),  # 8 = GGUF string type
        ("llama.context_length", 4, struct.pack("<I", context_length)),  # 4 = uint32
    ]
    out = bytearray(b"GGUF")
    out += struct.pack("<I", 3)  # version
    out += struct.pack("<Q", 0)  # tensor_count
    out += struct.pack("<Q", len(kvs))
    for key, vtype, vbytes in kvs:
        out += enc_str(key) + struct.pack("<I", vtype) + vbytes
    return bytes(out)


@pytest.mark.asyncio
async def test_run_pull_stamps_gguf_context_length(tmp_hal0_home: str) -> None:
    """The pulled artifact's own GGUF window lands in metadata.context_length."""
    body = _gguf_payload(context_length=131072)
    job = make_job("some-random-gguf")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job, hf_repo="org/random-GGUF", hf_file="random.gguf", registry=registry, client=client
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("some-random-gguf").metadata.get("context_length") == 131072


@pytest.mark.asyncio
async def test_run_pull_curated_context_length_backfills_unreadable_gguf(
    tmp_hal0_home: str,
) -> None:
    """When the header can't be read, the curated catalogue window is stamped.

    If a future GGUF layout ever defeats the header parser, the curated context_length (the same value the
    wizard card shows) must still reach the registry row — 8192-fallback on
    the steward's slot is the failure this exists to prevent.
    """
    body = _payload(4096)  # not a GGUF — detection yields nothing
    job = make_job("hal0-brain-sft-f16")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-brain-sft-ROCmFPX-GGUF",
            hf_file="hal0-brain-sft-F16.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("hal0-brain-sft-f16").metadata.get("context_length") == 131072


@pytest.mark.asyncio
async def test_run_pull_refreshes_context_length_on_repull(tmp_hal0_home: str) -> None:
    """#1657: an in-place update (replaced bytes, different GGUF header)
    must pick up the fresh context_length, not stay stuck at whatever the
    first pull happened to read. Repro: run_pull twice on the same
    model_id with different GGUF context_length headers."""
    job = make_job("some-random-gguf")
    registry = ModelRegistry()

    client = httpx.AsyncClient(transport=_ok_handler(_gguf_payload(context_length=4096)))
    try:
        await run_pull(
            job, hf_repo="org/random-GGUF", hf_file="random.gguf", registry=registry, client=client
        )
    finally:
        await client.aclose()
    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("some-random-gguf").metadata.get("context_length") == 4096

    job2 = make_job("some-random-gguf")
    client2 = httpx.AsyncClient(transport=_ok_handler(_gguf_payload(context_length=131072)))
    try:
        await run_pull(
            job2,
            hf_repo="org/random-GGUF",
            hf_file="random.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    assert registry.get("some-random-gguf").metadata.get("context_length") == 131072


@pytest.mark.asyncio
async def test_run_pull_keeps_operator_context_length(tmp_hal0_home: str) -> None:
    """A context_length the operator set explicitly (no context_length_detected
    marker — never stamped by this pull path) outranks a re-pull's fresh
    GGUF read, same absent-only contract as chat_template."""
    from hal0.registry.model import Model

    registry = ModelRegistry()
    registry.add(
        Model(
            id="some-random-gguf",
            name="some-random-gguf",
            path="/nonexistent/model.gguf",
            size_bytes=1,
            metadata={"context_length": 99999},
        )
    )
    job = make_job("some-random-gguf")
    client = httpx.AsyncClient(transport=_ok_handler(_gguf_payload(context_length=131072)))
    try:
        await run_pull(
            job, hf_repo="org/random-GGUF", hf_file="random.gguf", registry=registry, client=client
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("some-random-gguf").metadata.get("context_length") == 99999


@pytest.mark.asyncio
async def test_run_pull_stamps_curated_tool_calling(tmp_hal0_home: str) -> None:
    """A curated native tool-caller lands with capability_flags.tool_calling=True."""
    body = _payload(4096)
    job = make_job("lfm2.5-2.6b")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="LiquidAI/LFM2.5-2.6B-GGUF",
            hf_file="LFM2.5-2.6B-Q8_0.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("lfm2.5-2.6b").capability_flags.tool_calling is True


@pytest.mark.asyncio
async def test_run_pull_keeps_operator_tool_calling(tmp_hal0_home: str) -> None:
    """An operator's explicit tool_calling=False survives a re-pull."""
    from hal0.registry.model import Model, ModelCapabilities

    registry = ModelRegistry()
    registry.add(
        Model(
            id="lfm2.5-2.6b",
            name="lfm2.5-2.6b",
            path="/nonexistent/pre-pull.gguf",
            capability_flags=ModelCapabilities(tool_calling=False),
        )
    )
    body = _payload(4096)
    job = make_job("lfm2.5-2.6b")
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="LiquidAI/LFM2.5-2.6B-GGUF",
            hf_file="LFM2.5-2.6B-Q8_0.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("lfm2.5-2.6b").capability_flags.tool_calling is False


# ── quant stamping at pull time (#1890) ───────────────────────────────────────
#
# _register_pulled is the ONLY registration a pull-installed model ever gets
# (including the installer-seeded FPX brain model). Before this fix it built
# ``Model(...)`` with no ``quant=``, so every pull-registered row stored
# ``quant=None`` on the actual registry object — only the API list
# serializer's ``lazy_quant`` backfilled it for display, which made
# hal0#1790's ``_guard_fpx_quant_runner`` (fed the raw ``model_dump()``)
# silently inert for every model hal0 installs itself.


@pytest.mark.asyncio
async def test_run_pull_stamps_rocmfpx_quant_on_fresh_registration(tmp_hal0_home: str) -> None:
    """The exact hal0#1890 shape: a fresh pull of the FPX brain artifact must
    store ``quant="ROCmFP8"`` on the ``Model`` row itself, not just leave it
    for the API serializer to lazily derive."""
    body = _payload(4096)
    job = make_job("hal0-brain-sft-q8-rocmfpx")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-brain-sft-ROCmFPX-GGUF",
            hf_file="hal0-brain-sft-Q8_0_ROCMFPX_AGENT.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    entry = registry.get("hal0-brain-sft-q8-rocmfpx")
    assert entry.quant == "ROCmFP8"
    # And the raw model_dump() the guard reads directly must carry it too —
    # this is the exact shape _guard_fpx_quant_runner is handed.
    assert entry.model_dump()["quant"] == "ROCmFP8"


@pytest.mark.asyncio
async def test_run_pull_refreshes_quant_on_repull(tmp_hal0_home: str) -> None:
    """A re-pull that replaces the bytes with a different quant build must
    update the stored quant, not leave the first pull's value stuck."""
    job = make_job("some-random-gguf")
    registry = ModelRegistry()

    client = httpx.AsyncClient(transport=_ok_handler(_payload(4096)))
    try:
        await run_pull(
            job,
            hf_repo="org/random-GGUF",
            hf_file="random-Q4_K_M.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()
    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("some-random-gguf").quant == "Q4_K_M"

    job2 = make_job("some-random-gguf")
    client2 = httpx.AsyncClient(transport=_ok_handler(_payload(4096)))
    try:
        await run_pull(
            job2,
            hf_repo="org/random-GGUF",
            hf_file="random-Q8_0.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    assert registry.get("some-random-gguf").quant == "Q8_0"


@pytest.mark.asyncio
async def test_run_pull_capability_grouped_install_stamps_quant_from_hf_filename(
    tmp_hal0_home: str,
) -> None:
    """The installer-seeded FPX brain model's exact shape: ``capability=`` routes
    through ``_final_path_for_entry``, which renames the artifact to a canonical
    ``model.gguf`` — a basename with NO quant token, and the ROCmFPX custom
    ``general.file_type`` is deliberately unmapped, so on-disk detection alone
    yields ``None``. The quant must be derived from the HF source filename."""
    body = _payload(4096)
    job = make_job("hal0-brain-sft-q8-rocmfpx")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-brain-sft-ROCmFPX-GGUF",
            hf_file="hal0-brain-sft-Q8_0_ROCMFPX_AGENT.gguf",
            registry=registry,
            client=client,
            capability="chat",
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    entry = registry.get("hal0-brain-sft-q8-rocmfpx")
    # Prove the on-disk basename really carries no signal — the whole point.
    assert Path(entry.path).name == "model.gguf"
    assert entry.quant == "ROCmFP8"
    assert entry.model_dump()["quant"] == "ROCmFP8"


@pytest.mark.asyncio
async def test_run_pull_repull_clears_quant_when_replacement_unclassifiable(
    tmp_hal0_home: str,
) -> None:
    """A re-pull that swaps in an artifact detection cannot classify must CLEAR
    the stored quant, not leave the old value attached to the new bytes — a
    stale ``ROCmFP8`` on a plain gguf would falsely 422 the replacement on a
    cpu/vulkan runner via ``_guard_fpx_quant_runner``."""
    job = make_job("swappable-gguf")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(_payload(4096)))
    try:
        await run_pull(
            job,
            hf_repo="org/swap-GGUF",
            hf_file="model-Q8_0_ROCMFPX.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()
    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert registry.get("swappable-gguf").quant == "ROCmFP8"

    job2 = make_job("swappable-gguf")
    client2 = httpx.AsyncClient(transport=_ok_handler(_payload(4096)))
    try:
        await run_pull(
            job2,
            hf_repo="org/swap-GGUF",
            hf_file="plainmodel.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    entry = registry.get("swappable-gguf")
    assert entry.quant is None
    assert entry.hf_filename == "plainmodel.gguf"


def test_register_pulled_fileset_stamps_and_clears_quant(tmp_hal0_home: str) -> None:
    """The file-set registration path (ML-2/3) gets the same #1890 treatment as
    the single-file path: quant from the entry filename when the header carries
    no signal, and an unclassifiable replacement clears the stale value."""
    from hal0.registry.fileset import FileSetEntry, FileSetPlan
    from hal0.registry.pull import _register_pulled_fileset

    registry = ModelRegistry()
    root = Path(tmp_hal0_home) / "fileset-models"
    root.mkdir(parents=True, exist_ok=True)
    entry_dest = root / "model-Q8_0_ROCMFPX.gguf"
    entry_dest.write_bytes(_payload(2048))

    plan = FileSetPlan(
        repo="org/fpx-GGUF",
        revision="deadbeef",
        entry_rel="model-Q8_0_ROCMFPX.gguf",
        files=[FileSetEntry(rel="model-Q8_0_ROCMFPX.gguf", role="model")],
    )
    _register_pulled_fileset(
        registry,
        model_id="fileset-fpx",
        fileset=plan,
        installed=[(plan.files[0], entry_dest)],
        entry_dest=entry_dest,
        mmproj_dest=None,
    )
    assert registry.get("fileset-fpx").quant == "ROCmFP8"

    # Replacement set whose entry has no quant token → stale value cleared.
    plain_dest = root / "plainmodel.gguf"
    plain_dest.write_bytes(_payload(2048))
    plan2 = FileSetPlan(
        repo="org/fpx-GGUF",
        revision="deadbeef",
        entry_rel="plainmodel.gguf",
        files=[FileSetEntry(rel="plainmodel.gguf", role="model")],
    )
    _register_pulled_fileset(
        registry,
        model_id="fileset-fpx",
        fileset=plan2,
        installed=[(plan2.files[0], plain_dest)],
        entry_dest=plain_dest,
        mmproj_dest=None,
    )
    entry = registry.get("fileset-fpx")
    assert entry.quant is None
    assert entry.hf_filename == "plainmodel.gguf"


def test_register_pulled_fileset_clears_tombstones_for_extra_files(tmp_hal0_home: str) -> None:
    """A pull un-ignores every path it installs (#2748): clearing only the
    entry file left an extra_files tombstone behind, hiding a kept
    voices-v1.0.bin from scans even though the pull had brought it back."""
    from hal0.registry import tombstones
    from hal0.registry.fileset import FileSetEntry, FileSetPlan
    from hal0.registry.pull import _register_pulled_fileset

    registry = ModelRegistry()
    root = Path(tmp_hal0_home) / "tts" / "kokoro-v1"
    root.mkdir(parents=True, exist_ok=True)
    entry_dest = root / "kokoro-v1.0.gguf"
    extra_dest = root / "voices-v1.0.bin"
    entry_dest.write_bytes(_payload(2048))
    extra_dest.write_bytes(_payload(1024))

    added = tombstones.add([entry_dest, extra_dest])
    assert len(added) == 2
    assert set(tombstones.load()) >= set(added)

    plan = FileSetPlan(
        repo="hexgrad/kokoro-v1",
        revision="deadbeef",
        entry_rel="kokoro-v1.0.gguf",
        files=[
            FileSetEntry(rel="kokoro-v1.0.gguf", role="model"),
            FileSetEntry(rel="voices-v1.0.bin", role="config"),
        ],
    )
    _register_pulled_fileset(
        registry,
        model_id="kokoro-v1",
        fileset=plan,
        installed=[(plan.files[0], entry_dest), (plan.files[1], extra_dest)],
        entry_dest=entry_dest,
        mmproj_dest=None,
    )

    assert set(tombstones.load()).isdisjoint(added)


# ── MR-1: run_pull persists a durable snapshot for ALL callers ────────────────


@pytest.mark.asyncio
async def test_run_pull_persists_terminal_snapshot_for_direct_callers(
    tmp_hal0_home: str,
) -> None:
    """MR-1: installer/bundle-tier pulls call ``run_pull`` directly (bypassing
    the routes/models wrappers). ``run_pull`` must itself write the durable
    pull-job snapshot so a status poll after an install-time api restart
    resolves instead of 404ing."""
    body = _payload(2048)
    job = make_job("hal0-max")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/hal0-Max-GGUF",
            hf_file="hal0-max.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed"
    # The snapshot the /pull/status disk-fallback reads must exist and be terminal.
    snapshot = pull_job_file("hal0-max")
    assert snapshot.exists(), "run_pull must persist a durable snapshot itself (MR-1)"
    persisted = json.loads(snapshot.read_text(encoding="utf-8"))
    assert persisted["state"] == "completed"
    assert persisted["model_id"] == "hal0-max"


@pytest.mark.asyncio
async def test_run_pull_persists_failed_snapshot_on_error(tmp_hal0_home: str) -> None:
    """MR-1: a failed direct pull is also persisted terminally, so a restart
    doesn't leave the poller with no snapshot at all."""
    job = make_job("ghost")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_status_handler(404))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/ghost-GGUF",
            hf_file="ghost.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    snapshot = pull_job_file("ghost")
    assert snapshot.exists()
    persisted = json.loads(snapshot.read_text(encoding="utf-8"))
    assert persisted["state"] == "failed"


@pytest.mark.asyncio
async def test_run_pull_persists_live_progress_and_worker_identity(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct installer-style run_pull writes running byte progress durably."""
    first_chunk_written = asyncio.Event()
    continue_download = asyncio.Event()
    body = _payload(1024 * 1024)

    class PausedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body[: 512 * 1024]
            first_chunk_written.set()
            await continue_download.wait()
            yield body[512 * 1024 :]

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            stream=PausedStream(),
        )

    monkeypatch.setattr("hal0.registry.pull._SSE_MIN_INTERVAL_S", 0.0)
    job = make_job("install-live")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(
        run_pull(
            job,
            hf_repo="Hal0ai/install-live-GGUF",
            hf_file="install-live.gguf",
            registry=registry,
            client=client,
        )
    )
    snapshot = pull_job_file("install-live")
    try:
        await asyncio.wait_for(first_chunk_written.wait(), timeout=2)
        deadline = asyncio.get_running_loop().time() + 2
        while True:
            persisted = json.loads(snapshot.read_text(encoding="utf-8"))
            if persisted.get("bytes_downloaded", 0) > 0:
                break
            assert asyncio.get_running_loop().time() < deadline, (
                f"progress was not persisted: {persisted}"
            )
            await asyncio.sleep(0.01)
        assert persisted["state"] == "running"
        assert persisted["worker_pid"] == os.getpid()
        assert isinstance(persisted.get("worker_start_token"), str)
        assert persisted["worker_start_token"]
        assert worker_process_is_alive(persisted)
        assert persisted["bytes_downloaded"] > 0
    finally:
        continue_download.set()
        await task
        await client.aclose()

    assert job.state == "completed"


@pytest.mark.asyncio
async def test_run_pull_total_falls_back_to_linked_size_without_content_length(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3428: a chunked/encoded response carries no Content-Length. The job's
    total must still be known mid-download (HF's X-Linked-Size) so the UI can
    show a percentage, bytes/rate and ETA instead of 0%."""
    body = _payload(1024 * 1024)
    first_chunk_written = asyncio.Event()
    continue_download = asyncio.Event()

    class PausedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body[: 512 * 1024]
            first_chunk_written.set()
            await continue_download.wait()
            yield body[512 * 1024 :]

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-Linked-Size": str(len(body))},
            stream=PausedStream(),
        )

    monkeypatch.setattr("hal0.registry.pull._SSE_MIN_INTERVAL_S", 0.0)
    job = make_job("no-clen")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(
        run_pull(
            job,
            hf_repo="Hal0ai/no-clen-GGUF",
            hf_file="no-clen.gguf",
            registry=ModelRegistry(),
            client=client,
        )
    )
    try:
        await asyncio.wait_for(first_chunk_written.wait(), timeout=2)
        assert job.bytes_total == len(body)
    finally:
        continue_download.set()
        await task
        await client.aclose()
    assert job.state == "completed"


@pytest.mark.asyncio
async def test_run_pull_total_reads_linked_size_from_redirect_hop_without_content_length(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3428: Hugging Face sends X-Linked-Size on the resolve 302, and the CDN
    200 it lands on has neither it nor Content-Length. The total must come from
    the redirect history of a followed redirect."""
    body = _payload(1024 * 1024)
    first_chunk_written = asyncio.Event()
    continue_download = asyncio.Event()

    class PausedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body[: 512 * 1024]
            first_chunk_written.set()
            await continue_download.wait()
            yield body[512 * 1024 :]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "huggingface.co":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://cdn.example.test/blob",
                    "X-Linked-Size": str(len(body)),
                },
            )
        return httpx.Response(200, stream=PausedStream())

    monkeypatch.setattr("hal0.registry.pull._SSE_MIN_INTERVAL_S", 0.0)
    job = make_job("no-clen-redirect")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    task = asyncio.create_task(
        run_pull(
            job,
            hf_repo="Hal0ai/no-clen-GGUF",
            hf_file="no-clen.gguf",
            registry=ModelRegistry(),
            client=client,
        )
    )
    try:
        await asyncio.wait_for(first_chunk_written.wait(), timeout=2)
        assert job.bytes_total == len(body)
    finally:
        continue_download.set()
        await task
        await client.aclose()
    assert job.state == "completed"


# ── MR-4: disk-space preflight before streaming ──────────────────────────────


@pytest.mark.asyncio
async def test_run_pull_fails_fast_when_content_length_exceeds_free_disk(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MR-4: a pull whose advertised size exceeds free disk fails fast with
    model.insufficient_disk BEFORE streaming the body (no .part, no final)."""
    body = _payload(4096)

    # Advertise a large content-length, but report almost no free space.
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Length": str(40 * 1024**3)})

    monkeypatch.setattr(
        "hal0.registry.pull.shutil.disk_usage",
        lambda _p: SimpleNamespace(total=100, used=99, free=1024),
    )

    job = make_job("too-big")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/too-big-GGUF",
            hf_file="too-big.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    assert job.error_code == "model.insufficient_disk"
    # Nothing was written: no bytes downloaded, no final path recorded.
    assert job.bytes_downloaded == 0
    assert job.path is None
    # The failed snapshot is still persisted (Wave 2 MR-1 finally).
    persisted = json.loads(pull_job_file("too-big").read_text(encoding="utf-8"))
    assert persisted["state"] == "failed"
    assert persisted["error_code"] == "model.insufficient_disk"


@pytest.mark.asyncio
async def test_run_pull_proceeds_when_disk_probe_unavailable(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MR-4: if the free-space probe raises, the pull must NOT fail on that —
    it falls through to the existing stream-until-ENOSPC behavior."""
    body = _payload(2048)

    def raise_oserror(_p: object) -> object:
        raise OSError("statvfs unavailable")

    monkeypatch.setattr("hal0.registry.pull.shutil.disk_usage", raise_oserror)

    job = make_job("probe-fails")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Hal0ai/probe-GGUF",
            hf_file="probe.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"probe failure must not fail the pull: {job.error}"


@pytest.mark.asyncio
async def test_run_pull_404_marks_failed(tmp_hal0_home: str) -> None:
    job = make_job("ghost-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_status_handler(404))
    try:
        await run_pull(
            job,
            hf_repo="nope/nope",
            hf_file="nope.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()
    assert job.state == "failed"
    assert job.error_code == "model.pull_failed"
    assert "no file" in (job.error or "")


@pytest.mark.asyncio
async def test_run_pull_403_gated_repo(tmp_hal0_home: str) -> None:
    """Gated repos should surface a helpful HF_TOKEN hint."""
    job = make_job("gated-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_status_handler(403))
    try:
        await run_pull(
            job,
            hf_repo="meta-llama/something",
            hf_file="model.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()
    assert job.state == "failed"
    assert "HF_TOKEN" in (job.error or "")


@pytest.mark.asyncio
async def test_run_pull_uses_hf_token_header(tmp_hal0_home: str) -> None:
    """When hf_token is set, an Authorization: Bearer header goes upstream."""
    seen: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers.get("authorization", "")
        return httpx.Response(200, content=b"x" * 32, headers={"Content-Length": "32"})

    job = make_job("gated2")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await run_pull(
            job,
            hf_repo="org/foo",
            hf_file="foo.gguf",
            registry=registry,
            client=client,
            hf_token="hf_secret123",
        )
    finally:
        await client.aclose()
    assert seen["auth"] == "Bearer hf_secret123"
    assert job.state == "completed"


@pytest.mark.asyncio
async def test_run_pull_cancellation_removes_partial(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setting cancel_requested mid-stream should drop the partial file."""
    job = make_job("cancel-me")
    registry = ModelRegistry()

    body = _payload(64 * 1024)

    async def slow_stream(req: httpx.Request) -> httpx.Response:
        # The MockTransport gives us a one-shot response, but we trigger
        # cancellation BEFORE run_pull sees the first chunk by flipping
        # the flag immediately. The first chunk read still happens, then
        # the second-chunk check sees the flag.
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_stream))
    # Set the cancel flag before the task even starts — the very first
    # chunk-boundary check will trip it.
    job.cancel_requested = True
    try:
        await run_pull(
            job,
            hf_repo="org/cancel",
            hf_file="cancel.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()
    assert job.state == "cancelled"
    # No final file written.
    final_dir = Path(tmp_hal0_home) / "var-lib" / "hal0" / "models" / "cancel-me"
    if final_dir.exists():
        assert not any(final_dir.iterdir())
    # The cancel path also discards the staging .part + sidecar (MR-7).
    assert not _part_paths("cancel-me", "cancel.gguf")[0].exists()
    assert not _part_paths("cancel-me", "cancel.gguf")[1].exists()


# ── sweep_orphaned_partials: startup reaper (MR-9) ───────────────────────────


def test_sweep_orphaned_partials_reaps_old_but_keeps_fresh_and_final(
    tmp_hal0_home: str,
) -> None:
    """Aged *.part files are reaped; fresh partials and installed files survive."""
    tmp = _tmp_dir()
    tmp.mkdir(parents=True, exist_ok=True)

    # Stale partial left by a SIGKILL/OOM mid-pull — backdate its mtime 48h.
    old = tmp / "modelA.aaaa.part"
    old.write_bytes(b"partial")
    t = time.time() - 48 * 3600
    os.utime(old, (t, t))

    # An actively-growing partial from a concurrent pull — mtime is now.
    fresh = tmp / "modelB.bbbb.part"
    fresh.write_bytes(b"partial")

    # A completed install, NOT under .tmp — must never be touched.
    installed = _pull_root() / "modelC" / "model.gguf"
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_bytes(b"GGUF")

    removed = sweep_orphaned_partials()

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    assert installed.exists()


def test_sweep_orphaned_partials_missing_tmp_dir_is_noop(tmp_hal0_home: str) -> None:
    """No .tmp directory present → returns 0 and never raises (fail-soft)."""
    assert not _tmp_dir().exists()
    assert sweep_orphaned_partials() == 0


def test_sweep_orphaned_partials_reaps_stale_resume_sidecars(tmp_hal0_home: str) -> None:
    """A stale .part.json resume sidecar is reaped too, not left to linger."""
    tmp = _tmp_dir()
    tmp.mkdir(parents=True, exist_ok=True)
    old = time.time() - 48 * 3600

    stale_part = tmp / "modelA.part"
    stale_part.write_bytes(b"partial")
    stale_sidecar = tmp / "modelA.part.json"
    stale_sidecar.write_text('{"bytes": 7}', encoding="utf-8")
    for p in (stale_part, stale_sidecar):
        os.utime(p, (old, old))

    # A fresh sidecar from an in-flight pull must survive.
    fresh_sidecar = tmp / "modelB.part.json"
    fresh_sidecar.write_text('{"bytes": 3}', encoding="utf-8")

    removed = sweep_orphaned_partials()

    assert removed == 2  # stale .part + its stale sidecar
    assert not stale_part.exists()
    assert not stale_sidecar.exists()
    assert fresh_sidecar.exists()


# ── MR-7: resume / partial-download support ──────────────────────────────────


def _part_paths(model_id: str, filename: str) -> tuple[Path, Path]:
    """Return the deterministic per-(model, file) ``.part`` + sidecar paths.

    Mirrors ``hal0.registry.pull._staging_paths`` — staging is keyed by BOTH
    the model id and the filename so each file of a multi-file pull (WS-11)
    resumes independently.
    """
    tmp = _tmp_dir()
    stem = f"{_sanitise_id(model_id)}--{_sanitise_id(filename)}"
    return tmp / f"{stem}.part", tmp / f"{stem}.part.json"


def _seed_partial(
    model_id: str,
    filename: str,
    url: str,
    have: int,
    total: int,
    prefix: bytes,
    *,
    etag: str | None = None,
) -> tuple[Path, Path]:
    """Pre-create a valid-looking partial + sidecar as a prior interrupted pull."""
    tmp = _tmp_dir()
    tmp.mkdir(parents=True, exist_ok=True)
    part, sidecar = _part_paths(model_id, filename)
    part.write_bytes(prefix)
    sidecar.write_text(
        json.dumps({"url": url, "etag": etag, "bytes": have, "total": total}),
        encoding="utf-8",
    )
    return part, sidecar


def _fail_midstream(body: bytes, first_n: int, exc: Exception) -> httpx.MockTransport:
    """Transport that streams ``body[:first_n]`` then raises ``exc`` mid-body."""

    async def handler(req: httpx.Request) -> httpx.Response:
        async def agen():  # type: ignore[no-untyped-def]
            yield body[:first_n]
            raise exc

        return httpx.Response(200, headers={"Content-Length": str(len(body))}, content=agen())

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_run_pull_resumes_from_partial_with_range(tmp_hal0_home: str) -> None:
    """Primary MR-7 guard: an interrupted pull resumes via a Range request on
    the NEXT run_pull and produces a byte-identical SHA-256."""
    total = _CHUNK_BYTES * 3
    body = _payload(total)
    digest = hashlib.sha256(body).hexdigest()
    registry = ModelRegistry()

    # ── Pass 1: stream the first chunk, then drop the connection mid-body. ──
    job1 = make_job("resume-me")
    client1 = httpx.AsyncClient(
        transport=_fail_midstream(body, _CHUNK_BYTES, httpx.ReadError("dropped"))
    )
    try:
        await run_pull(
            job1,
            hf_repo="Org/Resume-GGUF",
            hf_file="resume.gguf",
            registry=registry,
            client=client1,
        )
    finally:
        await client1.aclose()

    assert job1.state == "failed"
    part, sidecar = _part_paths("resume-me", "resume.gguf")
    assert part.exists(), "transient error must PRESERVE the .part for resume"
    assert sidecar.exists(), "transient error must write a resume sidecar"
    assert part.stat().st_size == _CHUNK_BYTES
    assert json.loads(sidecar.read_text(encoding="utf-8"))["bytes"] == _CHUNK_BYTES

    # ── Pass 2: fresh job, same model_id → resumes with a Range header. ──
    job2 = make_job("resume-me")
    seen: dict[str, str] = {}

    async def resume_handler(req: httpx.Request) -> httpx.Response:
        seen["range"] = req.headers.get("range", "")
        remainder = body[_CHUNK_BYTES:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(remainder)),
                "Content-Range": f"bytes {_CHUNK_BYTES}-{total - 1}/{total}",
            },
            content=remainder,
        )

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(resume_handler))
    try:
        await run_pull(
            job2,
            hf_repo="Org/Resume-GGUF",
            hf_file="resume.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()

    assert seen["range"] == f"bytes={_CHUNK_BYTES}-"
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    final = Path(job2.path)  # type: ignore[arg-type]
    assert final.read_bytes() == body
    assert job2.sha256 == digest, "resume must produce a byte-identical hash"
    assert job2.bytes_downloaded == total
    # Staging cleaned up on success.
    assert not part.exists()
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_resume_rehash_runs_off_event_loop(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3031: re-hashing the on-disk prefix on resume must not block the loop."""
    import hal0.registry.pull as pull_mod

    total = _CHUNK_BYTES * 3
    body = _payload(total)
    registry = ModelRegistry()

    job1 = make_job("rehash-off-loop")
    client1 = httpx.AsyncClient(
        transport=_fail_midstream(body, _CHUNK_BYTES, httpx.ReadError("dropped"))
    )
    try:
        await run_pull(
            job1,
            hf_repo="Org/Rehash-GGUF",
            hf_file="rehash.gguf",
            registry=registry,
            client=client1,
        )
    finally:
        await client1.aclose()
    assert job1.state == "failed"

    loop_thread = threading.get_ident()
    calls: list[int] = []
    real = pull_mod._rehash_prefix

    def spy(part: Path, hasher: Any, stop: Any = None) -> int:
        calls.append(threading.get_ident())
        return real(part, hasher, stop)

    monkeypatch.setattr(pull_mod, "_rehash_prefix", spy)

    async def resume_handler(req: httpx.Request) -> httpx.Response:
        remainder = body[_CHUNK_BYTES:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(remainder)),
                "Content-Range": f"bytes {_CHUNK_BYTES}-{total - 1}/{total}",
            },
            content=remainder,
        )

    job2 = make_job("rehash-off-loop")
    client2 = httpx.AsyncClient(transport=httpx.MockTransport(resume_handler))
    try:
        await run_pull(
            job2,
            hf_repo="Org/Rehash-GGUF",
            hf_file="rehash.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()

    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    assert calls, "resume path must re-hash the on-disk prefix"
    assert all(t != loop_thread for t in calls), "prefix re-hash ran on the event loop"
    assert job2.sha256 == hashlib.sha256(body).hexdigest()


@pytest.mark.asyncio
async def test_download_one_staging_key_moves_the_partial_off_the_model_id(
    tmp_hal0_home: str,
) -> None:
    """``staging_key`` names the staging files; left out it is ``job.model_id`` (the key the
    resume test above relies on). A second user of the same model id and filename, with its
    own key, never shares a partial with the registry pull."""
    body = _payload(_CHUNK_BYTES * 3)
    job = make_job("shared-id")
    rec = PullFile(hf_filename="shared.gguf", kind="gguf", bytes_total=len(body))
    client = httpx.AsyncClient(
        transport=_fail_midstream(body, _CHUNK_BYTES, httpx.ReadError("dropped"))
    )
    try:
        with pytest.raises(httpx.ReadError):
            await _download_one(
                job,
                rec,
                client=client,
                hf_repo="Org/Shared-GGUF",
                base_headers={},
                final=Path(tmp_hal0_home) / "out" / "shared.gguf",
                base_done=0,
                base_total=len(body),
                staging_key="other-namespace-shared-id",
            )
    finally:
        await client.aclose()

    keyed_part, keyed_sidecar = _part_paths("other-namespace-shared-id", "shared.gguf")
    assert keyed_part.stat().st_size == _CHUNK_BYTES
    assert keyed_sidecar.exists()
    default_part, default_sidecar = _part_paths("shared-id", "shared.gguf")
    assert not default_part.exists()
    assert not default_sidecar.exists()


@pytest.mark.asyncio
async def test_run_pull_task_cancel_preserves_partial_for_resume(tmp_hal0_home: str) -> None:
    """Issue #1225: cancelling the asyncio TASK running a pull (what hal0-api's
    lifespan shutdown does to every in-flight pull so a `systemctl restart`
    doesn't have to wait out a multi-GB download) must land the partial file
    at a consistent checkpoint and write a resume sidecar — same contract as
    a transient transport error — so the NEXT run_pull for the same model_id
    resumes via Range instead of restarting from zero. This is deliberately
    different from the cooperative ``job.cancel_requested`` user-cancel path
    (test_run_pull_cancellation_removes_partial), which discards on purpose.
    """
    total = _CHUNK_BYTES * 3
    body = _payload(total)
    digest = hashlib.sha256(body).hexdigest()
    registry = ModelRegistry()

    reached_second_chunk = asyncio.Event()
    hang_forever = asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        async def agen():  # type: ignore[no-untyped-def]
            yield body[:_CHUNK_BYTES]
            reached_second_chunk.set()
            await hang_forever.wait()  # never set — task.cancel() interrupts this
            yield body[_CHUNK_BYTES:]

        return httpx.Response(200, headers={"Content-Length": str(len(body))}, content=agen())

    job = make_job("cancel-resume")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(
        run_pull(
            job,
            hf_repo="Org/CancelResume-GGUF",
            hf_file="cr.gguf",
            registry=registry,
            client=client,
        )
    )
    try:
        await asyncio.wait_for(reached_second_chunk.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await client.aclose()

    assert job.state == "cancelled"
    part, sidecar = _part_paths("cancel-resume", "cr.gguf")
    assert part.exists(), "a task-cancelled pull must PRESERVE the .part for resume"
    assert sidecar.exists(), "a task-cancelled pull must write a resume sidecar"
    assert part.stat().st_size == _CHUNK_BYTES
    assert json.loads(sidecar.read_text(encoding="utf-8"))["bytes"] == _CHUNK_BYTES

    # ── Resume: fresh job, same model_id → continues via a Range request. ──
    job2 = make_job("cancel-resume")
    seen: dict[str, str] = {}

    async def resume_handler(req: httpx.Request) -> httpx.Response:
        seen["range"] = req.headers.get("range", "")
        remainder = body[_CHUNK_BYTES:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(remainder)),
                "Content-Range": f"bytes {_CHUNK_BYTES}-{total - 1}/{total}",
            },
            content=remainder,
        )

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(resume_handler))
    try:
        await run_pull(
            job2,
            hf_repo="Org/CancelResume-GGUF",
            hf_file="cr.gguf",
            registry=registry,
            client=client2,
        )
    finally:
        await client2.aclose()

    assert seen["range"] == f"bytes={_CHUNK_BYTES}-"
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    assert job2.sha256 == digest, "resume must produce a byte-identical hash"
    assert not part.exists()
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_run_pull_restarts_when_server_ignores_range(tmp_hal0_home: str) -> None:
    """A CDN that ignores Range (returns 200 + full body) must reset the hasher
    and re-download cleanly — no double-counted prefix, correct SHA-256."""
    total = _CHUNK_BYTES * 2
    body = _payload(total)
    digest = hashlib.sha256(body).hexdigest()
    url = hf_download_url("Org/Ignore-GGUF", "ignore.gguf")
    _seed_partial("ignore-me", "ignore.gguf", url, _CHUNK_BYTES, total, body[:_CHUNK_BYTES])

    job = make_job("ignore-me")
    registry = ModelRegistry()

    async def ignore_range_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": str(total)}, content=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(ignore_range_handler))
    try:
        await run_pull(
            job,
            hf_repo="Org/Ignore-GGUF",
            hf_file="ignore.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.sha256 == digest
    assert job.bytes_downloaded == total
    assert Path(job.path).read_bytes() == body  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_run_pull_restarts_when_object_changed(tmp_hal0_home: str) -> None:
    """A changed object (If-Range miss → 200 full body) discards the stale
    prefix and re-pulls with the correct SHA-256."""
    total = _CHUNK_BYTES * 2
    body = _payload(total)
    digest = hashlib.sha256(body).hexdigest()
    url = hf_download_url("Org/Changed-GGUF", "changed.gguf")
    _seed_partial(
        "changed-me",
        "changed.gguf",
        url,
        _CHUNK_BYTES,
        total,
        body[:_CHUNK_BYTES],
        etag='"old-etag"',
    )

    job = make_job("changed-me")
    registry = ModelRegistry()
    seen: dict[str, str] = {}

    async def changed_handler(req: httpx.Request) -> httpx.Response:
        seen["if_range"] = req.headers.get("if-range", "")
        return httpx.Response(
            200,
            headers={"Content-Length": str(total), "ETag": '"new-etag"'},
            content=body,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(changed_handler))
    try:
        await run_pull(
            job,
            hf_repo="Org/Changed-GGUF",
            hf_file="changed.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert seen["if_range"] == '"old-etag"', "resume must send If-Range with the etag"
    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.sha256 == digest
    assert Path(job.path).read_bytes() == body  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_run_pull_transient_error_preserves_partial(tmp_hal0_home: str) -> None:
    """A mid-stream transport error must PRESERVE the .part + sidecar so the
    next run_pull can resume (regression guard for the failure-cleanup change)."""
    total = _CHUNK_BYTES * 3
    body = _payload(total)
    job = make_job("keepme")
    registry = ModelRegistry()
    client = httpx.AsyncClient(
        transport=_fail_midstream(body, _CHUNK_BYTES, httpx.TransportError("boom"))
    )
    try:
        await run_pull(
            job,
            hf_repo="Org/Keep-GGUF",
            hf_file="keep.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    part, sidecar = _part_paths("keepme", "keep.gguf")
    assert part.exists(), "transient error must preserve the .part"
    assert sidecar.exists()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["bytes"] == _CHUNK_BYTES


@pytest.mark.asyncio
async def test_run_pull_permanent_error_removes_partial(tmp_hal0_home: str) -> None:
    """A permanent 4xx (404) must DISCARD any leftover .part + sidecar — a
    permanent failure is not resumable."""
    url = hf_download_url("Org/Perm-GGUF", "perm.gguf")
    total = _CHUNK_BYTES * 2
    body = _payload(total)
    part, sidecar = _seed_partial(
        "permfail", "perm.gguf", url, _CHUNK_BYTES, total, body[:_CHUNK_BYTES]
    )
    assert part.exists()

    job = make_job("permfail")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_status_handler(404))
    try:
        await run_pull(
            job,
            hf_repo="Org/Perm-GGUF",
            hf_file="perm.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    assert not part.exists(), "permanent 4xx must discard the partial"
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_run_pull_ignores_legacy_id_keyed_partial(tmp_hal0_home: str) -> None:
    """Back-compat: a pre-multi-file ``<id>.part``/``<id>.part.json`` pair (the
    old staging key) must never crash or mis-stitch a new pull — it is simply
    ignored (and left for sweep_orphaned_partials to reap)."""
    tmp = _tmp_dir()
    tmp.mkdir(parents=True, exist_ok=True)
    legacy_part = tmp / "legacy-id.part"
    legacy_part.write_bytes(b"old-prefix")
    legacy_sidecar = tmp / "legacy-id.part.json"
    legacy_sidecar.write_text(
        json.dumps({"url": "https://old", "etag": None, "bytes": 10, "total": 20}),
        encoding="utf-8",
    )

    body = _payload(2048)
    job = make_job("legacy-id")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Org/Legacy-GGUF",
            hf_file="legacy.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.sha256 == hashlib.sha256(body).hexdigest()
    # Old-keyed staging files were not consumed by the new pull.
    assert legacy_part.exists()
    assert legacy_sidecar.exists()


# ── WS-11: multi-file pulls (main GGUF + mmproj sidecar) ─────────────────────


_MAIN_NAME = "vision-model.gguf"
_MMPROJ_NAME = "mmproj-F16.gguf"


def _two_file_transport(
    main: bytes,
    mmproj: bytes,
    *,
    extra_headers: dict[str, dict[str, str]] | None = None,
    on_request: Any = None,
) -> httpx.MockTransport:
    """Route by URL path: serve ``main`` / ``mmproj`` for their filenames.

    ``extra_headers`` maps filename → headers merged into that file's
    response. ``on_request(req)`` (if set) runs before each response —
    used to flip cancel flags mid-job.
    """

    def handler(req: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(req)
        path = req.url.path
        if path.endswith(_MAIN_NAME):
            body, name = main, _MAIN_NAME
        elif path.endswith(_MMPROJ_NAME):
            body, name = mmproj, _MMPROJ_NAME
        else:
            return httpx.Response(404, content=b"")
        headers = {"Content-Length": str(len(body))}
        headers.update((extra_headers or {}).get(name, {}))
        return httpx.Response(200, content=body, headers=headers)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_run_pull_multi_file_fetches_mmproj_and_sets_registry(
    tmp_hal0_home: str,
) -> None:
    """WS-11 primary guard: a two-file pull lands the main GGUF and the mmproj
    sidecar in the same directory, sets ``model.mmproj`` on the registry row
    directly (no scan), and reports AGGREGATE bytes on the job."""
    main = _payload(4096)
    mmproj = b"m" * 1024
    job = make_job("vision-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_two_file_transport(main, mmproj))
    try:
        await run_pull(
            job,
            hf_repo="Org/Vision-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    final = Path(job.path)  # type: ignore[arg-type]
    assert final.read_bytes() == main
    mmproj_path = final.parent / _MMPROJ_NAME
    assert mmproj_path.read_bytes() == mmproj, "mmproj must land beside the main model"

    # Aggregate progress across both files (the stable wire shape).
    assert job.bytes_downloaded == len(main) + len(mmproj)
    assert job.bytes_total == len(main) + len(mmproj)
    # Per-file manifest is exposed additively.
    snap = job.as_dict()
    assert snap["bytes_downloaded"] == len(main) + len(mmproj)
    assert [f["kind"] for f in snap["files"]] == ["model", "mmproj"]
    assert snap["files"][0]["sha256"] == hashlib.sha256(main).hexdigest()
    assert snap["files"][1]["sha256"] == hashlib.sha256(mmproj).hexdigest()
    # job.sha256 stays the MAIN file's hash (wire compat).
    assert job.sha256 == hashlib.sha256(main).hexdigest()

    # Registry row: mmproj associated directly — no directory scan needed.
    entry = registry.get("vision-model")
    assert entry.path == str(final)
    assert entry.mmproj == str(mmproj_path)
    assert entry.metadata.get("sha256") == hashlib.sha256(main).hexdigest()


@pytest.mark.asyncio
async def test_run_pull_single_file_wire_shape_unchanged(tmp_hal0_home: str) -> None:
    """Back-compat guard: a single-file job's as_dict() carries the exact
    top-level keys the UI reads, with the same values as before multi-file."""
    body = _payload(2048)
    job = make_job("plain-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="Org/Plain-GGUF",
            hf_file="plain.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    snap = job.as_dict()
    for key in (
        "id",
        "model_id",
        "state",
        "bytes_downloaded",
        "bytes_total",
        "started_at",
        "finished_at",
        "error",
        "error_code",
        "sha256",
        "path",
    ):
        assert key in snap
    assert snap["state"] == "completed"
    assert snap["bytes_downloaded"] == len(body)
    assert snap["bytes_total"] == len(body)
    assert snap["sha256"] == hashlib.sha256(body).hexdigest()
    # Single-file registry row keeps mmproj unset.
    assert registry.get("plain-model").mmproj is None


@pytest.mark.asyncio
async def test_run_pull_multi_file_progress_monotonic_across_boundary(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WS-11: aggregate bytes_downloaded never decreases across the main→mmproj
    file boundary (the UI's progress bar must not jump backwards)."""
    monkeypatch.setattr("hal0.registry.pull._SSE_MIN_INTERVAL_S", 0.0)
    main = _payload(_CHUNK_BYTES * 3)
    mmproj = b"m" * (_CHUNK_BYTES * 2)
    job = make_job("mono-model")
    registry = ModelRegistry()

    samples: list[int] = []
    orig_signal = job._signal

    def sampling_signal() -> None:
        samples.append(job.bytes_downloaded)
        orig_signal()

    job._signal = sampling_signal  # type: ignore[method-assign]

    client = httpx.AsyncClient(transport=_two_file_transport(main, mmproj))
    try:
        await run_pull(
            job,
            hf_repo="Org/Mono-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert samples == sorted(samples), "aggregate progress must be monotonic"
    # We actually crossed the boundary: some samples exceed the main file size.
    assert samples[-1] == len(main) + len(mmproj)
    assert any(0 < s < len(main) for s in samples)
    assert any(len(main) < s < len(main) + len(mmproj) for s in samples)


@pytest.mark.asyncio
async def test_run_pull_cancel_mid_second_file_then_repull_completes(
    tmp_hal0_home: str,
) -> None:
    """WS-11: cancelling while the mmproj streams leaves a clean state (main
    installed, mmproj staging discarded) and a follow-up pull completes with
    the full two-file result + registry association."""
    main = _payload(2048)
    mmproj = b"m" * 4096
    registry = ModelRegistry()

    # ── Pass 1: flip cancel_requested the moment the mmproj is requested. ──
    job1 = make_job("cancel2-model")

    def cancel_on_mmproj(req: httpx.Request) -> None:
        if req.url.path.endswith(_MMPROJ_NAME):
            job1.cancel_requested = True

    client1 = httpx.AsyncClient(
        transport=_two_file_transport(main, mmproj, on_request=cancel_on_mmproj)
    )
    try:
        await run_pull(
            job1,
            hf_repo="Org/Cancel2-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client1,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client1.aclose()

    assert job1.state == "cancelled"
    # Main file already installed (its download finished before the cancel)…
    main_final = _pull_root() / "cancel2-model" / _MAIN_NAME
    assert main_final.read_bytes() == main
    # …but the mmproj staging was discarded.
    mm_part, mm_sidecar = _part_paths("cancel2-model", _MMPROJ_NAME)
    assert not mm_part.exists()
    assert not mm_sidecar.exists()
    assert not (main_final.parent / _MMPROJ_NAME).exists()

    # ── Pass 2: plain re-pull finishes the pair and wires the registry. ──
    job2 = make_job("cancel2-model")
    client2 = httpx.AsyncClient(transport=_two_file_transport(main, mmproj))
    try:
        await run_pull(
            job2,
            hf_repo="Org/Cancel2-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client2,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client2.aclose()

    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    assert (main_final.parent / _MMPROJ_NAME).read_bytes() == mmproj
    entry = registry.get("cancel2-model")
    assert entry.mmproj == str(main_final.parent / _MMPROJ_NAME)


@pytest.mark.asyncio
async def test_run_pull_transient_error_mid_mmproj_resumes_second_file(
    tmp_hal0_home: str,
) -> None:
    """WS-11 + MR-7: a transport drop while streaming the mmproj preserves the
    mmproj's own .part + sidecar, and the next run_pull resumes THAT file via
    a Range request (per-file staging keys)."""
    main = _payload(_CHUNK_BYTES)
    mmproj = _payload(_CHUNK_BYTES * 3)
    registry = ModelRegistry()

    # ── Pass 1: main OK; mmproj drops after the first chunk. ──
    async def flaky_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(_MAIN_NAME):
            return httpx.Response(200, content=main, headers={"Content-Length": str(len(main))})

        async def agen():  # type: ignore[no-untyped-def]
            yield mmproj[:_CHUNK_BYTES]
            raise httpx.ReadError("dropped")

        return httpx.Response(200, headers={"Content-Length": str(len(mmproj))}, content=agen())

    job1 = make_job("flaky-vision")
    client1 = httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler))
    try:
        await run_pull(
            job1,
            hf_repo="Org/Flaky-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client1,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client1.aclose()

    assert job1.state == "failed"
    mm_part, mm_sidecar = _part_paths("flaky-vision", _MMPROJ_NAME)
    assert mm_part.exists(), "transient mmproj error must preserve its .part"
    assert json.loads(mm_sidecar.read_text(encoding="utf-8"))["bytes"] == _CHUNK_BYTES
    # The MAIN file's staging is gone (it installed successfully).
    assert not _part_paths("flaky-vision", _MAIN_NAME)[0].exists()

    # ── Pass 2: mmproj resumes with a Range header; main re-streams fresh. ──
    seen: dict[str, str] = {}

    async def resume_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(_MAIN_NAME):
            return httpx.Response(200, content=main, headers={"Content-Length": str(len(main))})
        seen["range"] = req.headers.get("range", "")
        remainder = mmproj[_CHUNK_BYTES:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(remainder)),
                "Content-Range": f"bytes {_CHUNK_BYTES}-{len(mmproj) - 1}/{len(mmproj)}",
            },
            content=remainder,
        )

    job2 = make_job("flaky-vision")
    client2 = httpx.AsyncClient(transport=httpx.MockTransport(resume_handler))
    try:
        await run_pull(
            job2,
            hf_repo="Org/Flaky-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client2,
            mmproj_file=_MMPROJ_NAME,
        )
    finally:
        await client2.aclose()

    assert seen["range"] == f"bytes={_CHUNK_BYTES}-"
    assert job2.state == "completed", f"got {job2.state}: {job2.error}"
    mmproj_final = Path(job2.path).parent / _MMPROJ_NAME  # type: ignore[arg-type]
    assert mmproj_final.read_bytes() == mmproj
    assert job2.files[1].sha256 == hashlib.sha256(mmproj).hexdigest()
    assert registry.get("flaky-vision").mmproj == str(mmproj_final)


# ── WS-12: integrity verification against HF's advertised hash ───────────────


@pytest.mark.asyncio
async def test_run_pull_checksum_mismatch_fails_and_keeps_part(
    tmp_hal0_home: str,
) -> None:
    """WS-12 primary guard: when HF advertises an LFS sha256 (X-Linked-ETag)
    that doesn't match the streamed bytes, the job fails with
    ``pull.checksum_mismatch``, nothing is installed, and the .part is kept
    for diagnosis (its resume sidecar dropped)."""
    body = _payload(2048)
    wrong = "0" * 64

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Length": str(len(body)), "X-Linked-ETag": f'"{wrong}"'},
        )

    job = make_job("corrupt-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await run_pull(
            job,
            hf_repo="Org/Corrupt-GGUF",
            hf_file="corrupt.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    assert job.error_code == "pull.checksum_mismatch"
    assert wrong in (job.error or "")
    # Nothing installed; nothing registered.
    assert job.path is None
    final = _pull_root() / "corrupt-model" / "corrupt.gguf"
    assert not final.exists()
    assert not registry.has("corrupt-model")
    # The complete .part is preserved for diagnosis; the sidecar is dropped
    # so a retry starts clean instead of "resuming" corrupt bytes.
    part, sidecar = _part_paths("corrupt-model", "corrupt.gguf")
    assert part.exists(), "checksum mismatch must preserve the .part"
    assert part.read_bytes() == body
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_run_pull_checksum_match_completes(tmp_hal0_home: str) -> None:
    """False-positive guard: a CORRECT advertised hash verifies and completes."""
    body = _payload(2048)
    digest = hashlib.sha256(body).hexdigest()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Length": str(len(body)), "X-Linked-ETag": f'"{digest}"'},
        )

    job = make_job("verified-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await run_pull(
            job,
            hf_repo="Org/Verified-GGUF",
            hf_file="verified.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.sha256 == digest
    assert job.files[0].expected_sha256 == digest


@pytest.mark.asyncio
async def test_run_pull_no_advertised_hash_stays_record_only(
    tmp_hal0_home: str,
) -> None:
    """WS-12: non-LFS files (no sha256-shaped X-Linked-ETag — e.g. a git-blob
    sha1 etag) keep the historic record-only behaviour: complete + record the
    computed sha256, no comparison."""
    body = _payload(2048)
    sha1_etag = "a" * 40  # git blob etag shape, NOT a sha256

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=body,
            headers={
                "Content-Length": str(len(body)),
                "ETag": f'"{sha1_etag}"',
                "X-Linked-ETag": f'"{sha1_etag}"',
            },
        )

    job = make_job("nolfs-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await run_pull(
            job,
            hf_repo="Org/NoLFS-GGUF",
            hf_file="nolfs.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert job.files[0].expected_sha256 is None, "sha1 etag must not be treated as sha256"
    assert job.sha256 == hashlib.sha256(body).hexdigest()
    assert registry.get("nolfs-model").metadata.get("sha256") == job.sha256


@pytest.mark.asyncio
async def test_run_pull_expected_hash_captured_from_redirect_hop(
    tmp_hal0_home: str,
) -> None:
    """WS-12: on the real HF flow the sha256 rides X-Linked-ETag on the 302
    from huggingface.co, not on the CDN's final 200 — the capture must look
    at ``resp.history``."""
    body = _payload(2048)
    wrong = "f" * 64

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "huggingface.co":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://cdn.example/blob",
                    "X-Linked-ETag": f'"{wrong}"',
                },
            )
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    job = make_job("redirected-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        await run_pull(
            job,
            hf_repo="Org/Redirected-GGUF",
            hf_file="redirected.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "failed"
    assert job.error_code == "pull.checksum_mismatch"
    assert job.files[0].expected_sha256 == wrong


# ── _register_pulled: backends + pooling_type propagation (#2192) ───────────
#
# hal0.model_meta.modality.derive_modalities_from_model_info() needs
# model_info["backends"] (a runtime-family string: moonshine/kokoro/flm/…)
# or model_info["metadata"]["pooling_type"] to recognise a non-chat model.
# _register_pulled already calls detect() for context_length/quant/arch —
# before this fix, detect()'s own suggested_backends/pooling_type were
# computed and then dropped on the floor, so a real Kokoro/Moonshine/
# embedding pull registered with backends=[] and no pooling_type. Every
# tts/transcription/embedding slot bound to such a model then had an empty
# LoadedSlot.modalities, and OmniRouter's resolve_for_request() could never
# route those tools to it — despite the routing logic itself being correct.


def test_register_pulled_new_row_gets_detected_backends(tmp_hal0_home: str) -> None:
    """A brand-new row for a moonshine-named pull gets backends=["moonshine"]
    from detect()'s filename classification — not the pre-fix backends=[]."""
    registry = ModelRegistry()
    root = Path(tmp_hal0_home) / "models"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "moonshine-small-streaming-en.bin"
    path.write_bytes(b"not-a-gguf-asr-blob")

    _register_pulled(
        registry,
        model_id="moonshine-small-streaming-en",
        path=str(path),
        size_bytes=path.stat().st_size,
        sha256="deadbeef",
        hf_repo="org/moonshine",
        hf_filename=path.name,
    )
    entry = registry.get("moonshine-small-streaming-en")
    assert entry.backends == ["moonshine"]


def test_register_pulled_new_row_gets_pooling_type_metadata(tmp_hal0_home: str) -> None:
    """A GGUF embedding pull's header-derived pooling_type reaches
    ``metadata.pooling_type`` — the fact derive_modalities_from_model_info
    reads for the embed/rerank branch of the closed modality taxonomy."""
    registry = ModelRegistry()
    root = Path(tmp_hal0_home) / "models"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "some-embedder.gguf"
    path.write_bytes(_payload(2048))

    import sys

    from hal0.registry.detect import DetectionResult

    detect_mod = sys.modules["hal0.registry.detect"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            detect_mod,
            "detect",
            lambda p: DetectionResult(
                suggested_backends=[],
                suggested_capabilities=["embed"],
                kind="llama",
                raw_hints={"pooling_type": 2},
            ),
        )
        _register_pulled(
            registry,
            model_id="some-embedder",
            path=str(path),
            size_bytes=path.stat().st_size,
            sha256="deadbeef",
            hf_repo="org/some-embedder",
            hf_filename=path.name,
        )
    entry = registry.get("some-embedder")
    assert entry.metadata.get("pooling_type") == 2


def test_register_pulled_backfills_backends_on_repull_only_when_unset(
    tmp_hal0_home: str,
) -> None:
    """A re-pull backfills an EMPTY backends list from this pull's detection
    (healing a pre-fix row) but never clobbers an operator-set/prior value —
    same "fill only if unset" rule the tokenizer_repo backfill uses."""
    from hal0.registry.model import Model

    registry = ModelRegistry()
    root = Path(tmp_hal0_home) / "models"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "kokoro-v1.bin"
    path.write_bytes(b"not-a-gguf-tts-blob")

    def _register(model_id: str) -> None:
        _register_pulled(
            registry,
            model_id=model_id,
            path=str(path),
            size_bytes=path.stat().st_size,
            sha256="deadbeef",
            hf_repo="org/kokoro",
            hf_filename=path.name,
        )

    # Pre-fix row: registered with no backends at all.
    registry.add(
        Model(id="kokoro-empty", name="kokoro-empty", path=str(path), backends=[]),
    )
    _register("kokoro-empty")
    assert registry.get("kokoro-empty").backends == ["kokoro"]

    # Operator/previously-tagged row: a re-pull must not override it.
    registry.add(
        Model(id="kokoro-custom", name="kokoro-custom", path=str(path), backends=["custom"]),
    )
    _register("kokoro-custom")
    assert registry.get("kokoro-custom").backends == ["custom"]


# ── _register_flm_pulled: capability classification (#1647) ──────────────────


def test_register_flm_pulled_uses_probe_capabilities_not_hardcoded_chat(
    tmp_hal0_home: str,
) -> None:
    """A fresh FLM registration must record the caller-supplied (probe-
    classified) capabilities — an embed/STT tag must not be mistyped as
    chat-only just because the registry row is new."""
    registry = ModelRegistry()
    _register_flm_pulled(
        registry,
        tag="embed-gemma:300m",
        path="/models/embed-gemma",
        size_bytes=123,
        capabilities=["embed"],
    )
    model = registry.get("embed-gemma:300m")
    assert model.capabilities == ["embed"]
    assert model.metadata.get("runtime") == "flm"


def test_register_flm_pulled_falls_back_to_chat_when_probe_has_no_classification(
    tmp_hal0_home: str,
) -> None:
    """When the probe couldn't classify the tag (transiently empty right
    after a pull), keep the old chat-default rather than writing an empty
    capabilities list."""
    registry = ModelRegistry()
    _register_flm_pulled(
        registry,
        tag="mystery:tag",
        path="/models/mystery",
        size_bytes=123,
        capabilities=None,
    )
    assert registry.get("mystery:tag").capabilities == ["chat"]


def test_register_flm_pulled_re_pull_corrects_stale_capabilities(
    tmp_hal0_home: str,
) -> None:
    """A re-pull (e.g. after upgrading the FLM toolbox) must self-heal a row
    that was mistyped by a prior buggy pull, not just leave it alone."""
    registry = ModelRegistry()
    _register_flm_pulled(
        registry,
        tag="embed-gemma:300m",
        path="/models/embed-gemma",
        size_bytes=100,
        capabilities=["chat"],  # simulates the pre-#1647 hardcoded write
    )
    _register_flm_pulled(
        registry,
        tag="embed-gemma:300m",
        path="/models/embed-gemma",
        size_bytes=200,
        capabilities=["embed"],
    )
    assert registry.get("embed-gemma:300m").capabilities == ["embed"]


# ── Task 3: provider seeded alongside backends on fresh registration ────────


def test_register_flm_pulled_stamps_provider_on_new_row(tmp_hal0_home: str) -> None:
    """A brand-new FLM-pulled row gets ``provider="flm"`` stamped alongside
    the ``backends=["flm"]`` tag — not left for lazy derivation.

    #2192: this used to write the hardware-lane label ``"npu"`` here, which
    ``derive_modalities_from_model_info``'s runtime-family set doesn't
    recognise (only "flm" does) — an FLM-routed stt/embed shadow slot's
    model info never resolved a modality, so OmniRouter's tool eligibility
    could never route to it. ``derive_model_provider`` already mapped both
    strings to "flm" (that half was never broken); only the modality side
    needed the literal fixed.
    """
    registry = ModelRegistry()
    _register_flm_pulled(
        registry,
        tag="qwen3-embed:4b",
        path="/models/qwen3-embed",
        size_bytes=100,
        capabilities=["embed"],
    )
    entry = registry.get("qwen3-embed:4b")
    assert entry.provider == "flm"
    assert entry.backends == ["flm"]


@pytest.mark.asyncio
async def test_run_pull_stamps_llama_server_provider_on_fresh_registration(
    tmp_hal0_home: str,
) -> None:
    """A plain GGUF chat pull (no comfyui/npu routing) gets the
    ``derive_model_provider`` default, ``"llama-server"``, stamped on the
    fresh row rather than left ``None``."""
    body = _payload(4096)
    job = make_job("some-plain-chat-gguf")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="org/plain-chat-GGUF",
            hf_file="plain-chat-Q4_K_M.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    entry = registry.get("some-plain-chat-gguf")
    assert entry.provider == "llama-server"


@pytest.mark.asyncio
async def test_run_pull_cancelled_after_download_does_not_register(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete cancels the job after the last chunk landed: the pull must not
    re-register the model it is deleting (ADR-0026)."""
    import hal0.registry.pull as pull_mod

    body = _payload(2048)
    job = make_job("being-deleted")
    registry = ModelRegistry()
    real_download = pull_mod._download_one

    async def download_then_cancel(*a: object, **kw: object) -> str:
        digest = await real_download(*a, **kw)
        job.cancel_requested = True
        return digest

    monkeypatch.setattr(pull_mod, "_download_one", download_then_cancel)
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="org/being-deleted-GGUF",
            hf_file="being-deleted.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "cancelled"
    assert not registry.has("being-deleted")


@pytest.mark.asyncio
async def test_run_pull_started_before_a_delete_does_not_register(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model was deleted after this job was created: never re-register it."""
    import hal0.registry.pull as pull_mod

    body = _payload(2048)
    job = make_job("raced-delete")
    registry = ModelRegistry()
    real_download = pull_mod._download_one

    async def download_then_delete(*a: object, **kw: object) -> str:
        digest = await real_download(*a, **kw)
        pull_mod.mark_deleted("raced-delete")
        return digest

    monkeypatch.setattr(pull_mod, "_download_one", download_then_delete)
    monkeypatch.setattr(pull_mod, "_DELETED_AT", {})
    client = httpx.AsyncClient(transport=_ok_handler(body))
    try:
        await run_pull(
            job,
            hf_repo="org/raced-GGUF",
            hf_file="raced.gguf",
            registry=registry,
            client=client,
        )
    finally:
        await client.aclose()

    assert job.state == "cancelled"
    assert not registry.has("raced-delete")


@pytest.mark.asyncio
async def test_run_pull_created_after_a_delete_registers(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    import hal0.registry.pull as pull_mod

    monkeypatch.setattr(pull_mod, "_DELETED_AT", {"re-pulled": _time.time() - 60})
    job = make_job("re-pulled")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_ok_handler(_payload(2048)))
    try:
        await run_pull(
            job, hf_repo="org/re-GGUF", hf_file="re.gguf", registry=registry, client=client
        )
    finally:
        await client.aclose()

    assert job.state == "completed"
    assert registry.has("re-pulled")


# ── ADR-0031 §4: a paired drafter is pulled with the model ──────────────────

_DRAFT_NAME = "model-dflash-lilicorr-Q8_0.gguf"


def _drafter_bytes(tmp_path: Path) -> bytes:
    """A real header-only dflash/lilicorr drafter GGUF, as bytes."""
    from tests.registry.gguf_fixtures import write_gguf

    path = write_gguf(
        tmp_path / "src-drafter.gguf",
        "dflash",
        uints={
            "dflash.embedding_length": 4096,
            "dflash.block_size": 8,
            "lilicorr.candidate_topk": 4,
        },
        int_arrays={"dflash.target_layers": [2, 19, 36]},
    )
    return path.read_bytes() + b"d" * 512


def _three_file_transport(
    main: bytes, mmproj: bytes, draft: bytes, seen: list[httpx.Request] | None = None
) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        path = req.url.path
        for name, body in (
            (_MAIN_NAME, main),
            (_MMPROJ_NAME, mmproj),
            (_DRAFT_NAME, draft),
        ):
            if path.endswith(name):
                return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})
        return httpx.Response(404, content=b"")

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_run_pull_fetches_draft_after_mmproj_and_sets_facts(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    main, mmproj, draft = _payload(4096), b"m" * 1024, _drafter_bytes(tmp_path)
    job = make_job("vision-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_three_file_transport(main, mmproj, draft))
    try:
        await run_pull(
            job,
            hf_repo="Org/Vision-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            mmproj_file=_MMPROJ_NAME,
            draft_file=_DRAFT_NAME,
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    assert [f["kind"] for f in job.as_dict()["files"]] == ["model", "mmproj", "draft"]
    final = Path(job.path)  # type: ignore[arg-type]
    draft_path = final.parent / _DRAFT_NAME
    assert draft_path.read_bytes() == draft

    entry = registry.get("vision-model")
    assert entry.draft == str(draft_path)
    assert entry.draft_kind == "dflash"
    meta = entry.metadata["draft"]
    assert meta["variant"] == "lilicorr"
    assert meta["size_bytes"] == len(draft)
    assert meta["sha256"] == hashlib.sha256(draft).hexdigest()
    assert entry.size_bytes == len(main) + len(mmproj) + len(draft)

    from hal0.db import repository
    from hal0.db.connection import connect

    with connect(registry.db_path) as conn:
        roles = {r["rel"]: r["role"] for r in repository.list_model_files(conn, "vision-model")}
    assert roles[_DRAFT_NAME] == "draft"
    with connect(registry.db_path) as conn:
        blob = repository.get_blob(conn, hashlib.sha256(draft).hexdigest())
    assert blob is not None
    assert blob["refcount"] == 1


@pytest.mark.asyncio
async def test_run_pull_draft_from_other_repo(tmp_hal0_home: str, tmp_path: Path) -> None:
    main, draft = _payload(2048), _drafter_bytes(tmp_path)
    seen: list[httpx.Request] = []
    job = make_job("vision-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_three_file_transport(main, b"", draft, seen))
    try:
        await run_pull(
            job,
            hf_repo="Org/Vision-GGUF",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            draft_file=_DRAFT_NAME,
            draft_repo="Other/Drafters-GGUF",
        )
    finally:
        await client.aclose()

    assert job.state == "completed", f"got {job.state}: {job.error}"
    by_name = {Path(r.url.path).name: r.url.path for r in seen}
    assert by_name[_DRAFT_NAME].startswith("/Other/Drafters-GGUF/")
    assert by_name[_MAIN_NAME].startswith("/Org/Vision-GGUF/")


@pytest.mark.asyncio
async def test_run_pull_without_draft_keeps_existing_pairing(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    main, draft = _payload(2048), _drafter_bytes(tmp_path)
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_three_file_transport(main, b"", draft))
    try:
        first = make_job("vision-model")
        await run_pull(
            first,
            hf_repo="Org/V",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            draft_file=_DRAFT_NAME,
        )
        second = make_job("vision-model")
        await run_pull(
            second, hf_repo="Org/V", hf_file=_MAIN_NAME, registry=registry, client=client
        )
    finally:
        await client.aclose()
    entry = registry.get("vision-model")
    assert second.state == "completed", second.error
    assert entry.draft is not None
    assert entry.draft_kind == "dflash"
    assert entry.metadata["draft"]["variant"] == "lilicorr"


@pytest.mark.asyncio
async def test_run_pull_fails_when_downloaded_draft_is_not_a_drafter(
    tmp_hal0_home: str,
) -> None:
    main = _payload(2048)
    job = make_job("vision-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(
        transport=_three_file_transport(main, b"", b"not a gguf at all" * 40)
    )
    try:
        await run_pull(
            job,
            hf_repo="Org/V",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            draft_file=_DRAFT_NAME,
        )
    finally:
        await client.aclose()
    assert job.state == "failed"
    assert job.error_code == "model.draft_not_a_drafter"
    _assert_no_pairing(registry, job)


def _assert_no_pairing(registry: ModelRegistry, job: PullJob) -> None:
    """A failed drafter leaves no draft fact, no draft file row, no file on disk."""
    from hal0.db import repository
    from hal0.db.connection import connect
    from hal0.registry.store import ModelNotFound

    with contextlib.suppress(ModelNotFound):
        assert registry.get("vision-model").draft is None
    with connect(registry.db_path) as conn:
        roles = [r["role"] for r in repository.list_model_files(conn, "vision-model")]
    assert "draft" not in roles
    assert job.files[0].dest is not None
    assert not (Path(job.files[0].dest).parent / _DRAFT_NAME).exists()


@pytest.mark.asyncio
async def test_run_pull_draft_404_leaves_no_pairing(tmp_hal0_home: str) -> None:
    main, mmproj = _payload(2048), b"m" * 256
    job = make_job("vision-model")
    registry = ModelRegistry()
    client = httpx.AsyncClient(transport=_two_file_transport(main, mmproj))
    try:
        await run_pull(
            job,
            hf_repo="Org/V",
            hf_file=_MAIN_NAME,
            registry=registry,
            client=client,
            mmproj_file=_MMPROJ_NAME,
            draft_file=_DRAFT_NAME,
        )
    finally:
        await client.aclose()
    assert job.state == "failed"
    _assert_no_pairing(registry, job)


def test_persist_pull_job_chowns_to_service_account_when_root(monkeypatch, tmp_path) -> None:
    """#3532: a root-written snapshot must be handed to hal0:hal0."""
    import grp
    import os
    import pwd
    from types import SimpleNamespace

    from hal0.registry import pull as pull_mod

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda _n: SimpleNamespace(pw_uid=4242))
    monkeypatch.setattr(grp, "getgrnam", lambda _n: SimpleNamespace(gr_gid=4343))
    calls: list[tuple] = []
    monkeypatch.setattr(os, "chown", lambda p, u, g: calls.append((str(p), u, g)))

    pull_mod.persist_pull_job(pull_mod.make_job("user.Chown"))

    assert calls and calls[0][1:] == (4242, 4343)
    assert pull_mod.pull_job_file("user.Chown").exists()


def test_persist_pull_job_skips_chown_when_not_root(monkeypatch, tmp_path) -> None:
    import os

    from hal0.registry import pull as pull_mod

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    calls: list[tuple] = []
    monkeypatch.setattr(os, "chown", lambda *a: calls.append(a))
    pull_mod.persist_pull_job(pull_mod.make_job("user.NoChown"))
    assert calls == []


def test_list_persisted_jobs_logs_unreadable_snapshot(monkeypatch, tmp_path, caplog) -> None:
    """#3532: an unreadable snapshot is logged, not silently dropped."""
    from pathlib import Path

    from hal0.registry import pull as pull_mod

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    pull_mod.persist_pull_job(pull_mod.make_job("user.Locked"))
    real = Path.read_text

    def fake(self, *a, **k):
        if self.name.endswith(".json"):
            raise PermissionError(13, "denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake)
    with caplog.at_level("WARNING"):
        assert pull_mod.list_persisted_jobs() == []
    assert "model.pull_job_unreadable" in caplog.text
