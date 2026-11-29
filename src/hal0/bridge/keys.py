"""Bridge client key format (ADR-0043).

A bridge key reads ``hal0bk_<name>.<token>``. ``<name>`` is the client's
name, embedded so the auth layer can look the client row up directly instead
of scanning every stored hash. ``<token>`` is ``secrets.token_urlsafe(32)``.
The separator is a literal ``.`` because the urlsafe alphabet includes ``_``
and ``-`` but never ``.``, so the first ``.`` after the prefix always ends the
name.

Only the sha256 hex digest of the whole key string is stored; the plaintext
is shown once at mint time and cannot be recovered.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping
from types import MappingProxyType

KEY_PREFIX = "hal0bk_"

#: The prefix of an agent key (ADR-0065 section 4): ``hal0ag_<agent>.<token>``,
#: the key of one of the box's own agents at the ``agent`` credential tier. Same
#: shape and alphabet as a bridge key, so the same name rule and separator hold;
#: distinct from ``hal0bk_`` (a bridge client) and ``hal0ak_`` (ADR-0062's
#: memory identity key, which is not a credential tier).
AGENT_KEY_PREFIX = "hal0ag_"

# Lowercase, starts with a letter or digit, at most 32 characters. No ``.``,
# so a name can never swallow the key's separator.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

#: What a bridge client may be granted, and the MCP server each scope opens:
#: ``scope -> (server id, mount)``, in the order onboarding lines are printed.
#: The one table of that mapping: the auth gate's scope prefixes
#: (:data:`hal0.api.auth.BRIDGE_SCOPE_PREFIXES`) and the onboarding lines
#: (:mod:`hal0.api.routes.bridge`) both derive from it. ``agents`` (delegate
#: to Hermes) is held by every client; ``memory`` reaches the memory MCP
#: server; ``admin`` reaches the hal0 admin MCP server.
SCOPE_SERVERS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "agents": ("hal0-agents", "/mcp/agents"),
        "memory": ("hal0-memory", "/mcp/memory"),
        "admin": ("hal0-admin", "/mcp/admin"),
    }
)
SCOPES: frozenset[str] = frozenset(SCOPE_SERVERS)

#: The scopes a client gets when none are asked for (ADR-0043, Decision 4).
#: The store applies it; the CLI and the REST body leave ``scopes`` out.
DEFAULT_SCOPES: tuple[str, ...] = ("agents", "memory")

# Names no client may take. A bridge principal's memory identity is the bare
# client name, so a client called ``hermes`` would read and write the bundled
# Hermes agent's private memory namespace, and ``shared`` or ``anonymous``
# would alias the namespaces memory already treats specially. ``admin`` is the
# name the operator's own credential reports on ``GET /api/bridge/me``.
# ``unknown`` is the identity stamped on a memory write whose caller had none
# (``hal0.memory.envelope.UNKNOWN_AGENT``): a client of that name would read
# those writers' private notes. ``unresolved`` and ``shared`` are also parts
# of a stored document id that are never a client
# (``hal0.memory.document_namespace``).
# Every name starting ``hal0`` is hal0's own (``hal0``, ``hal0-cli``,
# ``hal0-doctor``, and whatever caller it adds next), and ``hermes__<profile>``
# is a Hermes profile's namespace.
RESERVED_CLIENT_NAMES: frozenset[str] = frozenset(
    {"hermes", "pi", "admin", "anonymous", "shared", "unknown", "unresolved"}
)
RESERVED_CLIENT_PREFIXES: tuple[str, ...] = ("hermes__", "hal0")


def valid_name(name: str) -> bool:
    """Return True when ``name`` is an acceptable bridge client name."""
    return NAME_RE.fullmatch(name) is not None


def is_reserved_name(name: str) -> bool:
    """Return True when ``name`` is one no bridge client may take (ADR-0043)."""
    return name in RESERVED_CLIENT_NAMES or name.startswith(RESERVED_CLIENT_PREFIXES)


def client_name_for(label: str) -> str | None:
    """A bridge client name for ``label`` (a coding-agent harness name).

    ``label`` itself when it is a valid name that is not reserved; otherwise
    ``<label>-memory`` or ``agent-<label>`` built from its lowercased
    letters, digits, ``-`` and ``_`` (``pi`` gives ``pi-memory``); ``None``
    when neither is usable."""

    def usable(name: str) -> bool:
        return valid_name(name) and not is_reserved_name(name)

    if usable(label):
        return label
    base = "".join(c if c.isalnum() or c in "_-" else "-" for c in label.lower()).strip("-_")
    if not base:
        return None
    return next((n for n in (f"{base}-memory"[:32], f"agent-{base}"[:32]) if usable(n)), None)


def hash_key(key: str) -> str:
    """Return the sha256 hex digest of the whole key string."""
    return hashlib.sha256(key.encode()).hexdigest()


def mint(name: str) -> tuple[str, str]:
    """Create a key for ``name``; return ``(plaintext, sha256 hex)``.

    Raises ``ValueError`` when ``name`` fails :func:`valid_name`.
    """
    if not valid_name(name):
        raise ValueError(f"invalid bridge client name {name!r}")
    plain = f"{KEY_PREFIX}{name}.{secrets.token_urlsafe(32)}"
    return plain, hash_key(plain)


def mint_agent(name: str) -> tuple[str, str]:
    """Create an agent key for ``name``; return ``(plaintext, sha256 hex)``.

    Raises ``ValueError`` when ``name`` fails :func:`valid_name`.
    """
    if not valid_name(name):
        raise ValueError(f"invalid agent name {name!r}")
    plain = f"{AGENT_KEY_PREFIX}{name}.{secrets.token_urlsafe(32)}"
    return plain, hash_key(plain)


def _embedded_name(key: str, prefix: str) -> str | None:
    if not key.startswith(prefix):
        return None
    head, sep, token = key[len(prefix) :].partition(".")
    if not sep or not token or not valid_name(head):
        return None
    return head


def agent_name_of(key: str) -> str | None:
    """Return the agent name embedded in an agent key, or None when the shape is wrong.

    Shape only, as :func:`name_of`; the stored digest decides whether it is genuine.
    """
    return _embedded_name(key, AGENT_KEY_PREFIX)


def name_of(key: str) -> str | None:
    """Return the client name embedded in ``key``, or None when the shape is wrong.

    Shape is ``hal0bk_<name>.<token>`` with a :func:`valid_name` head. This
    checks shape only; whether the key is genuine is decided by comparing
    :func:`hash_key` against the stored digest.
    """
    if not key.startswith(KEY_PREFIX):
        return None
    head, sep, _token = key[len(KEY_PREFIX) :].partition(".")
    if not sep or not valid_name(head):
        return None
    return head


def normalize_scopes(values: Iterable[str]) -> frozenset[str]:
    """Return ``values`` as a canonical scope set that always includes ``agents``.

    Each value is stripped and lowercased. Raises ``ValueError`` naming the
    first scope that is not in :data:`SCOPES`.
    """
    scopes = {"agents"}
    for value in values:
        scope = value.strip().lower()
        if scope not in SCOPES:
            raise ValueError(f"unknown bridge scope {scope!r}")
        scopes.add(scope)
    return frozenset(scopes)
