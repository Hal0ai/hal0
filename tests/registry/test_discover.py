"""Tests for hal0.registry.discover — filesystem scan + auto-register."""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.config.schema import ModelsConfig
from hal0.registry.discover import (
    backfill_coordless,
    find_candidates,
    prune_missing,
    register_candidate,
    scan_and_register,
)
from hal0.registry.model import Model
from hal0.registry.store import ModelRegistry
from tests.registry.gguf_fixtures import write_gguf


def test_model_mmproj_defaults_none() -> None:
    """A Model with no sidecar carries mmproj=None (the registry contract
    the llama-server provider reads via model_info.get('mmproj'))."""
    m = Model(id="x", path="/tmp/x.gguf")
    assert m.mmproj is None


@pytest.fixture
def model_root(tmp_path: Path) -> Path:
    """A temp tree with a mix of model files and noise."""
    root = tmp_path / "models"
    root.mkdir()
    # Chat model — must show up.
    (root / "Qwen3-4B-Q4_K_M.gguf").write_bytes(b"x" * 128)
    # Safetensors variant — must show up.
    (root / "v1-5-pruned-emaonly.safetensors").write_bytes(b"y" * 256)
    # Embed model (capability_guess should be 'embed').
    (root / "nomic-embed-text-v1.gguf").write_bytes(b"z" * 64)
    # mmproj projector — must be skipped.
    (root / "mmproj-F16.gguf").write_bytes(b"a" * 32)
    # .tmp partial — must be skipped.
    (root / "incomplete.gguf.tmp").write_bytes(b"b" * 16)
    # Dotfile — must be skipped.
    (root / ".hidden.gguf").write_bytes(b"c" * 8)
    # Unrelated suffix — must be skipped.
    (root / "readme.txt").write_text("hi")
    # Whisper ASR — capability_guess should be 'asr'.
    sub = root / "whisper"
    sub.mkdir()
    (sub / "ggml-whisper-large-v3.bin").write_bytes(b"d" * 8)  # wrong ext, skipped
    (sub / "whisper-large-v3.gguf").write_bytes(b"e" * 64)
    return root


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(registry_dir=tmp_path / "registry")


def test_find_candidates_skips_noise(model_root: Path) -> None:
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    names = {c.path.name for c in candidates}
    assert "Qwen3-4B-Q4_K_M.gguf" in names
    assert "v1-5-pruned-emaonly.safetensors" in names
    assert "nomic-embed-text-v1.gguf" in names
    assert "whisper-large-v3.gguf" in names
    assert "mmproj-F16.gguf" not in names
    assert "incomplete.gguf.tmp" not in names
    assert ".hidden.gguf" not in names
    assert "readme.txt" not in names
    assert "ggml-whisper-large-v3.bin" not in names


def test_find_candidates_skips_comfyui_custom_nodes(tmp_path: Path) -> None:
    """Weights bundled inside a ComfyUI custom node (``custom_nodes/<node>/...``)
    are node assets, not routable models; they must not register as chat LLMs
    (#2443)."""
    root = tmp_path / "models"
    node = root / "custom_nodes" / "ComfyUI-Foo" / "weights"
    node.mkdir(parents=True)
    (node / "foo-detector.safetensors").write_bytes(b"x" * 64)
    (root / "real-chat-q4.gguf").write_bytes(b"y" * 64)
    names = {
        c.path.name
        for c in find_candidates(
            roots=[root], extensions=[".gguf", ".safetensors"], known_paths=set()
        )
    }
    assert names == {"real-chat-q4.gguf"}


def test_suggested_id_normalisation(model_root: Path) -> None:
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    by_name = {c.path.name: c for c in candidates}
    # underscores, dots, mixed case all collapse to single hyphens.
    assert by_name["Qwen3-4B-Q4_K_M.gguf"].suggested_id == "qwen3-4b-q4-k-m"
    assert by_name["v1-5-pruned-emaonly.safetensors"].suggested_id == "v1-5-pruned-emaonly"


def test_capability_guess(model_root: Path) -> None:
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    caps = {c.path.name: c.capability_guess for c in candidates}
    assert caps["nomic-embed-text-v1.gguf"] == "embed"
    assert caps["whisper-large-v3.gguf"] == "asr"
    # Default for a plain chat filename is 'chat'.
    assert caps["Qwen3-4B-Q4_K_M.gguf"] == "chat"


def test_capability_guess_classifies_diffusion_media() -> None:
    """Clearly-diffusion media files classify as image/video, not the chat
    default — keeps them out of the chat fallback pool (#940 hardening)."""
    from hal0.registry.discover import _guess_capability

    assert _guess_capability("ltx-2-19b-dev-fp8.gguf") == "video"
    assert _guess_capability("wan2.1-t2v-14b.gguf") == "video"
    assert _guess_capability("flux1-dev.gguf") == "image"
    assert _guess_capability("sdxl-base-1.0.safetensors") == "image"
    # A plain chat model is still 'chat' — the new branches are last-resort.
    assert _guess_capability("Qwen3-4B-Q4_K_M.gguf") == "chat"


def test_capability_guess_classifies_rerankers() -> None:
    """MR-3: a reranker filename must classify as 'rerank', not the old 'chat'
    default. rerank is checked before embed so a "bge-reranker" name (which
    also carries the embed token "bge") doesn't fall through to embed."""
    from hal0.registry.discover import _guess_capability

    # The bug: these auto-scanned as 'chat' before the shared-table fix.
    assert _guess_capability("bge-reranker-v2-m3-Q8_0.gguf") == "rerank"
    assert _guess_capability("bge-reranker-base-f16.gguf") == "rerank"
    # bge non-reranker stays embed (rerank precedence didn't swallow it).
    assert _guess_capability("bge-base-en-v1.5.gguf") == "embed"
    # No vocabulary regression for the other families.
    assert _guess_capability("ltx-2-19b-dev-fp8.gguf") == "video"
    assert _guess_capability("nomic-embed-text-v1.gguf") == "embed"
    assert _guess_capability("whisper-large-v3.gguf") == "asr"
    assert _guess_capability("llama-3.1-8b-instruct.gguf") == "chat"


def test_scan_and_register_reranker_capability(tmp_path: Path, registry: ModelRegistry) -> None:
    """End-to-end: a NON-curated reranker gguf under a scan root registers with
    capabilities == ['rerank'] (it registered as ['chat'] before MR-3), while
    an EXACT curated reranker filename still registers 'rerank' via the curated
    override branch."""
    root = tmp_path / "models"
    root.mkdir()
    # Non-curated reranker (Q8_0 is not a curated hf_file) → capability_guess.
    non_curated = root / "bge-reranker-v2-m3-Q8_0.gguf"
    non_curated.write_bytes(b"r" * 64)
    # Exact curated reranker filename → curated-override branch.
    curated = root / "bge-reranker-v2-m3-Q4_K_M.gguf"
    curated.write_bytes(b"c" * 64)

    cfg = ModelsConfig(roots=[str(root)])
    scan_and_register(registry, cfg)
    models = {Path(m.path).name: m for m in registry.list()}

    assert models["bge-reranker-v2-m3-Q8_0.gguf"].capabilities == ["rerank"]
    # The curated entry masks discover and still yields 'rerank'.
    curated_model = models["bge-reranker-v2-m3-Q4_K_M.gguf"]
    assert curated_model.capabilities == ["rerank"]
    assert curated_model.id == "bge-reranker-v2-m3-q4_k_m"


def test_curated_match_by_filename(model_root: Path) -> None:
    """A discovered file whose name matches a curated entry's hf_file
    must surface that curated entry on the candidate."""
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    by_name = {c.path.name: c for c in candidates}
    # Qwen3-4B-Q4_K_M.gguf is the curated qwen3-4b's hf_file.
    qwen = by_name["Qwen3-4B-Q4_K_M.gguf"]
    assert qwen.curated_match is not None
    assert qwen.curated_match.id == "qwen3-4b"
    # No curated entry for the embed model in CURATED_MODELS.
    embed = by_name["nomic-embed-text-v1.gguf"]
    assert embed.curated_match is None


def test_known_paths_short_circuit(model_root: Path) -> None:
    """Files already in known_paths must not appear in the candidate list."""
    already = (model_root / "Qwen3-4B-Q4_K_M.gguf").resolve()
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths={str(already)},
    )
    names = {c.path.name for c in candidates}
    assert "Qwen3-4B-Q4_K_M.gguf" not in names


def test_register_candidate_curated_uses_curated_id(
    model_root: Path, registry: ModelRegistry
) -> None:
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    qwen = next(c for c in candidates if c.path.name == "Qwen3-4B-Q4_K_M.gguf")
    model = register_candidate(registry, qwen)
    assert model.id == "qwen3-4b"
    assert "Qwen3" in model.name
    assert model.hf_repo  # populated from the curated entry
    # Task 3: a NEW row's provider is stamped alongside backends — a
    # non-comfyui curated match carries no backend tags, so this derives to
    # the llama-server default rather than being left None.
    assert model.provider == "llama-server"


def test_register_candidate_non_curated_uses_suggested_id(
    model_root: Path, registry: ModelRegistry
) -> None:
    candidates = find_candidates(
        roots=[model_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    embed = next(c for c in candidates if c.path.name == "nomic-embed-text-v1.gguf")
    model = register_candidate(registry, embed)
    assert model.id == "nomic-embed-text-v1"
    assert "embed" in model.capabilities
    assert model.provider == "llama-server"


def test_scan_and_register_idempotent(model_root: Path, registry: ModelRegistry) -> None:
    cfg = ModelsConfig(roots=[str(model_root)])
    first = scan_and_register(registry, cfg)
    assert len(first["added"]) >= 3
    # Second run finds no new files.
    second = scan_and_register(registry, cfg)
    assert second["added"] == []


@pytest.fixture
def vision_root(tmp_path: Path) -> Path:
    """A model directory laid out like the real chat model + mmproj sidecar."""
    root = tmp_path / "models"
    root.mkdir()
    vision_dir = root / "qwopus3.6-27b-v2"
    vision_dir.mkdir()
    (vision_dir / "qwopus3.6-27b-v2.STRIX_LEAN.gguf").write_bytes(b"m" * 256)
    # The sidecar — note the .mmproj extension is NOT in file_extensions,
    # so association must key on the filename, not the suffix.
    (vision_dir / "mmproj-F32.mmproj").write_bytes(b"p" * 64)
    # A plain chat model with no sidecar in its own directory.
    plain_dir = root / "plain-chat"
    plain_dir.mkdir()
    (plain_dir / "plain-chat-q4_k_m.gguf").write_bytes(b"c" * 128)
    return root


def test_find_candidates_associates_sidecar(vision_root: Path) -> None:
    """A *mmproj* file beside a main model attaches to that model's
    candidate; the sidecar itself is never emitted as a candidate."""
    candidates = find_candidates(
        roots=[vision_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    by_name = {c.path.name: c for c in candidates}
    # The sidecar is not a routable candidate.
    assert "mmproj-F32.mmproj" not in by_name
    # The main model carries the sidecar's resolved path.
    main = by_name["qwopus3.6-27b-v2.STRIX_LEAN.gguf"]
    assert main.mmproj is not None
    assert Path(main.mmproj).name == "mmproj-F32.mmproj"
    assert Path(main.mmproj).is_file()


def test_find_candidates_no_sidecar_is_none(vision_root: Path) -> None:
    """A model in a directory with no sidecar resolves mmproj=None
    (no false positives leaking across directories)."""
    candidates = find_candidates(
        roots=[vision_root],
        extensions=[".gguf", ".safetensors"],
        known_paths=set(),
    )
    by_name = {c.path.name: c for c in candidates}
    assert by_name["plain-chat-q4_k_m.gguf"].mmproj is None


def test_scan_and_register_attaches_and_omits_sidecar(
    vision_root: Path, registry: ModelRegistry
) -> None:
    """End-to-end: the registered main model resolves its mmproj path, and
    no standalone model is registered for the sidecar."""
    cfg = ModelsConfig(roots=[str(vision_root)])
    scan_and_register(registry, cfg)
    models = registry.list()
    # No registered model points at the sidecar.
    assert all("mmproj" not in Path(m.path).name.lower() for m in models)
    # The main vision model carries its sidecar path.
    main = next(m for m in models if m.path.endswith("STRIX_LEAN.gguf"))
    assert main.mmproj is not None
    assert Path(main.mmproj).name == "mmproj-F32.mmproj"
    # The plain model has no sidecar.
    plain = next(m for m in models if m.path.endswith("plain-chat-q4_k_m.gguf"))
    assert plain.mmproj is None


def test_scan_and_register_missing_root_is_silent(tmp_path: Path, registry: ModelRegistry) -> None:
    cfg = ModelsConfig(roots=[str(tmp_path / "does-not-exist")])
    result = scan_and_register(registry, cfg)
    assert result["added"] == []
    # The configured (missing) root is scanned silently. scan_roots() also folds
    # in the effective store/pull_root, so this is a membership check, not exact.
    assert str(tmp_path / "does-not-exist") in result["scanned_roots"]


def test_backfill_coordless_fills_from_curated(registry: ModelRegistry) -> None:
    """An existing registry row with empty coords whose on-disk filename matches
    a curated entry is repaired in place; the id is unchanged."""
    mid = "Qwen3.6-35B-A3B-MTP-GGUF"
    fname = "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf"
    registry.add(
        Model(
            id=mid,
            path=f"/models/{fname}",
            name="",
            hf_repo="",
            hf_filename="",
            capabilities=["chat"],
        )
    )
    repaired = backfill_coordless(registry)
    assert repaired == [mid]
    row = registry.get(mid)
    assert row.id == mid  # id never changes
    assert row.hf_repo == "unsloth/Qwen3.6-35B-A3B-MTP-GGUF"
    assert row.hf_filename == fname
    assert row.name  # display name filled


def test_scan_skips_fork_only_quants(tmp_path: Path, registry: ModelRegistry) -> None:
    """ROCmFPX-family / IU4 / ActiveFPX files are never registered by a scan:
    no hal0 runner can load them (ADR-0028), so the skip reason names the quant."""
    root = tmp_path / "models"
    root.mkdir()
    (root / "Some-Model-ROCmFP4.gguf").write_bytes(b"x" * 64)
    (root / "Plain-Model-Q4_K_M.gguf").write_bytes(b"x" * 64)
    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]))

    reasons = {Path(e["path"]).name: e["reason"] for e in result["skipped"]}
    assert reasons["Some-Model-ROCmFP4.gguf"] == "unsupported_quant:ROCmFP4"
    assert "Plain-Model-Q4_K_M.gguf" not in reasons
    assert not any("rocmfp4" in mid.lower() for mid in result["added"])
    assert len(result["added"]) == 1


def test_backfill_coordless_is_idempotent(registry: ModelRegistry) -> None:
    """A second backfill pass is a no-op once coords are present."""
    fname = "Qwopus3.6-27B-Coder-MTP-Q6_K.gguf"
    mid = "qwopus3-6-27b-coder-mtp-q6-k"
    registry.add(Model(id=mid, path=f"/models/{fname}", hf_repo="", hf_filename=""))
    assert backfill_coordless(registry) == [mid]
    assert backfill_coordless(registry) == []


def test_backfill_coordless_skips_rows_with_coords(registry: ModelRegistry) -> None:
    """A row that already carries coords is never touched, even with a curated
    match by filename."""
    fname = "Qwopus3.6-27B-Coder-MTP-Q6_K.gguf"
    registry.add(
        Model(
            id="qwopus3-6-27b-coder-mtp-q6-k",
            path=f"/models/{fname}",
            hf_repo="someone/custom-repo",
            hf_filename=fname,
        )
    )
    assert backfill_coordless(registry) == []
    assert registry.get("qwopus3-6-27b-coder-mtp-q6-k").hf_repo == "someone/custom-repo"


def test_backfill_coordless_no_curated_match_left_alone(registry: ModelRegistry) -> None:
    """A coord-less row with no curated filename match is left as-is."""
    registry.add(Model(id="mystery", path="/models/mystery.gguf", hf_repo="", hf_filename=""))
    assert backfill_coordless(registry) == []


def test_find_candidates_groups_complete_shard_set(tmp_path: Path) -> None:
    """ML-2 behaviour flip (plan §7.1c a4): a complete shard set is now
    GROUPED into one candidate (shard-1 as entry point, aggregate size,
    ordered ``shards`` list) instead of being silently dropped."""
    root = tmp_path / "models"
    root.mkdir()
    (root / "big-model-00001-of-00002.gguf").write_bytes(b"a" * 100)
    (root / "big-model-00002-of-00002.gguf").write_bytes(b"b" * 50)
    candidates = find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    names = {c.path.name for c in candidates}
    assert "big-model-00001-of-00002.gguf" in names
    assert "big-model-00002-of-00002.gguf" not in names  # not its own candidate
    cand = next(c for c in candidates if c.path.name == "big-model-00001-of-00002.gguf")
    assert cand.shards is not None
    assert [p.name for p in cand.shards] == [
        "big-model-00001-of-00002.gguf",
        "big-model-00002-of-00002.gguf",
    ]
    assert cand.size_bytes == 150  # aggregate across the whole set


def test_find_candidates_drops_incomplete_shard_set(tmp_path: Path) -> None:
    """An incomplete group (no shard-1) is still dropped — llama-server
    can't load a set missing its entry point."""
    root = tmp_path / "models"
    root.mkdir()
    (root / "big-model-00002-of-00003.gguf").write_bytes(b"a" * 100)
    (root / "big-model-00003-of-00003.gguf").write_bytes(b"b" * 50)
    candidates = find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    assert candidates == []


def test_register_candidate_writes_shard_model_file_rows(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """A grouped shard candidate populates `model_file` rows (ML-2 is the
    first writer of that table) alongside the registry row itself."""
    from hal0.db.connection import connect

    root = tmp_path / "models"
    root.mkdir()
    (root / "shardy-00001-of-00002.gguf").write_bytes(b"a" * 100)
    (root / "shardy-00002-of-00002.gguf").write_bytes(b"b" * 50)
    candidates = find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    cand = next(c for c in candidates if c.shards is not None)
    model = register_candidate(registry, cand)
    assert model.metadata["shards"]
    with connect(registry.db_path) as conn:
        rows = conn.execute(
            "SELECT rel, role, shard_index FROM model_file WHERE model_id = ? ORDER BY shard_index",
            (model.id,),
        ).fetchall()
    assert [dict(r) for r in rows] == [
        {"rel": "shardy-00001-of-00002.gguf", "role": "shard", "shard_index": 1},
        {"rel": "shardy-00002-of-00002.gguf", "role": "shard", "shard_index": 2},
    ]


def test_scan_and_register_backfills_existing_coordless_row(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """End-to-end: scan_and_register repairs an existing coord-less row whose
    file is already registered (so it never re-surfaces as a candidate)."""
    root = tmp_path / "models"
    root.mkdir()
    fname = "Qwopus3.6-27B-Coder-MTP-Q6_K.gguf"
    fpath = root / fname
    fpath.write_bytes(b"x" * 64)
    mid = "qwopus3-6-27b-coder-mtp-q6-k"
    registry.add(
        Model(id=mid, path=str(fpath.resolve()), hf_repo="", hf_filename="", capabilities=["chat"])
    )
    cfg = ModelsConfig(roots=[str(root)])
    result = scan_and_register(registry, cfg)
    assert mid in result["backfilled"]
    row = registry.get(mid)
    assert row.hf_repo == "Jackrong/Qwopus3.6-27B-Coder-MTP-GGUF"
    assert row.hf_filename == fname


# ── prune_missing / reconcile ──────────────────────────────────────────────


def test_prune_missing_removes_unprotected_missing_row(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """A row whose backing file no longer exists and is NOT referenced by any
    slot/stack is removed from the registry and reported under 'pruned'."""
    gone = tmp_path / "deleted-model-q4.gguf"
    gone.write_bytes(b"x" * 64)
    registry.add(Model(id="gone", path=str(gone.resolve()), capabilities=["chat"]))
    gone.unlink()  # weights deleted from disk → row is now stale

    result = prune_missing(registry, protected_ids=set())
    assert result["pruned"] == ["gone"]
    assert result["missing_referenced"] == []
    assert result["kept"] == 0
    assert not registry.has("gone")


def test_prune_missing_protects_referenced_missing_row(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """A row whose file is missing but whose id is in protected_ids is NOT
    removed — it is reported under 'missing_referenced' for repair instead."""
    gone = tmp_path / "slot-model-q4.gguf"
    gone.write_bytes(b"x" * 64)
    registry.add(Model(id="slot-model", path=str(gone.resolve()), capabilities=["chat"]))
    gone.unlink()

    result = prune_missing(registry, protected_ids={"slot-model"})
    assert result["pruned"] == []
    assert result["missing_referenced"] == ["slot-model"]
    assert result["kept"] == 0
    # Still present — functional drift the operator must repair, not delete.
    assert registry.has("slot-model")


def test_prune_missing_leaves_present_rows(tmp_path: Path, registry: ModelRegistry) -> None:
    """A row whose backing file still exists is untouched and counts as kept —
    even when its size_bytes metadata is 0 (stale meta is not authoritative)."""
    live = tmp_path / "live-model-q4.gguf"
    live.write_bytes(b"x" * 64)
    # size_bytes intentionally 0 (stale metadata) — must NOT trigger a prune.
    registry.add(Model(id="live", path=str(live.resolve()), size_bytes=0, capabilities=["chat"]))

    result = prune_missing(registry, protected_ids=set())
    assert result["pruned"] == []
    assert result["missing_referenced"] == []
    assert result["kept"] == 1
    assert registry.has("live")


def test_prune_missing_dry_run_does_not_remove(tmp_path: Path, registry: ModelRegistry) -> None:
    """dry_run reports what would be pruned without mutating the registry."""
    gone = tmp_path / "dry-model-q4.gguf"
    gone.write_bytes(b"x" * 64)
    registry.add(Model(id="dry", path=str(gone.resolve()), capabilities=["chat"]))
    gone.unlink()

    result = prune_missing(registry, protected_ids=set(), dry_run=True)
    assert result["pruned"] == ["dry"]
    assert registry.has("dry")  # unchanged


def test_scan_and_register_prune_true_prunes_and_returns_new_keys(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """scan_and_register(prune=True) folds prune results into its return under
    'pruned'/'missing_referenced' and removes the unprotected stale row."""
    root = tmp_path / "models"
    root.mkdir()
    # A live model that stays registered on-disk.
    live = root / "Qwen3-4B-Q4_K_M.gguf"
    live.write_bytes(b"y" * 128)
    # A stale row whose file was deleted.
    gone = root / "old-model-q4.gguf"
    gone.write_bytes(b"z" * 64)
    registry.add(Model(id="stale", path=str(gone.resolve()), capabilities=["chat"]))
    gone.unlink()

    cfg = ModelsConfig(roots=[str(root)])
    result = scan_and_register(registry, cfg, prune=True, protected_ids=set())
    assert "pruned" in result and "missing_referenced" in result
    assert result["pruned"] == ["stale"]
    assert result["missing_referenced"] == []
    assert not registry.has("stale")


def test_scan_and_register_default_does_not_prune(tmp_path: Path, registry: ModelRegistry) -> None:
    """Default (prune=False) never removes stale rows and returns empty
    'pruned'/'missing_referenced' so the return shape stays stable."""
    root = tmp_path / "models"
    root.mkdir()
    gone = root / "old-model-q4.gguf"
    gone.write_bytes(b"z" * 64)
    registry.add(Model(id="stale", path=str(gone.resolve()), capabilities=["chat"]))
    gone.unlink()

    cfg = ModelsConfig(roots=[str(root)])
    result = scan_and_register(registry, cfg)
    assert result["pruned"] == []
    assert result["missing_referenced"] == []
    # Stale row is left alone — add-only behavior preserved by default.
    assert registry.has("stale")


def test_find_candidates_skips_shard_set_under_custom_nodes(tmp_path: Path) -> None:
    """A COMPLETE shard set bundled in a ComfyUI custom node must not be
    grouped into a chat candidate: the shard branch has to honour the skip
    dirs too, not only the single-file branch (#2443)."""
    root = tmp_path / "models"
    node = root / "custom_nodes" / "ComfyUI-Foo" / "weights"
    node.mkdir(parents=True)
    (node / "detector-00001-of-00002.safetensors").write_bytes(b"a" * 64)
    (node / "detector-00002-of-00002.safetensors").write_bytes(b"b" * 64)
    (node / "encoded-silence.safetensors").write_bytes(b"c" * 64)
    (root / "real-chat-q4.gguf").write_bytes(b"y" * 64)
    names = {
        c.path.name
        for c in find_candidates(
            roots=[root], extensions=[".gguf", ".safetensors"], known_paths=set()
        )
    }
    assert names == {"real-chat-q4.gguf"}


def test_find_candidates_groups_hf_snapshot_shards_resolving_into_blobs(
    tmp_path: Path,
) -> None:
    """HF snapshot shards are symlinks whose targets live under ``blobs/``
    (itself skip-listed). The shard skip check reads the UN-resolved path,
    so such a set is still grouped."""
    repo = tmp_path / "models" / "hub" / "models--org--big"
    blobs = repo / "blobs"
    snap = repo / "snapshots" / "abc123"
    blobs.mkdir(parents=True)
    snap.mkdir(parents=True)
    for i, sha in ((1, "a" * 40), (2, "b" * 40)):
        (blobs / sha).write_bytes(b"x" * 32)
        (snap / f"big-0000{i}-of-00002.gguf").symlink_to(blobs / sha)
    candidates = find_candidates(
        roots=[tmp_path / "models"], extensions=[".gguf"], known_paths=set()
    )
    assert len(candidates) == 1
    assert candidates[0].shards is not None and len(candidates[0].shards) == 2


def _auto_scan_row(model_id: str, path: Path) -> Model:
    return Model(
        id=model_id,
        path=str(path),
        capabilities=["chat"],
        metadata={"discovered": True, "source": "auto-scan"},
    )


@pytest.fixture
def no_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the slot/stack/config reference collector to "nothing referenced,
    every source loaded" so reconcile tests never read host config."""
    from hal0.registry import discover

    monkeypatch.setattr(discover, "_collect_referenced_model_ids", lambda: (set(), True))


def test_scan_and_register_reconciles_auto_scan_rows_under_skip_dirs(
    tmp_path: Path, registry: ModelRegistry, no_refs: None
) -> None:
    """An upgraded box keeps rows an older scan registered under a dir the
    skip rules now exclude (#2443: ``custom_nodes/.../encoded-silence``).
    Scan-time reconcile drops AUTO-SCAN rows there, but never user-added or
    pulled rows, never slot/stack-referenced rows, and never an auto-scan
    shard row whose stored (resolved) path sits in an HF ``blobs/`` dir."""
    root = tmp_path / "models"
    node = root / "comfyui" / "custom_nodes" / "ComfyUI-WanVideoW" / "assets"
    node.mkdir(parents=True)
    silence = node / "encoded-silence.safetensors"
    silence.write_bytes(b"s" * 64)
    referenced = node / "referenced.safetensors"
    referenced.write_bytes(b"r" * 64)
    user_added = node / "user-added.safetensors"
    user_added.write_bytes(b"u" * 64)
    blob_dir = root / "hub" / "models--org--big" / "blobs"
    blob_dir.mkdir(parents=True)
    blob = blob_dir / ("c" * 40)
    blob.write_bytes(b"b" * 64)
    live = root / "real-chat-q4.gguf"
    live.write_bytes(b"y" * 64)

    registry.add(_auto_scan_row("encoded-silence", silence.resolve()))
    registry.add(_auto_scan_row("referenced", referenced.resolve()))
    registry.add(
        Model(
            id="user-added",
            path=str(user_added.resolve()),
            capabilities=["chat"],
            metadata={"discovered": True, "source": "add-from-path"},
        )
    )
    registry.add(Model(id="legacy-manual", path=str(user_added.resolve()), capabilities=["chat"]))
    registry.add(_auto_scan_row("hf-sharded", blob.resolve()))
    registry.add(_auto_scan_row("real-chat-q4", live.resolve()))

    cfg = ModelsConfig(roots=[str(root)], file_extensions=[".gguf", ".safetensors"])
    result = scan_and_register(registry, cfg, protected_ids={"referenced"})

    assert result["reconciled"] == ["encoded-silence"]
    assert result["reconcile_referenced"] == ["referenced"]
    assert not registry.has("encoded-silence")
    for kept in ("referenced", "user-added", "legacy-manual", "hf-sharded", "real-chat-q4"):
        assert registry.has(kept), kept


def test_scan_and_register_reconcile_defaults_protection_to_referenced_ids(
    tmp_path: Path, registry: ModelRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Callers that pass no ``protected_ids`` (boot auto-scan, config routes)
    still never drop a slot/stack-referenced row: reconcile always unions in
    the collected references."""
    from hal0.registry import discover

    root = tmp_path / "models"
    node = root / "custom_nodes" / "ComfyUI-Foo"
    node.mkdir(parents=True)
    a = node / "a.safetensors"
    a.write_bytes(b"a" * 64)
    b = node / "b.safetensors"
    b.write_bytes(b"b" * 64)
    registry.add(_auto_scan_row("a", a.resolve()))
    registry.add(_auto_scan_row("b", b.resolve()))
    monkeypatch.setattr(discover, "_collect_referenced_model_ids", lambda: ({"b"}, True))

    cfg = ModelsConfig(roots=[str(root)], file_extensions=[".safetensors"])
    result = scan_and_register(registry, cfg)

    assert result["reconciled"] == ["a"]
    assert result["reconcile_referenced"] == ["b"]
    assert registry.has("b")


def test_reconcile_skipped_when_reference_collection_incomplete(
    tmp_path: Path, registry: ModelRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If any slot/stack/config source failed to load, the protected set is
    partial; reconcile must skip that scan rather than delete with it."""
    from hal0.registry import discover

    root = tmp_path / "models"
    node = root / "custom_nodes" / "ComfyUI-Foo"
    node.mkdir(parents=True)
    a = node / "a.safetensors"
    a.write_bytes(b"a" * 64)
    registry.add(_auto_scan_row("a", a.resolve()))
    monkeypatch.setattr(discover, "_collect_referenced_model_ids", lambda: (set(), False))

    cfg = ModelsConfig(roots=[str(root)], file_extensions=[".safetensors"])
    result = scan_and_register(registry, cfg)

    assert result["reconciled"] == []
    assert registry.has("a")


def test_root_under_skip_named_parent_keeps_llm_rows(
    tmp_path: Path, registry: ModelRegistry, no_refs: None
) -> None:
    """Skip-dir names only count BELOW the scan root. A root such as
    ``/data/embeddings/models`` must keep (and keep discovering) its sharded
    and single-file LLMs; ``main`` registered such shard sets as auto-scan."""
    root = tmp_path / "embeddings" / "models"
    root.mkdir(parents=True)
    s1 = root / "qwen3-32b-q4-00001-of-00002.gguf"
    s2 = root / "qwen3-32b-q4-00002-of-00002.gguf"
    s1.write_bytes(b"a" * 64)
    s2.write_bytes(b"b" * 64)
    single = root / "llama-8b-q4.gguf"
    single.write_bytes(b"c" * 64)

    # Fresh discovery still groups the shard set under this root.
    names = {
        c.path.name for c in find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    }
    assert "qwen3-32b-q4-00001-of-00002.gguf" in names

    row = _auto_scan_row("qwen3-32b-q4-00001-of-00002", s1.resolve())
    row.metadata = {**row.metadata, "shards": [str(s1.resolve()), str(s2.resolve())]}
    registry.add(row)
    registry.add(_auto_scan_row("llama-8b-q4", single.resolve()))

    cfg = ModelsConfig(roots=[str(root)], file_extensions=[".gguf"])
    result = scan_and_register(registry, cfg)

    assert result["reconciled"] == []
    assert registry.has("qwen3-32b-q4-00001-of-00002")
    assert registry.has("llama-8b-q4")


def test_reconcile_leaves_rows_outside_every_root(
    tmp_path: Path, registry: ModelRegistry, no_refs: None
) -> None:
    """A row outside every configured root (e.g. a root since removed) is
    never reconciled, even when an ancestor dir is named like a skip dir."""
    root = tmp_path / "models"
    root.mkdir()
    elsewhere = tmp_path / "loras" / "llm"
    elsewhere.mkdir(parents=True)
    orphan = elsewhere / "mistral-7b-q4.gguf"
    orphan.write_bytes(b"m" * 64)
    registry.add(_auto_scan_row("mistral-7b-q4", orphan.resolve()))

    cfg = ModelsConfig(roots=[str(root)], file_extensions=[".gguf"])
    result = scan_and_register(registry, cfg)

    assert result["reconciled"] == []
    assert registry.has("mistral-7b-q4")


def test_collect_referenced_model_ids_covers_brain_chat_and_realtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[brain_chat] model``/``tool_model`` and ``[realtime] default_model``/
    ``stt_model``/``tts_model`` name model ids too; they must be protected."""
    import hal0.capabilities.config as cap_config
    import hal0.config.loader as loader
    import hal0.stacks as stacks
    from hal0.config.schema import BrainChatConfig, Hal0Config, RealtimeConfig
    from hal0.registry import discover

    class _NoStacks:
        def list(self) -> list:
            return []

    class _NoCaps:
        def __init__(self) -> None:
            self.selections: dict = {}

    cfg = Hal0Config(
        brain_chat=BrainChatConfig(model="brain-m", tool_model="tool-m"),
        realtime=RealtimeConfig(default_model="rt-chat", stt_model="rt-stt", tts_model="rt-tts"),
    )
    monkeypatch.setattr(loader, "list_slots", lambda: [])
    monkeypatch.setattr(loader, "load_hal0_config", lambda *a, **k: cfg)
    monkeypatch.setattr(cap_config, "load_capabilities_config", lambda *a, **k: _NoCaps())
    monkeypatch.setattr(stacks, "StacksCatalog", _NoStacks)

    ids, complete = discover._collect_referenced_model_ids()
    assert complete
    assert {"brain-m", "tool-m", "rt-chat", "rt-stt", "rt-tts"} <= ids


def test_collect_referenced_model_ids_flags_a_failed_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any source that raises marks the collection incomplete."""
    import hal0.config.loader as loader
    from hal0.registry import discover

    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("bad toml")

    monkeypatch.setattr(loader, "load_hal0_config", _boom)
    _ids, complete = discover._collect_referenced_model_ids()
    assert complete is False


# ── ADR-0026: dot dirs, tombstones, HF shard naming, hardlink dedupe ─────────


def test_find_candidates_skips_dot_dirs_below_root(tmp_path: Path) -> None:
    """``.Trash-1000/files/…`` inside a root never yields a candidate."""
    root = tmp_path / "models"
    (root / ".Trash-1000" / "files").mkdir(parents=True)
    (root / ".Trash-1000" / "files" / "deleted-q4.gguf").write_bytes(b"x" * 16)
    (root / "live-q4.gguf").write_bytes(b"x" * 16)

    found = {c.path.name for c in find_candidates([root], [".gguf"], set())}

    assert found == {"live-q4.gguf"}


def test_find_candidates_root_under_dot_dir_still_scans(tmp_path: Path) -> None:
    root = tmp_path / ".cache" / "models"
    root.mkdir(parents=True)
    (root / "cached-q4.gguf").write_bytes(b"x" * 16)

    found = {c.path.name for c in find_candidates([root], [".gguf"], set())}

    assert found == {"cached-q4.gguf"}


def test_find_candidates_skips_tombstoned_paths(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    gone = root / "deleted-q4.gguf"
    gone.write_bytes(b"x" * 16)
    (root / "flmdir").mkdir()
    (root / "flmdir" / "inner.gguf").write_bytes(b"x" * 16)
    (root / "live-q4.gguf").write_bytes(b"x" * 16)

    found = {
        c.path.name
        for c in find_candidates(
            [root],
            [".gguf"],
            set(),
            ignored_paths={str(gone.resolve()), str((root / "flmdir").resolve())},
        )
    }

    assert found == {"live-q4.gguf"}


def test_find_candidates_drops_shard_set_with_tombstoned_shard(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    s1 = root / "m-00001-of-00002.gguf"
    s2 = root / "m-00002-of-00002.gguf"
    s1.write_bytes(b"x" * 16)
    s2.write_bytes(b"x" * 16)

    assert find_candidates([root], [".gguf"], set(), ignored_paths={str(s2.resolve())}) == []


def test_hf_snapshot_shard_set_is_named_from_snapshot_not_blob(tmp_path: Path) -> None:
    """A shard set whose shards resolve into ``blobs/<sha>`` gets its id from
    the snapshot filename — never the hash-named blob."""
    root = tmp_path / "hub"
    repo = root / "models--org--big"
    blobs = repo / "blobs"
    snap = repo / "snapshots" / "rev"
    blobs.mkdir(parents=True)
    snap.mkdir(parents=True)
    for i, ch in ((1, "a"), (2, "b")):
        blob = blobs / (ch * 64)
        blob.write_bytes(b"x" * 16)
        (snap / f"big-model-0000{i}-of-00002.gguf").symlink_to(blob)

    cands = find_candidates([root], [".gguf"], set())

    assert len(cands) == 1
    assert cands[0].suggested_id == "big-model-00001-of-00002"
    assert cands[0].path == (blobs / ("a" * 64)).resolve()


def test_scan_skips_hardlinked_copy_of_registered_model(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    import os

    root = tmp_path / "models"
    root.mkdir()
    original = root / "store" / "m-q4.gguf"
    original.parent.mkdir()
    original.write_bytes(b"x" * 16)
    copy = root / "cache" / "other-name-q4.gguf"
    copy.parent.mkdir()
    os.link(original, copy)
    registry.add(Model(id="m-q4", path=str(original)))

    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]))

    assert result["added"] == []


def test_prune_missing_never_drops_flm_rows(tmp_path: Path, registry: ModelRegistry) -> None:
    registry.add(
        Model(id="qwen3:0.6b", path=str(tmp_path / "gone-flm-dir"), metadata={"runtime": "flm"})
    )
    registry.add(Model(id="ghost", path=str(tmp_path / "gone.gguf")))

    result = prune_missing(registry, protected_ids=set())

    assert result["pruned"] == ["ghost"]
    assert registry.has("qwen3:0.6b")


def test_prune_missing_with_roots_keeps_rows_under_an_empty_root(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / "other.gguf").write_bytes(b"x")
    unmounted = tmp_path / "nfs"
    unmounted.mkdir()
    registry.add(Model(id="gone", path=str(mounted / "gone.gguf")))
    registry.add(Model(id="unknown", path=str(unmounted / "m.gguf")))
    registry.add(Model(id="outside-dir-gone", path=str(tmp_path / "nope" / "m.gguf")))
    (tmp_path / "loose").mkdir()
    registry.add(Model(id="outside-file-gone", path=str(tmp_path / "loose" / "m.gguf")))

    result = prune_missing(registry, protected_ids=set(), roots=[mounted, unmounted])

    assert sorted(result["pruned"]) == ["gone", "outside-file-gone"]
    assert sorted(result["missing_unverified"]) == ["outside-dir-gone", "unknown"]
    assert registry.has("unknown")


def test_find_candidates_never_descends_into_dot_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dot dirs are pruned from the walk itself, so a huge ``.Trash`` tree
    costs no stats and no scan budget."""
    root = tmp_path / "models"
    deep = root / ".Trash-1000" / "files" / "a" / "b"
    deep.mkdir(parents=True)
    for i in range(20):
        (deep / f"junk{i}.gguf").write_bytes(b"x")
    (root / "live-q4.gguf").write_bytes(b"x")
    visited: list[str] = []
    real_is_file = Path.is_file

    def spy(self: Path, *a: object, **kw: object) -> bool:
        visited.append(str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", spy)

    found = {c.path.name for c in find_candidates([root], [".gguf"], set())}

    assert found == {"live-q4.gguf"}
    assert not [v for v in visited if ".Trash-1000" in v]


def test_prune_missing_releases_store_blob_refs(tmp_path: Path, registry: ModelRegistry) -> None:
    from hal0.db import repository
    from hal0.db.connection import connect, tx

    gone = tmp_path / "store" / "gone.gguf"
    sha = "e" * 64
    registry.add(Model(id="pulled-gone", path=str(gone)))
    with connect(registry.db_path) as conn, tx(conn):
        repository.insert_blob(conn, sha256=sha, size_bytes=8, blob_path=str(gone))
        repository.upsert_model_file(
            conn,
            model_id="pulled-gone",
            rel="gone.gguf",
            dest=str(gone),
            size_bytes=8,
            sha256=sha,
            lfs=True,
            role="model",
        )

    result = prune_missing(registry, protected_ids=set())

    assert result["pruned"] == ["pulled-gone"]
    with connect(registry.db_path) as conn:
        blob = repository.get_blob(conn, sha)
    assert blob is None or blob["refcount"] == 0


def test_prune_missing_trusts_an_empty_root_that_is_a_mountpoint(
    tmp_path: Path, registry: ModelRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    mounted_empty = tmp_path / "nfs"
    mounted_empty.mkdir()
    registry.add(Model(id="gone", path=str(mounted_empty / "m.gguf")))
    real_ismount = os.path.ismount
    monkeypatch.setattr(
        os.path,
        "ismount",
        lambda p: str(p) == str(mounted_empty.resolve()) or real_ismount(p),
    )

    result = prune_missing(registry, protected_ids=set(), roots=[mounted_empty])

    assert result["pruned"] == ["gone"]


# ── PR #2543 review round 2 ──────────────────────────────────────────────────


def test_scan_prunes_before_adding_so_a_moved_file_keeps_its_id(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    (root / "new").mkdir(parents=True)
    moved = root / "new" / "moved-q4.gguf"
    moved.write_bytes(b"x" * 16)
    registry.add(Model(id="moved-q4", path=str(root / "old" / "moved-q4.gguf")))

    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]), prune=True)

    assert result["pruned"] == ["moved-q4"]
    assert result["added"] == ["moved-q4"]
    assert registry.get("moved-q4").path == str(moved.resolve())


def test_scan_reports_missing_unverified(tmp_path: Path, registry: ModelRegistry) -> None:
    live = tmp_path / "live"
    live.mkdir()
    (live / "a-q4.gguf").write_bytes(b"x")
    empty = tmp_path / "nfs"
    empty.mkdir()
    registry.add(Model(id="on-nfs", path=str(empty / "m.gguf")))

    result = scan_and_register(registry, ModelsConfig(roots=[str(live), str(empty)]), prune=True)

    assert result["missing_unverified"] == ["on-nfs"]
    assert registry.has("on-nfs")


def test_tombstoned_mmproj_is_not_attached_to_a_sibling(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    mm = root / "mmproj-F16.gguf"
    mm.write_bytes(b"x")
    (root / "b-q4.gguf").write_bytes(b"x")

    cands = find_candidates([root], [".gguf"], set(), ignored_paths={str(mm.resolve())})

    assert [c.path.name for c in cands] == ["b-q4.gguf"]
    assert cands[0].mmproj is None


def test_walk_does_not_descend_into_tombstoned_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "models"
    kept = root / "kept-flm-model" / "deep"
    kept.mkdir(parents=True)
    for i in range(10):
        (kept / f"w{i}.gguf").write_bytes(b"x")
    (root / "live-q4.gguf").write_bytes(b"x")
    visited: list[str] = []
    real_is_file = Path.is_file

    def spy(self: Path, *a: object, **kw: object) -> bool:
        visited.append(str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", spy)

    found = find_candidates(
        [root], [".gguf"], set(), ignored_paths={str((root / "kept-flm-model").resolve())}
    )

    assert [c.path.name for c in found] == ["live-q4.gguf"]
    assert not [v for v in visited if "kept-flm-model" in v]


def test_prune_preview_leaves_out_rows_prune_would_keep_unverified(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    from hal0.services.models_service import missing_registry_rows

    live = tmp_path / "live"
    live.mkdir()
    (live / "other.gguf").write_bytes(b"x")
    empty = tmp_path / "nfs"
    empty.mkdir()
    registry.add(Model(id="gone", path=str(live / "gone.gguf")))
    registry.add(Model(id="on-nfs", path=str(empty / "m.gguf")))

    rows = missing_registry_rows(registry, roots=[live, empty])

    assert [r["id"] for r in rows] == ["gone"]


# ── speculative-decoding drafters (ADR-0031 §4 Scan) ─────────────────────────

_EXTS = [".gguf", ".safetensors"]


def _target(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_gguf(
        path,
        "qwen3",
        uints={"qwen3.embedding_length": 4096, "qwen3.block_count": 36},
    )


def _dflash(path: Path, *, width: int = 4096, lilicorr: bool = False) -> Path:
    return write_gguf(
        path,
        "dflash",
        uints={
            "dflash.embedding_length": width,
            "dflash.block_size": 8,
            **({"lilicorr.candidate_topk": 4} if lilicorr else {}),
        },
        int_arrays={"dflash.target_layers": [2, 19, 35]},
    )


def _scan(root: Path) -> tuple[list, list[dict]]:
    skipped: list[dict] = []
    found = find_candidates([root], _EXTS, set(), skipped=skipped)
    return found, skipped


def test_scan_pairs_drafter_in_same_dir(tmp_path: Path, registry: ModelRegistry) -> None:
    root = tmp_path / "models"
    d = root / "x"
    target = _target(d / "X.gguf")
    drafter = _dflash(d / "X-LiLiCorr.gguf", lilicorr=True)
    (d / "mmproj-X.gguf").write_bytes(b"p" * 16)

    found, skipped = _scan(root)
    assert [c.path.name for c in found] == ["X.gguf"]
    assert found[0].draft == drafter.resolve()
    assert found[0].mmproj is not None
    assert skipped == []

    model = register_candidate(registry, found[0])
    assert model.path == str(target.resolve())
    assert model.draft == str(drafter.resolve())
    assert model.draft_kind == "dflash"
    meta = model.metadata["draft"]
    assert meta["variant"] == "lilicorr"
    assert meta["size_bytes"] == drafter.stat().st_size
    stored = registry.get("x")
    assert stored.draft_kind == "dflash"


def test_scan_registers_draft_model_file_row(tmp_path: Path, registry: ModelRegistry) -> None:
    from hal0.db import repository
    from hal0.db.connection import connect

    root = tmp_path / "models"
    _target(root / "X.gguf")
    drafter = _dflash(root / "X-dflash.gguf")
    found, _ = _scan(root)
    model = register_candidate(registry, found[0])
    with connect(registry.db_path) as conn:
        rows = repository.list_model_files(conn, model.id)
    roles = {r["role"]: r["dest"] for r in rows}
    assert roles["draft"] == str(drafter.resolve())


def test_scan_never_registers_drafter_alone(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    drafter = _dflash(root / "lonely-dflash.gguf")
    found, skipped = _scan(root)
    assert found == []
    assert skipped == [{"path": str(drafter.resolve()), "reason": "drafter_without_target"}]


def test_scan_unnamed_drafter_is_found_by_header(tmp_path: Path) -> None:
    """A dflash header is a drafter whatever the file is called."""
    root = tmp_path / "models"
    _target(root / "X.gguf")
    drafter = _dflash(root / "weights.gguf")
    found, skipped = _scan(root)
    assert [c.path.name for c in found] == ["X.gguf"]
    assert found[0].draft == drafter.resolve()
    assert skipped == []


def test_scan_unpaired_drafter_fit_failure_is_separate(tmp_path: Path) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    drafter = _dflash(root / "X-dflash.gguf", width=2048)
    found, skipped = _scan(root)
    assert [c.path.name for c in found] == ["X.gguf"]
    assert found[0].draft is None
    assert skipped == [{"path": str(drafter.resolve()), "reason": "drafter_mismatch"}]


def test_scan_best_variant_wins_other_is_unpaired(tmp_path: Path) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    best = _dflash(root / "X-lilicorr.gguf", lilicorr=True)
    other = _dflash(root / "X-plain.gguf")
    found, skipped = _scan(root)
    assert found[0].draft == best.resolve()
    assert skipped == [{"path": str(other.resolve()), "reason": "drafter_unpaired"}]


def test_scan_simple_drafter_stays_a_model(tmp_path: Path) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    small = write_gguf(
        root / "tiny-llm.gguf",
        "qwen3",
        uints={"qwen3.embedding_length": 512, "qwen3.block_count": 4},
        strings={"tokenizer.ggml.model": "gpt2"},
    )
    found, skipped = _scan(root)
    assert {c.path.name for c in found} == {"X.gguf", small.name}
    assert all(c.draft is None for c in found)
    assert skipped == []


def test_scan_mtp_sidecar_pairs_by_name_and_header(tmp_path: Path) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    mtp = write_gguf(
        root / "mtp-X.gguf",
        "qwen3",
        uints={
            "qwen3.embedding_length": 4096,
            "qwen3.block_count": 1,
            "qwen3.nextn_predict_layers": 1,
        },
        tensor_names=["blk.0.nextn.eh_proj.weight"],
    )
    found, skipped = _scan(root)
    assert [c.path.name for c in found] == ["X.gguf"]
    assert found[0].draft == mtp.resolve()
    assert skipped == []


def test_scan_drafter_already_paired_is_not_reported_again(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    _dflash(root / "X-dflash.gguf")
    cfg = ModelsConfig(roots=[str(root)])
    first = scan_and_register(registry, cfg)
    assert first["added"] == ["x"]
    second = scan_and_register(registry, cfg)
    assert second["added"] == []
    assert all(not s["reason"].startswith("drafter_") for s in second["skipped"])


def _register_plain(registry: ModelRegistry, root: Path) -> None:
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))


def test_scan_pairs_drafter_to_registered_model(tmp_path: Path, registry: ModelRegistry) -> None:
    from hal0.db import repository
    from hal0.db.connection import connect

    root = tmp_path / "models"
    _target(root / "X.gguf")
    _register_plain(registry, root)
    assert registry.get("x").draft is None

    drafter = _dflash(root / "X-dflash.gguf")
    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    assert result["paired_drafts"] == [{"model_id": "x", "draft": str(drafter.resolve())}]
    assert result["added"] == []
    assert not any(s["reason"].startswith("drafter_") for s in result["skipped"])
    row = registry.get("x")
    assert (row.draft, row.draft_kind) == (str(drafter.resolve()), "dflash")
    assert row.metadata["draft"]["variant"] == "dflash"
    with connect(registry.db_path) as conn:
        roles = {r["role"] for r in repository.list_model_files(conn, "x")}
    assert "draft" in roles
    # Next scan is quiet.
    again = scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    assert again["paired_drafts"] == []


def test_scan_reports_mismatch_for_registered_model(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    _register_plain(registry, root)
    drafter = _dflash(root / "X-dflash.gguf", width=2048)
    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    assert result["paired_drafts"] == []
    assert {"path": str(drafter.resolve()), "reason": "drafter_mismatch"} in result["skipped"]
    assert registry.get("x").draft is None


def test_scan_leaves_an_already_paired_registered_model_alone(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    _target(root / "X.gguf")
    first = _dflash(root / "X-lilicorr.gguf", lilicorr=True)
    _register_plain(registry, root)
    assert registry.get("x").draft == str(first.resolve())
    extra = _dflash(root / "X-plain.gguf")
    result = scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    assert result["paired_drafts"] == []
    assert registry.get("x").draft == str(first.resolve())
    assert {"path": str(extra.resolve()), "reason": "drafter_unpaired"} in result["skipped"]


def _halogen_dir(root: Path) -> Path:
    """A halogen download dir: one checkpoint, its companions, a tokenizer/."""
    d = root / "halogen-flash-next"
    (d / "tokenizer").mkdir(parents=True)
    (d / "qwen38-flash-next-ht43.hgn").write_bytes(b"HGN1" + b"c" * 60)
    (d / "qwen38-flash-next-ngram.hgn").write_bytes(b"HGN1" + b"n" * 60)
    (d / "qwen38-flash-next-vision.hgn").write_bytes(b"HGN1" + b"v" * 60)
    (d / "qwen38-flash-next-mtp.hgn").write_bytes(b"HGN1" + b"m" * 60)
    (d / "qwen38-flash-next-ht43.overlay.hgn").write_bytes(b"HGN1" + b"o" * 60)
    (d / "tokenizer" / "tokenizer.json").write_text("{}")
    return d


def test_scan_skips_halogen_companions(tmp_path: Path) -> None:
    """Only the checkpoint is a candidate; ngram/vision/mtp/overlay companions
    and the tokenizer/ directory never become registry rows."""
    root = tmp_path / "models"
    _halogen_dir(root)
    candidates = find_candidates(
        roots=[root],
        extensions=[".gguf", ".safetensors", ".hgn"],
        known_paths=set(),
    )
    assert [c.path.name for c in candidates] == ["qwen38-flash-next-ht43.hgn"]
    assert candidates[0].suggested_id == "qwen38-flash-next-ht43"


def test_scan_and_register_picks_up_hgn_by_default(tmp_path: Path, registry: ModelRegistry) -> None:
    """``.hgn`` is in the default ``[models].file_extensions``, so a stock
    config registers the checkpoint and none of its companions."""
    root = tmp_path / "models"
    _halogen_dir(root)
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    assert [Path(m.path).name for m in registry.list()] == ["qwen38-flash-next-ht43.hgn"]


def test_scan_registers_a_halogen_checkpoint_with_its_companions(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """The auto-scan stamps the same halogen row add-from-path does: backend,
    provider, vision from the exact sidecar, companions and native context."""
    root = tmp_path / "models"
    d = _halogen_dir(root)
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))

    (m,) = registry.list()
    assert m.id == "qwen38-flash-next-ht43"
    assert m.backends == ["halogen"]
    assert m.provider == "halogen"
    # _halogen_dir's sidecar has the exact name the engine looks for.
    assert m.capabilities == ["chat", "vision"]
    assert m.size_bytes == (d / "qwen38-flash-next-ht43.hgn").stat().st_size
    assert "halogen" in m.tags
    assert m.metadata["companions"] == {
        "qwen38-flash-next-ngram.hgn": 64,
        "qwen38-flash-next-vision.hgn": 64,
        "qwen38-flash-next-mtp.hgn": 64,
        "qwen38-flash-next-ht43.overlay.hgn": 64,
    }
    assert m.metadata["native_ctx"] == 262144
    # The detection facts add-from-path records, so the same file registered by
    # either route carries the same keys (and the registry's context column).
    assert m.metadata["context_length"] == 262144
    assert m.metadata["detection_confidence"] == "high"
    # The generic scan stamp is still there.
    assert m.metadata["discovered"] is True
    assert m.metadata["source"] == "auto-scan"


def test_scan_gives_a_halogen_checkpoint_no_vision_without_the_exact_sidecar(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    d = _halogen_dir(root)
    (d / "qwen38-flash-next-vision.hgn").unlink()
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    (m,) = registry.list()
    assert m.capabilities == ["chat"]
    assert "qwen38-flash-next-vision.hgn" not in m.metadata["companions"]


def test_scan_leaves_a_gguf_row_without_halogen_facts(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    root.mkdir()
    (root / "Qwen3-4B-Q4_K_M.gguf").write_bytes(b"x" * 128)
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    (m,) = registry.list()
    assert m.provider == "llama-server"
    assert "halogen" not in m.tags
    assert "companions" not in m.metadata


def test_scan_registers_a_gguf_named_hgn1_file_as_halogen(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    """Content over name, as ``detect`` and add-from-path already decide: as a llama
    row this would crash-loop on a llama slot and be refused on a halogen one."""
    root = tmp_path / "models"
    root.mkdir()
    (root / "renamed.gguf").write_bytes(b"HGN1" + b"c" * 60)
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    (m,) = registry.list()
    assert m.provider == "halogen"
    assert m.backends == ["halogen"]
    assert "halogen" in m.tags
    assert m.metadata["detection_confidence"] == "high"


def test_scan_registers_an_hgn_named_gguf_as_a_llama_row(
    tmp_path: Path, registry: ModelRegistry
) -> None:
    root = tmp_path / "models"
    root.mkdir()
    write_gguf(root / "renamed.hgn", "llama")
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    (m,) = registry.list()
    assert m.provider == "llama-server"
    assert "halogen" not in m.tags


def test_scan_reads_no_gguf_header_for_an_ordinary_gguf(
    tmp_path: Path, registry: ModelRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four bytes per candidate is the whole cost: the walk may meet thousands of files."""
    root = tmp_path / "models"
    root.mkdir()
    (root / "Qwen3-4B-Q4_K_M.gguf").write_bytes(b"GGUF" + b"x" * 124)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("detect() reads the GGUF header")

    monkeypatch.setattr("hal0.registry.discover.detect", boom)
    scan_and_register(registry, ModelsConfig(roots=[str(root)]))
    (m,) = registry.list()
    assert m.provider == "llama-server"


def test_is_skippable_drops_halogen_companions() -> None:
    from hal0.registry.discover import is_skippable

    assert is_skippable(Path("/m/qwen38-flash-next-ngram.hgn"))
    assert is_skippable(Path("/m/qwen38-flash-next-mtp.hgn"))
    assert not is_skippable(Path("/m/qwen38-flash-next-ht43.hgn"))


# ── #4329: the automatic scan keeps to the model roots ─────────────────────


def _outside_gguf(tmp_path: Path) -> Path:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = outside / "leak-q4_k_m.gguf"
    target.write_bytes(b"\x00" * 64)
    return target


def test_find_candidates_takes_a_link_whose_target_is_under_a_root(tmp_path: Path) -> None:
    root = tmp_path / "models"
    (root / "real").mkdir(parents=True)
    (root / "real" / "inside-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    (root / "alias-q4_k_m.gguf").symlink_to(root / "real" / "inside-q4_k_m.gguf")
    paths = {
        Path(c.path).resolve()
        for c in find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    }
    assert (root / "real" / "inside-q4_k_m.gguf").resolve() in paths


def test_find_candidates_leaves_out_a_link_that_leads_out_of_every_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link is named in ``skipped`` and its target is never opened."""
    import os

    target = _outside_gguf(tmp_path)
    root = tmp_path / "models"
    root.mkdir()
    (root / "leak-q4_k_m.gguf").symlink_to(target)
    opened: list[str] = []
    real_open = os.open

    def spy_open(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        opened.append(os.path.realpath(os.fspath(path)))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    skipped: list[dict] = []
    found = find_candidates(roots=[root], extensions=[".gguf"], known_paths=set(), skipped=skipped)
    assert all(Path(c.path).resolve() != target.resolve() for c in found)
    assert {"path": str(root / "leak-q4_k_m.gguf"), "reason": "outside_model_roots"} in skipped
    assert str(target.resolve()) not in opened


def test_find_candidates_still_does_not_enter_a_linked_directory(tmp_path: Path) -> None:
    target = _outside_gguf(tmp_path)
    root = tmp_path / "models"
    root.mkdir()
    (root / "linked-dir").symlink_to(target.parent, target_is_directory=True)
    assert all(
        Path(c.path).resolve() != target.resolve()
        for c in find_candidates(roots=[root], extensions=[".gguf"], known_paths=set())
    )
