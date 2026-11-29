"""Capability/path routing heuristics — dispatcher resolution Step 4.

Extracted from :mod:`hal0.dispatcher.router` (finding DR-12) so the router
module no longer mixes the last-resort path/name heuristics with the core
registry/passthrough resolution logic.

This is a **leaf** module: it depends only on :mod:`hal0.errors`,
:mod:`hal0.slots.manager` (``SLOT_ALIASES``) and
:mod:`hal0.upstreams.registry` — never on ``router`` — so ``router`` can
``from hal0.dispatcher._capability_resolve import resolve_by_capability``
back without creating an import cycle.  ``router`` re-exports
:func:`resolve_by_capability` and :class:`LegacyResolutionFailed` verbatim
(and keeps them in ``__all__``), so every existing call site and importer
keeps working unchanged.  Routing behaviour is preserved verbatim — this is
a lift-and-shift, not a logic change.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from hal0.errors import CapabilityMismatch, Hal0Error
from hal0.slots._cfg_helpers import non_chat_signal
from hal0.slots.activation import slot_model_id
from hal0.slots.config_write import slot_is_flm
from hal0.slots.manager import SLOT_ALIASES
from hal0.upstreams.registry import Upstream, UpstreamRegistry

# Path default used only for routing — never written back into the body.
# Mirrors haloai lib/dispatcher.py:_DEFAULT_MODEL.
# ADR-0023: the default/fallback LLM anchor is the `agent` slot (was `chat`).
# Kept here (a leaf module) and imported by ``router`` so the two resolution
# steps that reference it share a single source without an import cycle.
_DEFAULT_MODEL = "agent"


# ── Capability/path routing constants ─────────────────────────────────────────
#
# Path + model-name heuristics that route a request to a slot when the registry
# and warm caches have nothing to say (the last-resort dispatch step).  Absorbed
# from the retired ``dispatcher.proxy`` module (ported from haloai
# ``lib/proxy.py``); operator muscle memory ("slot named coding-1m" addressing)
# and the four capability endpoints (embed/rerank/tts/image — whose model names
# the registry doesn't bind) depend on these heuristics.

# Path fragments that pin a request to the embed slot regardless of model.
# Mirrors haloai lib/proxy.py:51-58 (embeddings only; rerank split to its own
# dedicated slot in Phase C — see _RERANK_PATHS below).
_EMBED_PATHS = ("/embeddings",)

# Path fragments that pin a request to the dedicated rerank slot (vulkan
# llama-server with --reranking, port 8083, added Phase C task C5).
# Both /rerankings (hal0's public OpenAI-compat route) and /rerank (llama-
# server's native endpoint shape) route here; the dispatcher applies
# _UPSTREAM_PATH_REWRITES to translate /v1/rerankings → /v1/rerank on the
# outgoing upstream request (llama-server serves POST /rerank natively, not
# /rerankings).
_RERANK_PATHS = ("/rerankings", "/rerank")

# Path fragments that pin a request to the TTS slot (kokoro container).
# Model-id matching is unreliable — the kokoro container advertises "kokoro"
# while clients send "kokoro-v1", "tts", etc. — so we route by path instead.
# Only /audio/speech (synthesis); /audio/transcriptions is STT, not TTS.
_TTS_PATHS = ("/audio/speech",)

# Path fragments that pin a request to the image-gen slot (ComfyUI). The
# OpenAI shape is `/v1/images/generations` — when that hits this step we don't
# want it routed to the chat slot.
_IMAGE_PATHS = ("/images/generations", "/images/edits", "/images/variations")

# Substrings in the model name that pin to known slot roles.  Order matters:
# the ":" (FLM tag-style id) check runs before the bare-name substring checks
# so that "qwen3.5:embed" still routes to the NPU rather than to embed.
_EMBED_NAME_HINTS = ("embed", "rerank")

# Speech-to-text path (served by ``type = "transcription"`` slots).
_STT_PATHS = ("/audio/transcriptions",)

# Capability slot TYPES (a ``hal0.model_meta.SLOT_TYPES`` member) mapped to the
# request-path fragments they serve.  The authority for both dispatch-time
# capability gates (#3807): a slot's declared ``type`` is what the CLI's
# ``--type`` sets and what "determines how the dispatcher routes requests", so
# an operator-created ``--type reranking`` slot named ``zzrr`` is gated exactly
# like the stock ``rerank`` slot.  ``--reranking`` implies llama-server's
# embedding mode, so a reranking slot serves ``/embeddings`` too.  ``llm`` is
# deliberately absent: chat slots are gated by their mode flags instead
# (:func:`guard_chat_slot_capability`).
_CAPABILITY_ONLY_TYPE_PATHS: dict[str, tuple[str, ...]] = {
    "embedding": _EMBED_PATHS,
    "reranking": (*_RERANK_PATHS, *_EMBED_PATHS),
    "tts": _TTS_PATHS,
    "image": _IMAGE_PATHS,
    "transcription": _STT_PATHS,
}

# Fallback for when the resolved slot's config is not available (no slot
# manager wired, slot inventory unreadable): the stock role names, keyed by
# the ``slot_name`` behind the resolved upstream — same for local
# ``kind="slot"`` upstreams and container-backed remotes (#1894).  Only
# consulted when the slot type is unknown; a known type always wins.
_CAPABILITY_ONLY_SLOT_PATHS: dict[str, tuple[str, ...]] = {
    "embed": _EMBED_PATHS,
    "rerank": _RERANK_PATHS,
    "tts": _TTS_PATHS,
    "img": _IMAGE_PATHS,
}

# Chat/completions-shaped request paths.  "/completions" is a substring of
# both "/v1/completions" and "/v1/chat/completions", so one fragment covers
# both OpenAI-compat completion shapes.
_CHAT_SHAPED_PATHS = ("/completions",)


# ── Typed error ───────────────────────────────────────────────────────────────


class LegacyResolutionFailed(Hal0Error):
    """Raised when the capability/path heuristics find no slot to serve a request.

    Carries a ``dispatch.legacy_unresolved`` code so the structured error
    envelope distinguishes "nothing in registry AND nothing in capability
    routing" from "registry binding pointed at an unknown upstream."  The
    code string is part of the error contract (clients/dashboard key on it),
    so it is preserved verbatim from the retired ``dispatcher.proxy`` module.

    ``dispatch()`` wraps this into a client-facing ``NoRouteFound``
    (404) — callers never see ``dispatch.legacy_unresolved`` directly, only
    via ``details.legacy_error``.
    """

    code = "dispatch.legacy_unresolved"
    status = 404


def resolve_by_capability(  # TIER1
    path: str,
    body: dict[str, Any] | None,
    upstreams: UpstreamRegistry,
    *,
    tts_slot: str | None = None,
    embed_slot: str | None = None,
) -> Upstream:
    """Resolve a request to a slot Upstream using path+name heuristics.

    The last-resort dispatch step (Step 4): used when the registry and warm
    caches have nothing to say.  Absorbed verbatim from the retired
    ``dispatcher.proxy.resolve_slot`` (haloai ``lib/proxy.py``); returns a
    typed :class:`Upstream` (or raises a typed error) instead of the old
    ``(slot_name, port)`` tuple.

    Resolution rules (in order):
      1. ``/embeddings`` in path → ``embed`` slot.
      2. ``/rerankings`` or ``/rerank`` in path → ``rerank`` slot (Phase C;
         outgoing path is rewritten to ``/v1/rerank`` by the dispatcher —
         llama-server's native reranking endpoint is ``POST /rerank``, not
         ``/rerankings``).
      3. ``/audio/speech`` in path → the ``tts_slot`` the dispatcher picked by
         slot type (:func:`select_slot_by_type`, #2784), else the seeded ``tts``
         slot (kokoro; model-id unreliable).
      4. ``/images/...`` in path → ``img`` slot (ComfyUI).

    Path-pinned candidates (rules 1-4) accept either a local ``kind="slot"``
    upstream or a container-backed ``kind="remote"`` upstream whose
    ``slot_name`` matches the candidate (container slots register as remotes
    via ``SlotManager._register_container_upstream``, #656).  All other rules
    require ``kind="slot"``.
      5. Model id contains ``:`` (FLM tag-style) → ``npu`` slot.
      6. (Unused. Image model ids have no name rule: the image catalog owns
         them and ``img`` is reached by the rule-4 path pin. The numbering
         skips 6 because ADRs and release-validation notes cite rules 7 and 9
         by number.)
      7. Model id contains ``embed`` or ``rerank`` substring → ``embed`` slot.
         (If no embed slot is registered this fails resolution below and the
         dispatcher surfaces the documented clean 404; if one IS registered,
         the dispatch-time :func:`guard_capability_mismatch` choke point
         raises the typed 409 before any upstream call — #1894.)
      8. Model id exactly matches a registered slot upstream name (other
         than the default ``agent`` anchor) → that slot.  Back-compat alias
         (``embed-rerank`` → ``rerank``) is resolved first.
      9. Fallback → ``agent`` slot (ADR-0023 default anchor).

    Args:
        path:       The original request path (e.g. "/v1/chat/completions").
        body:       Parsed JSON body dict (may be None for GETs).
        upstreams:  Registry to resolve slot names against.
        tts_slot:   Name of a serving ``type = "tts"`` slot already chosen for
                    this request; replaces the seeded ``tts`` name on rule 3.

    Returns:
        An :class:`Upstream` representing the slot to forward to.

    Raises:
        LegacyResolutionFailed: If the heuristics select a slot name but no
            matching slot Upstream is registered.  Carries a
            ``dispatch.legacy_unresolved`` code via the typed Hal0Error envelope.
    """
    candidate: str | None = None
    # Path-pinned candidates ("route purely by path") may also resolve to a
    # container-backed kind="remote" upstream for that slot — container slots
    # register via SlotManager._register_container_upstream as kind="remote"
    # with slot_name set (#656), and a registered container remote for a
    # path-pinned slot is exactly the right target.  Model-name rules keep
    # the strict kind=="slot" gate.
    path_pinned = False

    # Rule 1 — path-based pin (embeddings → embed slot).
    if any(frag in path for frag in _EMBED_PATHS):
        # The dispatcher picks WHICH embedding slot by type and bound model, as
        # it does for speech (#4017): a box with two embedding slots routes a
        # request for the second slot's model to it, not to the seeded one.
        candidate = embed_slot or "embed"
        path_pinned = True
    # Rule 2 — rerank path pin (/rerankings or /rerank → rerank slot, Phase C).
    # The public route is /v1/rerankings; the upstream rewrite
    # (/v1/rerankings → /v1/rerank) is applied by the dispatcher before
    # forwarding (llama-server's native endpoint is POST /rerank).
    elif any(frag in path for frag in _RERANK_PATHS):
        candidate = "rerank"
        path_pinned = True
    # Rule 3 — TTS path pin (/audio/speech → tts slot).
    # Model-id matching is unreliable for kokoro (server advertises "kokoro",
    # clients send "kokoro-v1"/"tts"/etc.) so the path decides the capability;
    # the dispatcher picks WHICH tts slot by type (#2784) and hands it in as
    # ``tts_slot``, defaulting to the seeded name.
    elif any(frag in path for frag in _TTS_PATHS):
        candidate = tts_slot or "tts"
        path_pinned = True
    # Rule 4 — image-generation path pins to the img slot.  img is a
    # container slot post-Phase-D (ComfyUI via podman, registers as a
    # kind="remote" upstream) — same container-remote acceptance as the
    # embed/tts/rerank path pins.
    elif any(frag in path for frag in _IMAGE_PATHS):
        candidate = "img"
        path_pinned = True
    elif body:
        model = body.get("model", "")
        if isinstance(model, str) and model:
            m = model.lower()
            # Rule 5 — FLM tag format "name:tag" routes to NPU.
            if ":" in model:
                candidate = "flm"
            # Rule 7 — name-substring pin (embed/rerank → embed slot).
            #
            # Deliberately still *routes* rather than raising: when no embed
            # slot is registered (the fresh-install/offline default) this
            # candidate fails resolution below and ``dispatch()`` wraps it
            # into the documented clean typed 404 (``dispatch.no_route`` —
            # the contract recorded in tests/release-validation
            # regressions.yaml/known-issues.yaml). The #1894 typed-409 gate
            # lives at the dispatch choke point instead
            # (:func:`guard_capability_mismatch`), keyed on the *resolved*
            # slot's role — so it fires only when an embed slot actually
            # exists to mismatch against, on every resolution path.
            elif any(hint in m for hint in _EMBED_NAME_HINTS):
                candidate = "embed"
            else:
                # Rule 8 — explicit slot-name addressing.
                # Resolve back-compat aliases (embed-rerank→rerank) before the
                # upstream lookup so old callers still land correctly.
                m_resolved = SLOT_ALIASES.get(m, m)
                slot_match = upstreams.get(m_resolved)
                # ADR-0023: the anchor (`agent`) is reached via the rule-9 default,
                # not explicit name matching here — guard against double-routing.
                if (
                    slot_match is not None
                    and slot_match.kind == "slot"
                    and m_resolved != _DEFAULT_MODEL
                ):
                    candidate = m_resolved

    # Rule 9 — fallback default slot (ADR-0023: the `agent` anchor).
    if candidate is None:
        candidate = _DEFAULT_MODEL

    upstream = upstreams.get(candidate)
    # Acceptance: a local slot upstream always qualifies.  For PATH-pinned
    # candidates only, a container-backed remote (kind="remote" with
    # slot_name == candidate — how Step 0 preemption identifies container
    # slots) qualifies too: kokoro's tts container registers as a remote, so
    # the old kind=="slot"-only gate sent /audio/speech to NoRouteFound and
    # a dead legacy tts slot.  Genuine external remotes (slot_name=None)
    # are still rejected.
    acceptable = upstream is not None and (
        upstream.kind == "slot"
        or (path_pinned and upstream.kind == "remote" and upstream.slot_name == candidate)
    )
    if upstream is None or not acceptable:
        raise LegacyResolutionFailed(
            f"capability routing selected slot {candidate!r} but no matching slot upstream is registered",
            details={"slot": candidate, "path": path},
        )
    return upstream


def select_slot_by_type(
    configs: Iterable[dict[str, Any]],
    slot_type: str,
    model: str,
    *,
    seeded_name: str,
    is_serving: Callable[[str], bool],
    advertised: Callable[[str], Iterable[str]] = lambda _name: (),
) -> str | None:
    """Pick the serving slot of ``slot_type`` that should answer ``model`` (#2784).

    Candidates are the model-bound slots of that type that are serving now.
    With a ``model``, only slots bound to that registry id (or whose upstream
    advertises it — the kokoro container says ``kokoro`` while the registry id
    is ``kokoro-v1``) qualify. The ``seeded_name`` slot wins any tie, and is
    the pick when no model was named; otherwise declaration order decides.
    ``None`` when nothing qualifies, so the caller keeps its name-pinned
    default (and the existing clean 404 when that is absent too).
    """
    candidates: list[str] = []
    for cfg in configs:
        name = str(cfg.get("name") or "")
        if not name or str(cfg.get("type") or "").lower() != slot_type:
            continue
        bound = slot_model_id(cfg)
        if not bound or not is_serving(name):
            continue
        if model and model != bound and model not in advertised(name):
            continue
        candidates.append(name)
    if not candidates:
        return None
    return seeded_name if seeded_name in candidates else candidates[0]


def slot_type_of(cfg: dict[str, Any] | None) -> str:
    """Normalised declared ``type`` of a slot config, ``""`` when unknown."""
    if not cfg:
        return ""
    return str(cfg.get("type") or "").strip().lower()


def guard_capability_mismatch(
    slot: str,
    path: str,
    *,
    slot_type: str = "",
    model: str = "",
    resolution_path: str = "",
) -> None:
    """Raise a typed 409 when a capability-only slot resolved for a chat path.

    The dispatch-time capability gate for #1894, called by
    :meth:`Dispatcher.dispatch` at the single choke point every resolution
    branch (container preemption, registry, warm-cache passthrough,
    cold-prefetch passthrough, capability/path routing) converges on — so a
    chat/completions-shaped request that resolves to an embed/rerank/tts/img
    slot is rejected with a typed hal0 envelope *before* any upstream call,
    instead of being forwarded to a server that structurally cannot serve it
    (whose raw, confusing error — e.g. llama-server's "the current context
    does not logits computation" 500 — would otherwise pass through verbatim
    per ``Dispatcher.forward()``'s documented contract).

    Keyed on the *resolved* slot, not on model-name substrings: it fires only
    when hal0 itself has already decided the request lands on a
    capability-only slot.  The slot's declared ``slot_type`` decides (#3807),
    so a custom-named ``--type reranking`` slot is gated too and an ``llm``
    slot is never gated whatever its name; the stock role-name table is only
    the fallback when the type is unknown.  When no such slot resolves at all
    (embed offline / fresh install), resolution fails upstream of this gate
    and the documented clean ``dispatch.no_route`` 404 is preserved untouched.

    Args:
        slot:            Effective slot name behind the resolved upstream
                         (``slot_name`` or container slot name; ``""`` for a
                         genuine remote — always a no-op).
        path:            Incoming request path (e.g. "/v1/chat/completions").
        slot_type:       The slot's declared type (:func:`slot_type_of`);
                         ``""`` when its config is unavailable.
        model:           Requested model id, for the error envelope.
        resolution_path: Dispatch resolution breadcrumb, for the envelope.

    Raises:
        CapabilityMismatch: 409, code ``dispatch.capability_mismatch``, when
            ``slot`` is a capability-only slot and ``path`` is
            chat/completions-shaped.
    """
    if not slot:
        return
    if slot_type:
        serves = _CAPABILITY_ONLY_TYPE_PATHS.get(slot_type)
    else:
        serves = _CAPABILITY_ONLY_SLOT_PATHS.get(slot)
    if serves is None:
        # Not a capability-only slot (agent/coding/npu/… or a remote) —
        # chat-shaped requests are exactly what it is for.
        return
    if not any(frag in path for frag in _CHAT_SHAPED_PATHS):
        # The slot's own endpoints (/embeddings, /rerankings, /audio/speech,
        # /images/*) and anything else non-chat-shaped stay untouched.
        return
    raise CapabilityMismatch(
        f"model {model!r} resolved to the {slot!r} slot, which serves only "
        f"{', '.join(serves)} requests and cannot serve {path!r}",
        details={
            "model": model,
            "path": path,
            "slot": slot,
            "slot_type": slot_type,
            "serves": list(serves),
            "resolution_path": resolution_path,
        },
    )


def guard_chat_slot_capability(
    cfg: dict[str, Any] | None,
    path: str,
    *,
    model: str = "",
    resolution_path: str = "",
) -> None:
    """Raise a typed 409 when an embeddings/rerank request lands on a slot that cannot serve it.

    The reverse of :func:`guard_capability_mismatch`. Two shapes:

    * A chat (``type="llm"``, llama-server) slot started without
      ``--embedding``/``--reranking`` (#2672). Keyed on the slot's *mode flag*
      (via :func:`~hal0.slots._cfg_helpers.non_chat_signal`), so a chat slot
      whose profile carries ``--embedding`` / ``--reranking`` still passes.
    * A capability slot of another type (#3807): ``/v1/rerank`` resolved to an
      ``embedding`` slot (by passthrough on its advertised model id), or either
      path resolved to a ``tts``/``image``/``transcription`` slot. Keyed on the
      declared type via :data:`_CAPABILITY_ONLY_TYPE_PATHS`; an explicit
      ``--reranking`` flag on an ``embedding``-typed slot is still honoured.

    Without the gate llama-server answers with a raw 501 naming a flag a hal0
    user cannot act on. ``--reranking`` implies llama-server's embedding mode,
    so a reranking slot serves both paths; an embedding slot serves only
    embeddings.

    A missing config, an unknown type or an FLM/NPU slot (recognised by
    :func:`~hal0.slots.config_write.slot_is_flm`, not the ``provider`` label,
    which shipped FLM slots leave unset) is always a no-op: only a slot we can
    positively identify as unable to serve the path is rejected.
    """
    if not cfg:
        return
    needed: tuple[str, ...]
    if any(frag in path for frag in _RERANK_PATHS):
        needed, wanted = ("reranking",), "reranking"
    elif any(frag in path for frag in _EMBED_PATHS):
        needed, wanted = ("embedding", "reranking"), "embedding"
    else:
        return
    slot_type = slot_type_of(cfg)
    if slot_type == "llm":
        if slot_is_flm(cfg):
            # The FLM anchor serves embeddings/STT through its own [npu] modalities,
            # not llama-server mode flags; ``provider`` is not set on shipped FLM slots.
            return
        kind = "chat slot"
    else:
        serves = _CAPABILITY_ONLY_TYPE_PATHS.get(slot_type)
        if serves is None:
            # Unknown / missing type: not evidence either way.
            return
        if any(frag in path for frag in serves):
            return
        kind = f"{slot_type} slot"
    if non_chat_signal(cfg) in needed:
        return
    slot = str(cfg.get("name") or "")
    raise CapabilityMismatch(
        f"model {model!r} resolved to the {kind} {slot!r}, which is not running in "
        f"{wanted} mode and cannot serve {path!r}; address an {wanted} slot instead",
        details={
            "model": model,
            "path": path,
            "slot": slot,
            "slot_type": slot_type,
            "requires": wanted,
            "resolution_path": resolution_path,
        },
    )


# ── Model substitution (#4017) ────────────────────────────────────────────────

#: ``[dispatcher].unknown_model`` values (hal0.config.schema.DispatcherConfig).
UNKNOWN_MODEL_FALLBACK = "fallback"
UNKNOWN_MODEL_ERROR = "error"


class ModelNotServed(Hal0Error):
    """404 ``model_not_found``: the slot a request lands on does not serve the model it named.

    The code is OpenAI's own, so a client that checks ``error.code`` for a
    missing model reads it as one.
    """

    code = "model_not_found"
    status = 404


def _family(path: str) -> str:
    """``embedding``, ``transcription`` or ``""`` (every other family) for a request path."""
    if any(frag in path for frag in _EMBED_PATHS):
        return "embedding"
    if any(frag in path for frag in _STT_PATHS):
        return "transcription"
    return ""


def _names_the_slot(requested: str, slot: str, lane_slot: str) -> bool:
    """The request addressed the slot itself, not a model: its name, an alias, its lane."""
    name = requested.lower()
    name = name.removeprefix("hal0/")
    if name in (slot.lower(), lane_slot.lower()) and name:
        return True
    if SLOT_ALIASES.get(name) == slot:
        return True
    from hal0.services.models_service import is_alias

    # A hal0 routing alias (``embed``, ``whisper``, ``tts-1``, ...) names a role,
    # which the slot capability routing picked for it serves.
    return is_alias(name)


def guard_model_substitution(
    *,
    path: str,
    requested: str,
    slot: str,
    slot_cfg: dict[str, Any] | None,
    served: Iterable[str],
    substituted: bool,
    lane_slot: str = "",
    unknown_model: str = UNKNOWN_MODEL_FALLBACK,
    resolution_path: str = "",
) -> None:
    """Refuse a request the slot it lands on would answer with another model (#4017).

    Runs at the dispatch choke point after the capability gates, on a request
    resolved to a local slot. ``served`` holds the model ids the slot answers
    for (its advertised ``/v1/models`` and its configured model);
    ``substituted`` is true when resolution rewrote the request's model to the
    slot's (the registry's slot-as-truth remap, unreachable with today's
    registry; see ``UpstreamCall.substituted``).

    * A transcription request on a slot that cannot transcribe is refused,
      whatever the setting: an unknown name used to end at the ``agent``
      chat slot.
    * An embeddings or transcription request naming a model the slot does not
      serve is refused, whatever the setting: another model's vectors or
      transcript answer a different question.
    * Any other request naming a model the slot does not serve is refused only
      with ``unknown_model = "error"``; the default lets the slot answer, as
      ADR-0023's fallback always has.

    Requests that name no model, name the slot itself (its name, ``hal0/<slot>``,
    an alias, the lane the route layer pinned), and slots whose engine picks
    the model from the request (FastFlowLM) are never refused for the model.
    Nor is a request to a slot whose type or models hal0 cannot read: an
    inventory gap never blocks a request.

    Raises:
        ModelNotServed: 404 ``model_not_found``.
    """
    if not slot:
        return  # a remote provider answers for its own models
    family = _family(path)
    picks_by_request = slot_cfg is not None and slot_is_flm(slot_cfg)
    serves = sorted({m for m in served if m})
    serves_lower = {m.lower() for m in serves}
    details: dict[str, Any] = {
        "model": requested,
        "path": path,
        "slot": slot,
        "serves": serves,
        "unknown_model": unknown_model,
        "resolution_path": resolution_path,
    }
    slot_type = slot_type_of(slot_cfg)
    if (
        family == "transcription"
        and slot_type  # an unknown type is not evidence either way
        and slot_type != "transcription"
        and not picks_by_request
    ):
        raise ModelNotServed(
            f"no transcription slot serves model {requested!r}: it resolved to the "
            f"{slot!r} slot, which cannot transcribe; name a transcription slot or its model",
            details={**details, "reason": "not_a_transcription_slot"},
        )
    if not requested or picks_by_request or _names_the_slot(requested, slot, lane_slot):
        return
    if not serves:
        # Nothing is known about what the slot serves (cold cache, no config):
        # like the capability gates, an inventory gap never blocks a request.
        return
    # Model ids are matched without case, like the slot names above: an engine
    # answers "BGE-M3" and "bge-m3" with the same model.
    if requested.lower() in serves_lower and not substituted:
        return
    if family:
        raise ModelNotServed(
            f"the {slot!r} slot does not serve model {requested!r}; it serves "
            f"{', '.join(serves) or 'no model it can name'}. hal0 never answers "
            f"an {family} request with another model than the one it names",
            details={**details, "reason": f"other_{family}_model"},
        )
    if unknown_model == UNKNOWN_MODEL_ERROR:
        raise ModelNotServed(
            f"the model {requested!r} does not exist on this box: the {slot!r} slot it "
            f"routes to serves {', '.join(serves) or 'another model'}. "
            "[dispatcher].unknown_model is 'error', so no other model answers",
            details={**details, "reason": "unknown_model"},
        )


__all__ = [
    "UNKNOWN_MODEL_ERROR",
    "UNKNOWN_MODEL_FALLBACK",
    "LegacyResolutionFailed",
    "ModelNotServed",
    "guard_capability_mismatch",
    "guard_chat_slot_capability",
    "guard_model_substitution",
    "resolve_by_capability",
    "select_slot_by_type",
    "slot_type_of",
]
