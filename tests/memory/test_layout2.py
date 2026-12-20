"""The 2.0 bank layout: which bank a write lands in, and what a caller reads."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hal0.identity.caller import Caller
from hal0.identity.records import Agent, Grants, Install
from hal0.memory.layout2 import (
    AGENT_TAG_PREFIX,
    SCOPE_GLOBAL_TAG,
    SHARED_BANK,
    is_agent_bank,
    private_bank,
    project_tag,
    promotable,
    read_scopes,
    write_target,
)


def _agent(name: str = "builder", **grants: object) -> Agent:
    return Agent(
        name=name,
        kind="codex",
        grants=Grants(**grants),  # type: ignore[arg-type]
        created_at=datetime.now(UTC),
    )


def _caller(
    name: str = "builder",
    *,
    install: str | None = None,
    run_id: str | None = None,
    **grants: object,
) -> Caller:
    return Caller(
        kind="agent",
        agent=_agent(name, **grants),
        install=(
            Install(
                id="i1",
                agent=name,
                label=install,
                key_hash="hash",
                model_key_hash=None,
                created_at=datetime.now(UTC),
                last_seen=None,
                revoked_at=None,
                memory_mode="hooks",
            )
            if install is not None
            else None
        ),
        run_id=run_id,
    )


def test_private_write_lands_in_the_agents_own_bank() -> None:
    builder = _caller(private_read=True, private_write=True)
    bank, tags = write_target(builder, None, True)
    assert bank == "hal0:agent:builder"
    assert tags == ["scope:global", "agent:builder"]
    assert AGENT_TAG_PREFIX == "agent:"


def test_private_write_carries_install_and_run_provenance() -> None:
    builder = _caller(install="macbook", run_id="r1", private_write=True)
    bank, tags = write_target(builder, "Example Repo", True)
    assert bank == private_bank("builder")
    assert tags == ["project:example-repo", "agent:builder", "install:macbook", "run:r1"]


def test_shared_write_lands_in_the_shared_bank() -> None:
    builder = _caller(shared="write")
    bank, tags = write_target(builder, None, False)
    assert bank == SHARED_BANK
    assert tags == [SCOPE_GLOBAL_TAG, "agent:builder"]


def test_shared_read_blocks_shared_writes() -> None:
    reader = _caller(shared="read")
    with pytest.raises(PermissionError, match=r"grant\.memory\.shared"):
        write_target(reader, None, False)


def test_private_write_without_the_grant_is_refused() -> None:
    reader = _caller(shared="read")
    with pytest.raises(PermissionError, match=r"grant\.memory\.private_write"):
        write_target(reader, None, True)


def test_two_installs_of_one_agent_read_the_same_private_scope() -> None:
    macbook = _caller(install="macbook", private_read=True)
    devops = _caller(install="devops", private_read=True)
    assert read_scopes(macbook, None) == read_scopes(devops, None)
    assert read_scopes(macbook, None) == [("hal0:agent:builder", ["agent:builder"])]


def test_another_agent_never_reads_it() -> None:
    builder = _caller("builder", private_read=True)
    other = _caller("other", private_read=True)
    assert read_scopes(builder, None) != read_scopes(other, None)
    assert read_scopes(other, None) == [("hal0:agent:other", ["agent:other"])]


def test_read_without_any_grant_is_refused() -> None:
    with pytest.raises(PermissionError, match=r"grant\.memory\.read"):
        read_scopes(_caller(), None)


def test_no_project_is_scope_global() -> None:
    builder = _caller(shared="read")
    assert read_scopes(builder, None) == [(SHARED_BANK, ["scope:global"])]


def test_a_legacy_project_tag_reads_under_the_same_project() -> None:
    """A 1.x ``project:<slug>`` tag reads under the same 2.0 project."""
    builder = _caller(shared="read")
    slug_tag = "project:example-repo"
    assert project_tag("Example Repo") == slug_tag
    assert read_scopes(builder, "Example Repo") == [(SHARED_BANK, [slug_tag])]
    # The 1.x slug rule is unchanged: same spelling for the same name.
    assert project_tag("example-repo") == slug_tag
    assert project_tag("Example Repo!") == slug_tag


def test_a_private_bank_name_must_be_an_agent_name() -> None:
    assert private_bank("builder") == "hal0:agent:builder"
    assert is_agent_bank("hal0:agent:builder") is True
    assert is_agent_bank("hal0:shared") is False
    assert is_agent_bank("hal0:agent:../etc") is False
    assert is_agent_bank("hal0:agent:builder\n") is False
    with pytest.raises(ValueError, match=r"agent name must match"):
        private_bank("../etc")
    with pytest.raises(ValueError, match=r"agent name must match"):
        private_bank("builder\n")


def test_promotable_kinds() -> None:
    assert promotable(["decision", "agent:builder"]) is True
    assert promotable(["outcome"]) is True
    assert promotable(["plan"]) is True
    # A project fact is worth sharing; a working note is not.
    assert promotable(["fact", "project:example-repo"]) is True
    assert promotable(["fact", "scope:global"]) is False
    # An automatic session save never is.
    assert promotable(["session", "project:example-repo"]) is False
