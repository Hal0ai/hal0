"""The one runner for every ``hermes`` CLI call provisioning makes (ADR-0065 section 3).

Provisioning runs two Hermes commands against the agent's ``HERMES_HOME``:
``hermes config migrate`` and ``hermes config set <key> <value>`` for the keys
hal0 owns. Both run Hermes code, so both must run as the account the agent runs
as (:data:`hal0.agents.hermes_layout.HERMES_AGENT_ACCOUNT`), never as a more
privileged one: after the account split the agent can write its own home, and
hal0 or root running Hermes against that home would run code the agent can
change.

:func:`run_mode` picks one of three paths from the current euid:

``direct``
    The process already is the agent account (today: hal0-api and the
    provisioner both run as ``hal0``, the agent's account until ADR-0065
    PR 8), or the box has no such account (a dev checkout or CI). The
    command runs as it always has: same argv, same environment.
``refuse``
    The process is root. Root never runs Hermes code
    (:mod:`hal0.agents.hermes_gateway_regen` states the same rule); the
    root CLI paths drop to the service account before they provision.
``seam``
    Any other account, which is hal0-api as ``hal0`` once the agent has an
    account of its own. The command goes through
    ``sudo -n hal0-agentenv run-hermes-config hermes migrate|set <KEY>``,
    which drops to the agent account and runs only the fixed Hermes binary.
    A config VALUE never rides in argv on this path (sudo logs its command
    line, and argv is readable in ``/proc``): it is sent on stdin.

The seam validates the key again on the root side; :func:`valid_config_key`
here is the same rule, so a key the seam would refuse fails before ``sudo``.
"""

from __future__ import annotations

import os
import pwd
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from hal0.agents.hermes_layout import HERMES_AGENT_ACCOUNT, HERMES_BIN_PATH, HERMES_HOME_PATH

#: The root seam. Env-overridable for tests, like the provisioner's other
#: ``hal0-agentenv`` calls.
AGENTENV = os.environ.get("HAL0_AGENTENV", "/usr/lib/hal0/bin/hal0-agentenv")

#: The seam verb and the one agent it serves.
SEAM_VERB = "run-hermes-config"
SEAM_AGENT = "hermes"

#: Top-level ``config.yaml`` sections whose keys hal0 sets through
#: ``hermes config set``: every root :func:`hal0.agents.hermes_provision.
#: _build_config_overlay`, the STT/TTS wiring, the MCP join and the
#: command-approvals route emit. ``installer/wrappers/hal0-agentenv`` carries
#: the same list (``_hermes_config_key_ok``); a test holds the two equal and
#: checks every key the overlay builder emits against it.
CONFIG_KEY_ROOTS = frozenset(
    {
        "agent",
        "approvals",
        "auxiliary",
        "delegation",
        "display",
        "mcp_servers",
        "memory",
        "model",
        "model_aliases",
        "providers",
        "sessions",
        "skills",
        "stt",
        "terminal",
        "tts",
    }
)

#: The one top-level key hal0 sets that has no section.
CONFIG_KEY_BARE = frozenset({"hooks_auto_accept"})

#: A dotted key: a lowercase identifier, then up to seven segments of letters,
#: digits, ``_`` and ``-`` that start with a letter or digit (header names such
#: as ``X-hal0-Agent`` and ``Authorization`` keep their case). No segment may
#: be empty or start with ``-``, so a key is never read as a CLI option.
_KEY_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*){0,7}")
_KEY_MAX = 200

#: The seam reads at most this much of a value from stdin.
VALUE_MAX = 65536

RunMode = Literal["direct", "seam", "refuse"]


class HermesRunRefused(OSError):
    """A ``hermes`` call this process may not make. An ``OSError``, so the
    callers' existing ``except (SubprocessError, OSError)`` records it the
    same way as a failed call."""


def valid_config_key(key: str) -> bool:
    """True for a key the ``run-hermes-config`` seam accepts."""
    if not isinstance(key, str) or len(key) > _KEY_MAX or not _KEY_RE.fullmatch(key):
        return False
    if key in CONFIG_KEY_BARE:
        return True
    root, dot, _rest = key.partition(".")
    return bool(dot) and root in CONFIG_KEY_ROOTS


def _agent_uid() -> int | None:
    try:
        return pwd.getpwnam(HERMES_AGENT_ACCOUNT).pw_uid
    except KeyError:
        return None


def run_mode() -> RunMode:
    """``direct``, ``seam`` or ``refuse`` for this process (see the module doc)."""
    euid = os.geteuid()
    if euid == 0:
        return "refuse"
    agent_uid = _agent_uid()
    if agent_uid is None or euid == agent_uid:
        return "direct"
    return "seam"


def seam_argv(subcommand: str, key: str | None = None) -> list[str]:
    """The ``sudo`` argv for the seam: never carries a config value."""
    argv = ["sudo", "-n", AGENTENV, SEAM_VERB, SEAM_AGENT, subcommand]
    if key is not None:
        argv.append(key)
    return argv


def _check_seam_tree(hermes_bin: Path, hermes_home: Path) -> None:
    # The seam builds both paths itself, so it can only serve the system tree.
    if Path(hermes_bin) != HERMES_BIN_PATH or Path(hermes_home) != HERMES_HOME_PATH:
        raise HermesRunRefused(
            f"hermes as {HERMES_AGENT_ACCOUNT}: the seam serves only {HERMES_BIN_PATH} "
            f"with HERMES_HOME={HERMES_HOME_PATH}, not {hermes_bin} with {hermes_home}"
        )


def _refuse_root(what: str) -> HermesRunRefused:
    return HermesRunRefused(
        f"refusing to run `hermes {what}` as root: Hermes code runs only as "
        f"{HERMES_AGENT_ACCOUNT!r} (run provisioning through `hal0 agent reprovision hermes`)"
    )


def config_migrate(
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """Run ``hermes config migrate`` as the agent account. Raises on failure."""
    mode = run_mode()
    if mode == "refuse":
        raise _refuse_root("config migrate")
    if mode == "direct":
        return run(
            [str(hermes_bin), "config", "migrate"],
            check=True,
            env=env,
            # Never the caller's stdin: the tool waits on it when it has a
            # question, and provisioning from a pipe then never returns.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )  # nosec B603 — argv from local config
    _check_seam_tree(hermes_bin, hermes_home)
    return run(
        seam_argv("migrate"),
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )  # nosec B603 — fixed argv; the seam re-validates it


def config_set(
    key: str,
    value: str,
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """Run ``hermes config set <key> <value>`` as the agent account. Raises on failure."""
    mode = run_mode()
    if mode == "refuse":
        raise _refuse_root(f"config set {key}")
    if mode == "direct":
        return run(
            [str(hermes_bin), "config", "set", key, value],
            check=True,
            # Never the caller's stdin (#4539).
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
        )  # nosec B603 — argv from local config
    _check_seam_tree(hermes_bin, hermes_home)
    if not valid_config_key(key):
        raise HermesRunRefused(f"config key {key!r} is not one hal0 sets through the seam")
    if "\0" in value or len(value.encode("utf-8")) > VALUE_MAX:
        raise HermesRunRefused(f"config value for {key!r} is not a value the seam accepts")
    return run(
        seam_argv("set", key),
        check=True,
        input=value,
        capture_output=True,
        text=True,
    )  # nosec B603 — fixed argv; the value travels on stdin


def _profile_cli(
    args: list[str],
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    timeout: float,
    run: Callable[..., Any],
) -> Any:
    """Run ``hermes profile <args>`` as the agent account. Raises on failure or timeout.

    Profile creation is a call hal0-api itself makes: it already runs as the
    agent account, so only ``direct`` mode serves it. The root seam carries no
    ``profile`` verb, and root never runs Hermes code, so every other mode
    refuses. Every element of ``args`` is its own argv entry (no shell).
    """
    mode = run_mode()
    if mode == "refuse":
        raise _refuse_root("profile " + " ".join(args[:1]))
    if mode != "direct":
        raise HermesRunRefused(
            f"hermes profile {args[0]}: only the {HERMES_AGENT_ACCOUNT!r} account may run it"
        )
    return run(
        [str(hermes_bin), "profile", *args],
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )  # nosec B603 - fixed argv; the name was validated by the caller


def profile_create(
    name: str,
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    timeout: float = 60.0,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """``hermes profile create NAME``: no wrapper script, no copied keys or logins."""
    return _profile_cli(
        ["create", "--no-alias", "--no-credentials", name],
        hermes_bin=hermes_bin,
        hermes_home=hermes_home,
        env=env,
        timeout=timeout,
        run=run,
    )


def profile_delete(
    name: str,
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    timeout: float = 60.0,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """``hermes profile delete -y NAME``: only the rollback of a failed create calls it."""
    return _profile_cli(
        ["delete", "-y", name],
        hermes_bin=hermes_bin,
        hermes_home=hermes_home,
        env=env,
        timeout=timeout,
        run=run,
    )


def profile_list(
    *,
    hermes_bin: Path,
    hermes_home: Path,
    env: Mapping[str, str],
    timeout: float = 30.0,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """``hermes profile list``."""
    return _profile_cli(
        ["list"],
        hermes_bin=hermes_bin,
        hermes_home=hermes_home,
        env=env,
        timeout=timeout,
        run=run,
    )


__all__ = [
    "AGENTENV",
    "CONFIG_KEY_BARE",
    "CONFIG_KEY_ROOTS",
    "SEAM_AGENT",
    "SEAM_VERB",
    "VALUE_MAX",
    "HermesRunRefused",
    "config_migrate",
    "config_set",
    "profile_create",
    "profile_delete",
    "profile_list",
    "run_mode",
    "seam_argv",
    "valid_config_key",
]
