"""No path-based file operation under HERMES_HOME in src/hal0 (#4179).

ADR-0065 section 3: hal0 reads the agent's files through
:mod:`hal0.agents.agent_files` (by descriptor, one link, capped) and writes
them by descriptor with atomic replace. :mod:`tests.agents._home_io_scan` is
the scan: what it treats as tainted and as a hit is in its docstring, and
``test_agent_home_path_io_scan_examples.py`` pins its catches and its known
misses. This file runs it over ``src/hal0``.
"""

from __future__ import annotations

import functools
from pathlib import Path

from ._home_io_scan import scan_source

SRC = Path(__file__).resolve().parents[2] / "src" / "hal0"

#: Code that runs inside the agent's own process, as the agent: not hal0's reads.
EXCLUDED_DIRS = ("agents/hermes/plugins",)

#: ``(path under src/hal0, function)`` pairs owned by another change.
ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        # owned by another change: the Hermes release activation
        ("agents/hermes_release.py", "_lazy_installs_disabled"),
        ("agents/hermes_release.py", "build_web_ui"),
        ("agents/hermes_release.py", "_restore_config"),
        ("agents/hermes_release.py", "_config_migrate"),
        ("agents/hermes_release.py", "_activate"),
        ("agents/hermes_release.py", "_flip_back"),
    }
)

#: Pairs whose ``home`` / ``*_home`` / ``config_path`` parameter names a path
#: that is not HERMES_HOME, so the parameter rule does not apply.
NOT_AGENT_HOME: frozenset[tuple[str, str]] = frozenset(
    {
        # the Pi agent's profile home
        ("agents/overview.py", "pi_profile_checks"),
        # a coding-agent client's own home (~/.hindsight)
        ("memory/compat_client.py", "_allowed_owners"),
        ("memory/compat_client.py", "_write_here"),
        ("memory/compat_client.py", "checked_config_path"),
        ("memory/compat_client.py", "write_client_config"),
        ("memory/compat_client.py", "_as_home_owner"),
        ("memory/compat_client.py", "_read_here"),
        # the Pi coder's own home
        ("agents/pi_coder/driver.py", "_resolved_in"),
        ("agents/pi_coder/driver.py", "_read_target_in"),
        ("agents/pi_coder/driver.py", "_home_read_meta"),
        ("agents/pi_coder/driver.py", "_read_home_file"),
        ("agents/pi_coder/driver.py", "_foreign_owned_entries"),
        ("agents/pi_coder/driver.py", "_deployed_files_present"),
        ("agents/pi_coder/driver.py", "_require_profile_owned"),
        ("agents/pi_coder/driver.py", "_in_home"),
        ("agents/pi_coder/driver.py", "_home_write"),
        ("agents/pi_coder/driver.py", "_home_remove"),
        ("agents/pi_coder/driver.py", "_deploy_extension"),
        ("agents/pi_coder/driver.py", "_other_pi_sections"),
        ("agents/pi_coder/driver.py", "deploy"),
        # the memory engine's home, and coding-agent clients' homes
        ("memory/embedder_switch.py", "preflight"),
        ("memory/fold_in.py", "preflight"),
        ("memory/fold_in.py", "_default_client_configs"),
        # FastFlowLM's home
        ("providers/flm.py", "_check_link_target"),
        ("providers/flm.py", "_link_report"),
        ("providers/flm.py", "_own_home_dirs"),
    }
)

#: Pairs under HERMES_HOME that still operate by path, named so they stay
#: visible: not moved to descriptors in this change.
NOT_MOVED_YET: frozenset[tuple[str, str]] = frozenset(
    {
        # copies the bundled plugin trees into HERMES_HOME/plugins
        ("agents/hermes_provision.py", "_mirror_plugins"),
        # the HERMES.md and memories/HOST.md links
        ("agents/hermes_provision.py", "_phase_context_link"),
        # resolve() containment check of the recorded pm generation
        ("agents/hermes_platforms.py", "committed_generation"),
        ("agents/hermes_platforms.py", "generation_extras"),
        # the agent process's cwd; the shim stays pure stdlib
        ("cli/agent_shim.py", "cmd_serve"),
    }
)

#: Pairs the scan flags that already work by descriptor.
DESCRIPTOR_BASED: frozenset[tuple[str, str]] = frozenset(
    {
        # DirEntry.is_symlink on entries of os.scandir(<descriptor>)
        ("agents/hermes_provision.py", "wire_named_profiles"),
        ("agents/hermes_provision.py", "_phase_profile_mcp_wire"),
    }
)

_LISTED = ALLOWED | NOT_AGENT_HOME | NOT_MOVED_YET | DESCRIPTOR_BASED


@functools.cache
def _scan() -> dict[tuple[str, str], list[str]]:
    hits: dict[tuple[str, str], list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if any(rel.startswith(d + "/") for d in EXCLUDED_DIRS):
            continue
        for fn, line, op in scan_source(path.read_text(encoding="utf-8"), str(path)):
            hits.setdefault((rel, fn), []).append(f"{rel}:{line} {fn}() {op}")
    return hits


def test_no_path_based_io_under_hermes_home() -> None:
    hits = _scan()
    unexpected = sorted(loc for key, locs in hits.items() if key not in _LISTED for loc in locs)
    assert not unexpected, (
        "path-based file operations under HERMES_HOME; use hal0.agents.agent_files "
        "(reads, lexists, list_dir, subdirs, ensure_dir) or hal0.security.nofollow / "
        "owner_fs (writes):\n" + "\n".join(unexpected)
    )


def test_the_lists_have_no_stale_entries() -> None:
    hits = _scan()
    stale = sorted(f"{rel} {fn}()" for rel, fn in _LISTED if (rel, fn) not in hits)
    assert not stale, "list entries that no longer match; remove them:\n" + "\n".join(stale)


def test_the_lists_do_not_overlap() -> None:
    lists = (ALLOWED, NOT_AGENT_HOME, NOT_MOVED_YET, DESCRIPTOR_BASED)
    for i, a in enumerate(lists):
        for b in lists[i + 1 :]:
            assert not (a & b)
