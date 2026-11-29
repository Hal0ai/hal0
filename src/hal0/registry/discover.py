"""Model discovery — scan filesystem roots and auto-register found models.

The scanner walks each configured root (see :class:`hal0.config.schema.ModelsConfig`)
and looks for files matching ``ModelsConfig.file_extensions``.  Each
candidate is normalised, fingerprinted against the curated catalogue by
filename, and registered with the :class:`hal0.registry.store.ModelRegistry`
unless an entry already points at the same path.

This is the manual ``POST /api/models/scan`` path AND the startup
auto-scan in :func:`hal0.api.lifespan` — both share
:func:`scan_and_register`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hal0.comfyui.paths import is_under_models_root
from hal0.config.paths import inside_model_roots, model_roots
from hal0.config.schema import ModelsConfig
from hal0.model_meta import capability_from_filename, derive_model_provider
from hal0.registry import tombstones
from hal0.registry.curated import CURATED_MODELS, CuratedModel
from hal0.registry.detect import (
    detect,
    detection_metadata,
    halogen_registration,
    has_hgn_magic,
    is_halogen_companion,
    unsupported_moonshine_layout,
)
from hal0.registry.drafters import DrafterInfo, classify_drafter, draft_fit_errors
from hal0.registry.fileset import SHARD_RE
from hal0.registry.gguf_header import read_gguf_header
from hal0.registry.model import Model
from hal0.registry.store import ModelAlreadyExists, ModelRegistry

log = logging.getLogger(__name__)

#: Serialises a scan with a model delete (ADR-0026). The delete removes the
#: row, cleans up files and writes tombstones while holding it; without it a
#: scan landing between the row removal and the tombstone re-registers the
#: file, and the cleanup then treats the new row as a sharing owner.
SCAN_DELETE_LOCK = threading.Lock()

# Soft budget — beyond this the scan returns what it has and logs a warning.
_SCAN_BUDGET_SECONDS = 30.0

# Directory names whose contents are always skipped (vision projectors,
# tokenizer assets, training checkpoints — none of those are standalone
# models the dispatcher can route to). Also skip:
#   - HuggingFace cache internals (`blobs` holds hash-named binary blobs;
#     `snapshots/<rev>/<file>` symlinks into them are followed instead).
#   - ComfyUI accessory model directories — the .safetensors there are
#     auxiliary components (VAEs, text encoders, control nets) used by
#     a full image-gen workflow, not standalone models the dispatcher
#     can route to. ComfyUI's own tree is excluded by path (see
#     :func:`is_comfyui_asset`); these names also keep diffusers snapshots
#     and third-party ComfyUI trees under a scan root out of the chat list.
_SKIP_DIR_NAMES = frozenset(
    {
        "mmproj",
        ".git",
        "__pycache__",
        "blobs",
        # HF cache "this file doesn't exist on remote" sentinel — 0-byte
        # markers that satisfy the existence check but aren't real files.
        ".no_exist",
        # ComfyUI accessory components — pulled in via an image-gen
        # workflow, not standalone loadable models.
        "vae",
        "vae_approx",
        "clip",
        "clip_vision",
        "controlnet",
        "embeddings",
        "loras",
        "text_encoders",
        "upscale_models",
        "diffusion_models",
        "comfyui-nodes",
        # ComfyUI custom-node checkouts bundle their own detector / helper
        # weights; those are node assets, never routable chat models.
        "custom_nodes",
        "comfyui-user",
        # vibevoice / moonshine model assets live under voices/; those
        # are managed by their respective slot providers, not by the
        # generic dispatcher.
        "voices",
    }
)

# A filename whose stem is a long pure-hex string is almost always an
# HF cache blob (and the symlink that references it lives under
# snapshots/ with a real name). We deduplicate via symlink resolution
# upstream of this filter; this is a belt-and-suspenders fallback.
_HEX_BLOB_RE = re.compile(r"^[0-9a-f]{32,}$")

# HF Transformers multi-file shard pattern (e.g. model-00001-of-00003.safetensors).
#
# ML-2 (plan §7.1c a4 / seam S11): this used to be a LOCAL, stem-only pattern
# (``^.+-\d{5}-of-\d{5}$``) whose only use was dropping every shard on sight
# — a sharded model was invisible to auto-scan. ``SHARD_RE`` is now the
# SINGLE shared definition (:mod:`hal0.registry.fileset`), matched against
# the full filename (incl. extension). ``find_candidates`` below groups a
# complete shard set into ONE candidate (shard-1 as the entry point) instead
# of dropping every part; ``_is_skippable`` still recognises individual shard
# filenames (for callers that want "is this independently interesting",
# e.g. the scan-preview per-file listing) but no longer means every shard is
# silently discarded from registration — that grouping happens upstream of
# this check, in ``find_candidates``.


# ── Candidate dataclass ───────────────────────────────────────────────────


@dataclass
class CandidateModel:
    """One discovered file ready for registry registration."""

    path: Path
    size_bytes: int
    suggested_id: str
    curated_match: CuratedModel | None
    capability_guess: str
    # Resolved path to a multimodal projector (mmproj) GGUF sidecar that sits
    # in the same directory, or None. Associated post-walk by find_candidates.
    mmproj: Path | None = None
    # Resolved path to a speculative-decoding drafter GGUF that sits in the
    # same directory and fits this model (ADR-0031 §4 Scan), or None.
    draft: Path | None = None
    # Ordered list of sibling shard paths (INCLUDING `path` itself as
    # shard-1/entry point) when this candidate is a multi-shard model
    # (plan §7.1c a4 — discover groups instead of dropping). None for an
    # ordinary single-file candidate.
    shards: list[Path] | None = None


# ── helpers ───────────────────────────────────────────────────────────────


def _normalise_id(stem: str) -> str:
    """Turn a basename stem into a registry-friendly id."""
    lowered = stem.lower()
    replaced = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    collapsed = re.sub(r"-+", "-", replaced)
    return collapsed or "model"


def _guess_capability(filename: str) -> str:
    """Best-effort capability inference from the filename.

    Delegates to the single shared token table in
    :func:`hal0.model_meta.capability_from_filename` (MR-3) so the auto-scan,
    single-file detect, and ``classify`` heuristics can no longer drift.
    Reranker filenames now yield ``rerank`` instead of the old ``chat``
    default. ``chat`` remains the default for unrecognised filenames — the
    #940 backstop contract ``SlotManager._fallback_local_model`` relies on.
    """
    return capability_from_filename(filename) or "chat"


def _match_curated(filename: str) -> CuratedModel | None:
    """Return the curated entry whose ``hf_file`` equals ``filename``."""
    base = Path(filename).name
    for entry in CURATED_MODELS:
        if entry.hf_file == base:
            return entry
    return None


def _is_mmproj_sidecar(p: Path) -> bool:
    """True for a multimodal-projector (mmproj) sidecar file.

    Matched by filename rather than suffix: the real artifact is named
    ``mmproj-F32.mmproj`` and ``.mmproj`` is not one of the configured model
    ``file_extensions``, so an extension check would miss it.
    """
    return "mmproj" in p.name.lower()


#: Drafter variants, best first (ADR-0031 §3). Scan pairs the best fitting one.
_DRAFTER_ORDER = ("lilicorr", "dflash2", "dspark", "dflash", "eagle3", "mtp")


@dataclass
class _DrafterFile:
    """A drafter found by the walk, before it is paired with a target."""

    path: Path
    info: DrafterInfo | None  # None: the name says drafter, the header is unreadable

    @property
    def rank(self) -> int:
        variant = self.info.variant if self.info else "mtp"
        return _DRAFTER_ORDER.index(variant) if variant in _DRAFTER_ORDER else len(_DRAFTER_ORDER)


def _scan_drafter(naming_source: Path, resolved: Path) -> _DrafterFile | None:
    """``_DrafterFile`` if ``resolved`` is a header-identified drafter.

    A ``dflash`` / ``eagle3`` architecture is a drafter whatever it is named.
    An ``mtp`` layout also appears inside ordinary targets that carry their own
    next-n layers, so it counts only for a file named ``mtp-*``. A classic
    ``simple`` drafter is a model in its own right and is never auto-paired.
    A name hint alone (header unreadable) still keeps the file from being
    registered as a model.
    """
    from hal0.upstreams.huggingface import drafter_hint_from_name

    kind_hint, _ = drafter_hint_from_name(naming_source.name)
    header = read_gguf_header(resolved) if resolved.suffix.lower() == ".gguf" else None
    info = classify_drafter(header) if header else None
    if info is not None:
        if info.kind in ("dflash", "eagle3") or (info.kind == "mtp" and kind_hint == "mtp"):
            return _DrafterFile(resolved, info)
        return None
    if header is None and kind_hint is not None:
        return _DrafterFile(resolved, None)
    return None


def _pair_drafters(
    out: list[CandidateModel],
    drafters_by_dir: dict[Path, list[_DrafterFile]],
    skipped: list[dict] | None,
    registered: list[tuple[str, Path]] | None = None,
    registered_pairs: list[tuple[str, Path]] | None = None,
    occupied: list[Path] | None = None,
) -> None:
    """Pair each directory's best fitting drafter onto its models.

    ``occupied`` are registered models that already have a drafter: they are
    targets (so a spare drafter is ``drafter_unpaired`` / ``drafter_mismatch``,
    not ``drafter_without_target``) but take no second pairing.

    Targets are the new candidates in ``out`` and the already-registered
    models in ``registered`` (``(model_id, path)`` of rows with no drafter);
    a registered model's pairing lands in ``registered_pairs``.
    """
    registered = registered or []
    for directory, drafters in drafters_by_dir.items():
        cands = [c for c in out if c.path.parent == directory]
        regs = [(mid, p) for mid, p in registered if p.parent == directory]
        paired: set[Path] = set()
        fitting: set[Path] = set()
        busy = [p for p in (occupied or []) if p.parent == directory]
        targets: list[tuple[Path, str | None, CandidateModel | None]] = [
            (c.path, None, c) for c in cands
        ] + [(p, mid, None) for mid, p in regs]
        for path, model_id, cand in targets:
            header = read_gguf_header(path)
            if header is None:
                continue
            fits = [
                d for d in drafters if d.info is not None and not draft_fit_errors(header, d.info)
            ]
            fitting.update(d.path for d in fits)
            if not fits:
                continue
            best = min(fits, key=lambda d: (d.rank, d.path.name))
            paired.add(best.path)
            if cand is not None:
                cand.draft = best.path
            elif registered_pairs is not None and model_id is not None:
                registered_pairs.append((model_id, best.path))
        for path in busy:
            header = read_gguf_header(path)
            if header is not None:
                fitting.update(
                    d.path
                    for d in drafters
                    if d.info is not None and not draft_fit_errors(header, d.info)
                )
        for d in sorted(drafters, key=lambda d: d.path.name):
            if d.path in paired or skipped is None:
                continue
            if d.info is None:
                reason = "drafter_unreadable"
            elif not targets and not busy:
                reason = "drafter_without_target"
            elif d.path in fitting:
                reason = "drafter_unpaired"
            else:
                reason = "drafter_mismatch"
            skipped.append({"path": str(d.path), "reason": reason})


def preview_drafter_pairing(
    registry: ModelRegistry | None,
    rows: list[dict[str, Any]],
    drafters: list[_DrafterFile],
) -> tuple[list[dict], list[dict], list[dict]]:
    """``(skipped, paired_drafts, drafter_rows)`` for the scan preview.

    ``rows`` are preview rows (``resolved_path``); ``drafters`` the drafter
    files the preview walk set aside. A drafter fitting a new row also sets
    that row's ``draft``. ``drafter_rows`` are non-selectable
    (``role="draft"``) rows carrying ``pairs_with`` (the model row's path, or
    the registered model's id) or the skipped ``reason``. No writes.
    """
    by_dir: dict[Path, list[_DrafterFile]] = {}
    for d in drafters:
        by_dir.setdefault(d.path.parent, []).append(d)
    cands = [
        CandidateModel(
            path=Path(r["resolved_path"]),
            size_bytes=0,
            suggested_id="",
            curated_match=None,
            capability_guess="",
        )
        for r in rows
    ]
    registered: list[tuple[str, Path]] = []
    if registry is not None:
        for m in registry.list():
            if not m.draft and m.path.lower().endswith(".gguf"):
                with contextlib.suppress(OSError):
                    registered.append((m.id, Path(m.path).resolve()))
    skipped: list[dict] = []
    pairs: list[tuple[str, Path]] = []
    _pair_drafters(cands, by_dir, skipped, registered, pairs)
    partner: dict[Path, str] = {}
    for row, cand in zip(rows, cands, strict=True):
        if cand.draft is not None:
            row["draft"] = str(cand.draft)
            partner.setdefault(cand.draft, row["path"])
    for mid, p in pairs:
        partner.setdefault(p, mid)
    reasons = {item["path"]: item["reason"] for item in skipped}
    drafter_rows: list[dict] = []
    for d in sorted(drafters, key=lambda d: str(d.path)):
        with contextlib.suppress(OSError):
            size = d.path.stat().st_size
            drafter_rows.append(
                {
                    "path": str(d.path),
                    "resolved_path": str(d.path),
                    "size_bytes": size,
                    "suggested_backends": [],
                    "suggested_capabilities": [],
                    "context_length": None,
                    "confidence": "high" if d.info else "low",
                    "suggested_name": d.path.stem,
                    "kind": "drafter",
                    "role": "draft",
                    "draft_kind": d.info.kind if d.info else None,
                    "variant": d.info.variant if d.info else None,
                    "pairs_with": partner.get(d.path),
                    "reason": reasons.get(str(d.path)),
                    "raw_hints": {},
                }
            )
    return skipped, [{"model_id": mid, "draft": str(p)} for mid, p in pairs], drafter_rows


def draft_facts(draft: Path) -> tuple[str, dict[str, Any]] | None:
    """``(draft_kind, metadata["draft"])`` read from a drafter file's header."""
    info = classify_drafter(read_gguf_header(draft) or {})
    if info is None:
        return None
    meta = info.as_metadata()
    with contextlib.suppress(OSError):
        meta["size_bytes"] = draft.stat().st_size
    return info.kind, meta


def pair_registered_drafter(registry: ModelRegistry, model_id: str, draft: Path) -> bool:
    """Pair ``draft`` onto an already-registered model (row + ``model_file``)."""
    facts = draft_facts(draft)
    if facts is None:
        return False
    kind, meta = facts
    model = registry.get(model_id)
    registry.update(
        model_id,
        {
            "draft": str(draft),
            "draft_kind": kind,
            "metadata": {**model.metadata, "draft": meta},
        },
    )
    db_path = getattr(registry, "db_path", None)
    if db_path is not None:
        from hal0.db import repository
        from hal0.db.connection import connect, tx

        try:
            with connect(db_path) as conn, tx(conn):
                repository.insert_model_file(
                    conn,
                    model_id=model_id,
                    rel=draft.name,
                    dest=str(draft),
                    size_bytes=meta.get("size_bytes"),
                    role="draft",
                    shard_index=None,
                )
        except Exception:
            log.warning(
                "discover.draft_model_file_write_failed model_id=%s", model_id, exc_info=True
            )
    return True


def _shard_key(p: Path) -> tuple[str, str, str] | None:
    """Return the ``(dir, stem, total)`` grouping key for a shard file, else ``None``.

    Matched against ``p.name`` (the shared :data:`SHARD_RE` includes the
    extension) — the positive twin of the skip check below: this decides
    which files belong to the SAME shard set so ``find_candidates`` can
    group them into one candidate instead of dropping them.
    """
    m = SHARD_RE.match(p.name)
    if not m:
        return None
    return (str(p.parent), m.group("stem"), m.group("tot"))


def _shard_index(p: Path) -> int | None:
    """Return the 1-based shard index encoded in ``p``'s filename, or ``None``."""
    m = SHARD_RE.match(p.name)
    return int(m.group("idx")) if m else None


def _is_skippable(p: Path) -> bool:
    """Skip dotfiles, .tmp partials, hash-only blob names, shards, accessory dirs.

    A shard file is still flagged here (for callers wanting "is this
    independently interesting", e.g. the scan-preview per-file listing) —
    but ``find_candidates`` intercepts complete shard SETS earlier and
    surfaces them as one grouped candidate (plan §7.1c a4); this check no
    longer means "silently discarded forever" the way it used to.
    """
    name = p.name
    if name.startswith("."):
        return True
    if name.endswith(".tmp"):
        return True
    if "mmproj" in name.lower():
        return True
    # Halogen companions (ngram table, vision sidecar, mtp head, overlay) sit
    # beside a checkpoint and are found by the engine by name; only the
    # checkpoint is a model. Checked ahead of the drafter pairing, which would
    # otherwise take "-mtp.hgn" for a drafter.
    if is_halogen_companion(name):
        return True
    if _HEX_BLOB_RE.match(p.stem):
        return True
    if SHARD_RE.match(name):
        return True
    return any(part in _SKIP_DIR_NAMES for part in p.parts)


# ── public API ────────────────────────────────────────────────────────────


def find_candidates(
    roots: list[str | Path],
    extensions: list[str],
    known_paths: set[str],
    ignored_paths: set[str] | None = None,
    known_inodes: set[tuple[int, int]] | None = None,
    skipped: list[dict] | None = None,
    unpaired_models: list[tuple[str, Path]] | None = None,
    registered_pairs: list[tuple[str, Path]] | None = None,
    paired_models: list[Path] | None = None,
) -> list[CandidateModel]:
    """Walk each root and return :class:`CandidateModel`s not already registered.

    A speculative-decoding drafter (ADR-0031 §4 Scan) is never a candidate: a
    fitting one in a model's directory rides on ``CandidateModel.draft`` and
    the rest are appended to ``skipped`` (``{"path", "reason"}``) as
    ``drafter_without_target``, ``drafter_mismatch`` or ``drafter_unpaired``.
    ``unpaired_models`` are registered ``(id, resolved path)`` rows with no
    drafter: a fitting drafter beside one is reported in ``registered_pairs``
    for the caller to apply.

    Files whose absolute path is in ``known_paths`` are skipped silently
    so a re-scan after a manual registry add doesn't fight itself. The
    walk is case-insensitive on extension to handle ``.GGUF`` vs ``.gguf``.

    ``ignored_paths`` are tombstoned resolved paths
    (:mod:`hal0.registry.tombstones`): a file at or below one is never a
    candidate, so a model deleted with its files kept does not reappear.
    Any directory BELOW a root whose name starts with ``.`` is skipped
    (``.Trash-1000/``, ``.cache/``…); the root itself may live under a dot
    directory.

    ``known_inodes`` are ``(st_dev, st_ino)`` pairs of already-registered
    files: a hardlinked copy of a registered model (the same bytes under a
    second name, e.g. an HF-cache blob beside a store copy) is not a new
    candidate.
    """
    ignored = ignored_paths or set()
    inodes = known_inodes or set()
    exts = {e.lower() for e in extensions}
    seen: set[Path] = set()
    out: list[CandidateModel] = []
    # Resolved directory → resolved mmproj sidecar path. Collected during the
    # walk and associated with sibling candidates once the walk completes, so
    # ordering (sidecar before or after its model) doesn't matter.
    mmproj_by_dir: dict[Path, Path] = {}
    # Shard grouping key -> {shard_index: resolved path}. Populated during
    # the walk (plan §7.1c a4); closed out into ONE CandidateModel per
    # complete group (shard-1 present) after the walk, instead of the old
    # "drop every shard" behaviour. An incomplete group (no shard-1 seen)
    # is silently dropped, same as before.
    shard_groups: dict[tuple[str, str, str], dict[int, Path]] = {}
    shard_names: dict[tuple[str, str, str], Path] = {}
    drafters_by_dir: dict[Path, list[_DrafterFile]] = {}
    started = time.monotonic()
    # A walked file counts only when its real path lies under a model root
    # (#4329): the configured ones and the roots this scan walks. The walk
    # does not enter linked directories, but it does yield linked files.
    allowed_roots = [*model_roots(), *(str(Path(r).expanduser()) for r in roots)]
    for root in roots:
        root_path = Path(root).expanduser()
        if not root_path.exists() or not root_path.is_dir():
            continue
        for candidate in _walk_files(root_path, ignored):
            if time.monotonic() - started > _SCAN_BUDGET_SECONDS:
                log.warning(
                    "discover.budget_exceeded after=%.1fs roots=%s — returning partial results",
                    time.monotonic() - started,
                    [str(r) for r in roots],
                )
                return out
            # Before anything reads the file: a link that leads out of every
            # model root is left out, and only resolving it is looked up.
            if inside_model_roots(candidate, allowed_roots) is None:
                if skipped is not None:
                    skipped.append({"path": str(candidate), "reason": "outside_model_roots"})
                continue
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            # Record mmproj sidecars for association, then skip them so they
            # never become standalone routable candidates. Done before the
            # generic skip rule (which also drops mmproj) and before the
            # extension check (the real sidecar's .mmproj suffix isn't listed).
            if _is_mmproj_sidecar(candidate):
                try:
                    mmproj_abs = candidate.resolve()
                except OSError:
                    mmproj_abs = candidate
                # A tombstoned sidecar stays ignored: attaching it to a sibling
                # would hand the file back to a model (and to its later delete).
                if not tombstones.is_tombstoned(mmproj_abs, ignored):
                    mmproj_by_dir.setdefault(mmproj_abs.parent, mmproj_abs)
                continue
            # Shard grouping (plan §7.1c a4): bucket by (dir, stem, total)
            # instead of falling into the generic skip rule below, which
            # would drop it unconditionally. The group is closed out (or
            # dropped, if incomplete) after the walk finishes.
            shard_key = _shard_key(candidate)
            if shard_key is not None:
                if candidate.suffix.lower() not in exts:
                    continue
                # Honour the skip dirs here too (#2443): a complete shard
                # set bundled in e.g. ``custom_nodes/`` must not group into
                # a chat candidate. Check the UN-resolved path — HF snapshot
                # shards resolve into ``blobs/``, which is itself skip-listed —
                # and only the dirs BELOW the scan root, so a root such as
                # ``/data/embeddings/models`` still registers its shard sets.
                if _under_skip_dir(candidate, root_path):
                    continue
                try:
                    shard_abs = candidate.resolve()
                except OSError:
                    shard_abs = candidate
                # A symlink farm over ComfyUI's tree: the walk never entered it.
                if shard_abs != candidate and is_comfyui_asset(shard_abs):
                    continue
                idx = _shard_index(candidate)
                if idx is not None:
                    shard_groups.setdefault(shard_key, {})[idx] = shard_abs
                    if idx == 1:
                        # Name from the walked path, not the resolved one:
                        # an HF snapshot shard resolves to a hash-named blob.
                        shard_names[shard_key] = candidate
                continue
            if _is_skippable(candidate):
                continue
            if candidate.suffix.lower() not in exts:
                continue
            # Streaming Moonshine .ort files are never registered: the runner
            # cannot load them (surfaced in ``skipped`` for the operator).
            if unsupported_moonshine_layout(candidate):
                if skipped is not None:
                    skipped.append(
                        {"path": str(candidate), "reason": "unsupported_moonshine_layout"}
                    )
                continue
            abs_path = candidate.resolve()
            # A symlink into ComfyUI's tree: the walk never entered it.
            if abs_path != candidate and is_comfyui_asset(abs_path):
                continue
            # Re-check on the resolved path so HF snapshot symlinks that
            # point into a `/blobs/<sha>` cache get skipped — their suffix
            # check passes (the symlink name has the right extension) but
            # the resolved target has no extension and a hex-blob stem.
            if _is_skippable(abs_path):
                continue
            if str(abs_path) in known_paths:
                continue
            if tombstones.is_tombstoned(abs_path, ignored):
                continue
            if abs_path in seen:
                continue
            seen.add(abs_path)
            try:
                st = abs_path.stat()
            except OSError:
                size = 0
            else:
                if (st.st_dev, st.st_ino) in inodes:
                    continue
                size = st.st_size
            drafter = _scan_drafter(candidate, abs_path)
            if drafter is not None:
                drafters_by_dir.setdefault(abs_path.parent, []).append(drafter)
                continue
            # Prefer the symlink filename for id derivation + curated
            # match: the resolved blob is hash-named, but the snapshot
            # symlink carries the human-meaningful name.
            naming_source = candidate
            out.append(
                CandidateModel(
                    path=abs_path,
                    size_bytes=size,
                    suggested_id=_normalise_id(naming_source.stem),
                    curated_match=_match_curated(naming_source.name),
                    capability_guess=_guess_capability(naming_source.name),
                )
            )
    # Close out shard groups (plan §7.1c a4): a COMPLETE group (shard-1
    # present) becomes one candidate keyed off shard-1, aggregate size, and
    # the full ordered sibling list. An incomplete group (shard-1 missing —
    # e.g. only shards 2-3 of a 3-part set landed) is dropped entirely, same
    # as the old behaviour, since llama-server can't load a set missing its
    # entry point. Already-registered groups are filtered by shard-1's path,
    # mirroring the single-file `known_paths` check above.
    for key, idx_map in shard_groups.items():
        if 1 not in idx_map:
            continue
        ordered = [idx_map[i] for i in sorted(idx_map)]
        entry_path = ordered[0]
        if str(entry_path) in known_paths or entry_path in seen:
            continue
        if any(tombstones.is_tombstoned(sp, ignored) for sp in ordered):
            continue
        if _inode(entry_path) in inodes:
            continue
        seen.add(entry_path)
        total_size = 0
        for shard_path in ordered:
            try:
                total_size += shard_path.stat().st_size
            except OSError:
                continue
        naming_source = shard_names.get(key, entry_path)
        out.append(
            CandidateModel(
                path=entry_path,
                size_bytes=total_size,
                suggested_id=_normalise_id(naming_source.stem),
                curated_match=_match_curated(naming_source.name),
                capability_guess=_guess_capability(naming_source.name),
                shards=ordered,
            )
        )
    # Associate each sidecar with sibling main models in the same directory.
    for cand in out:
        sidecar = mmproj_by_dir.get(cand.path.parent)
        if sidecar is not None:
            cand.mmproj = sidecar
    _pair_drafters(out, drafters_by_dir, skipped, unpaired_models, registered_pairs, paired_models)
    return out


def register_candidate(registry: ModelRegistry, candidate: CandidateModel) -> Model:
    """Build a :class:`Model` from ``candidate`` and add it to ``registry``."""
    curated = candidate.curated_match
    # A halogen checkpoint is classified by its magic bytes and the companions
    # beside it (four bytes and one directory listing, so cheap even in a walk
    # that reads no GGUF header), then registered like add-from-path does. The
    # magic is read whatever the name, so a .gguf-named HGN1 file is not a llama
    # row. ``.hgn`` still goes through ``detect``: a bad-magic one is a low
    # confidence halogen guess, and one that holds a GGUF is a llama model.
    claims_halogen = candidate.path.suffix.lower() == ".hgn" or has_hgn_magic(candidate.path)
    halogen = detect(candidate.path) if claims_halogen else None
    if halogen is not None and halogen.kind == "halogen":
        halogen_tags, halogen_meta = halogen_registration(halogen)
        model = Model(
            id=candidate.suggested_id,
            name=candidate.path.stem,
            path=str(candidate.path),
            size_bytes=candidate.size_bytes,
            capabilities=list(halogen.suggested_capabilities),
            backends=list(halogen.suggested_backends),
            provider=derive_model_provider(halogen.suggested_backends),
            tags=halogen_tags,
            metadata={**detection_metadata(halogen, source="auto-scan"), **halogen_meta},
        )
    elif curated is not None:
        model = Model(
            id=curated.id,
            name=curated.display_name,
            path=str(candidate.path),
            size_bytes=candidate.size_bytes,
            license=curated.license,
            capabilities=[curated.capability] if curated.capability else ["chat"],
            # Task 3: stamp provider on a NEW row — the tag-era backends list
            # stays empty, provider is the write-path source of truth.
            provider=derive_model_provider([]),
            hf_repo=curated.hf_repo,
            hf_filename=curated.hf_file,
            tags=list(curated.tags),
            metadata={"discovered": True, "source": "auto-scan"},
            # Curated arch id (§7.1d) — feeds the model↔runner arch
            # fit-check (hal0#2118). The auto-scan path deliberately reads
            # no GGUF header (it may walk thousands of files), so the
            # uncurated branch below leaves ``architecture`` unset; those
            # rows pick it up if re-registered via scan-commit/add-from-path.
            architecture=curated.architecture,
        )
    else:
        model = Model(
            id=candidate.suggested_id,
            name=candidate.path.stem,
            path=str(candidate.path),
            size_bytes=candidate.size_bytes,
            capabilities=[candidate.capability_guess],
            provider=derive_model_provider([]),
            metadata={"discovered": True, "source": "auto-scan"},
        )
    # Carry a discovered mmproj sidecar onto the model so the llama-server
    # provider can surface it as --mmproj. None when no sidecar was found.
    if candidate.mmproj is not None:
        model.mmproj = str(candidate.mmproj)
    # Carry a paired drafter the same way, with the facts read from its header.
    if candidate.draft is not None:
        facts = draft_facts(candidate.draft)
        if facts is not None:
            model.draft = str(candidate.draft)
            model.draft_kind = facts[0]
            model.metadata = {**model.metadata, "draft": facts[1]}
        else:
            log.warning("discover.draft_unclassified path=%s", candidate.draft)
    # Multi-shard group (plan §7.1c a4): the shard list rides in metadata as
    # the lossless fallback for any registry backend, plus a best-effort
    # `model_file` row per shard/mmproj on the SQLite backend (see
    # `_maybe_register_shard_files`).
    if candidate.shards:
        model.metadata = {**model.metadata, "shards": [str(p) for p in candidate.shards]}
    try:
        registry.add(model)
    except ModelAlreadyExists:
        # A concurrent scan or manual add already claimed this id — return
        # the existing entry without raising so the caller's "added" count
        # stays meaningful.
        return registry.get(model.id)
    _maybe_register_shard_files(registry, model, candidate)
    return model


def _maybe_register_shard_files(
    registry: ModelRegistry, model: Model, candidate: CandidateModel
) -> None:
    """Best-effort ``model_file`` rows for a discovered shard group.

    Only applies when ``registry`` is SQLite-backed (duck-typed via
    ``db_path`` — the public ``ModelRegistry`` name is bound to
    :class:`hal0.registry.sqlite_store.SqliteModelRegistry`). The historic
    TOML store has no such table; ``model.metadata["shards"]`` above is the
    lossless fallback for that path. Never raises — a `model_file` write
    failure must not undo the registry row that just committed.
    """
    db_path = getattr(registry, "db_path", None)
    if db_path is None or not (candidate.shards or candidate.draft):
        return
    from hal0.db import repository
    from hal0.db.connection import connect, tx

    total = len(candidate.shards or [])
    try:
        with connect(db_path) as conn, tx(conn):
            for idx, shard_path in enumerate(candidate.shards or [], start=1):
                try:
                    size = shard_path.stat().st_size
                except OSError:
                    size = None
                repository.insert_model_file(
                    conn,
                    model_id=model.id,
                    rel=shard_path.name,
                    dest=str(shard_path),
                    size_bytes=size,
                    role="shard" if total > 1 else "model",
                    shard_index=idx if total > 1 else None,
                )
            if candidate.mmproj is not None:
                try:
                    mm_size = candidate.mmproj.stat().st_size
                except OSError:
                    mm_size = None
                repository.insert_model_file(
                    conn,
                    model_id=model.id,
                    rel=candidate.mmproj.name,
                    dest=str(candidate.mmproj),
                    size_bytes=mm_size,
                    role="mmproj",
                    shard_index=None,
                )
            if model.draft:
                draft_path = Path(model.draft)
                try:
                    draft_size = draft_path.stat().st_size
                except OSError:
                    draft_size = None
                repository.insert_model_file(
                    conn,
                    model_id=model.id,
                    rel=draft_path.name,
                    dest=str(draft_path),
                    size_bytes=draft_size,
                    role="draft",
                    shard_index=None,
                )
    except Exception:
        log.warning("discover.shard_model_file_write_failed model_id=%s", model.id, exc_info=True)


def backfill_coordless(registry: ModelRegistry) -> list[str]:
    """Repair existing registry rows that have empty HF coordinates.

    A row auto-registered before its curated coords landed carries empty
    ``hf_repo``/``hf_filename`` (so it classifies "unresolvable" on stack
    import and can't be pulled by id). For each such row, match it against the
    curated catalogue by the on-disk filename and fill in
    ``hf_repo``/``hf_filename`` — plus ``name``/``tags`` when those are empty —
    from the curated entry. The model id is never changed.

    Returns the list of ids that were backfilled. Idempotent: a row that
    already carries both coordinates is left untouched, so a second call is a
    no-op.
    """
    repaired: list[str] = []
    for row in registry.list():
        if row.hf_repo and row.hf_filename:
            continue
        curated = _match_curated(Path(row.path).name)
        if curated is None:
            continue
        registry.update(
            row.id,
            {
                "hf_repo": row.hf_repo or curated.hf_repo,
                "hf_filename": row.hf_filename or curated.hf_file,
                "name": row.name or curated.display_name,
                "tags": row.tags or list(curated.tags),
            },
        )
        repaired.append(row.id)
    return repaired


#: Origin marker :func:`register_candidate` stamps on every row it writes.
#: Only rows carrying it are eligible for :func:`reconcile_skipped_auto_scan`;
#: scan-commit (``"scan"``), add-from-path, pulls and hand-added rows carry a
#: different source (or none) and are never touched.
_AUTO_SCAN_SOURCE = "auto-scan"

#: Skip dirs that mark a stored registry path as "would no longer be
#: discovered". ``blobs`` is excluded: an auto-scanned HF shard set stores
#: its RESOLVED shard-1 path, which legitimately lives under ``blobs/``.
_RECONCILE_DIR_NAMES = _SKIP_DIR_NAMES - {"blobs"}


def _under_skip_dir(path: Path, root: Path) -> bool:
    """True when a directory BETWEEN ``root`` and ``path`` is a skip dir.

    Skip-dir names only count below the scan root: a root such as
    ``/data/embeddings/models`` is not itself "under a skipped dir".
    ``path`` must be inside ``root``.
    """
    return any(part in _SKIP_DIR_NAMES for part in path.parent.relative_to(root).parts)


def is_comfyui_asset(path: Path) -> bool:
    """True when ``path`` is, or resolves into, ComfyUI's models tree.

    The tree belongs to the image catalog (``hal0.comfyui``), never the LLM
    registry. The rule is ``is_under_models_root`` and nothing else: no path
    substring, so a relocated or symlinked tree is recognised too. A path that
    cannot be resolved (a symlink loop, an unreadable parent) counts as outside.
    """
    try:
        return is_under_models_root(path)
    except (OSError, RuntimeError):
        return False


def _inode(path: Path) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of ``path``, or ``None`` if it cannot be stat'd."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _walk_files(root: Path, ignored: set[str] | None = None) -> Iterator[Path]:
    """Yield every file below ``root`` without descending into dot directories.

    ``os.walk`` lets the walk prune ``.Trash-1000/``, ``.cache/`` and similar
    trees in place, so they cost neither stats nor the scan budget. Only
    directories BELOW ``root`` are pruned: a root that itself sits under a
    dot directory (``~/.cache/models``) still scans. Symlinked directories
    are not followed, matching the old ``Path.rglob`` walk; symlinked files
    (HF ``snapshots/``) are yielded. The file name itself is covered by
    :func:`_is_skippable`. A directory at or below a tombstoned path
    (``ignored``) is pruned too, so a kept FLM/ONNX model tree costs nothing.
    ComfyUI's models tree is pruned at its first directory (the root included),
    so none of its files reach the mmproj and shard branches of the caller.
    """

    def _onerror(exc: OSError) -> None:
        log.warning("discover.walk_failed root=%s err=%s", root, exc)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_onerror):
        here = Path(dirpath)
        if is_comfyui_asset(here):
            dirnames.clear()
            continue
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and not (ignored and tombstones.is_tombstoned(os.path.realpath(here / d), ignored))
        ]
        for name in filenames:
            yield here / name


def _containing_roots(path: Path, roots: list[Path]) -> list[Path]:
    """The roots (as given, and resolved) that contain ``path``, deduped."""
    out: list[Path] = []
    for root in roots:
        forms = [root]
        with contextlib.suppress(OSError):
            forms.append(root.resolve())
        for form in forms:
            if form not in out and path.is_relative_to(form):
                out.append(form)
    return out


def reconcile_skipped_auto_scan(
    registry: ModelRegistry,
    *,
    roots: list[str | Path],
    protected_ids: set[str],
) -> dict:
    """Drop auto-scan rows whose stored path now sits under a skip dir.

    An older scan may have registered files the skip rules now exclude (e.g.
    a ComfyUI ``custom_nodes/`` asset registered as a chat LLM, #2443). The
    add pass never revisits them (their paths are in ``known_paths``) and
    :func:`prune_missing` only drops rows whose file is gone, so without
    this the bogus row survives every upgrade.

    A row is removed only if ALL hold: ``metadata["source"] == "auto-scan"``;
    its stored path is under at least one of ``roots``; relative to EVERY
    root containing it, a directory below that root is a skip dir (``blobs``
    excepted); and its id is not in ``protected_ids``. Rows outside every
    root are left alone. Protected matches are reported under ``referenced``
    instead, mirroring ``prune_missing``'s ``missing_referenced``. Returns
    ``{"removed": [...], "referenced": [...]}``.
    """
    root_paths = [Path(r).expanduser() for r in roots]
    removed: list[str] = []
    referenced: list[str] = []
    for m in registry.list():
        if not _is_reconcilable(m, root_paths):
            continue
        if m.id in protected_ids:
            log.warning(
                "discover.reconcile_kept_referenced id=%s path=%s — under a skipped dir "
                "but referenced by a slot/stack",
                m.id,
                m.path,
            )
            referenced.append(m.id)
            continue
        try:
            registry.remove(m.id)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.reconcile_remove_failed id=%s err=%s", m.id, exc)
            continue
        log.info("discover.reconcile_removed id=%s path=%s — under a skipped dir", m.id, m.path)
        removed.append(m.id)
    return {"removed": removed, "referenced": referenced}


def _is_reconcilable(m: Model, roots: list[Path]) -> bool:
    """True for an auto-scan row that every scan root containing it would now
    skip (a skip dir below that root, ``blobs`` excepted), or that sits in
    ComfyUI's models tree wherever the scan roots are: those files belong to
    the image catalog, and a relocated tree has no skip-dir name to match."""
    if (m.metadata or {}).get("source") != _AUTO_SCAN_SOURCE:
        return False
    path = Path(m.path)
    if is_comfyui_asset(path):
        return True
    containing = _containing_roots(path, roots)
    if not containing:
        return False
    return all(
        any(part in _RECONCILE_DIR_NAMES for part in path.parent.relative_to(root).parts)
        for root in containing
    )


def is_runtime_managed(m: Model) -> bool:
    """True for a row whose bytes a runtime manages, not hal0 (FLM).

    FLM rows (``metadata.runtime == "flm"`` or ``provider == "flm"``) record
    the FLM model directory as ``path``; FLM pulls and removes those files
    itself. Prune never drops them and model delete never removes their
    directory.
    """
    if (m.metadata or {}).get("runtime") == "flm":
        return True
    return getattr(m, "provider", None) == "flm"


def _root_is_live(root: Path) -> bool:
    """True when a missing file under ``root`` can be trusted as deleted.

    * non-empty → live.
    * empty and a mount point (``os.path.ismount``) → live: the share IS
      mounted, it just holds nothing now.
    * empty and not a mount point, or absent → not live. That is what an
      unmounted NFS share looks like (its mount point is an empty local
      directory), so every row under it is "unknown", not "gone".

    Trade-off: an ordinary local root whose last model file was removed by
    hand is also empty and not a mount point, so its ghost row is kept as
    ``missing_unverified`` until the root holds something again or the row
    is deleted explicitly (ADR-0026).
    """
    try:
        with os.scandir(root) as it:
            if any(True for _ in it):
                return True
    except OSError:
        return False
    try:
        return os.path.ismount(root)
    except OSError:
        return False


def _missing_is_trustworthy(path: Path, roots: list[Path], live: dict[Path, bool]) -> bool:
    """Whether a missing ``path`` really means "deleted", not "not mounted".

    Under a scan root, the root must be live (:func:`_root_is_live`). Outside
    every root, the file's parent directory must still exist.
    """
    containing = [r for r in roots if path.is_relative_to(r)]
    if containing:
        for root in containing:
            if root not in live:
                live[root] = _root_is_live(root)
        return all(live[r] for r in containing)
    try:
        return path.parent.is_dir()
    except OSError:
        return False


def miss_checker(roots: list[str | Path]) -> Callable[[str | Path], bool]:
    """A predicate: may a missing ``path`` under ``roots`` be trusted as deleted?

    Wraps :func:`_missing_is_trustworthy` with resolved roots and a per-root
    liveness cache. :func:`prune_missing` and the prune preview
    (``models_service.missing_registry_rows``) share it, so the preview
    lists exactly what a prune would remove.
    """
    root_paths: list[Path] = []
    for r in roots:
        rp = Path(r).expanduser()
        with contextlib.suppress(OSError):
            rp = rp.resolve()
        root_paths.append(rp)
    live: dict[Path, bool] = {}

    def check(path: str | Path) -> bool:
        p = Path(path).expanduser()
        with contextlib.suppress(OSError):
            p = p.resolve()
        return _missing_is_trustworthy(p, root_paths, live)

    return check


def _prune_row(registry: ModelRegistry, model_id: str) -> None:
    """Remove one pruned row and release its ``store_blob`` references.

    The row's ``model_file`` rows cascade away with it; without the release
    the blob would stay positively referenced forever and
    :func:`hal0.registry.gc.prune_orphans` could never reclaim it. Same
    release an explicit delete does (ADR-0026). Best-effort.
    """
    from hal0.registry import gc

    db_path = getattr(registry, "db_path", None)
    refs: list[tuple[str, str]] = []
    if db_path is not None:
        try:
            refs = gc.model_blob_refs(db_path, model_id)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.prune_refs_read_failed id=%s err=%s", model_id, exc)
    try:
        registry.remove(model_id)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("discover.prune_remove_failed id=%s err=%s", model_id, exc)
        return
    if db_path is not None and refs:
        try:
            gc.release_blob_refs(db_path, refs, model_id=model_id)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.prune_release_failed id=%s err=%s", model_id, exc)


def prune_missing(
    registry: ModelRegistry,
    *,
    protected_ids: set[str],
    dry_run: bool = False,
    roots: list[str | Path] | None = None,
) -> dict:
    """Remove registry rows whose backing path no longer exists on disk.

    A row is pruned only if BOTH: its resolved path is missing AND its id is
    not in ``protected_ids`` (slot/stack-referenced ids). Protected-but-missing
    rows are returned under ``missing_referenced`` so callers can surface them
    as drift needing repair rather than silently deleting a referenced model.
    Rows of a runtime that manages its own files (FLM — see
    :func:`is_runtime_managed`) are never pruned: their ``path`` is the
    runtime's model directory, not a file hal0 owns, and they count as kept.

    When ``roots`` is given, a missing row is pruned only if the miss is
    trustworthy (:func:`_missing_is_trustworthy`): its scan root exists and
    is non-empty, or — outside every root — its parent directory exists. A
    row under an unmounted share is reported under ``missing_unverified``
    and kept.
    Returns {"pruned": [...], "missing_referenced": [...],
    "missing_unverified": [...], "kept": int}.
    """
    pruned: list[str] = []
    missing_referenced: list[str] = []
    missing_unverified: list[str] = []
    kept = 0
    trustworthy = miss_checker(roots or [])
    for m in registry.list():
        if is_runtime_managed(m):
            kept += 1
            continue
        # ``p.exists()`` is authoritative: do NOT special-case size_bytes==0
        # (that's stale metadata — the weights may well still be on disk).
        try:
            present = Path(m.path).exists()
        except OSError:
            present = False
        if present:
            kept += 1
            continue
        # Path is missing on disk.
        if m.id in protected_ids:
            # Referenced by a live slot or a stack — this is functional drift
            # that needs a repair, not a deletion. Report, never remove.
            missing_referenced.append(m.id)
            continue
        if roots is not None and not trustworthy(m.path):
            missing_unverified.append(m.id)
            continue
        pruned.append(m.id)
        if not dry_run:
            _prune_row(registry, m.id)
    return {
        "pruned": pruned,
        "missing_referenced": missing_referenced,
        "missing_unverified": missing_unverified,
        "kept": kept,
    }


def referenced_model_ids() -> set[str]:
    """Model ids referenced by any configured slot, stack, or hal0.toml field.

    Best-effort wrapper around :func:`_collect_referenced_model_ids` — each
    per-slot / per-stack / per-config load is wrapped so a single malformed
    config can't blow up the whole scan, and whatever loaded is returned.
    Callers that DELETE rows with this as protection on every boot should use
    the collector directly and act only when it reports ``complete``.
    """
    return _collect_referenced_model_ids()[0]


def _collect_referenced_model_ids() -> tuple[set[str], bool]:
    """``(ids, complete)`` — ``complete`` is False if any source failed to load.

    Union of: each slot's default model, capability child selections, every
    model id referenced by a stack (slot primaries + capability rows), and the
    hal0.toml fields that name a model id (``[brain_chat] model`` /
    ``tool_model``, ``[realtime] default_model`` / ``stt_model`` /
    ``tts_model``). Missing config files are not failures; a load that raises
    is.
    """
    ids: set[str] = set()
    complete = True

    # ── Slots (+ live capability child selections) ────────────────────────
    try:
        from hal0.config.loader import list_slots, load_slot_config

        for slot_name in list_slots():
            try:
                slot = load_slot_config(slot_name)
            except Exception as exc:  # pragma: no cover — defensive
                log.warning("discover.ref_slot_load_failed slot=%s err=%s", slot_name, exc)
                complete = False
                continue
            model_id = getattr(getattr(slot, "model", None), "default", "") or ""
            if model_id:
                ids.add(model_id)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("discover.ref_slots_failed err=%s", exc)
        complete = False

    # hal0.toml fields that name a model id directly.
    try:
        from hal0.config.loader import load_hal0_config

        hal0_cfg = load_hal0_config()
        brain = hal0_cfg.brain_chat
        rt = hal0_cfg.realtime
        for model_id in (
            brain.model,
            brain.tool_model,
            rt.default_model,
            rt.stt_model,
            rt.tts_model,
        ):
            if model_id:
                ids.add(model_id)
    except Exception as exc:
        log.warning("discover.ref_hal0_config_failed err=%s", exc)
        complete = False

    # Capability child selections (live [selections.<slot>.<child>] rows).
    try:
        from hal0.capabilities.config import load_capabilities_config

        cap_cfg = load_capabilities_config()
        for children in getattr(cap_cfg, "selections", {}).values():
            for sel in children.values():
                child_model = getattr(sel, "model", "") or ""
                if child_model:
                    ids.add(child_model)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("discover.ref_capabilities_failed err=%s", exc)
        complete = False

    # ── Stacks (slot primaries + capability rows) ─────────────────────────
    try:
        from hal0.stacks import StacksCatalog
        from hal0.stacks.portable import _referenced_model_ids

        for stack in StacksCatalog().list():
            try:
                # ResolvedStack duck-types StackConfig for _referenced_model_ids
                # (both expose ``.slots`` of StackSlotEntry).
                ids |= _referenced_model_ids(stack)
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "discover.ref_stack_failed stack=%s err=%s",
                    getattr(stack, "slug", "?"),
                    exc,
                )
                complete = False
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("discover.ref_stacks_failed err=%s", exc)
        complete = False

    return ids, complete


def scan_and_register(
    registry: ModelRegistry,
    cfg: ModelsConfig,
    *,
    prune: bool = False,
    protected_ids: set[str] | None = None,
) -> dict:
    """Discover candidates under ``cfg.roots`` and register the new ones.

    Returns a result dict shaped for both the API surface and the
    startup log line.

    When ``prune`` is True, also run :func:`prune_missing` BEFORE the add pass
    (so a file moved within a root re-registers under its id in the same
    scan) to drop registry rows whose backing file no longer exists — except
    rows in ``protected_ids`` (slot/stack-referenced), which are reported
    under ``missing_referenced`` for repair, and rows whose miss can't be
    trusted (empty/absent root), reported under ``missing_unverified``. The
    ``pruned`` / ``missing_referenced`` / ``missing_unverified`` keys are
    always present (``[]`` when ``prune`` is False) so the return shape is
    stable. The whole scan holds :data:`SCAN_DELETE_LOCK`.

    Every call also runs :func:`reconcile_skipped_auto_scan` first, so rows an
    older scan registered under a now-skipped dir are dropped (reported under
    ``reconciled``; protected matches under ``reconcile_referenced``). Its
    protection is ``protected_ids`` unioned with every slot/stack/hal0.toml
    reference, collected only if a row actually matches. If any reference
    source fails to load, reconcile is skipped for that scan rather than
    deleting with a partial protected set.
    """
    with SCAN_DELETE_LOCK:
        return _scan_and_register_locked(registry, cfg, prune=prune, protected_ids=protected_ids)


def _scan_and_register_locked(
    registry: ModelRegistry,
    cfg: ModelsConfig,
    *,
    prune: bool,
    protected_ids: set[str] | None,
) -> dict[str, Any]:
    # scan_roots() folds the effective store/pull_root into the declared roots
    # so a headless install (where --models-dir wrote pull_root but not roots)
    # still scans where the models actually are.
    roots = cfg.scan_roots()

    # Before the prune below, which would drop a row whose file only moved (#4206).
    relinked, relink_refused = _relink_moved_rows(registry, cfg, list(roots))

    reconciled: list[str] = []
    reconcile_referenced: list[str] = []
    root_paths = [Path(r).expanduser() for r in roots]
    if any(_is_reconcilable(m, root_paths) for m in registry.list()):
        ref_ids, complete = _collect_referenced_model_ids()
        if not complete:
            log.warning(
                "discover.reconcile_skipped — a slot/stack/config reference failed to "
                "load; not removing rows under skipped dirs this scan"
            )
        else:
            rec = reconcile_skipped_auto_scan(
                registry,
                roots=list(roots),
                protected_ids=ref_ids | (protected_ids or set()),
            )
            reconciled = rec["removed"]
            reconcile_referenced = rec["referenced"]

    # Prune BEFORE the add pass: a file moved within a root keeps its derived
    # id, so the stale row must go first or the new path is skipped as an
    # id_collision and the model is missing until the next scan.
    pruned: list[str] = []
    missing_referenced: list[str] = []
    missing_unverified: list[str] = []
    if prune:
        prune_result = prune_missing(
            registry,
            protected_ids=protected_ids or set(),
            dry_run=False,
            roots=list(roots),
        )
        pruned = prune_result["pruned"]
        missing_referenced = prune_result["missing_referenced"]
        missing_unverified = prune_result["missing_unverified"]
    # A row this scan removed is reported as removed (``pruned``, or
    # ``reconciled`` as under a skipped folder), not also as left to repair.
    removed = {*pruned, *reconciled}
    relink_refused = [left for left in relink_refused if left["id"] not in removed]
    _log_relink_refused(relink_refused)

    known_paths: set[str] = set()
    known_inodes: set[tuple[int, int]] = set()
    unpaired_models: list[tuple[str, Path]] = []
    paired_models: list[Path] = []
    for existing in registry.list():
        try:
            known_paths.add(str(Path(existing.path).resolve()))
        except OSError:
            known_paths.add(existing.path)
        known_paths.add(existing.path)
        if existing.draft:
            # A paired drafter is not a lone drafter on the next scan.
            known_paths.add(existing.draft)
            if existing.path.lower().endswith(".gguf"):
                with contextlib.suppress(OSError):
                    paired_models.append(Path(existing.path).resolve())
        elif existing.path.lower().endswith(".gguf"):
            with contextlib.suppress(OSError):
                unpaired_models.append((existing.id, Path(existing.path).resolve()))
        ino = _inode(Path(existing.path))
        if ino is not None:
            known_inodes.add(ino)

    drafter_skipped: list[dict] = []
    registered_pairs: list[tuple[str, Path]] = []
    candidates = find_candidates(
        roots=list(roots),
        extensions=list(cfg.file_extensions),
        known_paths=known_paths,
        ignored_paths=tombstones.load(),
        known_inodes=known_inodes,
        skipped=drafter_skipped,
        unpaired_models=unpaired_models,
        registered_pairs=registered_pairs,
        paired_models=paired_models,
    )
    paired_drafts: list[dict] = []
    for model_id, draft_path in registered_pairs:
        try:
            if pair_registered_drafter(registry, model_id, draft_path):
                paired_drafts.append({"model_id": model_id, "draft": str(draft_path)})
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.pair_draft_failed model=%s err=%s", model_id, exc)

    added: list[str] = []
    skipped: list[dict] = list(drafter_skipped)
    backfilled: list[str] = []

    # Backfill pass — repair EXISTING coord-less registry rows from the curated
    # catalogue. find_candidates() skips files already registered by path (they
    # are in known_paths), so a row auto-registered before the curated coords
    # landed never re-surfaces as a candidate. Match each coord-less row against
    # curated by its on-disk filename and fill hf_repo/hf_filename/name/tags.
    # Idempotent (a row with coords is left alone) and never changes the id.
    backfilled.extend(backfill_coordless(registry))

    from hal0.registry.detect import unsupported_gguf_contents, unsupported_quant

    for cand in candidates:
        existing_id = cand.curated_match.id if cand.curated_match else cand.suggested_id
        # Fork-only quants (ROCmFPX family, IU4, ActiveFPX) have no runner to
        # load them (ADR-0028); a scan never registers one. The resolved path
        # of an HF cache snapshot is a hash, so the symlink-derived id is
        # checked too, and the file's own tensor types catch a renamed build.
        fork_quant = unsupported_quant(None, cand.path.name, cand.suggested_id)
        for shard in [cand.path, *(cand.shards or [])]:
            if fork_quant is not None:
                break
            fork_quant = unsupported_gguf_contents(shard)
        if fork_quant is not None:
            skipped.append({"path": str(cand.path), "reason": f"unsupported_quant:{fork_quant}"})
            continue
        if registry.has(existing_id):
            existing = registry.get(existing_id)
            if existing.path == str(cand.path):
                skipped.append({"path": str(cand.path), "reason": "already_registered"})
                continue
            # Same id, different path — skip to avoid clobbering the
            # operator's hand-pinned location.
            skipped.append({"path": str(cand.path), "reason": f"id_collision:{existing_id}"})
            continue
        try:
            model = register_candidate(registry, cand)
            added.append(model.id)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.register_failed path=%s err=%s", cand.path, exc)
            skipped.append({"path": str(cand.path), "reason": f"register_failed:{exc}"})

    return {
        "added": added,
        "backfilled": backfilled,
        "paired_drafts": paired_drafts,
        "relinked": relinked,
        "relink_refused": relink_refused,
        "skipped": skipped,
        "scanned_roots": [str(r) for r in roots],
        "pruned": pruned,
        "missing_referenced": missing_referenced,
        "missing_unverified": missing_unverified,
        "reconciled": reconciled,
        "reconcile_referenced": reconcile_referenced,
    }


def _resolved(path: str | Path) -> str:
    try:
        return os.path.realpath(path)
    except OSError:  # pragma: no cover — defensive
        return str(path)


def _scan_would_skip(candidate: Path, root: Path, extensions: set[str], *, split: bool) -> bool:
    """Whether the scan would leave ``candidate`` alone: the rules of :func:`_is_skippable`.

    A split model's first part matches the shard pattern, which the scan
    groups into one candidate; for a split row that rule does not apply.
    """
    name = candidate.name
    if candidate.suffix.lower() not in extensions or is_comfyui_asset(candidate):
        return True
    if name.startswith(".") or name.endswith(".tmp") or "mmproj" in name.lower():
        return True
    if is_halogen_companion(name) or _HEX_BLOB_RE.match(candidate.stem):
        return True
    if SHARD_RE.match(name) and not split:
        return True
    rel = candidate.parent.relative_to(root).parts
    return any(part.startswith(".") or part in _SKIP_DIR_NAMES for part in rel)


def _moved_part(path: str, old_root: Path, root: Path) -> Path | None:
    """Where ``path``, below ``old_root``, would be below ``root``; ``None`` if not below it."""
    try:
        return root / Path(path).relative_to(old_root)
    except ValueError:
        return None


def _relink_refusal(
    row: Any, parts: list[str], new_parts: list[Path | None], records: list[dict[str, Any]]
) -> str | None:
    """Why the sizes do not prove ``new_parts`` are ``row``'s files, or ``None`` when they do.

    A pull keeps each file's size in its records; a model registered from a
    file on disk has none, and its own size is its model file's (a split
    model's: its parts' total). No size on record is no proof.
    """
    if any(p is None or not p.is_file() for p in new_parts):
        return "parts_missing"
    found = [p for p in new_parts if p is not None]
    by_dest = {r.get("dest"): r for r in records if r.get("dest")}
    sizes = [by_dest.get(part, {}).get("size_bytes") for part in parts]
    if all(sizes):
        same = all(f.stat().st_size == int(size) for f, size in zip(found, sizes, strict=True))
        return None if same else "size_differs"
    if any(r.get("role") in ("model", "shard") for r in records):
        return "size_unknown"  # a pulled model whose records do not name these files
    if not row.size_bytes:
        return "size_unknown"
    total = sum(f.stat().st_size for f in found)
    return None if total == row.size_bytes else "size_differs"


#: How many of the newest settings-change events a scan reads for the store
#: paths they name (#4206). Bounded: the activity log can be large.
_FORMER_STORE_EVENTS = 200


def former_stores(
    cfg: ModelsConfig, *, operator: str | None = None
) -> list[tuple[Path, list[str]]]:
    """The stores the setting named before the current one, each with where it came from.

    A row that lived under one of them is no guess to re-point (#4206). Sources,
    each checked as data, never trusted as it stands:

    * ``default_store``: hal0's own default model directory;
    * ``store_change_record``: the source and target in the persisted record
      of the last store change;
    * ``activity_log``: ``store`` and ``previous_store`` of the newest
      settings-change events (bounded; an unreadable log adds nothing);
    * ``operator``: a path the operator names (``hal0 model repoint --from``).

    A value is kept only as an absolute, normalised path that is neither the
    current store, an ancestor of it, nor ``/``. Logged once with its sources.
    """
    from hal0.activity import recent_event_data
    from hal0.config import paths as cfg_paths
    from hal0.registry.model_store import recorded_store_change

    candidates: list[tuple[str, str]] = []
    if operator is not None:
        candidates.append((operator, "operator"))
    else:
        candidates.append((str(cfg_paths.models_dir()), "default_store"))
        record = recorded_store_change() or {}
        for key in ("source", "target"):
            if isinstance(record.get(key), str):
                candidates.append((record[key], "store_change_record"))
        for data in recent_event_data("system.config_save", limit=_FORMER_STORE_EVENTS):
            for key in ("store", "previous_store"):
                if isinstance(data.get(key), str):
                    candidates.append((data[key], "activity_log"))
    current = cfg.effective_store()
    current_forms = {os.path.normpath(current), _resolved(current)} if current else set()
    named: dict[str, list[str]] = {}
    for value, source in candidates:
        if not value or not os.path.isabs(value):
            continue
        norm = os.path.normpath(value)
        if norm == os.sep:
            continue
        forms = {norm, _resolved(norm)}
        if any(
            f == c or c.startswith(f.rstrip(os.sep) + os.sep) for f in forms for c in current_forms
        ):
            continue  # the current store, or above it
        sources = named.setdefault(norm, [])
        if source not in sources:
            sources.append(source)
    out = [(Path(path), sources) for path, sources in named.items()]
    if out:
        log.info(
            "discover.former_stores stores=%s",
            "; ".join(f"{path} ({', '.join(src)})" for path, src in out),
        )
    return out


def _under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _absence_proven(path: Path, roots: list[Path], trusted: Callable[[str | Path], bool]) -> bool:
    """Whether ``path`` is surely gone, not only on a disk that is not mounted.

    As the prune proves it (:func:`miss_checker`), and stricter outside every
    scan root: there the folder that held the file must hold something or be a
    mount point, since an unmounted disk's mount point is an empty folder.
    """
    if not trusted(path):
        return False
    if any(_under(path, r) for r in roots):
        return True
    return _root_is_live(path.parent)


def _plan_relinks(
    registry: ModelRegistry,
    cfg: ModelsConfig,
    roots: list[str],
    formers: list[tuple[Path, list[str]]],
    *,
    only_former: bool = False,
) -> tuple[list[tuple[Any, Path, Path, str]], list[dict[str, str]]]:
    """Which rows to re-point where, and which rows to leave, with why.

    A row under a former store ``F`` (:func:`former_stores`) is re-pointed to the
    same place below the current store: the setting has left ``F``, so its
    paths are served whether ``F`` is mounted or not, and no absence check is
    needed. With no file at that place it is left as ``not_in_the_store`` (or
    ``not_a_file``), since only the operator can say where it went. Any other
    row goes by the narrowed rule: its absence proven
    (:func:`_absence_proven`), a file in the same folder with the same name in
    the store. Either way the candidate must be a file the scan would register,
    hidden by no tombstone, held by no other row (resolved path and inode), with
    the size on record (:func:`_relink_refusal`), and wanted by no second row.
    """
    store_root = cfg.effective_store()
    if not store_root:
        return [], []
    root = Path(store_root)
    file_records = getattr(registry, "file_records", None)
    rows = registry.list()
    # Every file a row already points at, to the row: by resolved path and by
    # inode (a hard link is the same file under another name).
    known: dict[str, str] = {}
    known_inodes: dict[tuple[int, int], str] = {}
    for m in rows:
        shards = m.metadata.get("shards") if isinstance(m.metadata, dict) else None
        for path in [m.path, m.mmproj, m.draft, *(shards if isinstance(shards, list) else [])]:
            if isinstance(path, str) and path:
                known.setdefault(_resolved(path), m.id)
                ino = _inode(Path(path))
                if ino is not None:
                    known_inodes.setdefault(ino, m.id)
    trusted = miss_checker(list(roots))
    root_paths = [Path(_resolved(r)) for r in roots]
    hidden = tombstones.load()
    extensions = {e.lower() for e in cfg.file_extensions}
    former_forms = [
        (form, path, sources)
        for path, sources in formers
        for form in dict.fromkeys((path, Path(_resolved(path))))
    ]
    plans: dict[str, tuple[Any, Path, Path, str]] = {}
    refused: list[dict[str, str]] = []

    def refuse(row: Any, candidate: Path, reason: str, held_by: str | None = None) -> None:
        entry = {"id": row.id, "path": row.path, "candidate": str(candidate), "reason": reason}
        if held_by is not None:
            # A row the scan registered for the moved file is a usual one: the
            # operator removes it (``hal0 model rm <id> --keep-files``) and the
            # next scan re-points this one.
            entry["held_by"] = held_by
        refused.append(entry)

    for row in rows:
        if not row.path or not os.path.isabs(row.path):
            continue
        if is_runtime_managed(row):
            # An FLM row names a folder FLM manages, below ``[models].flm_store``:
            # it follows that setting, which a store change rewrites (#4174),
            # and is never a file for this repair to offer.
            continue
        old = Path(os.path.normpath(row.path))  # no ``..`` can climb out of the store
        if os.path.lexists(old):
            continue
        under = [(form, sources) for form, _p, sources in former_forms if _under(old, form)]
        candidate: Path | None = None
        old_root: Path | None = None
        via = ""
        if under:
            form, sources = max(under, key=lambda item: len(item[0].parts))
            maybe = root / old.relative_to(form)
            if maybe.is_file():
                candidate, old_root, via = maybe, form, sources[0]
            else:
                # Gone from the former store, and the store has no file at the
                # same place: a leftover only the operator can place or remove.
                reason = "not_a_file" if os.path.lexists(maybe) else "not_in_the_store"
                refuse(row, maybe, reason)
                continue
        elif only_former:
            continue
        else:
            for keep in range(len(old.parts) - 1, 1, -1):
                maybe = root.joinpath(*old.parts[-keep:])
                if maybe.is_file():
                    candidate, old_root, via = maybe, Path(*old.parts[:-keep]), "same_place"
                    break
            if candidate is None:
                flat = root / old.name
                if flat.is_file():
                    refuse(row, flat, "only_the_file_name_matches")
                continue
            if not _absence_proven(old, root_paths, trusted):
                refuse(row, candidate, "absence_not_verified")
                continue
        assert candidate is not None and old_root is not None
        key = _resolved(candidate)
        shards = row.metadata.get("shards") if isinstance(row.metadata, dict) else None
        parts = [s for s in shards if isinstance(s, str)] if isinstance(shards, list) else []
        split = len(parts) > 1
        if not split:
            parts = [str(old)]
        holder = known.get(key) or known_inodes.get(_inode(candidate) or (-1, -1))
        if holder is not None:
            refuse(row, candidate, "another_row_points_at_it", holder)
            continue
        if tombstones.is_tombstoned(key, hidden):
            refuse(row, candidate, "hidden_by_a_tombstone")
            continue
        if _scan_would_skip(candidate, root, extensions, split=split):
            refuse(row, candidate, "not_a_model_file_the_scan_registers")
            continue
        records = file_records(row.id) if callable(file_records) else []
        reason = _relink_refusal(
            row,
            parts,
            [_moved_part(os.path.normpath(part), old_root, root) for part in parts],
            records,
        )
        if reason is not None:
            refuse(row, candidate, reason)
            continue
        if key in plans:
            first, first_candidate, _root, _via = plans.pop(key)
            refuse(first, first_candidate, "another_row_would_share_it")
            refuse(row, candidate, "another_row_would_share_it")
            known[key] = first.id  # a third row for the same file is refused above
            continue
        plans[key] = (row, candidate, old_root, via)
    return list(plans.values()), refused


def _apply_relinks(
    registry: ModelRegistry,
    plans: list[tuple[Any, Path, Path, str]],
    root: Path,
    refused: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Re-point each planned row; return ``{id, from, to, via}`` per row re-pointed."""
    rebase = getattr(registry, "rebase_paths", None)
    if not callable(rebase):
        return []
    relinked: list[dict[str, Any]] = []
    for row, candidate, old_root, via in plans:
        try:
            changed = rebase([(str(old_root), str(root))], model_ids={row.id})
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("discover.relink_failed model=%s err=%s", row.id, exc)
            changed = []
        if row.id not in changed:
            refused.append(
                {
                    "id": row.id,
                    "path": row.path,
                    "candidate": str(candidate),
                    "reason": "repoint_failed",
                }
            )
            continue
        entry: dict[str, Any] = {"id": row.id, "from": row.path, "to": str(candidate), "via": via}
        try:
            after = registry.get(row.id)
        except Exception:  # pragma: no cover — defensive
            after = None
        missing = [
            name
            for name in ("mmproj", "draft")
            if after is not None
            and isinstance(getattr(after, name, None), str)
            and getattr(after, name)
            and not os.path.lexists(getattr(after, name))
        ]
        if missing:
            # Its model file moved, but this side file is at neither place.
            entry["side_files_missing"] = missing
        log.info(
            "discover.relinked model=%s from=%s to=%s via=%s%s",
            row.id,
            row.path,
            candidate,
            via,
            f" side_files_missing={','.join(missing)}" if missing else "",
        )
        relinked.append(entry)
    return relinked


def _relink_moved_rows(
    registry: ModelRegistry, cfg: ModelsConfig, roots: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Re-point rows whose file moved into the current store; return what moved and what did not.

    Runs at every scan, before the prune. Rows under a store the setting named
    before (:func:`former_stores`) follow it; any other row goes by the
    narrowed rule (:func:`_plan_relinks`). Returns ``(relinked, refused)``:
    ``{"id", "from", "to", "via"}`` for each row re-pointed (``via`` names the
    source of its former store, or ``same_place``), and ``{"id", "path",
    "candidate", "reason"}`` for each row that was left, so the operator can
    re-point it by hand: a row with a likely file, and a row under a former
    store with nothing at the same place (``candidate`` is that place). The
    scan drops from the second list the rows its prune then removes, and logs
    the rest (:func:`_log_relink_refused`).
    """
    store_root = cfg.effective_store()
    if not store_root or not callable(getattr(registry, "rebase_paths", None)):
        return [], []
    plans, refused = _plan_relinks(registry, cfg, roots, former_stores(cfg))
    relinked = _apply_relinks(registry, plans, Path(store_root), refused)
    return relinked, refused


def _log_relink_refused(refused: list[dict[str, str]]) -> None:
    """One log line per row the scan left for the operator, as for each row re-pointed."""
    for left in refused:
        log.info(
            "discover.relink_refused model=%s path=%s candidate=%s reason=%s%s",
            left["id"],
            left["path"],
            left["candidate"],
            left["reason"],
            f" held_by={left['held_by']}" if left.get("held_by") else "",
        )


def repoint_from(
    registry: ModelRegistry, cfg: ModelsConfig, old_store: str, *, apply: bool
) -> dict[str, Any]:
    """Re-point the rows that lived under ``old_store``, which the operator names (#4206).

    ``hal0 model repoint --from <old store>``: the operator's statement that the
    setting once named that directory makes it a former store. Only rows under
    it are looked at, by the former-store rule of :func:`_plan_relinks`. With
    ``apply=False`` nothing changes and the reply lists what would. The path is
    used as a prefix and for existence checks only; nothing under it is opened.
    """
    formers = former_stores(cfg, operator=old_store)
    if not formers:
        from hal0.errors import BadRequest

        raise BadRequest(
            f"{old_store!r} cannot be a former model store: give the absolute path of a "
            "directory that is not the current store or above it",
            code="models.repoint_invalid_from",
            details={"from": old_store, "store": cfg.effective_store()},
        )
    with SCAN_DELETE_LOCK:
        plans, refused = _plan_relinks(registry, cfg, cfg.scan_roots(), formers, only_former=True)
        if not apply:
            planned = [
                {"id": row.id, "from": row.path, "to": str(candidate), "via": via}
                for row, candidate, _old_root, via in plans
            ]
            return {"applied": False, "would_repoint": planned, "refused": refused}
        relinked = _apply_relinks(registry, plans, Path(cfg.effective_store()), refused)
    return {"applied": True, "repointed": relinked, "refused": refused}


def is_skippable(p: Path) -> bool:
    """Public wrapper around the internal skip rules (shards, mmproj, hex blobs,
    HF/ComfyUI accessory dirs) plus ComfyUI's models tree itself. Used by
    ``scan/preview`` so the preview list obeys the same filters as
    auto-discovery."""
    return _is_skippable(p) or is_comfyui_asset(p)


__all__ = [
    "CandidateModel",
    "backfill_coordless",
    "find_candidates",
    "is_comfyui_asset",
    "is_runtime_managed",
    "is_skippable",
    "prune_missing",
    "reconcile_skipped_auto_scan",
    "referenced_model_ids",
    "register_candidate",
    "scan_and_register",
]
