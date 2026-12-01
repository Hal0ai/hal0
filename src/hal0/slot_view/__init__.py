"""slot_view — stateless read-model aggregation for the slots dashboard (issue #698).

``GET /api/slots`` used to inline five enrichment concerns in the route
handler (``api/routes/slots.py:list_slots``): slot-state serialization,
config-field lifting, container systemctl/port probing, per-slot memory
accounting, and metric injection. Testing any one concern meant mocking
five pieces of app state and calling the route over HTTP.

This module lifts each concern into a named, directly-testable unit:

  - :func:`serialize_slot` — Slot snapshot → wire dict.
  - :func:`config_enrichment` — pure: configs → per-slot TOML-derived
    fields (drawer seeds, NPU trio grouping).
  - :func:`container_enrichment` — per-slot systemctl + /health
    + image probes (provider injectable for tests).
  - :func:`synthesize_upstream_entries` — virtual entries for configured
    upstreams that have no local slot yet.
  - :class:`SlotViewAggregator` — eager composition of all of the above;
    ``snapshot()`` returns typed :class:`SlotView` records the route
    serializes verbatim.

The aggregator is **stateless** — constructor deps are stored, nothing
is cached between ``snapshot()`` calls; the route constructs one per
request. There are intentionally NO per-concern composition methods or
``include_*`` flags: ``list_slots`` is the only caller today, so the
eager one-shot ``snapshot()`` is the whole surface (design review on
the issue).

Device→backend translation comes from :mod:`hal0.model_meta`
(:func:`hal0.model_meta.device_to_backend`) — no re-derived heuristics
here. (``model_meta.classify`` is the designated classifier should a
modality bucket ever be needed in this view; the current wire shape
carries none.)

NOTE: kept import-light, mirroring ``hal0.slot_config``. Heavy
neighbours (``hal0.providers.*``, ``hal0.slots.manager``,
``hal0.slots.capacity``, ``hal0.api.routes.models``) are imported
lazily inside functions both to avoid import cycles (slots.manager is
in this module's call graph and api.routes.slots imports us) and so
route-level tests that monkeypatch those modules' attributes keep
working unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import time
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from hal0.model_meta import device_to_backend
from hal0.slots.activation import (
    autoload_enabled,
    claims_npu_anchor,
    effective_npu_table,
    is_xdna_slot,
    npu_modality_active,
    slot_binary,
)
from hal0.slots.naming import slot_instance_token, slot_unit_name
from hal0.slots.reaper import eviction_priority
from hal0.slots.reaper import is_pinned as reaper_is_pinned

log = logging.getLogger(__name__)

__all__ = [
    "CONVERSION_FIX",
    "SlotMetricsView",
    "SlotView",
    "SlotViewAggregator",
    "config_enrichment",
    "container_enrichment",
    "conversion_blocked",
    "image_status_for",
    "loaded_model_names_from_slots",
    "resolve_ctx_effective",
    "resolve_tune_effective",
    "serialize_slot",
    "shadow_state",
    "synthesize_upstream_entries",
    "unconverted_slot_files",
    "xdna_enrichment",
]


# ── typed records ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class SlotMetricsView:
    """Card-shaped live metrics for one slot (``slot.metrics.*`` on the wire)."""

    toks: float = 0.0
    ttft: int | None = None
    ctx: int = 0
    kv: float | None = None
    mem: float = 0.0
    #: Speculative-decoding view (ADR-0031 §6); ``None`` — and the key
    #: omitted on the wire — when the slot has no model to speculate for.
    spec: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "toks": self.toks,
            "ttft": self.ttft,
            "ctx": self.ctx,
            "kv": self.kv,
            "mem": self.mem,
        }
        if self.spec is not None:
            out["spec"] = self.spec
        return out


@dataclass(slots=True)
class SlotView:
    """One row of the ``GET /api/slots`` response, typed.

    ``payload`` carries the enriched wire fields exactly as the legacy
    inline dict built them (the enrichment key set is conditional —
    ``backend_url`` / ``coresident_group`` / ``container_*`` / … appear
    only when applicable, and the dashboard distinguishes absent from
    null). The aggregator-owned stamps (``mem_mb``, ``metrics``) are
    typed fields appended by :meth:`to_dict` in the legacy key order so
    the response stays byte-identical.
    """

    name: str
    kind: str
    status: str
    synthetic: bool
    #: Resident memory attribution in MB. ``None`` on synthetic entries —
    #: the legacy response omits the key there (they have no local cgroup).
    mem_mb: float | int | None
    metrics: SlotMetricsView
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.payload)
        if self.mem_mb is not None:
            out["mem_mb"] = self.mem_mb
        out["metrics"] = self.metrics.to_dict()
        return out


# ── concern 1: slot-state serialization ──────────────────────────────────────


def serialize_slot(slot: Any, model_cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """Serialise a real Slot snapshot into the API shape.

    Adds ``kind="local"`` so the UI can distinguish real slots from the
    synthetic upstream-backed entries (which carry ``kind="remote"`` or
    similar and ``_synthetic: true``).

    When ``model_cache`` is provided (a ``{slot_name: [model, ...]}``
    map), also includes a ``models`` list pulled from it. For an FLM
    slot serving chat + embed + asr concurrently, this surfaces all
    three tags so the dashboard can render the slot as multi-model
    instead of showing only the chat tag. ``model_cache=None`` omits the
    ``models`` key entirely (legacy ``_slot_to_dict(slot)`` behaviour).
    """
    base = slot.as_dict()
    base["kind"] = "local"
    base["status"] = slot.state.value
    # Lift backend / provider out of metadata to the top level so the UI
    # doesn't have to dig — the slot snapshot's `backend` is only set on
    # transitions that pass it explicitly, but metadata carries both
    # consistently after create / update_config.
    meta = base.get("metadata") or {}
    if not base.get("backend") and meta.get("backend"):
        base["backend"] = meta.get("backend")
    if not base.get("provider") and meta.get("provider"):
        base["provider"] = meta.get("provider")
    if "config_drift" in meta:
        base["config_drift"] = meta.get("config_drift")
    if model_cache is not None:
        # #3879: the cache entry is written on READY and never dropped, so it
        # outlives an unload, a delete and an unbound ``[model]``. A slot that
        # is not dispatchable serves nothing, whatever the cache last held.
        # Gating the read here covers every exit from serving in one place and
        # leaves the entry intact for the dispatcher (which holds multiplex
        # tags that only a restart re-seeds).
        from hal0.slots.state import is_dispatchable_state

        loaded = list(model_cache.get(slot.name, [])) if is_dispatchable_state(slot.state) else []
        if slot.model_id and slot.model_id in loaded:
            loaded.remove(slot.model_id)
            loaded.insert(0, slot.model_id)
        base["models"] = loaded
        # #792: a model-requiring slot that reports "serving" with zero
        # resident models is lying — nothing is actually loaded to serve.
        # The provided model_cache is the authoritative live loaded set, so
        # an empty list means nothing is resident. Downgrade the surfaced
        # status to idle — the documented "process up but /v1/models empty"
        # state (issue #31). Only SERVING is corrected: an empty cache for a
        # READY/IDLE slot can mean "not yet observed" rather than "definitely
        # empty". The true FSM ``state`` is preserved; only ``status`` moves.
        if base.get("status") == "serving" and not loaded:
            # Lazy import: top-level would cycle (hal0.slots.__init__ pulls in
            # the heavy manager, which imports this module). See module note.
            from hal0.slots.state import provider_requires_model

            if provider_requires_model(base.get("provider")):
                base["status"] = "idle"
    return base


# ── loaded-model derivation ──────────────────────────────────────────────────


def loaded_model_names_from_slots(slots: list[Any]) -> set[str]:
    """Model ids currently served by dispatchable slots.

    Derives the loaded set from Slot snapshots: a model counts as
    loaded when its slot is in the dispatchable ready-set (READY /
    SERVING / IDLE, per #696 / DR-8). Junk entries are skipped.
    """
    # Lazy import: top-level ``from hal0.slots...`` would cycle (hal0.slots
    # __init__ pulls in the heavy manager, which imports this module). Mirror
    # the pattern used in ``serialize_slot`` above. ``is_dispatchable_state``
    # owns the shared str/StrEnum normalisation, so pass the raw snapshot state.
    from hal0.slots.state import is_dispatchable_state

    names: set[str] = set()
    for slot in slots:
        if not is_dispatchable_state(getattr(slot, "state", "")):
            continue
        model_id = getattr(slot, "model_id", None)
        if isinstance(model_id, str) and model_id:
            names.add(model_id)
    return names


# ── concern 2: config-field lifting ──────────────────────────────────────────


def config_enrichment(configs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-slot TOML-derived fields for slot snapshots. Pure.

    Lifts the edit-drawer seed fields (type, model default + labels,
    n_gpu_layers, rope_freq_base, idle_timeout_s, workers, llamacpp_args)
    plus the NPU trio grouping and per-shadow modality state so the dashboard
    renders cards + drawers without a per-slot ``/config`` fetch.
    ``enable_thinking`` / ``mtp`` / ``vision`` are NOT lifted here — they
    are model-owned tri-state caps now (spec-hw-slot-ownership §1),
    surfaced via ``/api/models`` instead. Neither is ``enabled``: the field
    is gone (#1369) and the UI derives "grey / not configured" from
    ``model_default`` being absent.

    Coresident grouping:
      A slot of type=llm + device=npu serving as the chat anchor and
      any sibling ``stt`` / ``embed`` alias records share a
      ``coresident_group=npu-flm-trio`` marker. The dashboard uses this to
      render a "trio" badge linking the cards.
    """
    # First pass — is there an NPU LLM anchor with a model bound? That, not a
    # separate flag, is what makes the trio real (#1369).
    trio_active = any(claims_npu_anchor(cfg) for cfg in configs)

    out: dict[str, dict[str, Any]] = {}
    for cfg in configs:
        name = str(cfg.get("name", ""))
        if not name:
            continue
        model_default = ""
        model_labels: list[str] = []
        model_section = cfg.get("model")
        if isinstance(model_section, dict):
            model_default = str(model_section.get("default") or "")
            raw_labels = model_section.get("labels", ())
            if isinstance(raw_labels, (list, tuple)):
                model_labels = [str(x) for x in raw_labels]
        entry: dict[str, Any] = {}

        # PR-18: lift slot ``type`` + model ``labels`` + model ``default``
        # so the dashboard's chat surface can build the persona dropdown
        # (which chat-type slots have a model?) and decide whether to opt
        # in to OmniRouter (does the active persona's model carry the
        # ``tool-calling`` label?) without making a second call to
        # /api/slots/{name}/config per slot. ``model_default`` doubles as
        # the activation signal since #1369 — absent means grey/unconfigured,
        # so no separate ``enabled`` key is lifted.
        slot_type = cfg.get("type")
        if isinstance(slot_type, str) and slot_type:
            entry["type"] = slot_type
        if model_default:
            entry["model_default"] = model_default
        if model_labels:
            entry["labels"] = model_labels

        # §21.10 operator pin (#1367): lift the *effective* pin state —
        # explicit ``pinned`` key wins, else the default anchor set
        # (``agent``/``utility``/``npu``) applies — so the drawer's
        # Pinned/Unpinned toggle and the card badge render without a
        # per-slot /config fetch.
        entry["pinned"] = reaper_is_pinned(name, cfg)

        # Spec 2026-08-02: lift the EFFECTIVE autoload (migration shim
        # applied — absent key + bound model reads true) and eviction
        # priority so the drawer's controls render without a per-slot
        # /config fetch, same pattern as the pinned lift above.
        entry["autoload"] = autoload_enabled(cfg)
        entry["priority"] = eviction_priority(cfg)

        # SC-4 default marker: exactly one slot per ``type`` may carry
        # ``default = true`` (check_default_uniqueness). Lifted verbatim so the
        # slot list can render a "Set as default" action only on the slots that
        # are NOT already their type's default — the create modal no longer
        # asks, so this is the one place the operator re-points it.
        entry["default"] = cfg.get("default") is True

        # ADR-0045: the slot's [tune] overrides the launch honours ({} when
        # none; a key the launch would ignore as invalid is left out). The
        # merged result rides beside ``ctx_effective`` as ``tune_effective``.
        from hal0.slots.tune import slot_tune_table_valid

        entry["tune"] = slot_tune_table_valid(cfg)

        # Spec 1 / Component 1: surface the edit-panel config fields so the
        # card + drawer seed their controls without a per-slot /config fetch.
        # ``n_gpu_layers`` falls back to the ModelConfig default sentinel
        # (-1 = all layers) when unset.
        #
        # ADR-0029: every tune (context window, reasoning, MTP, vision, flags)
        # lives on the slot's profile; the slot payload carries placement.
        # NGL — a top-level placement field; absent = -1 (all layers).
        top_ngl = cfg.get("n_gpu_layers")
        entry["n_gpu_layers"] = top_ngl if isinstance(top_ngl, int) else -1
        # THREADS / BINARY / image_pin — the rest of the slot HW grid
        # (spec-hw-slot-ownership §2/§3), all top-level. Surfaced verbatim
        # (absent → null) so the edit-drawer dirty-tracks real on-disk state:
        #   threads: 0 = unset (runtime default)
        #   binary:  "" = derive the HW-gated default from device
        #   image_pin: null = release default (RUNNER_IMAGES[binary])
        # One carve-out from "verbatim" (#2141): a superseded runner-key
        # spelling (``vulkanfpx``, collapse spec §2/§3) folds to its
        # canonical key here, mirroring the SlotConfig read-side heal the
        # serve path's raw-dict flow bypasses — the drawer must never see
        # the retired spelling, and its next Save persists the canonical
        # key. Genuinely unknown keys still surface verbatim (the drawer's
        # out-of-vocab option owns that surface). Warn-once per key so a
        # pre-collapse box nudges the operator without flooding the journal
        # on every 5s poll (reuses the runners module's dedup, same as the
        # env-override warning).
        threads_val = cfg.get("threads")
        entry["threads"] = threads_val if isinstance(threads_val, int) else None
        entry["binary"] = slot_binary(cfg) or None
        entry["image_pin"] = cfg.get("image_pin")
        # METRICS (#1810) — completes the HW-grid lift: SlotConfig.metrics
        # controls whether --metrics reaches llama-server's argv. Surface it
        # so the edit-drawer can show/toggle it instead of it being
        # write-only via the raw /config endpoint. Absent → True (schema
        # default), same fallback the argv-emission side uses.
        metrics_val = cfg.get("metrics")
        entry["metrics"] = True if metrics_val is None else bool(metrics_val)
        entry["idle_timeout_s"] = cfg.get("idle_timeout_s")

        # [npu] table: expose asr/embed toggles so the dashboard can seed
        # its NPU modality controls. effective_npu_table() also folds in the
        # pre-[npu]-table [defaults].load_asr/load_embed fallback
        # providers/flm.py still honors when a pre-1.0 config has no [npu]
        # table at all (#1670) -- without it the pill renders off even while
        # the modality is actually running.
        npu_table = effective_npu_table(cfg)
        if npu_table:
            entry["npu"] = {
                "asr": bool(npu_table.get("asr")),
                "embed": bool(npu_table.get("embed")),
                # chat defaults ON (NpuConfig.chat=True) when the key is absent,
                # so the drawer's Chat pill seeds from the real persisted value.
                "chat": npu_table.get("chat", True) is not False,
            }

        # declared_backend: normalized token (rocm|vulkan|cpu|flm) from the
        # configured ``device`` so the UI renders a stable backend chip.
        _recipe, _llamacpp = device_to_backend(cfg.get("device"))
        declared_backend = _llamacpp or (_recipe if _recipe == "flm" else None)
        if _is_xdna_cfg(cfg):
            # The xdna runner's own backend token (ADR-0057), not FLM's.
            declared_backend = "npu"
        if declared_backend:
            entry["declared_backend"] = declared_backend

        # npu_modality_active: for a trio SHADOW, whether the anchor is
        # actually serving its modality (the anchor's ``[npu].asr`` / ``.embed``
        # — i.e. the ``flm serve`` flags). The shadow's own config cannot answer
        # this: it carries a placeholder model and, pre-#1369, a mirrored
        # ``enabled`` flag that drifted from what FLM launched with. Lifting the
        # resolved answer here keeps the shadow card's ON/OFF pill from having
        # to hunt for the anchor in the slot list.
        if cfg.get("device") == "npu" and cfg.get("type") != "llm":
            entry["npu_modality_active"] = npu_modality_active(configs, str(cfg.get("type") or ""))

        # Coresident grouping — every device=npu slot (anchor + stt/embed
        # shadows) backs the same FLM process, so they share a group marker.
        # Keyed on device, NOT slot name: deployment renamed the trio to
        # npu/stt/embed, so the old name-based set never matched in prod.
        # Membership requires only a live anchor: the shadows are records for
        # that one process and carry placeholder models, so per-shadow
        # membership was never independently meaningful (#1369).
        if cfg.get("device") == "npu" and trio_active and not _is_xdna_cfg(cfg):
            entry["coresident_group"] = "npu-flm-trio"

        out[name] = entry
    return out


def _has_context_window(cfg: Any) -> bool:
    """llm / embedding / reranking slots (llama-server or FLM) have a window."""
    return str(cfg.get("type") or "llm") in ("llm", "embedding", "reranking")


# ── concern: xdna runner fields ────────────────────────────────────────────


def _is_xdna_cfg(cfg: Mapping[str, Any]) -> bool:
    """True when a slot's own ``binary`` names the xdna runner.

    Mirrors ``hal0.providers.container._binary_runner``: xdna is opt-in
    via an explicit ``binary = "xdna"``, never the HW-gated default, so
    checking the raw field (no Runner resolution) is sufficient and keeps
    this module import-light.
    """
    return is_xdna_slot(dict(cfg))


def _npu_holder_names(configs: list[dict[str, Any]], *, exclude: str) -> list[str]:
    """Other slot names that hold the one physical NPU alongside *exclude*.

    "Holds the NPU" = an xdna slot (any ``binary="xdna"`` slot) or the FLM
    NPU anchor (:func:`hal0.slots.activation.claims_npu_anchor`). Shared by
    :func:`xdna_enrichment` and ``routes/npu.py``'s occupancy coexistence
    warning so the two surfaces never drift on what counts as a holder.
    """
    holders: list[str] = []
    for cfg in configs:
        if not isinstance(cfg, dict):
            continue
        name = str(cfg.get("name") or "")
        if not name or name == exclude:
            continue
        if _is_xdna_cfg(cfg) or claims_npu_anchor(cfg):
            holders.append(name)
    return holders


def xdna_enrichment(
    configs: list[dict[str, Any]], registry: Any = None
) -> dict[str, dict[str, Any]]:
    """Per-slot xdna-runner fields for slots whose ``binary == "xdna"``.

    Adds, for each xdna slot only:

      - ``xdna_path``: ``"fused"`` | ``"per-op"`` | ``None`` — from
        :func:`hal0.slots.model_fit.xdna_model_fit` on the slot's
        configured model path. ``None`` when no model is bound, the
        registry can't resolve it, or the file can't be read/classified
        (never guessed).
      - ``xdna_reason``: the human-readable reason behind ``xdna_path``,
        or ``None`` alongside it.
      - ``pmode``: the slot's ``[xdna].pmode``, or ``None`` when unset.
      - ``npu_shared_with``: names of other NPU holders (other xdna slots
        + the FLM anchor), via the shared :func:`_npu_holder_names` helper
        (also used by ``routes/npu.py``'s coexistence warning).

    Non-xdna slots get no entry at all (the caller's ``setdefault`` merge
    pattern then leaves these keys entirely absent from their payload —
    they are NOT set to ``null`` on a non-xdna slot).
    """
    out: dict[str, dict[str, Any]] = {}
    for cfg in configs:
        if not isinstance(cfg, dict) or not _is_xdna_cfg(cfg):
            continue
        name = str(cfg.get("name") or "")
        if not name:
            continue

        xdna_path: str | None = None
        xdna_reason: str | None = None
        model_id = _slot_model_default_id(cfg)
        if model_id and registry is not None:
            try:
                model = registry.get(model_id)
                path = getattr(model, "path", None) or (
                    model.get("path") if isinstance(model, Mapping) else None
                )
            except Exception:
                path = None
            if path:
                try:
                    from hal0.slots.model_fit import xdna_model_fit_cached

                    fit = xdna_model_fit_cached(path)
                    xdna_path, xdna_reason = fit.xdna_path, fit.reason
                except Exception:
                    xdna_path, xdna_reason = None, None

        xdna_table = cfg.get("xdna")
        pmode = xdna_table.get("pmode") if isinstance(xdna_table, dict) else None

        out[name] = {
            "xdna_path": xdna_path,
            "xdna_reason": xdna_reason,
            "pmode": pmode if isinstance(pmode, str) and pmode else None,
            "npu_shared_with": _npu_holder_names(configs, exclude=name),
        }
    return out


def _slot_model_default_id(cfg: Mapping[str, Any]) -> str:
    model = cfg.get("model")
    return str(model.get("default") or "") if isinstance(model, Mapping) else ""


#: How an operator fixes a slot file that still carries tuning keys.
CONVERSION_FIX = (
    "delete the tuning keys from the slot file, put their values on a profile "
    '(`hal0 profile create`), and name it with `profile = "<name>"` in the slot file; '
    "`hal0 config validate` confirms the file loads"
)


def conversion_blocked(cfg: Any) -> dict[str, Any] | None:
    """``{"reason", "fix"}`` for a slot file that still carries tuning keys
    (ADR-0029), else ``None``.

    Such a file fails to load (``slot.unconverted``) and the slot will not
    launch until the keys are moved onto a profile.
    """
    try:
        from hal0.config.schema import slot_tuning_keys

        found = slot_tuning_keys(cfg)
    except Exception:
        return None
    if not found:
        return None
    return {
        "reason": f"this slot file still carries {', '.join(found)} (not converted)",
        "fix": CONVERSION_FIX,
    }


def unconverted_slot_files() -> list[dict[str, str]]:
    """Every slot file on disk that still carries tuning keys (ADR-0029).

    ``{"target": file name, "slot": display name, "reason": what and the fix}``,
    sorted by file. Reads the raw TOML because a typed load refuses these files.
    A file that does not parse is skipped: it has its own load error, and nothing
    here can say whether it carries a tune.
    """
    from hal0.config import paths
    from hal0.slots.layout import read_slot_display_name

    found: list[dict[str, str]] = []
    for path in sorted(paths.slots_config_dir().glob("*.toml")):
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        blocked = conversion_blocked(raw)
        if blocked is None:
            continue
        found.append(
            {
                "target": path.name,
                "slot": read_slot_display_name(path) or path.stem,
                "reason": f"{blocked['reason']} — fix: {blocked['fix']}",
            }
        )
    return found


def resolve_ctx_effective(cfg: Any, model_registry: Any) -> tuple[int | None, str | None]:
    """``(ctx, source)`` a slot runs with: its profile's window (ADR-0029).

    Delegates to :func:`hal0.providers.container.slot_effective_context`, the
    one resolver every surface shares; a failure degrades to ``(None, None)``
    rather than breaking the caller.
    """
    try:
        from hal0.providers.container import slot_effective_context

        return slot_effective_context(cfg, model_registry)
    except Exception:
        return None, None


def resolve_tune_effective(cfg: Any) -> dict[str, Any] | None:
    """The slot's ``tune_effective`` read shape (ADR-0045), or ``None``.

    Computed from the launch resolver's own scalars
    (:func:`hal0.providers.container.tune_effective_for_slot`) so the view and
    the launch cannot drift. ``None`` for a slot a ``[tune]`` cannot apply to
    (not an llm slot, or on the NPU off the xdna runner) and for one whose
    profile does not resolve.
    """
    from hal0.slots.tune import tune_applies

    # The same test the launch applies (#3182), so view and launch cannot drift.
    if not tune_applies(cfg):
        return None
    try:
        from hal0.providers.container import tune_effective_for_slot

        return tune_effective_for_slot(cfg)
    except Exception:
        return None


# ── concern 3: container probe ───────────────────────────────────────────────


def _resolve_container_provider(provider: Any) -> Any:
    """Injected provider or the process-wide real one (lazy import)."""
    if provider is not None:
        return provider
    from hal0.providers.container import container_provider

    return container_provider()


#: Wall-clock bound on ONE slot's container probe (issue #1427).
#:
#: The probe is four independent IO waits (``systemctl is-active``, GET
#: /health on the slot port, ``podman inspect`` on the container, ``podman
#: image inspect`` on the declared image). Each has its own inner timeout,
#: but nothing bounded their SUM, and the whole thing ran serially across
#: every slot — which is where ``GET /api/slots`` got its measured 17-41 s.
#: A slot that blows this budget degrades to ``stopped`` / unhealthy for
#: that poll, exactly as a probe exception already did; the next poll
#: (2.5 s later) re-probes it.
_PROBE_TIMEOUT_S = 8.0

#: How many slot probes may be in flight at once. The probes are dominated
#: by subprocess waits that land in the default thread-pool executor, so an
#: unbounded fan-out over ~30 slots would just queue there while spawning
#: ~90 podman/systemctl children at once. Wide enough that a typical
#: deployment finishes in one wave.
_PROBE_CONCURRENCY = 8

#: ``podman image inspect`` answers ("is this image present on disk?") change
#: only when an image is pulled or pruned — nowhere near the dashboard's
#: 2.5 s poll cadence. Cache per image ref so a 20-slot box sharing 3 images
#: pays 3 inspects per TTL window instead of 20 per poll. Kept short enough
#: that a just-finished pull flips missing→present within one refresh.
_IMAGE_PRESENT_TTL_S = 15.0
_image_present_cache: dict[str, tuple[float, bool | None]] = {}


def _image_present_cached(cp: Any, image: str) -> bool | None:
    """TTL-cached ``cp.image_present`` (subprocess-backed, executor-called).

    Tri-state since #1939: ``None`` is "the image store could not be asked",
    and it is cached exactly like a real answer — a box with a broken seam
    would otherwise pay a sudo round-trip per image per poll to be told the
    same thing. Note the deliberate absence of a ``bool()`` here: coercing on
    the way in (or out) of the cache would restore the collapse this issue is
    about one poll later, silently.
    """
    now = time.monotonic()
    hit = _image_present_cache.get(image)
    if hit is not None and now - hit[0] < _IMAGE_PRESENT_TTL_S:
        return hit[1]
    answer = cp.image_present(image)
    present = None if answer is None else bool(answer)
    _image_present_cache[image] = (time.monotonic(), present)
    return present


def image_status_for(present: bool | None) -> str:
    """Project a tri-state presence answer onto the ``image_status`` payload.

    The single place the mapping lives, so the aggregator, the pull-status
    route and the tests cannot disagree about what ``None`` means.

    ``unknown`` is the whole point (#1939): ``missing`` is a claim that podman
    was asked and the image is not there, which is what makes ``missing`` on a
    ``running`` slot a meaningful defect signal (regression
    ``image-status-wrong-podman-store``). Reporting an unanswerable probe as
    ``missing`` both lies and blunts that signal.
    """
    if present is None:
        return "unknown"
    return "present" if present else "missing"


async def container_enrichment(
    configs: list[dict[str, Any]],
    *,
    pull_jobs: dict[str, Any] | None = None,
    provider: Any = None,
) -> dict[str, dict[str, Any]]:
    """Per-slot live container state.

    For each slot, probes two live sources:
      1. ``provider.is_active`` (systemctl) → ``container_status``
         (``running`` | ``stopped`` | ``starting`` | ``crashed``)
      2. GET /health on the slot port → ``container_health`` (bool)

    plus image facts: ``actual_image`` (podman inspect, #663),
    ``image_mismatch`` against the declared profile image, and
    ``image_status`` (present | pulling | missing | unknown | not-configured —
    an in-flight job in ``pull_jobs`` wins without an inspect syscall;
    ``not-configured`` marks a slot that resolved no image ref, so there is
    nothing to check (#1226; a profile-less slot resolves one, #2750);
    ``unknown`` marks a probe that could not be MADE, #1939 — including an
    image resolution that raised, #2800, logged as ``reason=resolve-error`` —
    which is a different claim from ``missing``).

    ``provider`` is injectable for unit tests; ``None`` resolves the real
    ContainerProvider lazily so route-level patches on the class keep
    working. Never raises — probe failures degrade to ``stopped`` /
    ``False`` rather than surfacing as a 500.

    Slots are probed **concurrently** (bounded by
    :data:`_PROBE_CONCURRENCY`) and each slot's probe is bounded by
    :data:`_PROBE_TIMEOUT_S`. Issue #1427: this loop used to run serially,
    so ``GET /api/slots`` paid the sum of every slot's connect timeouts —
    17-41 s measured on a 19-29 slot box. Concurrency turns that sum into a
    max, and the per-slot deadline bounds the max.
    """
    from hal0.slots.manager import _cfg_port  # type: ignore[attr-defined]

    jobs = pull_jobs or {}
    named = [(str(cfg.get("name", "")), cfg) for cfg in configs]
    named = [(name, cfg) for name, cfg in named if name]
    if not named:
        return {}

    # The profile catalogue is process-global config, not per-slot state —
    # load it ONCE instead of re-reading and re-parsing profiles.toml inside
    # every slot's probe.
    try:
        from hal0.config.loader import load_profiles_config

        profiles: dict[str, Any] | None = load_profiles_config().profile
    except Exception:
        # ``None`` (not ``{}``) so an unreadable catalogue degrades exactly as
        # the old per-slot ``except`` did: image + resolved_command are nulled
        # rather than half-resolved.
        profiles = None

    loop = asyncio.get_event_loop()
    sem = asyncio.Semaphore(_PROBE_CONCURRENCY)

    async def _probe_status(name: str, cfg: dict[str, Any]) -> tuple[str, bool]:
        """(container_status, container_health) for one slot."""
        try:
            cp = _resolve_container_provider(provider)
            # 1) systemctl is-active (synchronous — run in executor, #1427: on
            # the event loop it would serialise every slot's check). The CONFIG
            # goes down, not the name: the unit is keyed by the slot's instance
            # token, which is the durable id on a post-migration box (#1417).
            active = await loop.run_in_executor(None, cp.is_active, cfg)
            if active:
                # 2) /health probe on the slot port to distinguish running vs starting.
                # ComfyUI ships no llama-style /health — its readiness probe is
                # GET /system_stats (ComfyUIProvider.health). Probing the
                # generic path 404'd forever, so a healthy img slot rendered
                # "starting"/unhealthy in the dashboard indefinitely. Only when
                # no provider was injected (tests inject fakes and expect them
                # to answer): production resolves the real family provider.
                port = _cfg_port(cfg)
                if port:
                    health_probe = cp.health
                    if provider is None:
                        from hal0.providers.comfyui import ComfyUIProvider
                        from hal0.providers.container import _spec_provider_for

                        sp = _spec_provider_for(cfg)
                        if isinstance(sp, ComfyUIProvider):
                            health_probe = sp.health
                    health = await health_probe(port)
                    container_health = bool(health.get("ok"))
                    return ("running" if container_health else "starting", container_health)
                return "running", False
            # Distinguish crashed (failed) from clean stop by checking unit state
            # via is-active exit codes: 0=active, 3=inactive, other=failed
            try:
                import subprocess

                # In an executor: subprocess.run blocks, and on the event loop
                # it would serialise every stopped slot's 5 s worst case into
                # the request (#1427). Through the naming seam, not an
                # f-string on the name: this discriminator was the last place
                # that hardcoded a name-keyed unit (#1417), so on an
                # id-keyed box it reported every slot "stopped" and never
                # "crashed".
                result = await loop.run_in_executor(
                    None,
                    lambda: subprocess.run(
                        ["systemctl", "is-active", slot_unit_name(slot_instance_token(cfg))],
                        capture_output=True,
                        timeout=5,
                    ),
                )
                if result.stdout.decode().strip() == "failed":
                    return "crashed", False
            except Exception:
                pass
            return "stopped", False
        except Exception:
            return "stopped", False

    async def _one(name: str, cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        entry: dict[str, Any] = {}

        container_status, container_health = await _probe_status(name, cfg)
        entry["container_status"] = container_status
        entry["container_health"] = container_health

        # [npu] table: expose asr/embed toggles so the dashboard can seed
        # its NPU modality controls without a separate /config fetch.
        # effective_npu_table() also folds in the pre-[npu]-table
        # [defaults].load_asr/load_embed fallback providers/flm.py still
        # honors when a pre-1.0 config has no [npu] table at all (#1670).
        npu_table = effective_npu_table(cfg)
        if npu_table:
            entry["npu"] = {
                "asr": bool(npu_table.get("asr")),
                "embed": bool(npu_table.get("embed")),
                # chat defaults ON (NpuConfig.chat=True) when the key is absent,
                # so the drawer's Chat pill seeds from the real persisted value.
                "chat": npu_table.get("chat", True) is not False,
            }

        # Emit runtime / profile / image so the UI doesn't have to dig
        # into metadata, and resolved_command so the drawer can show the
        # real podman argv instead of fabricating flags client-side.
        entry["runtime"] = "container"
        profile_name = str(cfg.get("profile") or "")
        entry["profile"] = profile_name
        image: str | None = None
        resolve_failed = False
        try:
            prof = None
            if profile_name:
                if profiles is None:
                    raise RuntimeError("profiles catalogue unreadable")
                prof = profiles.get(profile_name)
            # Resolve through the SAME chain the launch uses (image_pin →
            # [slots].default_images → runner default). _resolve_image_ref
            # tolerates prof=None, which covers a profile name the catalogue
            # can't resolve, a pin-only slot, and a bare slot with no profile
            # and no pin: every container launch resolves a runner image
            # (#2389 for fixed-family, #2750 for bare llama), so the view
            # reports it rather than claiming there is nothing to check.
            from hal0.providers.container import _resolve_image_ref

            image = _resolve_image_ref(cfg, prof)
            entry["image"] = image
        except Exception as exc:
            # Every container launch resolves a runner image (#2750), so a
            # resolve failure is a fault, not "nothing to check". Log the
            # reason (#1939) and report image_status=unknown below.
            resolve_failed = True
            image = None
            entry["image"] = None
            log.warning(
                "slot_view.image_probe_failed slot=%s profile=%s reason=resolve-error "
                "error=%s — reporting image_status=unknown",
                name,
                profile_name,
                exc,
            )
        # resolved_command = llama-server argv starting from the image. Its
        # own try: a failure here is a preview problem, not an image-resolve
        # one, so it must not flip image_status or log resolve-error.
        # Off the event loop: it re-reads config + resolves the runner
        # image, which is filesystem work, not a pure function.
        try:
            from hal0.providers.container import resolved_command_for_slot

            entry["resolved_command"] = await loop.run_in_executor(
                None, resolved_command_for_slot, cfg
            )
        except Exception:
            entry["resolved_command"] = None

        # #663: deterministic backend-of-record - the running container's image
        # IS the backend. Surface actual_image (via podman inspect) and compute
        # image_mismatch against the slot's declared profile image. Replaces the
        # fragile /proc actual_backend sniff. Degrades silently - never 500
        # the hot path.
        # Only a live container can have a running image — skip the podman
        # inspect for stopped/crashed slots entirely. On a box where most
        # slots are offline this was the bulk of the probe's subprocess
        # spawns, and its answer was always None (#1507 latency follow-up).
        running_image = None
        if container_status in ("running", "starting"):
            try:
                from hal0.providers.container import _image_mismatch

                cp = _resolve_container_provider(provider)
                # By CONFIG: the container is named after the instance token
                # (#1417) — a bare name inspected a container that never exists on
                # an id-keyed box, leaving the image backend-of-record inert.
                running_image = await loop.run_in_executor(None, cp.running_image, cfg)
            except Exception:
                running_image = None
        if running_image:
            entry["actual_image"] = running_image
            if image:
                entry["image_mismatch"] = _image_mismatch(running_image, image)

        # image_status: present | pulling | missing | unknown | not-configured
        # Check the pull-jobs registry first so an in-flight pull
        # surfaces as "pulling" without an extra inspect syscall.
        active_job = jobs.get(name)
        if active_job is not None and getattr(active_job, "state", None) == "pulling":
            entry["image_status"] = "pulling"
        elif image:
            try:
                cp = _resolve_container_provider(provider)
                present = await loop.run_in_executor(None, _image_present_cached, cp, image)
                entry["image_status"] = image_status_for(present)
            except Exception as exc:
                # #1939: this branch used to answer "missing". Whatever went
                # wrong here — resolving the provider, the executor, the probe
                # itself — the one thing we did NOT learn is whether the image
                # is on disk, so that is what we say.
                #
                # And we say WHY in the journal. The payload deliberately
                # carries no reason field, so an `unknown` with no log line
                # behind it would be undiagnosable — the failure family this
                # whole issue is about. `image_present` logs its own seam
                # reasons; this covers every unknown that never reached it.
                log.warning(
                    "slot_view.image_probe_failed slot=%s image=%s reason=probe-error "
                    "error=%s — reporting image_status=unknown",
                    name,
                    image,
                    exc,
                )
                entry["image_status"] = "unknown"
        elif resolve_failed:
            # Image resolution raised above (e.g. unreadable profiles.toml):
            # a fault whose reason was logged, not "nothing to check" (#2800).
            entry["image_status"] = "unknown"
        else:
            # Resolution succeeded but yielded no ref; nothing to check, which
            # is not a missing-image fault (#1226).
            entry["image_status"] = "not-configured"

        return name, entry

    async def _bounded(name: str, cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        # Acquire FIRST, then start the clock — a slot queued behind the
        # semaphore must not spend its deadline waiting for a turn.
        async with sem:
            try:
                return await asyncio.wait_for(_one(name, cfg), timeout=_PROBE_TIMEOUT_S)
            except TimeoutError:
                log.warning("slot_view.container_probe_timeout slot=%s", name)
                profile_name = str(cfg.get("profile") or "")
                # Every container slot resolves a runner image at launch
                # (image_pin → [slots].default_images → runner default), so a
                # timeout always means we never reached the store (#1939).
                # This is the third route to image_status="unknown" and it
                # needs the same reason-bearing line as the other two.
                log.warning(
                    "slot_view.image_probe_failed slot=%s profile=%s reason=probe-timeout — "
                    "the slot probe exceeded %ss before the image store was read; "
                    "reporting image_status=unknown",
                    name,
                    profile_name,
                    _PROBE_TIMEOUT_S,
                )
                return name, {
                    "container_status": "stopped",
                    "container_health": False,
                    "runtime": "container",
                    "profile": profile_name,
                    "image": None,
                    "resolved_command": None,
                    "image_status": "unknown",
                }

    out: dict[str, dict[str, Any]] = {}
    for item in await asyncio.gather(
        *(_bounded(name, cfg) for name, cfg in named), return_exceptions=True
    ):
        if isinstance(item, BaseException):
            continue
        name, entry = item
        out[name] = entry

    # #733: trio shadow slots (embed/stt — device=npu, non-llm) never run a
    # unit or container of their own; the npu anchor's FLM child serves them
    # coresident. Their own probe always reads "stopped", so inherit the
    # anchor's live status instead and mark the relationship for the UI.
    anchor_cfg = next((c for c in configs if claims_npu_anchor(c)), None)
    if anchor_cfg is not None:
        anchor_name = str(anchor_cfg.get("name", ""))
        anchor_entry = out.get(anchor_name)
        if anchor_entry is not None:
            for cfg in configs:
                name = str(cfg.get("name", ""))
                if (
                    name
                    and name != anchor_name
                    and cfg.get("device") == "npu"
                    and cfg.get("type") != "llm"
                    and name in out
                ):
                    out[name]["container_status"] = anchor_entry["container_status"]
                    out[name]["container_health"] = anchor_entry["container_health"]
                    out[name]["served_by"] = anchor_name
    return out


def shadow_state(modality_active: Any, anchor_state: str | None) -> str:
    """The state an FLM trio shadow (``flm-stt`` / ``flm-embed``) should report.

    A shadow has no process of its own: the anchor's FLM child serves its role
    while that role is on (``npu_modality_active``, which config_enrichment
    lifts from the anchor's ``[npu]`` table or its pre-1.0 load_* keys). So it is
    exactly as live as the anchor while its role is on, and ``offline``
    otherwise. Its own SlotManager state is always ``offline``, which showed a
    working STT lane as stopped wherever the UI read it directly.
    """
    if modality_active is not True:
        return "offline"
    return str(anchor_state or "offline")


# ── synthetic upstream entries ───────────────────────────────────────────────


def _synthetic_reason(u: Any) -> str:
    """Human-readable reason a synthetic entry exists, per upstream.

    #1905 review nit: the composite string belongs to the reserved
    ``hal0`` upstream by NAME, not to every ``kind="slot"`` upstream —
    each loaded container slot registers a same-name slot-kind upstream
    (``SlotManager._register_container_upstream``), and real-slot-wins
    only masks that on the happy path (the synthetic fall-throughs in
    ``get_slot`` and ``/api/status`` can still surface these entries).
    The composite string must stay verbatim in sync with the UI's copy
    (``ui/src/dash/data.jsx``). The reserved name alone isn't enough
    either: an operator may define an explicit ``hal0`` entry in
    ``upstreams.toml`` with ``kind="remote"`` — that one is genuinely
    remote-backed, so require the local slot-kind stand-in too.
    """
    from hal0.upstreams.registry import RESERVED_UPSTREAM_NAME

    if u.name == RESERVED_UPSTREAM_NAME and u.kind == "slot":
        return "Composite /v1 endpoint that fronts every chat model — not a lifecycle slot."
    if u.kind == "slot":
        return (
            f"Registered upstream for container slot {getattr(u, 'slot_name', None) or u.name!r}; "
            "the real slot entry is authoritative."
        )
    return "Backed by remote upstream; install a local slot of the same name to take over."


def synthesize_upstream_entries(
    upstreams: Any,
    model_cache: dict[str, Any],
    last_used_model: dict[str, str],
    loaded_models: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build virtual slot entries from configured upstreams.

    Until every upstream has a corresponding local slot, the dashboard
    still needs to show remote-backed inference targets. Each upstream
    surfaces as a read-only slot entry. ``status`` is computed by kind:

      * local composite (``kind="slot"``) — ``serving`` only when one of
        the upstream's advertised models appears in the live loaded
        set (``loaded_models``). The catalogue cache lists every configured
        chat model, so it is NOT a liveness signal; consulting the loaded
        set is what keeps the dashboard from showing evicted models as
        resident. Falls back to the catalogue heuristic only when health
        was unreadable (``loaded_models is None``).
      * remote (``kind="remote"``) — ``serving`` when its model cache is
        populated, since that cache is a live ``/v1/models`` probe of the
        remote. ``offline`` otherwise.

    The slot's ``model`` reflects the most recently dispatched model id
    for this upstream (tracked in ``last_used_model``); falls back to
    the first non-alias from the catalog before any inference has
    happened.

    ``upstreams`` is whatever the caller passes — real callers (see
    ``hal0.api.routes.slots._synthesize_slots_from_upstreams``) fold the
    direct-read composite catalogue entry into the list before calling
    this function, so it needs no hal0-specific special-casing here.
    """
    out: list[dict[str, Any]] = []
    for u in upstreams.list():
        models = model_cache.get(u.name, [])
        from hal0.api.routes.models import _is_alias  # local to avoid cycle

        real_models = [m for m in models if not _is_alias(m)]
        primary_model = (
            last_used_model.get(u.name)
            or (real_models[0] if real_models else "")
            or (models[0] if models else "")
        )
        if u.kind == "slot":
            # Local composite upstream: ``models`` comes from the slot
            # CATALOGUE (config), so a non-empty list says nothing about
            # what is resident. Truth comes from the live loaded set.
            # If health was unreadable (loaded_models is None) fall back to
            # the catalogue heuristic rather than flapping to offline on a
            # transient probe error.
            serving = bool(models) if loaded_models is None else bool(set(models) & loaded_models)
        else:
            # Remote upstream: ``models`` is a live /v1/models probe of the
            # remote, so a populated list is a genuine liveness signal.
            serving = bool(models)
        out.append(
            {
                "name": u.name,
                "kind": u.kind,
                "model": primary_model,
                "status": "serving" if serving else "offline",
                "backend": "remote" if u.kind == "remote" else "vulkan",
                "provider": "remote-upstream" if u.kind == "remote" else "llama-server",
                "url": u.url,
                "advertised_models": len(models),
                "last_used_model": last_used_model.get(u.name) or None,
                "_synthetic": True,
                "_synthetic_reason": _synthetic_reason(u),
            }
        )
    return out


# ── the aggregator ───────────────────────────────────────────────────────────


class SlotViewAggregator:
    """Eagerly compose the full ``/api/slots`` read model.

    Constructor deps mirror what the route used to pull off
    ``request.app.state`` (plus the two provider seams), so tests inject
    fakes instead of crossing HTTP:

      - ``slot_manager`` — ``list()`` + ``iter_configs()``.
      - ``registry`` — model registry handed to the capacity probe for
        memory attribution (``app.state.model_registry``).
      - ``metrics`` — async zero-arg callable returning the raw per-slot
        metrics rows (the route passes a bound ``slot_metrics`` call).
      - ``container_provider`` — duck-typed ContainerProvider for the
        container probe; defaults to the real one, lazily.
      - ``model_cache`` / ``upstreams`` / ``last_used_model`` /
        ``slot_pull_jobs`` — the remaining ``app.state`` reads
        (serialization's multi-model list, synthetic upstream entries,
        and the in-flight image-pull registry).

    ``snapshot()`` is **eager** — one computation, no per-concern
    composition methods, no ``include_*`` flags (single caller today;
    see module docstring).
    """

    def __init__(
        self,
        slot_manager: Any,
        registry: Any = None,
        metrics: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        *,
        container_provider: Any = None,
        model_cache: dict[str, Any] | None = None,
        upstreams: Any = None,
        last_used_model: dict[str, str] | None = None,
        slot_pull_jobs: dict[str, Any] | None = None,
    ) -> None:
        self._slot_manager = slot_manager
        self._registry = registry
        self._metrics = metrics
        self._container_provider = container_provider
        self._model_cache = model_cache if model_cache is not None else {}
        self._upstreams = upstreams
        self._last_used_model = last_used_model if last_used_model is not None else {}
        self._slot_pull_jobs = slot_pull_jobs if slot_pull_jobs is not None else {}

    # ── snapshot ─────────────────────────────────────────────────────────

    async def snapshot(self) -> list[SlotView]:
        """One eager pass over every concern; returns typed rows in wire order.

        Real SlotManager-backed entries first (manager order), then
        synthetic upstream-backed ones for upstreams without a local
        slot of the same name — real slots win on name collision.
        """
        real_slots = await self._slot_manager.list()
        payloads: list[dict[str, Any]] = [
            serialize_slot(s, model_cache=self._model_cache) for s in real_slots
        ]
        real_names = {str(p["name"]) for p in payloads}

        configs = await self._safe_configs()

        enrichment = config_enrichment(configs)
        xdna_fields = xdna_enrichment(configs, self._registry)
        cfg_by_name = {str(c.get("name")): c for c in configs if isinstance(c, dict)}
        # #1427: the container probe, the capacity probe and the metrics
        # fan-out are three independent IO waits over the same slot set —
        # there is no data dependency between them, so awaiting them one
        # after another just added their latencies together on every
        # dashboard poll. Run them concurrently.
        c_enrichment, per_slot_mem, raw_metrics = await asyncio.gather(
            container_enrichment(
                configs,
                pull_jobs=self._slot_pull_jobs,
                provider=self._container_provider,
            ),
            self._safe_per_slot_mem(real_slots),
            self._safe_metrics(),
        )
        for payload in payloads:
            slot_name = str(payload["name"])
            extra = enrichment.get(slot_name)
            if extra:
                for k, v in extra.items():
                    payload.setdefault(k, v)
            x_extra = xdna_fields.get(slot_name)
            if x_extra:
                for k, v in x_extra.items():
                    payload.setdefault(k, v)
            c_extra = c_enrichment.get(slot_name)
            if c_extra:
                for k, v in c_extra.items():
                    payload.setdefault(k, v)

            # ADR-0029: the window comes from the slot's profile (FLM: its
            # profile, else 8192); a TTS/STT/image slot has none.
            cfg = cfg_by_name.get(slot_name)
            if isinstance(cfg, dict) and _has_context_window(cfg):
                ctx, source = resolve_ctx_effective(cfg, self._registry)
                payload["ctx_effective"] = ctx
                payload["ctx_source"] = source
            if isinstance(cfg, dict):
                payload["tune_effective"] = resolve_tune_effective(cfg)
            if isinstance(cfg, dict):
                blocked = conversion_blocked(cfg)
                if blocked is not None:
                    payload["conversion_blocked"] = blocked

        # Trio shadows take their state from the anchor and their role flag
        # (shadow_state). container_enrichment only lends them the anchor's
        # container status, and setdefault above keeps their own "offline".
        payload_by_name = {str(p["name"]): p for p in payloads}
        for payload in payloads:
            anchor_name = payload.get("served_by")
            if not anchor_name:
                continue
            anchor_payload = payload_by_name.get(str(anchor_name)) or {}
            payload["state"] = shadow_state(
                payload.get("npu_modality_active"), anchor_payload.get("state")
            )
            if payload["state"] == "offline":
                # A role that is off is not served, whatever the anchor's container does.
                payload["container_status"] = "stopped"
                payload["container_health"] = False

        # Per-slot resident memory (model weights + KV-cache estimate) so the
        # dashboard memory map (W4) attributes a real footprint per slot. Only
        # resident slots get a non-zero row; everything else reads 0. Never let
        # a memory-probe failure break the slots list. (Probed above, in the
        # concurrent gather.)
        mem_by_name: dict[str, float | int] = {}
        for payload in payloads:
            slot_name = str(payload["name"])
            row = per_slot_mem.get(slot_name)
            mem_by_name[slot_name] = round(float(row.get("mem_mb", 0) or 0), 1) if row else 0

        synthetic: list[dict[str, Any]] = []
        if self._upstreams is not None:
            synthetic = synthesize_upstream_entries(
                self._upstreams,
                self._model_cache,
                self._last_used_model,
                loaded_models=loaded_model_names_from_slots(real_slots),
            )

        views: list[SlotView] = []
        for payload in payloads:
            slot_name = str(payload.get("name"))
            mem_mb = mem_by_name.get(slot_name, 0)
            views.append(
                SlotView(
                    name=slot_name,
                    kind=str(payload.get("kind", "")),
                    status=str(payload.get("status", "")),
                    synthetic=False,
                    mem_mb=mem_mb,
                    metrics=_metrics_view(
                        raw_metrics,
                        slot_name,
                        mem_mb,
                        plan=_speculation_plan(cfg_by_name.get(slot_name)),
                    ),
                    payload=payload,
                )
            )
        for entry in synthetic:
            if entry["name"] in real_names:
                continue
            slot_name = str(entry.get("name"))
            views.append(
                SlotView(
                    name=slot_name,
                    kind=str(entry.get("kind", "")),
                    status=str(entry.get("status", "")),
                    synthetic=True,
                    # Synthetic entries have no local cgroup — the legacy
                    # response omits mem_mb there entirely.
                    mem_mb=None,
                    metrics=_metrics_view(raw_metrics, slot_name, 0),
                    payload=entry,
                )
            )
        return views

    # ── never-raise dependency wrappers ──────────────────────────────────

    async def _safe_configs(self) -> list[dict[str, Any]]:
        try:
            return list(await self._slot_manager.iter_configs())
        except Exception:
            return []

    async def _safe_per_slot_mem(self, real_slots: list[Any]) -> dict[str, Any]:
        try:
            from hal0.slots import capacity

            return await capacity.build_per_slot(real_slots, registry=self._registry)
        except Exception:
            return {}

    async def _safe_metrics(self) -> dict[str, Any]:
        if self._metrics is None:
            return {}
        try:
            raw = await self._metrics()
        except Exception:
            return {}
        return raw if isinstance(raw, dict) else {}


def _speculation_plan(cfg: dict[str, Any] | None) -> dict[str, Any] | None:
    """``{mode, kind, variant, unavailable_reason}`` for a slot's current model.

    Same inputs and resolver as the resolved-argv route
    (``resolved_argv_detail_for_slot``), so no container call. ``None`` for a
    slot with no model, one llama-server does not compose, or any failure —
    the list must never break on a plan.
    """
    if not isinstance(cfg, dict):
        return None
    model = cfg.get("model")
    if not (isinstance(model, dict) and model.get("default")):
        return None
    try:
        from hal0.providers.container import resolved_argv_detail_for_slot

        detail = resolved_argv_detail_for_slot(cfg)
    except Exception:
        return None
    plan = (detail or {}).get("speculation")
    return dict(plan) if isinstance(plan, dict) else None


def _spec_view(rm: dict[str, Any], plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """Merge the scraped counters with the plan into ``metrics.spec``."""
    scraped = rm.get("spec")
    if plan is None and not scraped:
        return None
    scraped = scraped if isinstance(scraped, dict) else {}
    out: dict[str, Any] = {
        "active": bool(scraped.get("active", False)),
        "draft_tokens": int(scraped.get("draft_tokens") or 0),
        "accepted_tokens": int(scraped.get("accepted_tokens") or 0),
        "drafts": int(scraped.get("drafts") or 0),
        "acceptance": scraped.get("acceptance"),
        "mean_accepted_len": scraped.get("mean_accepted_len"),
        "live_acceptance": scraped.get("live_acceptance"),
    }
    for key in ("mode", "kind", "variant", "unavailable_reason"):
        out[key] = (plan or {}).get(key)
    return out


def _metrics_view(
    raw_metrics: dict[str, Any],
    name: str,
    mem_mb: float | int,
    plan: dict[str, Any] | None = None,
) -> SlotMetricsView:
    """Remap one raw metrics row to the card-expected shape (#26 / BE-METRICS).

    The dashboard reads ``slot.metrics.{toks,ttft,ctx,kv,mem}``. Absent
    rows leave the frontend's zero/null defaults in place.
    """
    rm = raw_metrics.get(name) or {}
    kv = rm.get("kv_cache_usage")
    ttft_s = rm.get("ttft_seconds")
    return SlotMetricsView(
        toks=round(float(rm.get("tokens_per_sec") or 0), 1),
        ttft=round(float(ttft_s) * 1000) if ttft_s else None,
        ctx=int(rm.get("ctx") or 0),
        kv=round(float(kv) * 100, 1) if kv is not None else None,
        mem=round(float(mem_mb or 0) / 1024.0, 2),
        spec=_spec_view(rm, plan),
    )
