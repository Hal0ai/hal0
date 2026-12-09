"""A Hermes profile's own inference key (#4551).

With ``require_auth`` on, ``/v1`` answers 401 to the fixed placeholder
(:data:`hal0.agents.hermes_provision.DISCOVERY_API_KEY`), so every profile's
first model call failed. Each profile is an identity agent
(:mod:`hal0.identity.records`); its inference key is that agent's *model key*
(``h0m_``), minted on a dedicated install labelled :data:`INSTALL_LABEL`.

* Only the hash is stored, so the raw key goes into the profile's provider entry
  when it is minted. :func:`mint` replaces the hash and ends the old key; a
  provisioning pass keeps a key its config already holds while it verifies
  (:func:`live_key_in`), so an unchanged pass leaves the file as it was.
* The gate (:func:`hal0.api.auth._model_key_principal`) admits the key to
  ``/v1`` and the models listing only, and ``/v1`` refuses a slot outside the
  agent's grant (:func:`hal0.api.routes.v1._refuse_ungranted_slot`).
* Deleting the agent deletes its installs, which ends the key.

Nothing here logs or returns a raw key except :func:`mint`'s return value.
"""

from __future__ import annotations

import contextlib
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
import yaml

from hal0.identity import Grants
from hal0.identity.records import MODEL_KEY_PREFIX
from hal0.security import nofollow

if TYPE_CHECKING:
    from hal0.identity import IdentityStore

log = structlog.get_logger(__name__)

#: The install a profile's inference key lives on, apart from the install that holds
#: its agent key, so each can be rotated or revoked on its own.
INSTALL_LABEL = "inference"


def mint(store: IdentityStore, agent: str) -> str:
    """A fresh inference key for ``agent``; the previous one stops working.

    The install is reused (its model-key hash is replaced) while it is live. A
    revoked install keeps its label, so a new one is added under the next free
    label. Raises ``KeyError`` when the agent does not exist.
    """
    live = None
    taken: set[str] = set()
    for install in store.list_installs(agent):
        taken.add(install.label)
        if install.revoked_at is None and install.label.startswith(INSTALL_LABEL):
            live = install
    if live is None:
        label, n = INSTALL_LABEL, 1
        while label in taken:
            n += 1
            label = f"{INSTALL_LABEL}-{n}"
        live, _agent_key = store.add_install(agent, label)
    return store.mint_model_key(live.id)


def live_key_in(store: IdentityStore, agent: str, config_path: Path | None) -> str | None:
    """The key ``config_path`` already holds, when it is still ``agent``'s live key.

    The raw key is read from the profile's own config (the store keeps only a hash)
    and checked against that hash; anything else (no file, the placeholder, another
    agent's key, a revoked one) gives ``None`` and the caller mints.
    """
    if config_path is None:
        return None
    try:
        data = nofollow.read_bytes(config_path, max_bytes=4_000_000)
        if data is None:
            return None
        cfg = yaml.safe_load(data.decode("utf-8")) or {}
        raw = cfg["providers"]["custom"]["api_key"]
    except Exception:
        return None
    if not isinstance(raw, str) or not raw.startswith(MODEL_KEY_PREFIX):
        return None
    install = store.find_install_by_model_key(raw)
    if install is None or install.revoked_at is not None or install.agent != agent:
        return None
    return raw


def ensure_default_agent(store: IdentityStore, name: str, slots: list[str]) -> None:
    """The default profile's identity agent, with the slots it may call.

    Created on first use; on later passes only the slot grant is refreshed, and
    only when it differs, so the agent's other grants stay as the operator left
    them.
    """
    wanted = tuple(dict.fromkeys(s for s in slots if s))
    agent = store.get_agent(name)
    if agent is None:
        default = wanted[0] if wanted else ""
        store.create_agent(
            name,
            "hermes-profile",
            Grants(slots=wanted, default_slot=default, private_read=True, private_write=True),
        )
        return
    # An empty list means the slot list could not be read, not that the operator
    # removed every slot: keep the grant the agent already has.
    if wanted and tuple(agent.grants.slots) != wanted:
        grants = agent.grants
        default = (
            grants.default_slot if grants.default_slot in wanted else (wanted[0] if wanted else "")
        )
        store.update_grants(name, replace(grants, slots=wanted, default_slot=default))


def revoke(store: IdentityStore, agent: str) -> None:
    """End ``agent``'s inference key, leaving its other installs alone."""
    for install in store.list_installs(agent):
        if install.label.startswith(INSTALL_LABEL) and install.revoked_at is None:
            store.revoke_install(install.id)


def secure_config(path: Path) -> bool:
    """Make a config file holding a key mode 0600, owned by its directory's owner.

    Opened ``O_NOFOLLOW`` and changed through the descriptor, so a link planted
    at ``path`` is refused, never followed. ``True`` when the file is in the
    wanted state; ``False`` (and a log line without the path's content) when it is
    not a plain file or the change failed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        log.warning("hermes.profile_key_config_unsecured", error=type(exc).__name__)
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        if os.geteuid() == 0:
            uid, gid = nofollow.dir_owner(path.parent)
            if (st.st_uid, st.st_gid) != (uid, gid):
                os.fchown(fd, uid, gid)
        return True
    except OSError as exc:
        log.warning("hermes.profile_key_config_unsecured", error=type(exc).__name__)
        return False
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
