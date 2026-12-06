"""Namespace resolution — shared by the MCP + REST surfaces.

The MCP server (:mod:`hal0.mcp.memory`) and the REST shims
(:mod:`hal0.api.routes.memory`) both translate caller-supplied
``dataset`` + identity context into the effective dataset name.
Keeping that logic in one place ensures the two surfaces can't drift —
issue #317 surfaced exactly that kind of drift, where the REST handler
hardcoded ``"shared"`` while the MCP dispatcher correctly honored
``private:<client_id>`` promotion.

The rule:

  - Writes default to ``"shared"``.
  - Callers in "private mode" promote to ``private:<client_id>`` for
    writes; ``--private`` wins over an explicit body ``dataset`` field
    so a private-mode client can't smuggle data into ``shared``.
  - Private-mode reads expand to ``[shared, private:<client_id>]`` so
    a caller sees their own scoped items alongside the shared bucket
    without having to opt in per-call.
  - Requesting ``private`` without an authenticated ``client_id`` is
    a usage error — the namespace promotion has no identity to scope to.
  - The namespace set is CLOSED and two-valued (ADR 0005): ``shared`` |
    the caller's own ``private:<client_id>``. Free-form names used to
    pass through verbatim, which let any caller read/write arbitrary
    engine banks (and made the items undeletable through the id-scoped
    delete sweep). Writes to unknown namespaces raise; reads *degrade* —
    an unaddressable entry is dropped from a list that still names at
    least one addressable namespace, so a multi-namespace read keeps
    working instead of erroring.
  - ``agents`` and ``project:<id>`` were retired from the grammar
    (ADR 0005): scoping within ``shared`` is done with tags (the
    agent-identity cards carry the ``agent-identity`` tag; project
    provenance is a ``project:<id>`` *tag*), and per-repository coding
    memory lives outside this namespace system entirely, in
    ``coding-agent::<repo>`` banks written by the coding-agent clients.
  - A read request that names namespaces and resolves to NONE of them
    fails CLOSED (#1451). Dropping the last entry used to yield ``[]``,
    which every downstream ``requested or [DEFAULT_DATASET]`` read back
    as "nothing requested" and expanded into the default shared sweep —
    so an approval-gated ``memory_delete`` scoped to a nonexistent bank
    executed against ``shared``, and reads scoped exclusively to banks
    the caller may not address returned shared rows. ``[]`` means *no
    banks*; only ``None`` may expand to the default.

This module is intentionally tiny: pure functions + the
``MemoryNamespaceError`` sentinel. The wrapper-level enforcement
(rejecting cross-client writes, intersecting read scopes) still lives
in the active provider — this layer is for transport-side resolution.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

DEFAULT_DATASET = "shared"
PRIVATE_PREFIX = "private:"

#: A caller-supplied ``document_id``: the identity grammar (alnum, ``-``, ``_``,
#: at most 64 chars), optionally behind the ``private:<agent>:`` prefix the
#: provider puts on a private document's id in the unified bank. ``add``
#: returns that prefixed id, and re-sending it must upsert the same document.
#: Apply it with ``fullmatch``: with ``match`` the trailing ``$`` also passes
#: an id that ends in a newline (#4158).
DOCUMENT_ID_PATTERN = re.compile(r"^(?:private:[a-zA-Z0-9_\-]{1,64}:)?[a-zA-Z0-9_\-]{1,64}$")

# Retired namespaces (ADR 0005). Kept as named constants only so the
# rejection messages and tests can refer to them without magic strings.
RETIRED_AGENTS_DATASET = "agents"
RETIRED_PROJECT_PREFIX = "project:"

# Sentinel the MCP/REST identity resolvers emit for an absent/malformed
# ``X-hal0-Agent`` header. It is NOT a real identity: a private write under it
# must be rejected, not mis-scoped into a ``private:anonymous`` bank. See
# ``mcp_mount.client_id_resolver`` whose contract delegates that rejection here.
ANONYMOUS_CLIENT_ID = "anonymous"


# Identity grammar the MCP/REST resolvers enforce on a header claim.
AGENT_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")

# The (identity, private) a queued call was made under, set while an approved
# call runs outside the request that queued it. The identity resolvers read it
# before the live request, which an approval executor does not have (#4325).
_replayed_caller: ContextVar[tuple[str, bool] | None] = ContextVar(
    "hal0_replayed_memory_caller", default=None
)


def replayed_caller() -> tuple[str, bool] | None:
    """The ``(identity, private)`` being replayed, or ``None`` outside a replay."""
    return _replayed_caller.get()


@contextmanager
def replay_caller(identity: str, private: bool) -> Iterator[None]:
    """Run a block as ``identity`` with ``private`` mode, as captured at queue time.

    The values come from the pending record, never from the approver's request.
    ``identity`` must fit :data:`AGENT_ID_PATTERN` (or be ``anonymous``);
    anything else raises :class:`MemoryNamespaceError` rather than act as
    an identity the resolver would have refused.
    """
    if identity != ANONYMOUS_CLIENT_ID and not AGENT_ID_PATTERN.fullmatch(identity):
        raise MemoryNamespaceError(f"captured identity {identity!r} is not a valid identity")
    token = _replayed_caller.set((identity, private))
    try:
        yield
    finally:
        _replayed_caller.reset(token)


def namespace_label(identity: str | None, private: bool | None) -> str:
    """The namespace a call made under ``identity``/``private`` acts in.

    ``shared`` or ``private:<id>``; ``unknown`` when nothing was captured.
    A private call with no usable identity acts in ``shared``.
    """
    if identity is None or private is None:
        return "unknown"
    if private and identity and identity != ANONYMOUS_CLIENT_ID:
        return f"{PRIVATE_PREFIX}{identity}"
    return DEFAULT_DATASET


class MemoryNamespaceError(ValueError):
    """Raised when namespace resolution can't be satisfied (e.g. private
    requested without an authenticated client_id, or an unknown
    namespace on a write)."""


def is_known_namespace(name: str, *, client_id: str | None = None) -> bool:
    """ADR 0005 table membership: ``shared`` | the caller's own
    ``private:<client_id>``."""
    if name == DEFAULT_DATASET:
        return True
    if name.startswith(PRIVATE_PREFIX):
        return client_id is not None and name == f"{PRIVATE_PREFIX}{client_id}"
    return False


def is_callers_namespace(name: str, *, identity: str | None) -> bool:
    """True iff ``name`` is ``shared`` or the caller's own ``private:<identity>``.

    The one judgment of "the caller's own namespace" every surface makes
    (``/mcp/admin``, ``/mcp/memory`` and the REST routes, #4178). ``identity``
    is the caller's memory identity: the verified ``X-hal0-Agent`` value
    (:func:`hal0.api.mcp_mount.client_id_resolver` on the MCP mounts,
    ``_agent_id`` in :mod:`hal0.api.routes.memory`), never an audit label such
    as ``agent:<name>``. ``None``, ``""`` and :data:`ANONYMOUS_CLIENT_ID` are no
    identity, so only ``shared`` is the caller's.
    """
    if identity in (None, "", ANONYMOUS_CLIENT_ID):
        identity = None
    return is_known_namespace(name, client_id=identity)


def resolve_write_dataset(
    requested: str | None,
    *,
    private: bool,
    client_id: str | None,
) -> str:
    """Translate a write request into the effective dataset name.

    Mirrors :func:`hal0.mcp.memory._resolve_dataset` (which delegates
    here) — the rule described in the module docstring applies:

      - ``private=True`` → ``private:<client_id>`` (raises if no
        ``client_id`` is available).
      - ``requested`` is ``None`` / empty → :data:`DEFAULT_DATASET`.
      - ``requested`` starts with ``private:`` and ``private=False``
        → ``MemoryNamespaceError``. PR #366 review hardening: a
        non-private caller must not be able to address the private
        namespace by passing the prefix in the body — the toggle is
        the only path in. Surfaces as 400 at the transport layer
        instead of silently being forwarded to the wrapper.
      - ``requested`` outside the namespace table (ADR 0005) →
        ``MemoryNamespaceError`` (closed-set hardening; see module
        docstring).
    """
    if private:
        if not client_id or client_id == ANONYMOUS_CLIENT_ID:
            raise MemoryNamespaceError("private namespace requires an authenticated client_id")
        return f"{PRIVATE_PREFIX}{client_id}"
    if requested is None or not requested.strip():
        return DEFAULT_DATASET
    if requested.startswith(PRIVATE_PREFIX):
        raise MemoryNamespaceError(
            "non-private callers cannot address the private namespace by name; "
            "send X-hal0-Private: 1 (REST) or private=true (MCP) instead"
        )
    if not is_known_namespace(requested, client_id=client_id):
        hint = ""
        if requested == RETIRED_AGENTS_DATASET or requested.startswith(RETIRED_PROJECT_PREFIX):
            hint = (
                " ('agents' and 'project:<id>' were retired — write to 'shared' "
                "with a scoping tag instead; see ADR 0005)"
            )
        raise MemoryNamespaceError(
            f"unknown namespace {requested!r}; writes accept 'shared' "
            f"(private goes through the private-mode toggle){hint}"
        )
    return requested


def resolve_read_datasets(
    requested: str | list[str] | None,
    *,
    private: bool,
    client_id: str | None,
) -> str | list[str]:
    """Translate a read request into the effective dataset filter.

    Mirrors the read branch from :func:`hal0.mcp.memory._memory_search`:

      - ``requested`` already a non-empty list → filtered against the
        namespace table of ADR 0005 (unknown / foreign-private entries are
        dropped — the provider applies the same rule, this keeps the
        contract visible at the front door). If **every** entry is
        dropped the call raises ``MemoryNamespaceError`` rather than
        returning ``[]``: an empty filter result is indistinguishable
        from "unscoped" to every downstream ``or DEFAULT_DATASET``, and
        that collapse is #1451 (an approved foreign-bank delete executing
        against ``shared``). Partial drops still degrade.
      - ``requested`` an empty list → no namespace was named at all, so it
        is treated exactly like ``None`` (below), not as a rejection.
      - ``requested`` empty/``None`` + ``private`` + ``client_id`` →
        expand to ``[shared, private:<client_id>]``.
      - ``requested`` empty/``None`` otherwise → :data:`DEFAULT_DATASET`.
      - ``requested`` non-empty string → resolved via
        :func:`resolve_write_dataset` (same rule applies; e.g. an explicit
        ``shared`` from a private-mode client still gets promoted —
        consistent with the write side).
      - ``private=True`` with no authenticated ``client_id`` → always
        ``MemoryNamespaceError``, regardless of ``requested`` shape — same
        guard :func:`resolve_write_dataset` applies. Without this, an
        unauthenticated private-mode caller with no explicit ``requested``
        fell through the empty/``None`` branch's ``private and client_id``
        check straight to the "not private at all" default (``shared``),
        silently degrading a claimed-private read into an unscoped shared
        one instead of refusing it (#1669).
    """
    if private and (not client_id or client_id == ANONYMOUS_CLIENT_ID):
        raise MemoryNamespaceError("private namespace requires an authenticated client_id")
    if isinstance(requested, list) and requested:
        names = [str(d) for d in requested]
        kept = [d for d in names if is_known_namespace(d, client_id=client_id)]
        if not kept:
            raise MemoryNamespaceError(
                "no addressable namespace in the requested scope "
                f"{names!r}; reads accept 'shared' or your own 'private:<client_id>'"
            )
        return kept
    if requested is None or isinstance(requested, list) or not requested.strip():
        if private:
            return [DEFAULT_DATASET, f"{PRIVATE_PREFIX}{client_id}"]
        return DEFAULT_DATASET
    return resolve_write_dataset(requested, private=private, client_id=client_id)


__all__ = [
    "DEFAULT_DATASET",
    "PRIVATE_PREFIX",
    "RETIRED_AGENTS_DATASET",
    "RETIRED_PROJECT_PREFIX",
    "MemoryNamespaceError",
    "is_known_namespace",
    "resolve_read_datasets",
    "resolve_write_dataset",
]
