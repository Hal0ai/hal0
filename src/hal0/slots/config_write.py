"""Shared slot-config write pipeline (guards for every writer).

``SlotManager.update_config``, ``SlotManager.create``, and the stacks apply
engine (:mod:`hal0.stacks.apply`) all project "partial updates onto an
existing slot config". Historically only ``update_config``/``create`` ran
the full guard pipeline; the stacks engine hand-rolled its own merge and
could persist a vulkan-device+rocm-profile incoherence or a second NPU
anchor. These module-level, synchronous functions are the ONE pipeline
every writer calls.

P3-slots §1f extraction: moved verbatim out of ``hal0.slots.manager``
(was module scope there too). ``hal0.slots.manager`` re-exports every name
here (P3-slots §5 contract) — ``stacks/apply.py`` and
``slot_view/__init__.py`` keep importing from ``hal0.slots.manager``
unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.slot_config import merge_slot_config
from hal0.slots._cfg_helpers import _cfg_to_dict
from hal0.slots.activation import claims_npu_anchor as _claims_npu_anchor
from hal0.slots.state import (
    NpuExclusivityViolation,
    SlotConfigError,
    SlotNpuConflict,
    provider_requires_model,
)

_log = logging.getLogger(__name__)

# ── device/profile coherence ────────────────────────────────────────────────


def _cfg_effective_backend(cfg: Any) -> str | None:
    """Derive the EFFECTIVE runtime backend token from a slot config.

    W3 truth fix: ``device`` is the authoritative hardware-intent
    field. The dashboard's SlotCard backend chip must reflect what
    ``device`` will run — NOT the legacy, never-resynced ``backend``
    TOML field which drifts the moment a user flips backend (which only
    rewrites ``device``).

    Returns the normalized token ``rocm`` | ``vulkan`` | ``cpu`` |
    ``flm`` (NPU → ``flm``; an xdna slot → ``npu``, its runner's backend), or ``None`` when neither ``device`` nor a
    legacy ``backend`` is set so callers can fall through to "unknown".
    Pure/synchronous — safe on the status hot path.
    """
    d = _cfg_to_dict(cfg)
    from hal0.slots.activation import is_xdna_slot

    if is_xdna_slot(d):
        # The xdna runner's backend (ADR-0057): on the NPU, but not FLM.
        return "npu"
    device = d.get("device")
    if not device:
        # An unconverted TOML may carry only ``backend`` (the profile-centric
        # conversion rewrites it to ``device``); map it so a raw reader still
        # emits the device-derived token rather than the raw legacy string.
        legacy = d.get("backend")
        if not legacy:
            return None
        from hal0.config.schema import map_backend_to_device

        device = map_backend_to_device(str(legacy))
    # Reuse the single device→(recipe, llamacpp_backend) mapping so the
    # displayed token can never diverge from what the load path derives.
    from hal0.model_meta import device_to_backend

    recipe, llamacpp_backend = device_to_backend(str(device))
    # NPU → recipe="flm" with no llamacpp_backend; surface "flm".
    return llamacpp_backend or (recipe if recipe == "flm" else None)


def _cfg_effective_provider(cfg: Any) -> str | None:
    """The provider that actually launches a slot, from its profile (ADR-0029).

    A slot's runtime comes from its profile's runtime family, else the
    launch dispatch's device/type fallbacks (:func:`hal0.providers.container.
    _spec_provider_for` — the exact function the launch uses), so the
    reported provider can never disagree with what runs. ``llama-server``
    is the dispatch's own answer when no single-purpose engine claims the
    slot, never a default stamped over a Kokoro/Moonshine/ComfyUI slot.

    An explicit ``provider`` key is consulted only when the dispatch itself
    fails (it never raises for a missing profile); ``None`` when nothing is
    known, so ``provider_requires_model`` stays permissive.
    """
    d = _cfg_to_dict(cfg)
    flat = dict(d)
    nested = d.get("slot")
    if isinstance(nested, dict):
        # Nested on-disk shape: [slot] is authoritative for slot scalars.
        flat.update(nested)
    try:
        from hal0.providers.container import _spec_provider_for

        provider = _spec_provider_for(flat)
    except Exception:
        explicit = flat.get("provider")
        return str(explicit) if isinstance(explicit, str) and explicit else None
    return str(provider.name) if provider is not None else "llama-server"


def _reconcile_device_profile(cfg_dict: dict[str, Any], changed: set[str]) -> None:
    """Apply a runner-carrying profile's runtime to the slot (profile-carried runtime).

    When the operator (re)selects a profile that names a ``runner``, the slot's
    ``binary`` becomes that runner and, for a single-backend runner, its
    ``device`` follows (a ROCm-only runner on a host with no ROCm lane is
    refused before any write). A profile without a runner selects no
    hardware (ADR-0029) and leaves ``device`` alone, but a non-llama ``binary``
    that profile cannot launch is cleared, so opting out of such a runner
    returns the slot to a llama runner (a write naming ``binary`` itself is the
    operator's choice, judged by :func:`check_runner_family`). Mutates
    ``cfg_dict`` in place — through
    :func:`hal0.slot_config.slot_scalar_table` (#1685), since ``device``/
    ``profile`` are scalar fields that live under ``[slot]`` on a
    nested-shape config, not at ``cfg_dict``'s root.
    """
    from hal0.slot_config import slot_scalar_table

    scalars = slot_scalar_table(cfg_dict)
    profile_name = scalars.get("profile")
    prof = None
    if isinstance(profile_name, str) and profile_name:
        from hal0.config.loader import load_profiles_config

        prof = load_profiles_config().profile.get(profile_name)

    from hal0.config.schema import map_backend_to_device

    prof_runner = getattr(prof, "runner", None) if prof is not None else None
    if not prof_runner and "profile" in changed and "binary" not in changed:
        from hal0.providers.container import runner_family_mismatch

        if runner_family_mismatch({**cfg_dict, **scalars}) is not None:
            scalars.pop("binary", None)
        return
    if prof_runner and "profile" in changed:
        from hal0.runners import get_runner

        key = prof_runner
        try:
            runner = get_runner(key)
        except Exception:
            return  # unknown key in a hand-edited profiles.toml: leave slot alone
        sups = runner.supported_backends
        new_device = None
        if len(sups) == 1:
            lane = sups[0]
            if lane == "rocm":
                # Physical feasibility gate (D4): a ROCm-only runtime on a
                # host without the ROCm lane can never spawn — fail the apply
                # with a plain message instead of writing a doomed config.
                # The lane is /dev/kfd AND a render node (#2313): the picker
                # hides ROCm-only rows on a kfd-only box (#2354), so the apply
                # must not accept one there either. Vulkan-lane feasibility
                # stays with the existing spawn-time Vulkan-gated-pin check
                # (hal0.runners.pins.vulkan_capable_refs). Checked BEFORE any mutation so an infeasible apply
                # leaves ``scalars`` untouched (no partial write).
                from hal0.providers._gpu import rocm_lane_present

                if not rocm_lane_present():
                    raise SlotConfigError(
                        f"profile {profile_name!r} needs the {runner.title or key} "
                        "runtime (ROCm), but this host has no /dev/kfd with a "
                        "/dev/dri/renderD* render node — "
                        "pick a Vulkan-capable runtime or profile",
                        details={"profile": profile_name, "runner": key, "lane": lane},
                    )
                new_device = map_backend_to_device(lane)
            elif lane in ("vulkan", "cuda"):
                new_device = map_backend_to_device(lane)
            elif lane == "npu":
                new_device = "npu"
            elif runner.device_class == "cpu":
                new_device = "cpu"
        # Every write below happens only after the feasibility gate above has
        # already passed (or there was nothing to gate) — no partial write.
        scalars["binary"] = key
        if new_device is not None:
            scalars["device"] = new_device
        return


def check_runner_family(cfg_dict: dict[str, Any], changed_keys: set[str]) -> None:
    """Refuse a write that leaves ``binary`` naming a runner the profile cannot launch.

    Judged on the merged config, after :func:`_reconcile_device_profile`, so a
    profile change that clears the runner passes. Only a write that moves one of
    the two keys is judged: an unrelated edit did not create a state already on
    disk. The load path refuses the part of this that cannot launch at all
    (:meth:`hal0.providers.container.ContainerProvider.load_sync`).

    Raises:
        RunnerFamilyMismatch: code ``slot.runner_family_mismatch`` (HTTP 409).
    """
    if not changed_keys & {"binary", "profile"}:
        return
    from hal0.providers.container import runner_family_mismatch
    from hal0.slot_config import slot_scalar_table

    mismatch = runner_family_mismatch({**cfg_dict, **slot_scalar_table(cfg_dict)})
    if mismatch is not None:
        raise mismatch


# ── guard/merge pipeline (shared with stacks/apply.py) ──────────────────────


def _read_slot_toml_dict(path: Path) -> dict[str, Any] | None:
    """Best-effort raw read of one ``slots/*.toml`` (with the [slot] hoist).

    Returns ``None`` on a missing or malformed file — guard peer-walks skip
    those rather than blocking the caller's legitimate write (the malformed
    slot surfaces its own error on its own paths).
    """
    import tomllib

    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    slot_tbl = data.pop("slot", None)
    if isinstance(slot_tbl, dict):
        for k, v in slot_tbl.items():
            data[k] = v
    return data


def _iter_peer_configs(
    slot_name: str, slots_dir: Path | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """(name, cfg) for every readable configured slot other than ``slot_name``.

    ``slot_name`` is the DISPLAY name. On an id-keyed box (#1569) the file
    stem is the slot's numeric id and the display name lives in the body, so
    exclusion must also match the embedded name — keyed on stems alone, the
    slot's own file (``flm`` stored as ``8.toml``) counted as a peer and the
    cross-slot guards vetoed every write against the slot itself. Peers are
    likewise reported by their embedded display name when one exists.
    """
    base = Path(slots_dir) if slots_dir is not None else paths.slots_config_dir()
    if not base.is_dir():
        return []
    peers: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(base.glob("*.toml")):
        if path.stem == slot_name:
            continue
        peer = _read_slot_toml_dict(path)
        if peer is None:
            continue
        display = peer.get("name")
        if display == slot_name:
            continue
        label = (
            display if isinstance(display, str) and display and not display.isdigit() else path.stem
        )
        peers.append((label, peer))
    return peers


def check_npu_exclusivity(
    slot_name: str,
    cfg_dict: dict[str, Any],
    *,
    slots_dir: Path | None = None,
) -> None:
    """Reject a write that would land a second model-bound NPU LLM anchor.

    Sync core of :meth:`SlotManager._check_npu_exclusivity` (see its
    docstring for the full contract), shared with the stacks apply engine.
    ``slots_dir`` overrides the default config dir for engines constructed
    against a custom directory (tests).

    A slot claims the AMDXDNA chat context when it is ``device=npu,
    type=llm`` AND has a non-empty ``[model].default`` — model-presence is
    the activation signal since #1369, so a model-less NPU LLM slot is inert
    config that may coexist and the model write is what gets refused.
    """
    if not _claims_npu_anchor(cfg_dict):
        return
    offenders = [
        name for name, peer in _iter_peer_configs(slot_name, slots_dir) if _claims_npu_anchor(peer)
    ]
    if offenders:
        raise NpuExclusivityViolation(
            "only one NPU LLM slot may have a model configured at a time "
            f"(slot {slot_name!r} would conflict with {offenders[0]!r})",
            details={
                "slot": slot_name,
                "conflicting_slots": sorted(offenders),
                "hint": "clear the existing NPU LLM slot's model before configuring another",
            },
        )


def registry_model_path(model_id: str) -> str | None:
    """A registered model's file path, as the slot payload resolves ``xdna_path``."""
    if not model_id:
        return None
    try:
        from hal0.registry.store import ModelRegistry

        model = ModelRegistry().get(model_id)
    except Exception as exc:
        _log.debug(
            "slot.npu_autoload_model_lookup_failed",
            extra={"model_id": model_id, "error_type": type(exc).__name__},
        )
        return None
    path = getattr(model, "path", None) or (model.get("path") if isinstance(model, dict) else None)
    return str(path) if path else None


#: The write keys that can move the per-op/FLM autoload pair (#3666): the
#: autoload switch itself, what decides fused vs per-op (the model, the
#: binary, ``[xdna].env``, ``[server].env``), and what decides whether the slot
#: is on the NPU at all (device, type, a profile that re-derives them).
#: ``"server.env"`` stands for an update whose ``server`` table carries ``env``.
NPU_AUTOLOAD_GUARD_KEYS: frozenset[str] = frozenset(
    {"autoload", "model", "binary", "xdna", "server.env", "device", "type", "profile"}
)


def npu_autoload_changed_keys(updates: dict[str, Any]) -> set[str]:
    """The keys a partial write moves, as :func:`check_npu_autoload_conflict` reads them."""
    keys = _changed_scalar_keys(updates)
    server = updates.get("server")
    if isinstance(server, dict) and "env" in server:
        keys.add("server.env")
    return keys


def check_npu_autoload_conflict(
    slot_name: str,
    cfg_dict: dict[str, Any],
    *,
    slots_dir: Path | None = None,
    model_path_for: Callable[[str], str | None],
    changed_keys: set[str] | None = None,
) -> None:
    """Refuse a write that makes a per-op xdna slot and the FLM anchor both autoload.

    Autoload slots start from systemd at boot and never pass the load-time
    NPU guard (#3666), so the write is the only place to stop the pair. Only
    fires when the written config autoloads; state is ignored and any
    configured peer with ``autoload`` on counts. ``model_path_for`` resolves a
    model id to its file so the rule can tell fused from per-op.

    ``changed_keys`` follows :func:`check_default_uniqueness`: the keys this
    write touches (see :func:`npu_autoload_changed_keys`). When supplied and
    none is in :data:`NPU_AUTOLOAD_GUARD_KEYS`, the write cannot create the
    pair, so a box already in that state (possible before this guard) is not
    refused an unrelated edit such as a ctx-size change. ``None`` checks the
    full config, which is what ``create()`` wants.

    A peer whose env the launch would refuse (an unknown ``GGML_XDNA_*`` key
    in a hand-edited TOML) is judged per-op, as the load-time guard does,
    rather than failing this write with the peer's 422.

    Raises:
        SlotNpuConflict: ``reason="autoload"``.
    """
    from hal0.slots import npu_conflict as nc
    from hal0.slots.activation import autoload_enabled, is_xdna_slot, slot_model_id
    from hal0.slots.npu.trio import is_npu_trio_shadow
    from hal0.slots.reaper import is_pinned

    if changed_keys is not None and not changed_keys & NPU_AUTOLOAD_GUARD_KEYS:
        return

    unresolved: list[str] = []

    def role_of(cfg: dict[str, Any], *, peer: bool = False) -> nc.NpuRole | None:
        path: nc.XdnaPath | None = None
        if is_xdna_slot(cfg):
            if peer:
                try:
                    env = nc.xdna_launch_env(cfg)
                except Exception:
                    # Fail safe like the manager's peer scan: per-op is the
                    # side that excludes FLM.
                    return nc.npu_role(cfg, "per-op")
            else:
                env = nc.xdna_launch_env(cfg)
            model_id = slot_model_id(cfg)
            model_path = model_path_for(model_id) if model_id else None
            if model_id and not model_path and model_id not in unresolved:
                unresolved.append(model_id)
            path = nc.effective_xdna_path(env, model_path)
        return nc.npu_role(cfg, path)

    if not autoload_enabled(cfg_dict) or is_npu_trio_shadow(dict(cfg_dict)):
        return
    mine = role_of(cfg_dict)
    if mine is None:
        return
    peers = _iter_peer_configs(slot_name, slots_dir)
    holders: list[tuple[str, dict[str, Any]]] = [
        (name, peer)
        for name, peer in peers
        if autoload_enabled(peer) and nc.roles_conflict(mine, role_of(peer, peer=True))
    ]
    if not holders:
        return
    holder_engine = "xdna" if mine == "flm" else "flm"
    names = [n for n, _ in holders]
    unloads = list(names)
    if holder_engine == "flm":
        for n, peer in peers:
            if peer.get("served_by") in names and n not in unloads:
                unloads.append(n)
    note = "".join(
        f" (model {m} is not in the registry, so it is treated as per-op)" for m in unresolved
    )
    raise SlotNpuConflict(
        f"slot {slot_name!r} and {', '.join(names)} would both autoload and need the whole NPU"
        + note
        + "; turn autoload off on one of them",
        details={
            "slot": slot_name,
            "holders": names,
            "holder_engine": holder_engine,
            "unloads": unloads,
            "pinned": any(is_pinned(n, peer) for n, peer in holders),
            "pending": False,
            "reason": "autoload",
        },
    )


def check_default_uniqueness(
    slot_name: str,
    cfg_dict: dict[str, Any],
    *,
    slots_dir: Path | None = None,
    changed_keys: set[str] | None = None,
) -> None:
    """Reject a write that would land a second ``default=true`` per type.

    Sync core of :meth:`SlotManager._check_default_uniqueness` (see its
    docstring for the full contract), shared with the stacks apply engine.

    ``changed_keys`` is the set of keys this write actually touches. When it is
    supplied and does NOT contain ``"default"``, the check is skipped outright:
    the write isn't moving the invariant, so a pre-existing pair of stale
    ``default=true`` peers on disk is not this write's problem to fix — and
    must not veto it. (Without this, a plain ``update_config("b",
    {"n_gpu_layers": 40})`` on a slot that merely *happens* to carry
    ``default=true`` in an already-violated state gets rejected for a conflict
    it did not create.) ``None`` — the default — keeps the historical behaviour
    of validating the full merged dict, which is what ``create()`` wants: there
    every key is new.
    """
    if changed_keys is not None and "default" not in changed_keys:
        return
    if cfg_dict.get("default") is not True:
        return
    type_ = cfg_dict.get("type")
    if not type_:
        return
    offenders = [
        name
        for name, peer in _iter_peer_configs(slot_name, slots_dir)
        if peer.get("type") == type_ and peer.get("default") is True
    ]
    if offenders:
        raise SlotConfigError(
            f"slot type {type_!r} already has a default=true slot "
            f"(slot {slot_name!r} would conflict with {offenders[0]!r})",
            details={
                "slot": slot_name,
                "type": type_,
                "conflicting_slots": sorted(offenders),
                "hint": "clear the existing default before setting another",
            },
        )


# ── model ↔ engine fit ──────────────────────────────────────────────────────


def slot_is_flm(cfg: Any) -> bool:
    """True when the slot drives the NPU / FastFlowLM engine.

    Read off the slot's own scalars (``device`` normalised through
    ``BACKEND_TO_DEVICE`` so an old ``backend``-era token still counts, or an
    explicit ``provider = "flm"``) rather than a profile lookup: this runs on
    the write path, which must not resolve (and possibly persist) a profile.
    A slot on the xdna runner (``binary = "xdna"``, ADR-0057) sits on the NPU
    but runs llama-server on plain GGUF, so it is not an FLM slot.
    """
    from hal0.model_meta import BACKEND_TO_DEVICE
    from hal0.slot_config import slot_scalar_table
    from hal0.slots.activation import is_xdna_slot

    raw = _cfg_to_dict(cfg)
    # The whole dict, not the scalar table: is_xdna_slot applies the loader's
    # "[slot] wins, root still counts" rule, which the table alone would drop.
    if is_xdna_slot(raw):
        return False
    scalars = slot_scalar_table(raw)
    device = str(scalars.get("device") or "").strip().lower()
    if BACKEND_TO_DEVICE.get(device, device) == "npu":
        return True
    if str(scalars.get("provider") or "").strip().lower() == "flm":
        return True
    return _profile_is_flm(scalars.get("profile"))


def _profile_is_flm(profile_name: Any) -> bool:
    """Whether the slot's profile belongs to the FLM runtime family (read-only).

    The launch path picks FastFlowLM from the profile's runtime family even
    with no ``device``/``provider`` on the slot (``_spec_provider_for``), so
    the fit check must too. See :func:`profile_runtime_family`.
    """
    return profile_runtime_family(profile_name) == "flm"


def profile_runtime_family(profile_name: Any) -> str | None:
    """The runtime family of the slot's profile, read-only; ``None`` when unknown.

    Reads ``profiles.toml`` directly, never ``ProfileCatalog.resolve`` (which can
    persist a shipped seed): an unseeded ``flm`` profile is recognised by name,
    as ``_runtime_family`` does. Any failure reads as "unknown", never an error:
    this runs on the write path, which only refuses a positively identified
    mismatch.
    """
    if not isinstance(profile_name, str) or not profile_name:
        return None
    try:
        from hal0.config.loader import load_profiles_config
        from hal0.profiles import runtime_family_of

        prof = load_profiles_config().profile.get(profile_name)
        if prof is None:
            return "flm" if profile_name == "flm" else None
        return str(runtime_family_of(profile_name, prof))
    except Exception:
        return None


def model_is_flm(model_id: str, registry: Any) -> bool | None:
    """Whether ``model_id`` is an FLM (NPU) model; ``None`` when unknown.

    Registry rows answer through the same ``provider`` -> backend-tag
    derivation ``/api/models`` serves as ``provider_effective``. FLM-owned
    ``<tag>-FLM`` ids that are installed host-side (never registry rows) are
    FLM too. An id neither source knows is *unknown*, not "not FLM": the guard
    only refuses a positively identified mismatch.
    """
    from hal0.model_meta import derive_model_provider

    if registry is not None:
        try:
            model = registry.get(model_id)
        except Exception:
            model = None
        if model is not None:
            provider = getattr(model, "provider", None) or derive_model_provider(
                getattr(model, "backends", None)
            )
            return provider == "flm"
    from hal0.providers.flm import is_installed_flm_id

    return True if is_installed_flm_id(model_id) else None


def check_model_fits_slot(slot_name: str, cfg: Any, model_id: str | None, registry: Any) -> None:
    """Refuse binding an FLM model to a non-FLM slot, or a non-FLM one to an FLM slot.

    FLM models run only on the NPU (``flm`` runner, format ``flm``); the GPU/CPU
    llama.cpp runners (format ``gguf``) cannot load them, and an FLM slot cannot
    serve a GGUF. Without this the bind is accepted and the slot crash-loops at
    load. ``cfg`` is the slot's config AFTER the write (merged), so a write that
    changes ``device`` and ``model`` together is judged on the final pair.
    Unknown models pass (see :func:`model_is_flm`).

    Raises:
        SlotConfigError: a positively identified engine mismatch (HTTP 400,
            code ``slot.model_engine_mismatch``).
    """
    if not model_id:
        return
    flm_model = model_is_flm(str(model_id), registry)
    if flm_model is None:
        return
    flm_slot = slot_is_flm(cfg)
    if flm_model == flm_slot:
        return
    if flm_model:
        msg = (
            f"model {model_id!r} is an FLM (NPU) model and cannot run on slot "
            f"{slot_name!r}, which is not an NPU slot"
        )
        hint = "pick a GGUF model for this slot, or bind the FLM model to an NPU slot"
    else:
        msg = f"model {model_id!r} is not an FLM model and cannot run on NPU slot {slot_name!r}"
        hint = "pick an FLM model for this NPU slot"
    raise SlotConfigError(
        msg,
        details={"slot": slot_name, "model_id": str(model_id), "hint": hint},
        code="slot.model_engine_mismatch",
    )


def check_model_registered(
    slot_name: str,
    cfg: Any,
    model_id: str | None,
    registry: Any,
    *,
    current_model_id: str | None = None,
) -> None:
    """Refuse binding a slot to a model id hal0 cannot resolve (#2668).

    ``load`` and ``swap`` already answer an unresolvable id with a 404, but a
    config write used to store it: the next ``load`` then served a same-capability
    stand-in (:func:`hal0.registry.fallback.resolve_servable_model`) under a
    ``ready`` state that gave no hint the configured model was never used.

    An id passes when any of these holds:

    * ``registry`` is ``None`` (nothing to judge against, as :func:`model_is_flm`);
    * ``model_id`` is empty, or equals ``current_model_id`` (the slot already
      carries it, so re-sending it is not a new bind — a slot file that predates
      this guard still saves its other fields);
    * the slot is an NPU/FLM slot or a ComfyUI slot: their models are engine tags
      and catalogue image models, never registry rows
      (``resolve_servable_model`` leaves them alone too);
    * the slot's engine is self-managed (``SELF_MANAGED_PROVIDERS``: Kokoro,
      Qwen3-TTS, Moonshine, VibeVoice): it serves baked-in or operator-staged
      weights and its model id is not a registry row
      (:func:`hal0.slots.state.provider_requires_model` owns that fact);
    * :func:`hal0.model_meta.is_resolvable` — a registry row or an installed FLM id;
    * the id is in the curated catalogue, which ``load`` pulls on demand.

    Raises:
        BadRequest: code ``validation.model_not_registered`` (HTTP 400).
    """
    if not model_id or registry is None or model_id == current_model_id:
        return
    provider = _cfg_effective_provider(cfg)
    if slot_is_flm(cfg) or provider == "comfyui" or not provider_requires_model(provider):
        return
    from hal0.model_meta import is_resolvable
    from hal0.registry.curated import get_curated

    if is_resolvable(model_id, registry) or get_curated(model_id) is not None:
        return
    from hal0.errors import BadRequest

    raise BadRequest(
        f"model {model_id!r} is not registered, so slot {slot_name!r} cannot bind it "
        "(slot not touched). Register it with `hal0 model add <path>` or `hal0 model scan`, "
        "pull a curated one with `hal0 model pull <alias>`, or pick a registered id from "
        "`hal0 model list`",
        code="validation.model_not_registered",
        details={
            "slot": slot_name,
            "model_id": str(model_id),
            "hint": "register the model (hal0 model add / scan / pull), then retry",
        },
    )


def guard_slot_write_payload(updates: dict[str, Any]) -> None:
    """Run the slot-write PARTITION boundary over an in-process write payload.

    The key-space partitions the HTTP slot-config routes enforce
    (``api.routes.slots._reject_slot_tuning_keys`` +
    ``_reject_unknown_config_keys`` → ``reject_removed_slot_keys``), applied
    to a raw ``updates`` dict so an IN-PROCESS writer that never passes
    through a FastAPI handler is held to the same contract:

      - :func:`~hal0.slot_config.reject_slot_tuning_keys` — every tune
        (context window, ``[server].extra_args``, ``parallel``,
        ``chat_template``, ``mtp``, ``enable_thinking``, ``vision``,
        ``workers``) belongs on the slot's profile (ADR-0029 §5). Without
        this an in-process writer would persist a file that then fails to
        load as ``slot.unconverted``.
      - :func:`~hal0.slot_config.reject_unknown_slot_keys` — a key
        ``SlotConfig`` does not declare (``extra="forbid"``) would fail the
        slot's next load, and a key hal0 removed (``enabled``, #1369) would
        be inert debris while the caller believes the setting took. Removed
        keys are reported with their replacement.

    Checked against ``updates`` (the write payload), NEVER the merged result:
    moving a stale tuning key off a slot file is the operator's job (the
    one-shot converter is gone), not this guard's.

    Raises:
        hal0.errors.BadRequest: the payload crosses a partition.
    """
    from hal0.slot_config import reject_slot_tuning_keys, reject_unknown_slot_keys

    reject_slot_tuning_keys(updates)
    reject_unknown_slot_keys(updates)


def reconcile_slot_updates(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Normalize + merge ``updates`` onto ``base`` and keep device/profile coherent.

    The write-side projection shared by ``SlotManager.update_config`` and the
    stacks apply engine: the copy-safe one-level merge
    (:func:`hal0.slot_config.merge_slot_config`) followed by
    :func:`_reconcile_device_profile` driven by exactly the keys the caller
    changed. Returns a fresh dict; ``base`` is never mutated.

    ADR-0029 §5: a tuning key in ``updates`` is refused here
    (``slot.tuning_key_denied``), so no in-process writer — including
    ``SlotManager.update_config`` — can persist a slot file that would then
    fail to load as ``slot.unconverted``.

    Raises:
        hal0.errors.BadRequest: ``updates`` carries a tuning key.
    """
    from hal0.slot_config import reject_identity_change, reject_slot_tuning_keys

    # A slot's name and id decide its file, unit and container names: a write
    # may not set or change them (slot.identity_key_denied).
    reject_identity_change(base, updates)
    reject_slot_tuning_keys(updates)
    merged = merge_slot_config(base, updates)
    _reconcile_device_profile(merged, set(updates.keys()))
    return merged


def guard_and_normalize_tune(merged: dict[str, Any], updates: dict[str, Any]) -> None:
    """Validate, guard and normalize a ``tune`` write on the projected config.

    The one place every in-process writer (``PUT /config`` through
    ``SlotManager.update_config``, ``SlotManager.create``, the stacks apply
    engine) checks a ``[tune]`` update. Does nothing unless *updates* carries a
    ``tune`` key. ``tune: null`` drops the table from *merged* (on either file
    shape). Otherwise: value ranges first (a bad value would persist and then
    fail the slot's next typed load), then
    :func:`hal0.slots.tune.guard_tune_write` (``slot.tune_not_supported`` /
    ``slot.tune_pinned_by_flags``), and finally ``merged["tune"]`` is replaced by
    the coerced model dump, so what lands on disk is the typed value (``"off"``
    becomes ``False``), with ``None`` keys dropped and an empty table removed.

    Only the keys *updates* carries are judged. A key already stored in the slot
    file that this write does not touch is kept when it is valid and dropped
    when it is not (a hand edit or an older build left it): the read path
    already ignores such a key (:func:`hal0.slots.tune.slot_tune_table_valid`,
    the one owner of "which stored keys count"), so refusing the write for it
    named a row the drawer never shows and left the operator no field to fix.
    """
    if "tune" not in updates:
        return
    tune_update = updates["tune"]
    if tune_update is None:
        # merge_slot_config sends a scalar-valued None into [slot] on a nested
        # file, which leaves the root [tune] table behind.
        merged.pop("tune", None)
        return
    from pydantic import ValidationError

    from hal0.config.schema import SlotTuneConfig
    from hal0.errors import BadRequest, Hal0Error
    from hal0.slots.tune import guard_tune_write, slot_tune_table_valid

    if not isinstance(tune_update, dict):
        raise BadRequest(
            "tune must be an object of overrides (or null to clear it)",
            code="validation.tune_invalid",
        )
    stored = {
        k: v
        for k, v in (merged.get("tune") or {}).items()
        if v is not None and k not in tune_update
    }
    slot_name = merged.get("name") or (merged.get("slot") or {}).get("name")
    kept = slot_tune_table_valid({"name": slot_name, "tune": stored})
    dropped = sorted(set(stored) - set(kept))
    raw = {**kept, **{k: v for k, v in tune_update.items() if v is not None}}
    bad_bool = [k for k in ("ctx_size", "reasoning_budget") if isinstance(raw.get(k), bool)]
    if bad_bool:
        raise BadRequest(
            "invalid tune override: " + ", ".join(f"{k}: must be an integer" for k in bad_bool),
            code="validation.tune_invalid",
            details={"errors": [{"loc": [k], "msg": "must be an integer"} for k in bad_bool]},
        )
    try:
        normalized = SlotTuneConfig.model_validate(raw).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise BadRequest(
            "invalid tune override: "
            + "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()),
            code="validation.tune_invalid",
            details={"errors": [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]},
        ) from exc

    # A pure per-key clear (the console's "back to the profile") removes
    # overrides; like ``tune: null`` it can never be refused, even on a slot
    # where the key is unsupported or pinned by the profile's flags.
    if any(v is not None for v in tune_update.values()):
        # Scalars live in [slot] on a nested-shape file and at the root on a flat one.
        view = {**{k: v for k, v in merged.items() if k != "slot"}, **(merged.get("slot") or {})}
        profile = None
        if any(
            tune_update.get(k) is not None for k in ("enable_thinking", "speculation", "ctx_size")
        ):
            # Only the thinking pin and the engine family (a halogen slot has no
            # n-gram drafter and a native context window) need the profile; a
            # profile that does not resolve is not this guard's error (the launch
            # path owns that), so those checks are skipped rather than blocking
            # the write.
            from hal0.providers.container import resolve_slot_profile

            try:
                profile = resolve_slot_profile(view)
            except Hal0Error:
                profile = None
        # Judged on the validated values (a numeric string has been coerced by
        # now), and only for the keys this write carries, not the stored table.
        carried = {
            k: normalized[k] for k, v in tune_update.items() if v is not None and k in normalized
        }
        guard_tune_write(view, {**updates, "tune": carried}, profile)

    if dropped:
        import logging

        logging.getLogger(__name__).warning(
            "slot.tune_stored_key_dropped slot=%s keys=%s: invalid stored [tune] keys were not "
            "carried into this write, the profile's value applies",
            slot_name,
            ",".join(dropped),
        )
    if normalized:
        merged["tune"] = normalized
    else:
        merged.pop("tune", None)


#: Stored tune keys whose validity depends on the profile's engine family, so a
#: profile switch must re-judge them (#3281).
_PROFILE_JUDGED_TUNE_KEYS = ("ctx_size", "speculation")


def _tune_updates_for_profile_switch(
    merged: dict[str, Any], updates: dict[str, Any]
) -> dict[str, Any]:
    """*updates*, plus the stored engine-family-sensitive tune keys on a profile switch.

    ``guard_and_normalize_tune`` judges only the keys a write carries, so a
    ``profile`` change alone left a stored ``ctx_size`` past a halogen engine's
    native window unjudged (the next load exited 2). Carrying those stored keys
    into the same guard keeps one code path and one error
    (``slot.tune_unsupported_value``).
    """
    if "profile" not in updates or "tune" in updates:
        return updates
    stored = merged.get("tune") or {}
    carried = {k: stored[k] for k in _PROFILE_JUDGED_TUNE_KEYS if stored.get(k) is not None}
    return {**updates, "tune": carried} if carried else updates


def guard_and_normalize_xdna(merged: dict[str, Any], updates: dict[str, Any]) -> None:
    """Validate, guard and normalize an ``xdna`` write on the projected config.

    Mirrors :func:`guard_and_normalize_tune`'s shape for the ``[xdna]`` table.
    Does nothing unless *updates* carries an ``xdna`` key. ``xdna: null``
    drops the table from *merged*. Otherwise:

      - refuses ``[xdna]`` on a slot whose (post-write) ``binary`` is not
        ``"xdna"`` (``slot.xdna_not_supported``);
      - ``pmode`` is validated via
        :func:`hal0.runners.knobs.validate_xdna_pmode` (400 naming the
        allowed list);
      - ``env`` is screened via :func:`hal0.runners.knobs.screen_xdna_env`
        (400 naming the bad key);
      - ``host_xrt`` must be an absolute path (400 otherwise).

    On success, ``merged["xdna"]`` is replaced with the typed model dump
    (``exclude_none``) so what lands on disk is the coerced value.

    Raises:
        hal0.errors.BadRequest: any of the above checks fails.
    """
    if "xdna" not in updates:
        return
    xdna_update = updates["xdna"]
    if xdna_update is None:
        merged.pop("xdna", None)
        return
    from hal0.errors import BadRequest

    if not isinstance(xdna_update, dict):
        raise BadRequest(
            "xdna must be an object of {pmode, env, host_xrt} (or null to clear it)",
            code="validation.xdna_invalid",
        )
    binary = merged.get("binary") or (merged.get("slot") or {}).get("binary")
    if binary != "xdna":
        slot_name = merged.get("name") or (merged.get("slot") or {}).get("name") or "?"
        raise BadRequest(
            f"slot {slot_name!r} is not an xdna slot (binary={binary!r}); "
            'the [xdna] table only applies to a slot with binary="xdna"',
            code="slot.xdna_not_supported",
            details={"slot": slot_name, "binary": binary},
        )

    from hal0.runners.knobs import refuse_xdna_pinned_env, screen_xdna_env, validate_xdna_pmode

    pmode = xdna_update.get("pmode")
    validate_xdna_pmode(pmode)

    env = xdna_update.get("env")
    if env is not None and not isinstance(env, dict):
        raise BadRequest(
            "xdna.env must be an object of env-var overrides", code="validation.xdna_invalid"
        )
    if env:
        for key in env:
            if not str(key).startswith("GGML_XDNA_"):
                raise BadRequest(
                    f"xdna.env key {key!r} is not a GGML_XDNA_* variable; "
                    "[xdna].env only accepts GGML_XDNA_* overrides",
                    code="validation.xdna_env_invalid",
                    details={"key": key},
                )
    screen_xdna_env(env)
    refuse_xdna_pinned_env(env)

    host_xrt = xdna_update.get("host_xrt")
    if host_xrt is not None:
        if not isinstance(host_xrt, str) or not host_xrt:
            raise BadRequest(
                "xdna.host_xrt must be a non-empty string path", code="validation.xdna_invalid"
            )
        if not Path(host_xrt).is_absolute():
            raise BadRequest(
                f"xdna.host_xrt must be an absolute path; got {host_xrt!r}",
                code="validation.xdna_invalid",
                details={"value": host_xrt},
            )

    from pydantic import ValidationError

    from hal0.config.schema import XdnaConfig

    try:
        normalized = XdnaConfig.model_validate(xdna_update).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise BadRequest(
            "invalid xdna override: "
            + "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()),
            code="validation.xdna_invalid",
            details={"errors": [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]},
        ) from exc
    if normalized:
        merged["xdna"] = normalized
    else:
        merged.pop("xdna", None)


def guard_xdna_slot_shape(merged: dict[str, Any], changed_keys: set[str] | None = None) -> None:
    """Refuse an xdna slot write that pins nothing hal0 keeps pinned, or is not chat.

    Two checks on the merged config of a slot whose ``binary`` is xdna:

      - ``[server].env`` setting a pinned xdna variable
        (:data:`hal0.runners.knobs.XDNA_PINNED_ENV`, i.e.
        ``GGML_XDNA_PGEMM_GLU_A``) to another value: the same 400 as the
        ``[xdna].env`` route, because the launch merges both into one env;
      - a ``type`` other than ``llm``: xdna is a llama-server chat runner, and
        an xdna ``transcription``/``embedding`` slot would read as an FLM trio
        shadow (``slot.xdna_not_supported``).

    ``changed_keys`` limits the check to writes that move ``server``,
    ``binary`` or ``type`` (an unrelated edit did not create a state already
    on disk); ``None`` (create) always checks.

    Raises:
        hal0.errors.BadRequest: either check fails.
    """
    from hal0.slots.activation import is_xdna_slot

    if not is_xdna_slot(merged):
        return
    if changed_keys is not None and not changed_keys & {"server", "binary", "type"}:
        return
    from hal0.runners.knobs import refuse_xdna_pinned_env

    refuse_xdna_non_llm(merged)
    server = merged.get("server")
    env = server.get("env") if isinstance(server, dict) else None
    if isinstance(env, dict):
        refuse_xdna_pinned_env(env)
    if changed_keys is None or "binary" in changed_keys:
        # An [npu] table is FLM's modality switch; on an xdna slot it is inert,
        # and a leftover one from before a binary flip would advertise FLM
        # ASR/embed tags. Drop it as the slot becomes xdna.
        merged.pop("npu", None)


def refuse_xdna_non_llm(cfg: dict[str, Any]) -> None:
    """Refuse an xdna slot whose ``type`` is not ``llm`` (``slot.xdna_not_supported``).

    The xdna runner serves chat only. Shared by the write seam
    (:func:`guard_xdna_slot_shape`) and the launch seam
    (``ContainerProvider.check_load``), which catches a hand-edited file.
    """
    from hal0.errors import BadRequest
    from hal0.slot_config import slot_scalar_table
    from hal0.slots.activation import is_xdna_slot

    if not is_xdna_slot(cfg):
        return
    slot_type = str(slot_scalar_table(cfg).get("type") or cfg.get("type") or "llm")
    if slot_type != "llm":
        slot_name = cfg.get("name") or (cfg.get("slot") or {}).get("name") or "?"
        raise BadRequest(
            f"slot {slot_name!r} is type {slot_type!r}, but the xdna runner serves "
            "chat (type llm) only; pick another runtime for this slot",
            code="slot.xdna_not_supported",
            details={"slot": slot_name, "type": slot_type, "binary": "xdna"},
        )


def _changed_scalar_keys(updates: dict[str, Any]) -> set[str]:
    """The keys a write moves, with a nested ``[slot]`` table's keys hoisted."""
    keys = set(updates.keys())
    slot_tbl = updates.get("slot")
    if isinstance(slot_tbl, dict):
        keys |= set(slot_tbl.keys())
    return keys


def reconcile_and_guard_slot_config(
    slot_name: str,
    base: dict[str, Any],
    updates: dict[str, Any],
    *,
    slots_dir: Path | None = None,
) -> dict[str, Any]:
    """The full guarded write pipeline: partition + normalize + merge + guards.

    Raises :class:`SlotConfigError` / :class:`NpuExclusivityViolation` when the
    projected config is incoherent (conflicting device+profile backends) or
    violates a cross-slot invariant (second model-bound NPU anchor, second
    default=true of a type). Used by the stacks apply engine so a stack can no
    longer persist what ``update_config`` would have refused.

    Runs :func:`guard_slot_write_payload` FIRST so the key-space partition is
    enforced before any merge work: previously this pipeline checked only the
    two cross-slot invariants, so ``POST /api/stacks/{slug}/apply`` could land
    profile-owned ``mtp``/``enable_thinking``/``vision`` (and unscreened
    ``[server].extra_args``) on an existing slot's TOML that
    ``PUT /api/slots/{name}/config`` 400s on. The guard lives HERE, at the one
    shared in-process guarded write path, rather than at the stacks call site,
    so every future caller inherits it — this function's whole reason to exist
    is "a writer can no longer persist what ``update_config`` would refuse".

    Raises:
        hal0.errors.BadRequest: ``updates`` carries a key the slot does not own.
    """
    guard_slot_write_payload(updates)
    if "port" in updates:
        # Same range check as the HTTP routes: update_config, stacks apply and
        # the orchestrators write through here and must not persist a port
        # ``SlotConfig`` rejects (#3858). Update-only: ``create`` takes an
        # already-normalised config and has its own route-level check.
        from hal0.slots.port_alloc import validate_explicit_slot_port

        validate_explicit_slot_port(updates["port"])
    merged = reconcile_slot_updates(base, updates)
    check_runner_family(merged, set(updates.keys()))
    guard_and_normalize_tune(merged, _tune_updates_for_profile_switch(merged, updates))
    guard_and_normalize_xdna(merged, updates)
    guard_xdna_slot_shape(merged, _changed_scalar_keys(updates))
    check_npu_exclusivity(slot_name, merged, slots_dir=slots_dir)
    check_npu_autoload_conflict(
        slot_name,
        merged,
        slots_dir=slots_dir,
        model_path_for=registry_model_path,
        changed_keys=npu_autoload_changed_keys(updates),
    )
    # Only the keys this apply actually carries drive the SC-4 guard — an
    # unrelated stack field must not be blocked by a stale duplicate-default
    # state it neither created nor touches.
    check_default_uniqueness(
        slot_name,
        merged,
        slots_dir=slots_dir,
        changed_keys=set(updates.keys()),
    )
    return merged


__all__ = [
    "_cfg_effective_backend",
    "_cfg_effective_provider",
    "_iter_peer_configs",
    "_read_slot_toml_dict",
    "_reconcile_device_profile",
    "check_default_uniqueness",
    "check_model_fits_slot",
    "check_model_registered",
    "check_npu_exclusivity",
    "check_runner_family",
    "guard_and_normalize_tune",
    "guard_and_normalize_xdna",
    "guard_slot_write_payload",
    "guard_xdna_slot_shape",
    "model_is_flm",
    "reconcile_and_guard_slot_config",
    "reconcile_slot_updates",
    "refuse_xdna_non_llm",
    "slot_is_flm",
]
