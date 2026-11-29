"""The address the operator declared for a companion app behind a reverse proxy.

One reader for ``[network].<app>_public_url`` (hal0.toml), so
``GET /api/config/urls``, ``GET /api/services``, the services health route and
the Hermes agent overview cannot disagree about a link (#4185). The setting is
edited from Settings, Network (``POST /api/settings/network``) and read live:
the parsed section is cached on the file's path and
:func:`hal0.config.loader.config_file_key`, so a polled route never re-parses
an unchanged hal0.toml and a save applies on the next request.

Which services have such a setting, and under which key, is the registry's
fact (:class:`hal0.services.registry.ServiceDef`).
"""

from __future__ import annotations

import logging
import os

from hal0.services.registry import SERVICES, ServiceDef, service_by_id

log = logging.getLogger(__name__)

# (hal0.toml path, its change key, {[network] key: address}). The change key is
# None while the file is absent, so a stock box is cached too.
_cache: tuple[str, tuple[int, int, int] | None, dict[str, str]] | None = None


def _network_settings() -> dict[str, str]:
    """The declared addresses in ``[network]``, by key; ``{}`` when none or unreadable.

    Fail-soft: a hal0.toml that cannot load declares nothing here, and the
    caller still falls back to the variable. The failure is logged once per
    version of the file, not on every poll.
    """
    global _cache
    from hal0.config import loader, paths

    target = str(paths.hal0_toml())
    key = loader.config_file_key(target)
    cached = _cache
    if cached is not None and cached[0] == target and cached[1] == key:
        return cached[2]

    declared: dict[str, str] = {}
    if key is not None:
        try:
            network = loader.load_hal0_config().network
        except Exception:
            log.warning("services.public_url_config_load_failed", exc_info=True)
        else:
            for sdef in SERVICES:
                if not sdef.public_url_key:
                    continue
                value = getattr(network, sdef.public_url_key, None)
                if value:
                    declared[sdef.public_url_key] = value.rstrip("/")
    _cache = (target, key, declared)
    return declared


#: Where a declared address came from, as ``GET /api/config/urls`` reports it.
SOURCE_SETTING = "setting"
SOURCE_ENV = "env"

# Variable name -> (raw value last seen, the address it yields). A value that
# fails validation is logged once, not on every poll of a services route.
_env_cache: dict[str, tuple[str, str]] = {}


def _from_variable(sdef: ServiceDef) -> str:
    """The address in ``sdef.public_url_env``, held to the setting's own rule, or ``""``.

    The variable is validated like ``[network].<app>_public_url`` (http or
    https only, no user name, query or fragment, bounded length), so the
    fallback cannot turn into a link the setting would refuse. A value that
    fails is dropped, and one log line names the variable (never the value).
    """
    if not sdef.public_url_env or not sdef.public_url_key:
        return ""
    raw = os.environ.get(sdef.public_url_env, "").strip()
    if not raw.rstrip("/"):
        return ""
    cached = _env_cache.get(sdef.public_url_env)
    if cached is not None and cached[0] == raw:
        return cached[1]

    from pydantic import ValidationError

    from hal0.config.schema import NetworkConfig

    try:
        address = getattr(NetworkConfig(**{sdef.public_url_key: raw}), sdef.public_url_key) or ""
    except ValidationError:
        address = ""
        # The variable's name only: the validator's message quotes the value,
        # and a refused value may carry a user name and password.
        log.warning(
            "services.public_url_variable_ignored variable=%s: not an address "
            "[network].%s would accept, so it is not used as a link",
            sdef.public_url_env,
            sdef.public_url_key,
        )
    _env_cache[sdef.public_url_env] = (raw, address)
    return address


def declared_public_url_and_source(service_id: str) -> tuple[str, str]:
    """``(address, source)`` for ``service_id``; ``("", "")`` when none is declared.

    ``source`` is :data:`SOURCE_SETTING` when ``[network].<app>_public_url``
    holds the address and :data:`SOURCE_ENV` when the variable does, so a
    page can say why a link exists while its Settings field is empty.
    """
    sdef = service_by_id(service_id)
    if sdef is None or not sdef.public_url_key:
        return "", ""
    declared = _network_settings().get(sdef.public_url_key, "")
    if declared:
        return declared, SOURCE_SETTING
    # HAL0-SUNSET: v2.0.0 — HAL0_<APP>_PUBLIC_URL in api.env held this address
    # before the [network] setting existed. It is read only while the setting
    # is empty, so a box that declared it there keeps its links across the
    # update. Drop this fallback, _from_variable and ServiceDef.public_url_env
    # together (#4189).
    from_variable = _from_variable(sdef)
    if from_variable:
        return from_variable, SOURCE_ENV
    return "", ""


def declared_public_url(service_id: str) -> str:
    """The address the operator declared for ``service_id``, no trailing slash, or ``""``.

    ``[network].<app>_public_url`` when it is set. ``""`` for a service with no
    such setting and for an unknown id.
    """
    return declared_public_url_and_source(service_id)[0]


def public_url_setting(env_var: str) -> str | None:
    """``"network.<key>"`` for the setting that replaced ``env_var``, or None.

    Lets a surface that refuses ``HAL0_<APP>_PUBLIC_URL`` (Settings, Secrets)
    say where the value goes instead.
    """
    for sdef in SERVICES:
        if sdef.public_url_env == env_var and sdef.public_url_key:
            return f"network.{sdef.public_url_key}"
    return None
