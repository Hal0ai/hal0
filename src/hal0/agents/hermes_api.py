"""Discover the Hermes API server's profiles, endpoint and per-profile keys.

Pure read-side helpers (plus one idempotent key writer) over Hermes's own
truth: its ``/p/<profile>/health`` probes, ``config.yaml`` and ``.env`` files.
Verified against Hermes 0.23.3 (commit ``caafe538``; first written at 0.22.2,
``d923a5eb``, and every cited construct re-read at 0.23.3):

* The API server binds ``127.0.0.1:8642`` by default; host/port resolve from
  config ``gateway.platforms.api_server.{host,port}``, then env
  ``API_SERVER_HOST`` / ``API_SERVER_PORT``, then the defaults
  (``listen_address``, ``gateway/platforms/api_server.py:170-185``). "Env" is
  the gateway's, which ``hermes_cli/env_loader.py:735`` fills from
  ``$HERMES_HOME/.env`` with ``override=True``; hal0 reads that file, never
  hal0-api's own process environment.
* The gateway serves one ``/p/<profile>/`` prefix per profile returned by
  ``profiles_to_serve`` (``hermes_cli/profiles.py:1091``). Under it the
  advertised model id is the profile name; the default profile advertises
  ``hermes-agent`` (``_resolve_model_name``, ``api_server.py:1328-1338``).
* Named profiles fail closed: each needs its own ``API_SERVER_KEY`` in
  ``profiles/<p>/.env``; placeholder or <16-char keys count as unusable
  (``_expected_api_key``, ``api_server.py:1405-1414``;
  ``hermes_cli/auth.py:305-312``).
* ``_load_profile_secret_scope`` re-reads ``.env`` for every request
  (``gateway/run.py:1766-1778``), so a key written here needs no gateway
  restart.
* The default profile's key is process environment, loaded once at gateway
  start: config ``api_server.key``, else ``$HERMES_HOME/.env`` (which
  ``hermes_cli/env_loader.py:735`` loads with ``override=True``), else the
  environment the unit inherits from hal0's root-only vault.
* Dotenv semantics mirror ``agent/secret_scope.py:321-391``.

Every file read here is one the agent can write, so it is read through
:mod:`hal0.agents.agent_files` (by descriptor, one link, capped, strict
parsers), and the API server's host is used only when it is loopback.
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog

from hal0.agents import agent_files
from hal0.agents import hermes_provision as hp
from hal0.config.locking import file_lock
from hal0.security import nofollow

log = structlog.get_logger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8642
DEFAULT_PROFILE = "default"
DEFAULT_MODEL_ID = "hermes-agent"
UPSTREAM_PREFIX = "hermes"

_KEY_NAME = "API_SERVER_KEY"
_MIN_KEY_LENGTH = 16
_UNUSABLE_KEYS = frozenset({"", "changeme", "placeholder", "your-api-key", "your_api_key", "xxx"})


def hermes_home() -> Path:
    """``$HERMES_HOME`` when set and non-empty, else the provisioner default."""
    raw = os.environ.get("HERMES_HOME", "").strip()
    return Path(raw) if raw else Path(hp.HERMES_HOME_DEFAULT)


def _config(home: Path) -> dict[str, Any]:
    try:
        text = agent_files.read_untrusted_text(home / "config.yaml")
    except OSError:
        return {}
    return hp._parse_yaml_config(text) or {}


def read_config(home: Path) -> dict[str, Any]:
    """``home/config.yaml`` parsed, or ``{}`` when it is absent or unreadable."""
    return _config(home)


def _api_server_block(home: Path) -> dict[str, Any]:
    node: Any = _config(home)
    for part in ("gateway", "platforms", "api_server"):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _as_port(value: Any) -> int | None:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def gateway_env(home: Path, name: str) -> str | None:
    """``name`` as the gateway sees it: from ``home/.env`` (Hermes's own env file)."""
    return _dotenv_get(home / ".env", name)


_logged_hosts: set[str] = set()
_logged_hosts_lock = threading.Lock()


def is_loopback_host(host: str) -> bool:
    """Whether ``host`` is ``localhost``, an IPv4 address in ``127.0.0.0/8`` or
    ``::1`` (bracketed or not). Nothing is resolved."""
    if host == "localhost":
        return True
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        addr = ipaddress.ip_address(bare)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        return addr == ipaddress.IPv6Address("::1")
    return addr in ipaddress.IPv4Network("127.0.0.0/8")


def _loopback_or_default(host: str) -> str:
    if is_loopback_host(host):
        return host
    with _logged_hosts_lock:
        first = host not in _logged_hosts
        if first and len(_logged_hosts) < 64:
            _logged_hosts.add(host)
    if first:
        log.warning("hermes_api.host_not_loopback", host=host, used=DEFAULT_HOST)
    return DEFAULT_HOST


def api_server_endpoint(home: Path | None = None) -> tuple[str, int]:
    """``(host, port)``: config, then ``API_SERVER_HOST/PORT`` in ``.env``, then defaults.

    The host is used only when it is loopback (:func:`is_loopback_host`); any
    other host gives :data:`DEFAULT_HOST`. A port outside 1-65535 gives
    :data:`DEFAULT_PORT`."""
    root = home if home is not None else hermes_home()
    block = _api_server_block(root)
    raw = block.get("host")
    host = raw.strip() if isinstance(raw, str) else ""
    host = host or (gateway_env(root, "API_SERVER_HOST") or "").strip()
    host = _loopback_or_default(host) if host else DEFAULT_HOST
    port = _as_port(block.get("port")) or _as_port(gateway_env(root, "API_SERVER_PORT"))
    return host, port or DEFAULT_PORT


def authority(host: str, port: int) -> str:
    """``host:port`` for a URL; an IPv6 literal (``::1``) is bracketed."""
    return f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"


def api_server_base(home: Path) -> str:
    """``http://<authority>`` of the API server, IPv6-safe."""
    return "http://" + authority(*api_server_endpoint(home))


def is_profile_id(name: str) -> bool:
    """Whether ``name`` is a profile id Hermes would serve
    (:data:`hal0.agents.hermes_provision.HERMES_PROFILE_ID_RE`, matched whole)."""
    return hp.HERMES_PROFILE_ID_RE.fullmatch(name) is not None


def profile_dirs(home: Path) -> list[str]:
    """Sorted names of the profile entries under ``home/profiles``: real
    directories and symlinks whose name is a profile id; ``[]`` when absent.

    An entry whose name breaks Hermes's profile id rule (:func:`is_profile_id`,
    e.g. one starting with a dot) is not a profile Hermes serves, so it is not
    listed: no caller probes it, reports it, or writes a key into it (#4141).

    Listed by descriptor. A symlinked profile is listed so its callers refuse
    it by name (the profile merge opens it ``O_NOFOLLOW`` and reports it), and
    the terminal gate on a terminal-off box fails for it like any other refused
    profile; it is never followed."""
    profiles = home / "profiles"
    try:
        names = agent_files.list_dir(profiles)
    except OSError:
        return []
    real = set(agent_files.subdirs(profiles))
    return [
        n for n in names if is_profile_id(n) and (n in real or agent_files.is_link(profiles / n))
    ]


def probe_status(url: str, *, timeout: float = 3.0) -> int:
    """HTTP status of ``GET url``, including 4xx/5xx; ``0`` only on a transport error.

    Unlike ``hermes_provision._http_get`` (0 for any failure, 404 included),
    this lets callers tell "the gateway is down" from "this profile is not
    served". A loopback target ignores the proxy environment.
    """
    import httpx

    from hal0.service_identity import is_loopback_url

    try:
        resp = httpx.get(url, timeout=timeout, trust_env=not is_loopback_url(url))
    except (httpx.HTTPError, OSError):
        return 0
    return int(resp.status_code)


def gateway_alive(home: Path, *, probe: Callable[[str], int] | None = None) -> bool:
    """Whether the API server's default ``/health`` answers exactly 200."""
    check = probe if probe is not None else probe_status
    return check(f"{api_server_base(home)}/health") == 200


def profile_health(home: Path, profile: str, *, probe: Callable[[str], int] | None = None) -> int:
    """Status of ``/p/<profile>/health`` (``0`` on a transport error)."""
    check = probe if probe is not None else probe_status
    return check(f"{api_server_base(home)}/p/{profile}/health")


def served_profiles(home: Path, *, probe: Callable[[str], int] | None = None) -> list[str]:
    """``["default"]`` plus each profile dir whose ``/p/<name>/health`` answers 200."""
    served = [DEFAULT_PROFILE]
    for name in profile_dirs(home):
        if profile_health(home, name, probe=probe) == 200:
            served.append(name)
    return served


def env_key_name(profile: str) -> str:
    """Env var carrying ``profile``'s key: ``HAL0_HERMES_API_KEY__<PROFILE>``."""
    return "HAL0_HERMES_API_KEY__" + re.sub(r"[^A-Za-z0-9]", "_", profile).upper()


def _usable(value: str | None) -> bool:
    if value is None or agent_files.has_control_char(value.strip()):
        # A control character can never go into the process environment.
        return False
    v = value.strip()
    return len(v) >= _MIN_KEY_LENGTH and v.lower() not in _UNUSABLE_KEYS


def _dotenv_get(path: Path, name: str) -> str | None:
    """``name`` from the ``.env`` at ``path`` (:func:`agent_files.dotenv_get`):
    no expansion, no command substitution; ``None`` when absent or refused.
    :func:`env_refusal` tells the two apart."""
    try:
        return agent_files.dotenv_get(path, name)
    except agent_files.RefusedFile:
        return None


def profile_env_path(profile: str, home: Path) -> Path:
    """The ``.env`` file hal0 reads ``profile``'s API server key from."""
    return home / ".env" if profile == DEFAULT_PROFILE else home / "profiles" / profile / ".env"


def env_refusal(profile: str, home: Path) -> str | None:
    """Why ``profile``'s ``.env`` is refused, or ``None`` when it is not."""
    return agent_files.dotenv_refusal(profile_env_path(profile, home))


def api_key_for(profile: str, home: Path) -> str | None:
    """The usable ``API_SERVER_KEY`` for ``profile``, or ``None``.

    ``default``: config ``gateway.platforms.api_server.key`` when usable, else
    ``home/.env``. Named profiles: ``home/profiles/<p>/.env`` only.
    """
    if profile == DEFAULT_PROFILE:
        cfg = _api_server_block(home).get("key")
        if isinstance(cfg, str) and _usable(cfg):
            return cfg.strip()
        value = _dotenv_get(home / ".env", _KEY_NAME)
    else:
        value = _dotenv_get(home / "profiles" / profile / ".env", _KEY_NAME)
    return value.strip() if _usable(value) and value is not None else None


def _append_env_key(target: Path, value: str, *, name: str = _KEY_NAME) -> bool:
    """Append ``NAME=value`` (default ``API_SERVER_KEY``) to ``target`` atomically.

    Other lines stay byte-identical; the file keeps its mode and, as root, its
    owner. A new file is created ``0600`` and, as root, owned like its
    directory, so the gateway (which runs as that owner) can read it. An
    unreadable or unwritable target is skipped with ``hermes_api.key_skipped``
    rather than raised: one bad profile must never abort the sweep.
    """
    # Through hal0.security.nofollow (#2975): this runs as root from the
    # provisioning prelude (agent_commands._mirror_default_key_as_root), and
    # the hal0 account can swap .hermes for a link. Every step goes by
    # descriptor and refuses a link, so the vault's key never lands elsewhere.
    # The read is agent_files': one link, capped, by descriptor.
    existing: bytes | None
    try:
        existing = agent_files.read_untrusted(target)
    except FileNotFoundError:
        existing = None
    except agent_files.RefusedFile as exc:  # refused: skipped, never written through
        log.warning(
            "hermes_api.key_skipped",
            path=str(target),
            refused=agent_files.refusal_reason(exc),
        )
        return False
    except OSError as exc:  # unreadable: skip, never abort the sweep
        log.warning("hermes_api.key_skipped", path=str(target), error=str(exc))
        return False
    prefix = existing if not existing or existing.endswith(b"\n") else existing + b"\n"
    line = f"{name}={value}\n".encode()
    if len((prefix or b"") + line) > agent_files.ENV_CAP:
        # The reader refuses a .env over its cap, so the key would never be read.
        log.warning(
            "hermes_api.key_skipped",
            path=str(target),
            refused=f"the file would be larger than {agent_files.ENV_CAP} bytes",
        )
        return False
    try:
        if existing is None:
            # New file: 0600, owned like its directory (as root), so the gateway
            # running as that owner can read it.
            owner = nofollow.dir_owner(target.parent) if os.geteuid() == 0 else None
            nofollow.write_file(target, line, mode=0o600, owner=owner, create_dirs=False)
        else:
            # Keeps the replaced file's mode and, as root, its owner.
            nofollow.write_file(target, prefix + line, create_dirs=False)
    except OSError as exc:  # dir not writable by this user, or unsafe: skip
        log.warning("hermes_api.key_skipped", path=str(target), error=str(exc))
        return False
    return True


def append_profile_env(profile: str, home: Path, name: str, value: str) -> bool:
    """Append ``name=value`` to a named profile's ``.env`` (same checks as the API key).

    ``value`` must be one line of printable ASCII, so nothing can start a second entry.
    """
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) or not re.fullmatch(
        r"[\x21-\x7e]{1,512}", value
    ):
        return False
    return _append_env_key(profile_env_path(profile, home), value, name=name)


def ensure_profile_key(profile: str, home: Path) -> bool:
    """Append a fresh ``API_SERVER_KEY`` to a named profile lacking a usable one.

    Returns ``True`` when it wrote. Never touches ``default`` (see
    :func:`ensure_default_key`) or an existing usable key.
    """
    if profile == DEFAULT_PROFILE:
        return False
    if not is_profile_id(profile):
        return False  # not a profile Hermes serves: never key it (#4141)
    if not _real_profile_dir(home, profile):
        return False  # a link or not a directory: no lock file, no .env there
    if api_key_for(profile, home) is not None:
        return False
    target = home / "profiles" / profile / ".env"
    try:
        # Re-check under the cross-process lock: hal0-api's periodic sweep and
        # a CLI provision may run at once, and both must not mint a key.
        with file_lock(target):
            if api_key_for(profile, home) is not None:
                return False
            return _append_env_key(target, hp._generate_api_server_key())
    except OSError as exc:  # lock file not creatable (dir not writable): skip
        log.warning("hermes_api.key_skipped", path=str(target), error=str(exc))
        return False


def ensure_default_key(home: Path, *, value: str | None = None) -> bool:
    """Mirror the gateway's default ``API_SERVER_KEY`` into ``home/.env``.

    Provisioning keeps the default key in hal0's root-only vault
    (``hermes_provision.HERMES_SECRETS_ENV``); the gateway gets it as process
    environment, and hal0-api cannot read it there. Hermes loads ``home/.env``
    over the process environment at gateway start
    (``hermes_cli/env_loader.py:516``, ``override=True``), so the same value in
    that file changes nothing for the gateway and makes the key readable to
    hal0-api. Writes only when neither config ``api_server.key`` nor
    ``home/.env`` holds a usable key. ``value`` is the key the caller just
    minted; otherwise the vault's, which only root can read. Never mints a key
    of its own: a fresh value would desynchronise hal0 from the running
    gateway until its next restart. Returns ``True`` when it wrote.
    """
    if api_key_for(DEFAULT_PROFILE, home) is not None:
        return False
    key = value if value is not None else hp._read_secrets_env().get(_KEY_NAME)
    if not key or not hp._is_strong_api_server_key(key):
        return False
    target = home / ".env"
    try:
        with file_lock(target):
            if api_key_for(DEFAULT_PROFILE, home) is not None:
                return False
            return _append_env_key(target, key.strip())
    except OSError as exc:
        log.warning("hermes_api.key_skipped", path=str(target), error=str(exc))
        return False


def ensure_profile_mcp(home: Path) -> dict[str, Any]:
    """Wire hal0's MCP servers into every named profile (``hermes_provision``)."""
    return hp.wire_named_profiles(home)


def ensure_profile_keys(home: Path) -> list[str]:
    """Give every profile a key hal0-api can read; returns the profiles written.

    ``default`` (mirrored, see :func:`ensure_default_key`) comes first, then
    each named profile dir that got a fresh key. Idempotent: a profile with a
    usable key is left alone, and a profile whose ``.env`` cannot be read or
    written is skipped (``hermes_api.key_skipped``) rather than aborting the
    sweep.
    """
    written = [DEFAULT_PROFILE] if ensure_default_key(home) else []
    for name in profile_dirs(home):
        if not _real_profile_dir(home, name):
            continue
        if ensure_profile_key(name, home):
            written.append(name)
    return written


_SKIPPED_PROFILES: set[str] = set()


def _real_profile_dir(home: Path, profile: str) -> bool:
    """Whether ``home/profiles/<profile>`` is a real directory, checked by
    descriptor without following it, before any lock or write there. A link
    or a non-directory is skipped and logged once per path."""
    path = home / "profiles" / profile
    if agent_files.is_real_dir(path):
        return True
    key = str(path)
    if key not in _SKIPPED_PROFILES and len(_SKIPPED_PROFILES) < 512:
        _SKIPPED_PROFILES.add(key)
        log.warning(
            "hermes_api.key_skipped",
            path=key,
            refused="the profile is a link or not a directory",
        )
    return False


def default_model_id(home: Path | None = None) -> str:
    """Model id the default profile advertises at ``/v1/models``.

    Hermes feeds ``extra.model_name`` into ``_resolve_model_name`` as the
    explicit override, which wins over ``hermes-agent``
    (``api_server.py:1126-1128``, ``:1386-1396``; precedence in
    ``hermes_cli/model_switch.py:638-649``). Env beats config.yaml
    (``gateway/config.py:826`` "Priority: env > config.yaml"):
    ``env_extras`` overwrites ``extra["model_name"]`` whenever
    ``API_SERVER_MODEL_NAME`` is truthy (``gateway/platform_env.py:85-100``,
    called from ``gateway/config_env.py:120``), gated on a usable
    ``API_SERVER_KEY`` (``config_env.py:114-116``). So: env,
    then config ``gateway.platforms.api_server.model_name``, then
    ``hermes-agent``. "Env" is the gateway's, read here from
    ``$HERMES_HOME/.env`` (:func:`gateway_env`); hal0 renders no
    ``API_SERVER_*`` into the gateway's unit environment.
    """
    root = home if home is not None else hermes_home()
    env = (gateway_env(root, "API_SERVER_MODEL_NAME") or "").strip()
    if env:
        return env
    block = _api_server_block(root)
    configured = block.get("model_name")
    name = configured.strip() if isinstance(configured, str) else ""
    return name or DEFAULT_MODEL_ID


def model_id_for(profile: str, home: Path | None = None) -> str:
    """Model id Hermes advertises for ``profile``.

    The override applies to the default profile only: under a ``/p/<profile>/``
    prefix Hermes calls ``_resolve_model_name("")`` (``api_server.py:2422``),
    so the explicit tier is empty and the profile name wins.
    """
    return default_model_id(home) if profile == DEFAULT_PROFILE else profile


def upstream_name_for(profile: str) -> str:
    """hal0 upstream name: ``hermes`` or ``hermes.<profile>``."""
    return UPSTREAM_PREFIX if profile == DEFAULT_PROFILE else f"{UPSTREAM_PREFIX}.{profile}"


def profile_of_upstream(name: str) -> str | None:
    """Inverse of :func:`upstream_name_for`; ``None`` for non-Hermes names."""
    if name == UPSTREAM_PREFIX:
        return DEFAULT_PROFILE
    head, sep, tail = name.partition(".")
    return tail if head == UPSTREAM_PREFIX and sep and tail else None
