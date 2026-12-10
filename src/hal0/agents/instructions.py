"""A Hermes profile's standing instructions: the text of its ``SOUL.md``.

Hermes loads ``SOUL.md`` from a profile's home as the agent's identity, ahead of the
rest of its prompt. The default profile's home is the Hermes home itself; a named
profile's is ``<home>/profiles/<name>``. Each profile keeps its own text, so one
agent's edit never reaches another.

Everything under the Hermes home is writable by the agent account, so the path is
never built from raw input:

* the agent name must be a known identity agent of kind ``hermes-profile``, and its
  profile one the Hermes home lists (:func:`hal0.agents.hermes_api.profile_dirs`) or the
  default profile;
* the profile directory must be a real directory (not a link), and the file is read
  and written by descriptor, with no link followed at any component
  (:mod:`hal0.security.nofollow`);
* a write keeps the owner and mode of the file it replaces, or the directory's owner
  and mode 0644 (what Hermes seeds) for a new one;
* the text is capped, must be UTF-8, and holds no NUL.

The text is read by Hermes when a session starts, so a change reaches a new chat and
the next gateway restart, not a chat already running.
"""

from __future__ import annotations

from pathlib import Path

from hal0.agents import agent_files, hermes_api
from hal0.agents import hermes_provision as hp
from hal0.security import nofollow

#: The most text one profile's instructions may hold, in bytes.
INSTRUCTIONS_CAP = 16_000
FILE_NAME = "SOUL.md"
#: Mode Hermes gives the file it seeds.
FILE_MODE = 0o644


class InstructionsError(ValueError):
    """The request cannot be honoured; ``code`` is the API error code."""

    def __init__(self, code: str, message: str, *, missing: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.missing = missing


def profile_for(agent: str) -> str:
    """The Hermes profile an identity agent runs: ``default`` for the default agent."""
    if agent == hp.DEFAULT_PROFILE_AGENT_ID:
        return hermes_api.DEFAULT_PROFILE
    return agent


def soul_path(agent: str, root: Path | None = None) -> Path:
    """The ``SOUL.md`` of ``agent``'s profile, only when that profile is known and real."""
    home = Path(root) if root is not None else hermes_api.hermes_home()
    profile = profile_for(agent)
    if not agent_files.is_real_dir(home):
        raise InstructionsError("agent.profile_refused", "the Hermes home is a link or missing")
    if profile == hermes_api.DEFAULT_PROFILE:
        return home / FILE_NAME
    if not hermes_api.is_profile_id(profile) or profile not in hermes_api.profile_dirs(home):
        raise InstructionsError(
            "agent.no_profile", f"no Hermes profile for agent: {agent}", missing=True
        )
    directory = home / "profiles" / profile
    if not agent_files.is_real_dir(directory):
        raise InstructionsError("agent.profile_refused", "the profile is a link or not a directory")
    return directory / FILE_NAME


def validate(text: object) -> str:
    """The text, or an :class:`InstructionsError` saying what is wrong with it."""
    if not isinstance(text, str):
        raise InstructionsError("instructions.invalid", "the instructions must be text")
    if "\x00" in text:
        raise InstructionsError("instructions.invalid", "the instructions hold a NUL character")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InstructionsError(
            "instructions.invalid", "the instructions are not valid text"
        ) from exc
    if len(data) > INSTRUCTIONS_CAP:
        raise InstructionsError(
            "instructions.too_large", f"the instructions are over {INSTRUCTIONS_CAP} bytes"
        )
    return text


def read(agent: str, root: Path | None = None) -> str:
    """The profile's current instructions; empty when it has no ``SOUL.md`` yet."""
    path = soul_path(agent, root)
    try:
        return agent_files.read_untrusted_text(path, limit=INSTRUCTIONS_CAP + 1)
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise InstructionsError(
            "instructions.unreadable", "the instructions file could not be read safely"
        ) from exc


def write(agent: str, text: object, root: Path | None = None) -> int:
    """Replace the profile's instructions; returns the number of bytes written."""
    body = validate(text)
    path = soul_path(agent, root)
    owner = None
    if not agent_files.lexists(path):
        owner = nofollow.dir_owner(path.parent)
    try:
        nofollow.write_file(
            path,
            body,
            mode=None if agent_files.lexists(path) else FILE_MODE,
            owner=owner,
            create_dirs=False,
        )
    except OSError as exc:
        raise InstructionsError(
            "instructions.unwritable", "the instructions file could not be written safely"
        ) from exc
    return len(body.encode("utf-8"))
