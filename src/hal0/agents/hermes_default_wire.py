"""Wire the default Hermes profile the way a new profile is wired (#4597).

A profile made by :func:`hal0.agents.hermes_profile_create.create_profile` reaches hal0
through the ``hal0`` plugin bundle with its own agent key. The default profile used to
reach it through two older MCP servers (``hal0-admin``, ``hal0-memory``) and the
``hal0-memory`` memory provider, which send their calls without a key once sign-in is on.
This module gives the default profile the new wiring and retires the old one.

Where each thing lives, for the default profile (``home`` is ``$HERMES_HOME``):

* ``home/plugins/hal0/*``      the bundle (copied, 0644, never linked)
* ``home/hal0-agent.key``      the agent's key, 0600, owned like ``home``
* ``home/.env``                ``HAL0_AGENT_KEY_FILE``, ``HAL0_API_BASE``, ``HAL0_AGENT_NAME``
* ``home/config.yaml``         ``plugins.enabled`` gains ``hal0``; ``tools.tool_search.enabled``
                               is ``off`` unless the operator set it; REMOVED: the
                               ``mcp_servers`` entries ``hal0-admin`` and ``hal0-memory``
                               (their ``X-hal0-Agent-Key`` headers go with them),
                               ``memory.provider: hal0-memory`` and ``hal0.agent_key``.

A key never goes into a log line or a returned report.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import structlog

from hal0.agents import agent_files, hermes_api
from hal0.agents.hermes.bundle import _http
from hal0.security import nofollow

log = structlog.get_logger(__name__)

PLUGIN_NAME = "hal0"
KEY_FILE = "hal0-agent.key"
#: The MCP servers the default profile no longer carries.
OLD_MCP_SERVERS: tuple[str, ...] = ("hal0-admin", "hal0-memory")
#: The older memory provider (``plugins/hal0-memory``), replaced by the bundle.
OLD_MEMORY_PROVIDER = "hal0-memory"
#: ``hal0.agent_key``: the record the older memory provider read its key from.
OLD_KEY_RECORD = "agent_key"
_BUNDLE_DIR = Path(__file__).parent / "hermes" / "bundle"


def retired_keys(base: dict[str, Any]) -> list[str]:
    """The raw keys the older wiring holds in ``base``: server key headers and ``hal0.agent_key``.

    Read before :func:`retire_old_wiring` removes them. Never logged or returned to a caller
    outside this module.
    """
    keys: list[str] = []
    servers = base.get("mcp_servers")
    for name in OLD_MCP_SERVERS:
        entry = servers.get(name) if isinstance(servers, dict) else None
        headers = entry.get("headers") if isinstance(entry, dict) else None
        value = headers.get("X-hal0-Agent-Key") if isinstance(headers, dict) else None
        if isinstance(value, str) and value:
            keys.append(value)
    block = base.get("hal0")
    record = block.get(OLD_KEY_RECORD) if isinstance(block, dict) else None
    value = record.get("key") if isinstance(record, dict) else None
    if isinstance(value, str) and value:
        keys.append(value)
    return keys


def revoke_retired_keys(store: Any, agent: str, keys: list[str], keep_raw: str | None) -> int:
    """Revoke the live installs of ``agent`` behind ``keys``, except the one ``keep_raw`` is.

    A plaintext copy of a key stays usable until its install is revoked, and the config file
    may have been backed up. A key that is not ``agent``'s, is unknown or is already revoked
    is left as it is. Returns how many were revoked.
    """
    keep = store.find_install_by_key(keep_raw) if keep_raw else None
    revoked = 0
    for raw in dict.fromkeys(keys):
        install = store.find_install_by_key(raw)
        if install is None or install.agent != agent or install.revoked_at is not None:
            continue
        if keep is not None and install.id == keep.id:
            continue
        store.revoke_install(install.id)
        revoked += 1
    return revoked


def retire_old_wiring(base: dict[str, Any]) -> bool:
    """Remove the older MCP servers, memory provider and key record from ``base`` in place.

    ``True`` when anything was removed. The ``X-hal0-Agent-Key`` header lives inside the
    server entries, so it goes with them.
    """
    changed = False
    servers = base.get("mcp_servers")
    if isinstance(servers, dict):
        for name in OLD_MCP_SERVERS:
            if name in servers:
                del servers[name]
                changed = True
        if not servers:
            del base["mcp_servers"]
    memory = base.get("memory")
    if isinstance(memory, dict) and memory.get("provider") == OLD_MEMORY_PROVIDER:
        del memory["provider"]
        changed = True
    block = base.get("hal0")
    if isinstance(block, dict) and OLD_KEY_RECORD in block:
        del block[OLD_KEY_RECORD]
        if not block:
            del base["hal0"]
        changed = True
    return changed


def config_layer(base: dict[str, Any]) -> dict[str, Any]:
    """The keys the default profile's ``config.yaml`` needs, as a layer to deep-merge.

    ``plugins.enabled`` is the operator's list plus ``hal0`` (never replaced). A value
    that is not a list is left alone. ``tools.tool_search.enabled`` is written only when
    the operator has not set it.
    """
    layer: dict[str, Any] = {}
    plugins = base.get("plugins")
    enabled = plugins.get("enabled") if isinstance(plugins, dict) else None
    if enabled is None:
        layer["plugins"] = {"enabled": [PLUGIN_NAME]}
    elif isinstance(enabled, list) and PLUGIN_NAME not in enabled:
        layer["plugins"] = {"enabled": [*enabled, PLUGIN_NAME]}
    tools = base.get("tools")
    search = tools.get("tool_search") if isinstance(tools, dict) else None
    if not (isinstance(search, dict) and "enabled" in search):
        layer["tools"] = {"tool_search": {"enabled": "off"}}
    return layer


def _owner(home: Path) -> tuple[int, int] | None:
    return nofollow.dir_owner(home) if os.geteuid() == 0 else None


def _same(path: Path, content: bytes) -> bool:
    try:
        return nofollow.read_bytes(path, max_bytes=len(content) + 1) == content
    except OSError:
        return False


def _install_bundle(home: Path) -> bool:
    """Copy the bundle to ``home/plugins/hal0`` when it differs. ``True`` when it wrote."""
    owner = _owner(home)
    wrote = False
    for src in [*sorted(_BUNDLE_DIR.glob("*.py")), _BUNDLE_DIR / "plugin.yaml"]:
        data = src.read_bytes()
        dst = home / "plugins" / PLUGIN_NAME / src.name
        if _same(dst, data):
            continue
        nofollow.write_file(dst, data, mode=0o644, owner=owner, mkdir_mode=0o755)
        wrote = True
    return wrote


def _key_is_live(store: Any, agent: str, raw: str) -> bool:
    install = store.find_install_by_key(raw)
    return install is not None and install.revoked_at is None and install.agent == agent


def read_key_file(home: Path) -> str | None:
    """The key in ``home``'s key file, or ``None``. Read without following links."""
    try:
        raw = nofollow.read_bytes(home / KEY_FILE, max_bytes=4096)
    except OSError:
        return None
    return raw.decode("utf-8", "ignore").strip() or None if raw is not None else None


def _ensure_key_file(store: Any, agent: str, home: Path) -> Path | None:
    """Keep the key file's key while it is still ``agent``'s live key, else mint a new one.

    Returns the key file's path, or ``None`` when it was kept as it is.
    """
    path = home / KEY_FILE
    try:
        current = nofollow.read_bytes(path, max_bytes=4096)
    except OSError:
        current = None
    if current is not None and _key_is_live(
        store, agent, current.decode("utf-8", "ignore").strip()
    ):
        return None
    _install, raw = store.add_install(agent, _free_label(store, agent))
    nofollow.write_file(path, raw + "\n", mode=0o600, owner=_owner(home), create_dirs=False)
    return path


def _free_label(store: Any, agent: str) -> str:
    taken = {i.label for i in store.list_installs(agent)}
    label, n = "hermes", 1
    while label in taken:
        n += 1
        label = f"hermes-{n}"
    return label


def _ensure_env(home: Path, agent: str, key_path: Path) -> bool:
    """Add the three ``.env`` lines the bundle reads, each only when its name is absent."""
    try:
        existing = (
            nofollow.read_bytes(home / ".env", max_bytes=agent_files.ENV_CAP) or b""
        ).decode("utf-8", "ignore")
    except OSError:
        return False
    have = {ln.split("=", 1)[0].strip() for ln in existing.splitlines() if "=" in ln}
    wrote = False
    for var, value in (
        ("HAL0_AGENT_KEY_FILE", str(key_path)),
        ("HAL0_API_BASE", os.environ.get("HAL0_API_BASE") or _http.DEFAULT_BASE),
        ("HAL0_AGENT_NAME", agent),
    ):
        if var in have:
            continue
        if not hermes_api.append_profile_env(hermes_api.DEFAULT_PROFILE, home, var, value):
            raise OSError(f"{var} was not written")
        wrote = True
    return wrote


def provision_files(store: Any, agent: str, home: Path) -> dict[str, Any]:
    """Install the bundle, the key file and the ``.env`` lines. Never raises, never names a key.

    ``{"changed": bool, "error": str | None}``; ``error`` is an exception class name.
    """
    changed = False
    try:
        changed = _install_bundle(home) or changed
        minted = _ensure_key_file(store, agent, home)
        changed = minted is not None or changed
        changed = _ensure_env(home, agent, home / KEY_FILE) or changed
    except Exception as exc:
        log.warning("hermes.default_wire_failed", error=type(exc).__name__)
        return {"changed": changed, "error": type(exc).__name__}
    return {"changed": changed, "error": None}


def converge_config(
    config_path: Path, store: Any = None, agent: str = "", keep_raw: str | None = None
) -> bool:
    """Retire the older wiring and add the plugin block in ``config_path``. ``True`` when it wrote.

    A second pass finds nothing to do and writes nothing. The file is replaced without
    following links and keeps its mode (``write_file`` defaults to the replaced file's) and,
    for a root caller, its owner. Operator keys outside the ones named in the module
    docstring are untouched, the keys the removed wiring held are revoked when ``store`` is given
    (:func:`revoke_retired_keys`, after the write), and a profile that opted out with ``hal0: {wire_mcp: false}`` is
    left entirely alone; ``plugins.enabled`` keeps what the operator listed.
    """
    from hal0.agents.hermes_provision import _deep_merge, _wire_mcp_opted_out

    text = agent_files.read_untrusted_text(config_path) if agent_files.lexists(config_path) else ""
    base = agent_files.load_yaml_mapping(text) if text else {}
    if _wire_mcp_opted_out(base):
        return False  # ``hal0: {wire_mcp: false}``: the operator wires this profile
    old = retired_keys(base)
    retired = retire_old_wiring(base)
    layer = config_layer(base)
    if not retired and not layer:
        return False
    out = agent_files.dump_yaml(_deep_merge(base, layer), path=config_path)
    nofollow.write_file(config_path, out, create_dirs=False)
    if store is not None and old:
        revoke_retired_keys(store, agent, old, keep_raw)  # only after the copy is gone
    return True


def process_start_time(pid: int, proc: str = "/proc") -> float | None:
    """Unix start time of ``pid`` from ``/proc/<pid>/stat`` field 22 and ``btime``; ``None`` if unreadable.

    Not the mtime of ``/proc/<pid>``: procfs stamps that when the inode is first looked up,
    not when the process started. ``comm`` (field 2) may hold spaces and ``)``, so the
    fields are counted from the last ``)``.
    """
    try:
        fields = agent_files.read_untrusted_text(f"{proc}/{int(pid)}/stat", limit=4096)
        fields = fields.rsplit(")", 1)[1].split()
        ticks = int(fields[19])  # field 22; fields[0] is field 3
        lines = agent_files.read_untrusted_text(f"{proc}/stat", limit=1 << 20).splitlines()
        btime = next(int(ln.split()[1]) for ln in lines if ln.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def stale_gateway_message(home: Path) -> str | None:
    """A message when the running gateway for ``home`` loaded its plugins before the wiring landed.

    The gateway builds the toolset list from the plugins it loaded at start, and a plugin
    enabled afterwards is not offered to a model until it restarts. ``hermes chat`` runs on
    that gateway's session, so a default profile wired under a running gateway sends the
    model only the built-in tools, with ``hal0_*`` missing and nothing logged (#4632).
    ``None`` when no gateway serves ``home``, or it started after the bundle was written.
    """
    import json

    try:
        record = json.loads(agent_files.read_untrusted_text(home / "gateway.pid", limit=4096))
        pid = int(record["pid"])
        if Path(str(record.get("hermes_home") or "")) != home:
            return None
    except (OSError, ValueError, KeyError, TypeError, agent_files.RefusedFile):
        return None
    started = process_start_time(pid)
    # Only the bundle's own files: config.yaml is rewritten by every reprovision, and the
    # plugin directory's mtime moves when the gateway writes __pycache__ into it. A wiring
    # that changed config.yaml alone restarts through ``default_wire_changed`` instead.
    bundle = home / "plugins" / PLUGIN_NAME
    try:
        names = [n for n in agent_files.list_dir(bundle) if agent_files.is_regular(bundle / n)]
    except OSError:
        return None
    marks = [agent_files.mtime(bundle / n) for n in names]
    wired = max((m for m in marks if m is not None), default=None)
    if started is None or wired is None or started >= wired:
        return None
    return (
        f"the hal0 plugin is enabled in {home}/config.yaml but the running gateway (pid {pid}) "
        "started before it was wired, so the model is not offered the hal0 tools; "
        "restart it: systemctl restart hermes-gateway"
    )
