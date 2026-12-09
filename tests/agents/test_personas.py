"""Unit tests for :mod:`hal0.agents.personas` (PR-3, v0.3).

Persona TOML is the hal0-side concept layered on top of Hermes's
``agent.system_prompt`` overlay + tool gating + memory namespacing. These
tests pin the round-trip + malformed-handling + seed contracts every
downstream surface (config_write Phase 7, the activate API in PR-4,
the dashboard chooser in PR-10) depends on.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from hal0.agents import personas as P


def test_persona_dataclass_round_trips_through_toml(tmp_path: Path) -> None:
    """A persona round-trips through save → load with no data loss."""
    persona = P.Persona(
        id="example",
        display_name="Example",
        summary="A test persona.",
        system_prompt="You are a test persona. Be terse.",
        tools_allowed=("memory.*", "search.*"),
        memory_namespace="private:example",
        approval=P.PersonaApproval(
            default_policy="auto-approve",
            auto_approve=("memory.read.*",),
            require_approval=("files.write.*",),
        ),
        preferred_upstream="hal0",
        preferred_model="qwen3-coder-q4kxl",
    )
    P.save_persona(persona, root=tmp_path)
    loaded = P.load_persona("example", root=tmp_path)
    assert loaded == persona


def test_load_persona_missing_file_raises_filenotfound(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        P.load_persona("nope", root=tmp_path)


def test_malformed_toml_raises_persona_error(tmp_path: Path) -> None:
    (tmp_path / "bad.toml").write_text(
        "[persona]\nid = 'bad'\ndisplay_name = unterminated string",
        encoding="utf-8",
    )
    with pytest.raises(P.PersonaError) as exc_info:
        P.load_persona("bad", root=tmp_path)
    assert "malformed TOML" in str(exc_info.value)


def test_filename_id_mismatch_raises_persona_error(tmp_path: Path) -> None:
    """The filename stem must match ``[persona].id`` to prevent silent renames."""
    (tmp_path / "actual.toml").write_text(
        '[persona]\nid = "different"\ndisplay_name = "Different"\n',
        encoding="utf-8",
    )
    with pytest.raises(P.PersonaError) as exc_info:
        P.load_persona("actual", root=tmp_path)
    assert "doesn't match filename" in str(exc_info.value)


def test_missing_id_raises_persona_error(tmp_path: Path) -> None:
    (tmp_path / "noid.toml").write_text("[persona]\ndisplay_name = 'foo'\n", encoding="utf-8")
    with pytest.raises(P.PersonaError):
        P.load_persona("noid", root=tmp_path)


def test_invalid_default_policy_raises_persona_error(tmp_path: Path) -> None:
    (tmp_path / "bad-policy.toml").write_text(
        '[persona]\nid = "bad-policy"\ndisplay_name = "Bad"\n'
        '[persona.approval]\ndefault_policy = "yolo"\n',
        encoding="utf-8",
    )
    with pytest.raises(P.PersonaError) as exc_info:
        P.load_persona("bad-policy", root=tmp_path)
    assert "default_policy" in str(exc_info.value)


def test_list_personas_skips_malformed_files_with_warning(tmp_path: Path, caplog) -> None:
    """One bad persona must not hide the others — log + continue."""
    good = P.Persona(id="good", display_name="Good")
    P.save_persona(good, root=tmp_path)
    (tmp_path / "broken.toml").write_text("not = valid persona toml at all", encoding="utf-8")
    items = P.list_personas(root=tmp_path)
    # Only the parseable one comes back; broken is logged not raised.
    assert [p.id for p in items] == ["good"]


def test_list_personas_empty_when_root_missing(tmp_path: Path) -> None:
    assert P.list_personas(root=tmp_path / "no-such-dir") == []


def test_active_pointer_round_trips(tmp_path: Path) -> None:
    p = P.Persona(id="example", display_name="Example")
    P.save_persona(p, root=tmp_path)
    P.set_active("example", root=tmp_path)
    assert P.get_active(root=tmp_path) == "example"


def test_get_active_returns_none_when_pointer_missing(tmp_path: Path) -> None:
    assert P.get_active(root=tmp_path) is None


def test_get_active_strips_whitespace(tmp_path: Path) -> None:
    (tmp_path / "active.txt").write_text("  whitespaced  \n", encoding="utf-8")
    assert P.get_active(root=tmp_path) == "whitespaced"


def test_set_active_refuses_missing_persona(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        P.set_active("ghost", root=tmp_path)


def test_seed_default_personas_writes_files_and_pointer(tmp_path: Path) -> None:
    written = P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert {p.id for p in written} == {"hermes", "hal0-brain"}
    assert (tmp_path / "hermes.toml").exists()
    assert not (tmp_path / "coder.toml").exists()  # retired seed never lands
    assert (tmp_path / "hal0-brain.toml").exists()
    assert (tmp_path / P.ACTIVE_POINTER).read_text().strip() == "hermes"


def test_seed_hal0_brain_targets_brain_slot_with_own_memory(tmp_path: Path) -> None:
    """The dashboard agent-chat profile: brain slot default + separate memory."""
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    brain = P.load_persona("hal0-brain", root=tmp_path)
    assert brain.preferred_model == "hal0/brain"
    assert brain.preferred_upstream == "hal0"
    # The steward is a first-class profile agent-id, not just a persona — its
    # memory rides the profile bank private:hermes__hal0-brain.
    assert brain.memory_namespace == f"private:{P.BRAIN_PROFILE_AGENT_ID}"
    assert brain.memory_namespace == "private:hermes__hal0-brain"
    # Its memory bank is its own — distinct from the other seeds.
    others = {P.load_persona(p, root=tmp_path).memory_namespace for p in ("hermes",)}
    assert brain.memory_namespace not in others
    assert "platform steward" in brain.system_prompt


def test_seed_default_personas_idempotent_no_overwrite(tmp_path: Path) -> None:
    """Re-running seed without --repair leaves operator edits alone."""
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    # Operator edits the hermes persona
    hand_edit = (
        '[persona]\nid = "hermes"\ndisplay_name = "Custom"\n'
        '[persona.prompt]\nsystem = "operator-edited"\n'
    )
    (tmp_path / "hermes.toml").write_text(hand_edit, encoding="utf-8")
    written = P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert written == []  # nothing re-written
    loaded = P.load_persona("hermes", root=tmp_path)
    assert loaded.display_name == "Custom"


def test_seed_default_personas_overwrite_restores_defaults(tmp_path: Path) -> None:
    """``--repair`` (overwrite=True) re-writes the canonical seed."""
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    (tmp_path / "hermes.toml").write_text(
        '[persona]\nid = "hermes"\ndisplay_name = "Custom"\n',
        encoding="utf-8",
    )
    written = P.seed_default_personas(agent_id="hermes-agent", root=tmp_path, overwrite=True)
    assert {p.id for p in written} == {"hermes", "hal0-brain"}
    loaded = P.load_persona("hermes", root=tmp_path)
    assert loaded.display_name == "Hermes"


def test_seed_preserves_operator_active_choice(tmp_path: Path) -> None:
    """Operator-chosen active persona survives re-seeding."""
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    P.set_active("hal0-brain", root=tmp_path)
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert P.get_active(root=tmp_path) == "hal0-brain"


def test_seed_removes_pristine_retired_coder(tmp_path: Path) -> None:
    """The retirement sweep: an untouched coder.toml from an older seeder
    disappears on the next seed pass."""
    P.save_persona(P._seed_coder("hermes-agent"), root=tmp_path)
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert not (tmp_path / "coder.toml").exists()


def test_seed_keeps_operator_edited_retired_coder(tmp_path: Path) -> None:
    """Any divergence from the canonical retired seed = operator data."""
    import dataclasses

    edited = dataclasses.replace(
        P._seed_coder("hermes-agent"), system_prompt="operator-edited prompt"
    )
    P.save_persona(edited, root=tmp_path)
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert P.load_persona("coder", root=tmp_path).system_prompt == "operator-edited prompt"


def test_seed_keeps_active_retired_coder(tmp_path: Path) -> None:
    """A pristine but ACTIVE coder is in use — never delete it."""
    P.save_persona(P._seed_coder("hermes-agent"), root=tmp_path)
    P.set_active("coder", root=tmp_path)
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert (tmp_path / "coder.toml").exists()
    assert P.get_active(root=tmp_path) == "coder"


def test_seed_recovers_dangling_active_pointer(tmp_path: Path) -> None:
    """If active.txt names a missing persona, reseed resets to hermes."""
    (tmp_path / P.ACTIVE_POINTER).write_text("ghost\n", encoding="utf-8")
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    assert P.get_active(root=tmp_path) == "hermes"


def test_build_prompt_addendum_includes_mcp_servers() -> None:
    persona = P._seed_hermes("hermes-agent")
    servers = [
        {"name": "hal0-memory", "usage_hint": "persistent context"},
        {"name": "hal0-admin", "usage_hint": "platform state"},
    ]
    block = P.build_prompt_addendum(persona, mcp_servers=servers)
    assert "hal0-memory: persistent context" in block
    assert "hal0-admin: platform state" in block
    assert "Approval policy (active persona 'hermes'):" in block
    assert persona.system_prompt.split(".")[0] in block


def test_build_prompt_addendum_lists_approval_lists() -> None:
    persona = P.Persona(
        id="strict",
        display_name="Strict",
        approval=P.PersonaApproval(
            default_policy="never",
            auto_approve=("memory.read.*",),
            require_approval=("files.*", "shell.*"),
        ),
    )
    block = P.build_prompt_addendum(persona)
    assert "memory.read.*" in block
    assert "files.*, shell.*" in block
    assert "Default policy: never" in block


def test_activate_writes_active_and_returns_payload(tmp_path: Path) -> None:
    """``activate`` only moves the pointer and returns an API-shaped payload;
    making it live is persona_live's job (tests/agents/test_persona_live.py)."""
    P.seed_default_personas(agent_id="hermes-agent", root=tmp_path)
    result = P.activate("hal0-brain", root=tmp_path)
    assert result["persona_id"] == "hal0-brain"
    assert result["display_name"] == "hal0 Brain"
    assert P.get_active(root=tmp_path) == "hal0-brain"
    assert "hot_reload" not in result


def test_activate_propagates_filenotfound_for_missing_persona(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        P.activate("ghost", root=tmp_path)


# ── #2975: --reset-personas runs as root inside the hal0-owned Hermes home ──


def test_save_persona_never_writes_through_a_planted_tmp(tmp_path: Path) -> None:
    root = tmp_path / "personas"
    root.mkdir()
    victim = tmp_path / "root-only"
    victim.write_text("precious\n")
    (root / "example.toml.tmp").symlink_to(victim)
    (root / "active.tmp").symlink_to(victim)
    P.save_persona(P.Persona(id="example", display_name="Example"), root=root)
    P.set_active("example", root=root)
    assert victim.read_text() == "precious\n"
    assert P.get_active(root=root) == "example"


def test_save_persona_refuses_a_symlinked_hermes_home(tmp_path: Path) -> None:
    from hal0.security.nofollow import UnsafePathError

    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o2775)
    victim = tmp_path / "etc"
    victim.mkdir()
    (state / ".hermes").symlink_to(victim)
    with pytest.raises(UnsafePathError):
        P.save_persona(
            P.Persona(id="example", display_name="Example"), root=state / ".hermes" / "personas"
        )
    assert list(victim.iterdir()) == []


def test_prompt_addendum_describes_shared_memory_not_a_private_namespace() -> None:
    """Agents must not be told ``private:<id>`` is theirs: naming it is a schema error."""
    persona = P._seed_hermes("hermes")
    block = P.build_prompt_addendum(persona)
    assert "private:hermes" not in block
    assert "shared by default" in block
    assert "private=true" in block


def test_hermes_templates_do_not_claim_a_private_namespace() -> None:
    from pathlib import Path

    from hal0.agents import hermes_provision as hp

    root = Path(hp.__file__).parent / "hermes_templates"
    for name in ("SOUL.md.j2", "HERMES.md.j2", "AGENTS.md.j2", "MCP-CLIENTS.md.j2"):
        text = (root / name).read_text(encoding="utf-8")
        assert "private:hermes" not in text, name
        assert "namespace is yours" not in text, name
    for name in ("SOUL.md.j2", "HERMES.md.j2", "AGENTS.md.j2"):
        assert "private=true" in (root / name).read_text(encoding="utf-8"), name


def test_hermes_templates_name_only_callable_admin_tools() -> None:
    """#3855: ``hal0_admin:<tool>`` is not callable under Hermes tool_search.

    Every ``mcp__hal0_admin__<tool>`` a shipped template names must be a real
    tool of the admin MCP server, so a rename there fails here.
    """
    import re
    from pathlib import Path

    from hal0.agents import hermes_provision as hp
    from hal0.mcp import admin

    known = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    root = Path(hp.__file__).parent / "hermes_templates"
    named: set[str] = set()
    for name in ("SOUL.md.j2", "HERMES.md.j2", "AGENTS.md.j2"):
        text = (root / name).read_text(encoding="utf-8")
        assert not re.search(r"hal0_admin:[a-z]", text), name
        named |= set(re.findall(r"mcp__hal0_admin__([a-z0-9_]+)", text))
    assert {"slot_list", "slot_status", "hardware_probe", "capability_set"} <= named
    assert named <= known, sorted(named - known)

    soul = (root / "SOUL.md.j2").read_text(encoding="utf-8")
    assert "tool_search" in soul
    assert "tool_call" in soul
    assert "not from recall" in soul


def test_prompt_carries_the_chat_formatting_guide_after_the_operators_text() -> None:
    persona = replace(
        P._seed_hermes("hermes-agent"), system_prompt="OPERATOR RULE: always answer in French."
    )
    block = P.build_prompt_addendum(persona)
    assert block.startswith("OPERATOR RULE: always answer in French.")
    assert P.CHAT_FORMATTING_GUIDE.rstrip() in block
    assert block.index("OPERATOR RULE") < block.index("How your replies are shown")


def test_chat_formatting_guide_is_short_and_names_the_forms() -> None:
    guide = P.CHAT_FORMATTING_GUIDE
    assert len(guide.strip().splitlines()) < 25
    for word in (
        "Table",
        "Numbered list",
        "Code block",
        "[!WARNING]",
        "<details>",
        "Headings",
        "Allowed HTML",
    ):
        assert word in guide
