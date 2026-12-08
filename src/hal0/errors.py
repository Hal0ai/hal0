"""Leaf-module home for the structured-error base class.

Lives here (not in ``hal0.api.middleware.error_codes``) so non-api modules
— probes, loaders, providers — can raise typed errors without triggering
the api import chain. The middleware re-exports ``Hal0Error`` for the
import path everything else has always used.

Typed 4xx subclasses
====================

For the common HTTP client-error statuses, this module also provides
ready-to-raise subclasses that set ``status`` correctly. Each one carries
a sensible default ``code`` in the appropriate namespace, but callers can
override the code per-raise to keep code strings stable and descriptive.

Example::

    from hal0.errors import BadRequest, NotFound

    if not body.get("name"):
        raise BadRequest("'name' is required", code="slot.name_missing")

    slot = registry.get(name)
    if slot is None:
        raise NotFound(f"slot {name!r} not found", code="slot.not_found")

The api error envelope middleware (:mod:`hal0.api.middleware.error_codes`)
catches these uniformly with the rest of the ``Hal0Error`` family and
renders them as the canonical envelope ``{"error": {"code", "message",
"details"}}`` with the right HTTP status.
"""

from __future__ import annotations

from typing import Any


class Hal0Error(Exception):
    """Base class for typed errors with stable codes.

    Subclasses set ``code`` (dotted namespace, e.g. ``slot.not_ready``) and
    optionally ``status`` (HTTP status code surfaced by the api middleware).
    """

    code: str = "system.internal"
    status: int = 500

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        *,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}
        # Per-instance code override — lets callers raise the generic 4xx
        # subclasses (BadRequest, NotFound, ...) without sub-subclassing
        # for every distinct error site. Defaults to the class attribute
        # so existing subclass-driven sites keep working unchanged.
        if code is not None:
            self.code = code


class MemoryEngineUnavailable(Hal0Error):
    """503 — a memory write could not connect to the engine."""

    code = "memory.engine_unavailable"
    status = 503

    def __init__(self) -> None:
        super().__init__(
            "Memory engine unavailable; retry shortly.",
            details={"retry_after_s": 5},
        )


class MemoryUnavailable(Hal0Error):
    """503 — the memory engine did not answer.

    The 2.0 memory routes raise this when the engine is unreachable or did
    not answer inside its budget: an automatic (hook) save must be able to
    log an error and end, never to hang (the slice-1 review focus 5).
    """

    code = "memory.unavailable"
    status = 503


# ── Typed 4xx subclasses ─────────────────────────────────────────────────────
#
# These cover the everyday client-error statuses. They're deliberately thin —
# the api middleware does the envelope rendering. Each subclass sets the
# correct ``status`` plus a default ``code`` in a sensible namespace.
#
# Per the hal0 error envelope contract (see docs/error-envelope.md / #39),
# every non-2xx ``/api/*`` response carries ``{"error": {"code", "message",
# "details"}}``. These subclasses are the ergonomic on-ramp for routes that
# want the right status + envelope shape without inventing a new exception
# class per call site.


class BadRequest(Hal0Error):
    """400 — the request was syntactically or semantically invalid.

    Use this for client-side validation failures the route itself catches
    (missing fields, malformed JSON, unparseable values) before any business
    logic runs.

    Example::

        raise BadRequest("'name' must be a non-empty string")
        raise BadRequest("unknown backend", code="slot.unknown_backend",
                         details={"backend": value})
    """

    code = "validation.invalid"
    status = 400


class MultiStatus(Hal0Error):
    """207 — the operation partially succeeded; ``details`` enumerates what did
    not complete and why.

    Use when a mutation is best-effort across several resources and some
    sub-operations failed while others succeeded — the caller needs an honest
    per-item breakdown rather than an all-or-nothing 2xx/5xx. The canonical
    case is an uninstall that removed most of an agent's tree but hit entries
    the service user can't delete (e.g. root-owned files): report a 207 with the
    residual paths instead of a bare 500.

    Example::

        raise MultiStatus(
            "uninstall incomplete",
            code="agent.uninstall_incomplete",
            details={"removed": True, "residual": [{"path": ..., "reason": ...}]},
        )
    """

    code = "resource.partial"
    status = 207


class Unauthorized(Hal0Error):
    """401 — no valid credentials presented.

    Use when the caller needs to authenticate but didn't, or presented
    credentials that didn't validate. For authenticated-but-insufficient,
    use :class:`Forbidden` instead.

    Example::

        raise Unauthorized("missing bearer token", code="auth.required")
    """

    code = "auth.required"
    status = 401


class Forbidden(Hal0Error):
    """403 — authenticated but the credentials lack the required scope.

    Example::

        raise Forbidden("admin scope required", code="auth.forbidden")
    """

    code = "auth.forbidden"
    status = 403


class NotFound(Hal0Error):
    """404 — the named resource does not exist.

    Example::

        raise NotFound(f"slot {name!r} not found", code="slot.not_found")
    """

    code = "resource.not_found"
    status = 404


class Conflict(Hal0Error):
    """409 — the request conflicts with current resource state.

    Use for duplicate-create attempts, edit-vs-edit races, or operations
    that aren't valid for the resource's current lifecycle state.

    Example::

        raise Conflict("slot is already running", code="slot.already_running")
    """

    code = "resource.conflict"
    status = 409


class CapabilityMismatch(Hal0Error):
    """409 — the named model's disclosed capability does not serve this endpoint.

    Use when dispatch can already tell, from where the request *resolved*,
    that it cannot succeed — e.g. a chat-completions request that resolved
    (via registry binding, warm-cache passthrough, or name heuristics) to a
    capability-only slot such as embed/rerank/tts/img. Without this gate,
    such a request would otherwise be forwarded to a slot that can't serve
    it and the caller would see that upstream's raw, confusing error (e.g.
    llama-server's "the current context does not logits computation" 500)
    instead of a typed hal0 envelope (#1894).

    Example::

        raise CapabilityMismatch(
            f"model {model!r} resolved to the {slot!r} slot, which cannot "
            f"serve {path!r}",
            details={"model": model, "path": path, "slot": slot},
        )
    """

    code = "dispatch.capability_mismatch"
    status = 409


class TooManyRequests(Hal0Error):
    """429 — the caller has exceeded a rate budget and should back off.

    Use for brute-force / abuse throttles (e.g. the login endpoint's
    per-IP attempt limiter). Carry a ``retry_after_s`` hint in ``details``
    so a client can pace its next attempt.

    Example::

        raise TooManyRequests(
            "too many login attempts",
            code="auth.rate_limited",
            details={"retry_after_s": 42},
        )
    """

    code = "system.rate_limited"
    status = 429


class UnsupportedMediaType(Hal0Error):
    """415 — the request body's media type is not one the route can handle.

    Use this when the route received bytes labelled as one type but couldn't
    decode them (e.g. ``/v1/audio/transcriptions`` got a multipart upload
    whose file part wasn't actually audio the upstream could decode). The
    default ``code`` lives in the ``audio.*`` namespace because that's the
    only current call site; override per-raise for other media surfaces.

    Example::

        raise UnsupportedMediaType(
            "unsupported audio format; expected wav/mp3/flac/ogg/m4a/webm",
            code="audio.unsupported_format",
        )
    """

    code = "audio.unsupported_format"
    status = 415


class UnprocessableEntity(Hal0Error):
    """422 — the request was well-formed but failed business-rule validation.

    Distinct from :class:`BadRequest` (400) which signals structural or
    syntactic failures. Use 422 when the shape is correct but the values
    are semantically incompatible (e.g. cross-field constraints).

    Note: FastAPI's automatic pydantic validation also produces 422s — those
    are caught by ``hal0.api.middleware.error_codes`` and reshaped into the
    envelope automatically. Raise this class explicitly for hand-written
    validation in route bodies.

    Example::

        raise UnprocessableEntity(
            "start_at must be earlier than end_at",
            code="schedule.invalid_window",
            details={"start_at": start, "end_at": end},
        )
    """

    code = "validation.unprocessable"
    status = 422


__all__ = [
    "BadRequest",
    "CapabilityMismatch",
    "Conflict",
    "Forbidden",
    "Hal0Error",
    "MemoryEngineUnavailable",
    "MemoryUnavailable",
    "MultiStatus",
    "NotFound",
    "TooManyRequests",
    "Unauthorized",
    "UnprocessableEntity",
    "UnsupportedMediaType",
]
