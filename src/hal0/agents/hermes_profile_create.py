"""Create a Hermes profile and its hal0 agent record as one step that leaves no half state.

``POST /api/identity/agents/hermes-profile`` is the only caller. The steps, in order:

1. validate the name (one allow-list, :func:`validate_name`) and refuse a name any of hal0's
   records, the profiles directory or ``hermes profile list`` already holds;
2. ``hermes profile create`` (no wrapper script, no copied keys or logins);
3. insert the identity row (grants: the one slot and the agent's own memory bank);
4. write the profile's API server key, copy the plugin bundle into the profile, mint the
   agent's own key into a 0600 file and set ``HAL0_AGENT_KEY_FILE``, ``HAL0_API_BASE`` and
   ``HAL0_AGENT_NAME`` in the profile's ``.env``;
5. wire the profile with :func:`hal0.agents.hermes_provision.wire_profile` without hal0's MCP
   pair, memory provider or identity key (the profile reaches hal0 through the bundle with its
   own key, never the box admin key): the terminal gate, ``plugins.enabled`` and the model.

A failure, a timeout or a lost race after step 2 deletes the profile again
(``hermes profile delete``), so there is never a profile without a row or a row without a
profile; the row goes too. One process-wide lock covers the whole sequence; a second create while it is held is
refused rather than queued.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from hal0.agents import agent_files, chat_formats, hermes_api, hermes_cli_runner
from hal0.agents import hermes_provision as hp
from hal0.agents import profile_model_key as pmk
from hal0.agents.hermes.bundle import _http
from hal0.agents.hermes_gateway_control import serve_new_profile
from hal0.agents.hermes_layout import HERMES_BIN_PATH
from hal0.identity import Grants
from hal0.security import nofollow

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from hal0.identity import Agent, IdentityStore

log = structlog.get_logger(__name__)

#: Lowercase letters, digits and hyphen; a letter first; 32 characters at most. Matched with
#: ``fullmatch`` so a trailing newline cannot slip past a ``$``.
_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
#: A slot name, the same shape.
_SLOT_RE = _NAME_RE
DEFAULT_SLOT = "agent"
_RESERVED = frozenset({"default", "hermes", "hal0-brain", "anonymous"})

_LOCK = threading.Lock()


class ProfileCreateError(Exception):
    """A refusal or failure, with the API error ``code`` and a message safe to show."""

    def __init__(self, code: str, message: str, *, conflict: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.conflict = conflict


def validate_name(name: object) -> str:
    """The name when it is one hal0 creates a profile for, else :class:`ProfileCreateError`."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ProfileCreateError(
            "agent.invalid",
            "name: 1 to 32 lowercase letters, digits or hyphens, starting with a letter",
        )
    from hal0.bridge.keys import is_reserved_name

    if name in _RESERVED or is_reserved_name(name):
        raise ProfileCreateError("agent.reserved", f"{name!r} is a reserved name")
    return name


def validate_slot(slot: object) -> str:
    if not isinstance(slot, str) or not _SLOT_RE.fullmatch(slot):
        raise ProfileCreateError("agent.invalid", "slot: a slot name")
    return slot


def _cli_env(home: Path) -> dict[str, str]:
    env = {"HERMES_HOME": str(home), "LANG": "C.UTF-8"}
    for key in ("PATH", "HOME"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _listed_names(text: str) -> set[str]:
    """The profile names in ``hermes profile list`` output (first column), lowercased."""
    names: set[str] = set()
    for line in text.splitlines()[1:]:
        cells = line.replace("◆", " ").split()
        if cells:
            names.add(cells[0].lower())
    return names


def _model_keys(home: Path, slot: str, api_key: str | None = None) -> dict[str, Any]:
    """The model block: the default profile's provider name and endpoint, the slot's model id.

    Named fields only, never the provider entry or config as a whole."""
    base = hermes_api.read_config(home)
    model = base.get("model") if isinstance(base.get("model"), dict) else {}
    out: dict[str, Any] = {
        "model": {
            "default": f"hal0/{slot}",
            "provider": model.get("provider", "custom"),
        }
    }
    if "base_url" in model:
        out["model"]["base_url"] = model["base_url"]
    providers = base.get("providers")
    if isinstance(providers, dict) and isinstance(providers.get("custom"), dict):
        # Named fields only: the default profile's provider entry can carry keys.
        custom = providers["custom"]
        out["providers"] = {
            "custom": {k: custom[k] for k in ("name", "base_url", "discover_models") if k in custom}
        }
        # The discovery placeholder by name (hermes_provision.DISCOVERY_API_KEY), never read
        # from the default profile: Hermes's model picker needs some key to run discovery.
        out["providers"]["custom"]["api_key"] = api_key or hp.DISCOVERY_API_KEY
    return out


#: Where the bundle is read from, and the folder Hermes scans for a profile's own plugins
#: (``hermes_cli/plugins_discovery.py``: user plugins are ``<profile home>/plugins/<name>``,
#: and a plugin runs only when named in the profile's ``plugins.enabled``).
_BUNDLE_DIR = Path(__file__).parent / "hermes" / "bundle"
PLUGIN_NAME = "hal0"
KEY_FILE = "hal0-agent.key"


def _ensure_config_file(profile_dir: Path) -> None:
    """Give the profile an empty ``config.yaml`` when Hermes wrote none.

    ``hermes profile create --no-credentials`` skips the model seed
    (``hermes_cli/profile_provision.py:236`` passes ``seed_model=False``;
    ``hermes_cli/profiles.py:1325`` then returns before ``_seed_model_config``), so the
    profile has no ``config.yaml``. hal0 writes the model block itself from the default
    profile's config, so the box's keys stay out and nothing is copied by Hermes.
    """
    path = profile_dir / "config.yaml"
    if not agent_files.lexists(path):
        nofollow.write_file(path, "{}\n", mode=0o600, create_dirs=False)


def _install_bundle(profile_dir: Path) -> None:
    """Copy the plugin bundle into ``<profile>/plugins/hal0`` (no links, files 0644)."""
    files = [*sorted(_BUNDLE_DIR.glob("*.py")), _BUNDLE_DIR / "plugin.yaml"]
    for src in files:
        nofollow.write_file(
            profile_dir / "plugins" / PLUGIN_NAME / src.name,
            src.read_bytes(),
            mode=0o644,
            mkdir_mode=0o755,
        )


def _write_agent_access(store: IdentityStore, name: str, root: Path) -> None:
    """Mint the agent's own key, put it in a 0600 file in the profile and point the env at it.

    ``HAL0_AGENT_KEY_FILE``, ``HAL0_API_BASE`` and ``HAL0_AGENT_NAME`` go into the profile's
    ``.env``, which Hermes loads for that profile (``hermes_cli/env_loader.py``).
    """
    profile_dir = root / "profiles" / name
    _install, raw = store.add_install(name, "hermes")
    key_path = profile_dir / KEY_FILE
    nofollow.write_file(key_path, raw + "\n", mode=0o600, create_dirs=False)
    base = os.environ.get("HAL0_API_BASE") or _http.DEFAULT_BASE
    for var, value in (
        ("HAL0_AGENT_KEY_FILE", str(key_path)),
        ("HAL0_API_BASE", base),
        ("HAL0_AGENT_NAME", name),
    ):
        if not hermes_api.append_profile_env(name, root, var, value):
            raise OSError(f"{var} was not written")


def _rollback(
    name: str,
    home: Path,
    *,
    run: Callable[..., Any],
) -> str | None:
    """Delete the profile again. ``None`` when it is gone, else why it is not."""
    target = home / "profiles" / name
    try:
        if agent_files.lexists(target):
            hermes_cli_runner.profile_delete(
                name,
                hermes_bin=HERMES_BIN_PATH,
                hermes_home=home,
                env=_cli_env(home),
                run=run,
            )
    except Exception as exc:
        log.warning("hermes_profile.rollback_failed", profile=name, error=type(exc).__name__)
    if agent_files.lexists(target):
        return "the new profile could not be removed again; remove it with `hermes profile delete`"
    return None


def create_profile(
    store: IdentityStore,
    name: str,
    slot: str = DEFAULT_SLOT,
    *,
    home: Path | None = None,
    run: Callable[..., Any] | None = None,
) -> Agent:
    """Create the profile and its agent record; raise :class:`ProfileCreateError` on a refusal."""
    import subprocess

    name = validate_name(name)
    slot = validate_slot(slot)
    root = Path(home) if home is not None else hermes_api.hermes_home()
    runner: Callable[..., Any] = run or subprocess.run
    env: Mapping[str, str] = _cli_env(root)

    if not _LOCK.acquire(blocking=False):
        raise ProfileCreateError(
            "agent.busy", "another profile is being created; try again", conflict=True
        )
    try:
        taken = {a.name.lower() for a in store.list_agents()}
        taken |= {n.lower() for n in hermes_api.profile_dirs(root)}
        try:
            listing = hermes_cli_runner.profile_list(
                hermes_bin=HERMES_BIN_PATH, hermes_home=root, env=env, run=runner
            )
            taken |= _listed_names(str(listing.stdout or ""))
        except Exception as exc:
            raise ProfileCreateError("agent.hermes_failed", "hermes profile list failed") from exc
        if name.lower() in taken:
            raise ProfileCreateError("agent.exists", f"{name} already exists", conflict=True)

        # Rollback removes only what this call made: a directory that was already there when
        # the create call started belongs to someone else, whatever the CLI then does.
        existed = agent_files.lexists(root / "profiles" / name)
        try:
            hermes_cli_runner.profile_create(
                name, hermes_bin=HERMES_BIN_PATH, hermes_home=root, env=env, run=runner
            )
        except Exception as exc:
            left = None if existed else _rollback(name, root, run=runner)
            raise ProfileCreateError(
                "agent.hermes_failed",
                "hermes profile create failed" + (f"; {left}" if left else ""),
            ) from exc

        # The identity row comes first: the profile is wired with this agent's own key, so a
        # later failure must remove the row as well as what this call made on disk.
        # Least power: the one slot, and the agent's own memory bank. No shared memory, no tools.
        grants = Grants(slots=(slot,), default_slot=slot, private_read=True, private_write=True)
        try:
            agent = store.create_agent(name, "hermes-profile", grants)
        except ValueError as exc:
            if not existed:
                _rollback(name, root, run=runner)
            raise ProfileCreateError(
                "agent.exists", f"{name} already exists", conflict=True
            ) from exc
        try:
            _ensure_config_file(root / "profiles" / name)
            if not hermes_api.ensure_profile_key(name, root) and (
                hermes_api.api_key_for(name, root) is None
            ):
                raise OSError("no API server key was written")
            _install_bundle(root / "profiles" / name)
            chat_formats.ensure_section(root / "profiles" / name / "SOUL.md", cap=16_000)
            _write_agent_access(store, name, root)
            extra = hp._deep_merge(
                _model_keys(root, slot, api_key=pmk.mint(store, name)),
                {
                    "plugins": {"enabled": [PLUGIN_NAME]},
                    # Hermes defers every plugin tool behind tool_search/tool_call
                    # (tools/tool_search.py:is_deferrable_tool_name: a plugin toolset is not a
                    # direct-surface toolset), so the model never sees hal0_remember by name.
                    # Off for this profile keeps the bundle's tools in the model's tool list.
                    "tools": {"tool_search": {"enabled": "off"}},
                },
            )
            wired = hp.wire_profile(root, name, extra=extra, hal0_mcp=False)
            if not pmk.secure_config(root / "profiles" / name / "config.yaml"):
                raise OSError("the profile config could not be restricted to its owner")
            if not wired.get("wired") or wired.get("error"):
                raise OSError(str(wired.get("error") or wired.get("reason") or "not wired"))
            # A running gateway has not seen this profile: ask it to serve it and load its
            # plugins. Best effort, never a restart; without it the tools appear at the
            # gateway's next start.
            serve_new_profile(root, root / "profiles" / name)
            return agent
        except Exception as exc:
            store.delete_agent(name)
            left = _rollback(name, root, run=runner)
            raise ProfileCreateError(
                "agent.wire_failed",
                "the profile was created but not wired; it was removed again"
                if left is None
                else f"the profile was not wired; {left}",
            ) from exc
    finally:
        _LOCK.release()
