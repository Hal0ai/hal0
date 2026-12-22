"""The 2.0 bank layout: the bank a write lands in, and what a caller may read.

2.0 has one shared bank and one bank per agent (D16)::

    hal0:shared          scope:global, project:<slug>
    hal0:agent:<name>    one per agent, shared by every install of that agent

There is no ``hal0:private`` bank in 2.0: the private bank of 1.x held every
agent's notes in one engine bank, and 2.0 gives each agent its own.

Every write is stamped with who wrote it (``agent:<name>``), from which
install (``install:<label>``) and in which run (``run:<id>``), so a recall
shows the provenance without a second lookup. The tag spellings are the ones
1.x wrote, so a memory imported from 1.x carries tags this layout reads
(``hal0.memory.envelope``'s ``agent:`` and ``scope:global``,
``hal0.memory.projects``'s ``project:``), and a project is spelled by the
rule 1.x used (``hal0.project_slug.normalise_slug``) so a 1.x
``project:<slug>`` tag reads under the same 2.0 project.

Pure: no I/O, no engine, no provider state. The grants come from the caller's
agent record (:class:`hal0.identity.records.Grants`); a caller whose grants
do not cover a read or a write is refused with a
``PermissionError("grant.memory.<what>")``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from hal0.project_slug import normalise_slug

if TYPE_CHECKING:
    from collections.abc import Iterable

    from hal0.identity.caller import Caller
    from hal0.identity.records import Grants

#: The bank every shared memory lives in.
SHARED_BANK = "hal0:shared"

#: The prefix of the one bank an agent's private memory lives in.
AGENT_BANK_PREFIX = "hal0:agent:"

#: The tag prefixes of a 2.0 write. The spellings are 1.x's, so an imported
#: 1.x memory reads under the same tags (see the module docstring).
PROJECT_TAG_PREFIX = "project:"
SCOPE_GLOBAL_TAG = "scope:global"
AGENT_TAG_PREFIX = "agent:"
INSTALL_TAG_PREFIX = "install:"
RUN_TAG_PREFIX = "run:"

#: The kinds a write may carry, as its kind tag. ``fact`` is the default.
WRITE_KINDS: tuple[str, ...] = ("fact", "decision", "outcome", "plan")

#: The kind an automatic (hook) session save carries. Not a write kind: a
#: session transcript is a working note, never something worth promoting into
#: the shared bank (the spec's anti-goal: a shared bank that fills with
#: session transcripts).
SESSION_KIND = "session"

#: The kinds promotion copies from a private bank into the shared one.
PROMOTED_KINDS: tuple[str, ...] = ("decision", "outcome", "plan")

#: The agent-name rule, the same one the identity store applies
#: (``hal0.identity.records._NAME_RE``). A bank id lands in an engine URL
#: path, so it is checked here rather than trusted.
_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\Z")


def private_bank(agent: str) -> str:
    """The engine bank one agent's private memory lives in.

    ``hal0:agent:<name>``. Raises :class:`ValueError` for a name that is not
    an agent name: the bank id becomes a path segment in the engine's URL.
    """
    if not _AGENT_NAME_RE.match(agent):
        raise ValueError(f"agent name must match {_AGENT_NAME_RE.pattern}: {agent!r}")
    return f"{AGENT_BANK_PREFIX}{agent}"


def is_agent_bank(bank: str) -> bool:
    """Whether ``bank`` is a 2.0 per-agent private bank id (``hal0:agent:<name>``)."""
    return bank.startswith(AGENT_BANK_PREFIX) and bool(
        _AGENT_NAME_RE.match(bank.removeprefix(AGENT_BANK_PREFIX))
    )


def project_tag(project: str | None) -> str:
    """The scope tag of a write in ``project``: ``project:<slug>``, or
    ``scope:global`` when there is no project (or none that survives the
    slug rule)."""
    slug = normalise_slug(project) if project else None
    return f"{PROJECT_TAG_PREFIX}{slug}" if slug else SCOPE_GLOBAL_TAG


def agent_tag(agent: str) -> str:
    """The provenance tag of the agent that wrote a memory."""
    return f"{AGENT_TAG_PREFIX}{agent}"


def kind_tag(kind: str) -> str:
    """The kind tag of a write. The kind is one of :data:`WRITE_KINDS` (or
    :data:`SESSION_KIND` for an automatic session save); the tag is the kind
    itself, so a write is stamped ``plan`` and not ``kind:plan``."""
    if kind not in WRITE_KINDS and kind != SESSION_KIND:
        raise ValueError(f"unknown memory kind: {kind!r}")
    return kind


def _grants(caller: Caller) -> tuple[str, Grants]:
    """The caller's agent name and grants; a caller with no agent has none."""
    agent = caller.agent
    if agent is None:
        raise PermissionError("grant.memory.agent")
    return agent.name, agent.grants


def write_target(caller: Caller, project: str | None, private: bool) -> tuple[str, list[str]]:
    """The bank a write lands in, and the tags it carries.

    A private write goes to the caller's own bank (``hal0:agent:<name>``) and
    needs the ``private_write`` grant; a shared write goes to
    ``hal0:shared`` and needs the ``shared`` grant at ``write``. The tags are
    the scope tag (``project:<slug>`` or ``scope:global``) and the
    provenance: ``agent:<name>``, then ``install:<label>`` and ``run:<id>``
    when the caller has them.

    Raises :class:`PermissionError` (``grant.memory.<what>``) when the
    caller's grants do not cover the write.
    """
    name, grants = _grants(caller)
    if private:
        if not grants.private_write:
            raise PermissionError("grant.memory.private_write")
        bank = private_bank(name)
    else:
        if grants.shared != "write":
            raise PermissionError("grant.memory.shared")
        bank = SHARED_BANK
    tags = [project_tag(project), agent_tag(name)]
    install = caller.install
    if install is not None:
        tags.append(f"{INSTALL_TAG_PREFIX}{install.label}")
    if caller.run_id:
        tags.append(f"{RUN_TAG_PREFIX}{caller.run_id}")
    return bank, tags


def read_scopes(caller: Caller, project: str | None) -> list[tuple[str, list[str]]]:
    """The banks a caller may read, and the tags each read is held to.

    The shared bank comes first (a caller with the ``shared`` grant reads
    it), then the caller's own private bank (the ``private_read`` grant).
    The shared read is held to the scope tag of ``project``; the private read
    to the caller's own ``agent:`` tag, so one agent's notes never reach
    another.

    Raises :class:`PermissionError` (``grant.memory.read``) when the caller's
    grants cover no read at all.
    """
    name, grants = _grants(caller)
    scopes: list[tuple[str, list[str]]] = []
    if grants.shared in ("read", "write"):
        scopes.append((SHARED_BANK, [project_tag(project)]))
    if grants.private_read:
        scopes.append((private_bank(name), [agent_tag(name)]))
    if not scopes:
        raise PermissionError("grant.memory.read")
    return scopes


def promotable(tags: Iterable[str]) -> bool:
    """True when a memory carrying ``tags`` is worth copying into the shared
    bank.

    A decision, an outcome and a plan are worth sharing wherever they were
    written. A fact is worth sharing when it is about a project (the spec's
    "project facts"); a fact with no project is a working note and stays
    private. An automatic session save never is.
    """
    kinds = {tag for tag in tags if tag in WRITE_KINDS or tag == SESSION_KIND}
    if SESSION_KIND in kinds:
        return False
    if kinds & set(PROMOTED_KINDS):
        return True
    if "fact" in kinds:
        return any(tag.startswith(PROJECT_TAG_PREFIX) for tag in tags)
    return False


__all__ = [
    "AGENT_BANK_PREFIX",
    "AGENT_TAG_PREFIX",
    "INSTALL_TAG_PREFIX",
    "PROJECT_TAG_PREFIX",
    "PROMOTED_KINDS",
    "RUN_TAG_PREFIX",
    "SCOPE_GLOBAL_TAG",
    "SESSION_KIND",
    "SHARED_BANK",
    "WRITE_KINDS",
    "agent_tag",
    "is_agent_bank",
    "kind_tag",
    "private_bank",
    "project_tag",
    "promotable",
    "read_scopes",
    "write_target",
]
