"""Declarative catalog of hal0 companion services.

One ``ServiceDef`` per service, consumed by the ``/api/services`` routes.
Everything the API needs to reason about a service lives here: the owning
systemd unit, how to probe it, which lifecycle verbs are permitted, and how
to derive a browser-facing URL.

Design constraints baked into the entries (see the unit map in
ARCHITECTURE.md and packaging/ + installer/systemd/):

* ComfyUI's lifecycle is owned by the seeded img slot unit
  (``hal0-slot@img.service``); a raw ``systemctl stop`` would bypass the
  GpuArbiter switchover logic in ``hal0.api.routes.comfyui``, so only
  ``restart`` is exposed — the same verb the FirstRun repair button uses.
* Hermes (``hal0-agent@hermes.service``, :9119) and Hindsight
  (``hindsight-api.service``, :9177) bind loopback-only: no host:port URL
  fallback exists, so a link is advertised only via their
  ``HAL0_*_PUBLIC_URL`` env override.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Every lifecycle verb any service may carry. ``systemd.unit_action``
#: enforces this set again at the execution boundary.
LIFECYCLE_ACTIONS = ("start", "stop", "restart", "enable", "disable")

#: Full verb set for services whose unit hal0 owns outright.
_FULL = LIFECYCLE_ACTIONS


@dataclass(frozen=True)
class ServiceDef:
    """One companion service as the management layer sees it.

    #2028: this table is the ONE place a service is declared — both
    ``GET /api/services`` (services.py) and ``GET /api/services/health``
    (services_health.py, the Overview card's stable feed) iterate it, so a
    service added here (hindsight included) appears on both without either
    route hand-listing ids. ``category``/``source``/``modalities`` are
    additive fields with no builtin consumer yet: they exist so a future
    extension-manifest-driven row (w2b's extension loader) can describe
    itself the same way a builtin does, without a second, parallel shape.
    """

    id: str
    name: str
    description: str
    #: Owning systemd unit; None = unmanaged/external (no lifecycle actions).
    unit: str | None = None
    #: Port for the ``http://<request-host>:<port>`` link fallback and, with
    #: ``mdns``, the mDNS announcement. A LAN-published service answers there
    #: from other machines. ComfyUI's ``port=8188`` answers on the LAN by
    #: default and on the box's loopback only under
    #: ``[network].comfyui_listen = "loopback"`` (see :func:`is_mdns_capable`).
    #: None when hal0 has no port to link (hermes, hindsight).

    port: int | None = None
    #: ``[network]`` key (hal0.toml) holding the address the operator declared
    #: for this service behind a reverse proxy. None = no such setting (the
    #: service has no browser page of its own). Read through
    #: :func:`hal0.services.public_url.declared_public_url`, never directly.
    public_url_key: str | None = None
    #: Variable in ``api.env`` that held the same address before the setting
    #: existed (#4185). ``declared_public_url`` reads it only while the setting
    #: is empty, so a box that declared it there keeps its links.
    public_url_env: str | None = None
    #: Probe strategy: "http" | "systemd" | "comfyui" | "tcp" | "none".
    #: "none" is honest-by-construction: services_health/_probe never
    #: fabricates an "up" for it — it reports up=False, detail="unmonitored".
    probe: str = "none"
    #: Default URL for http probes (loopback), overridable via probe_url_env.
    probe_url: str | None = None
    probe_url_env: str | None = None
    #: "tcp" probe target when probe="tcp"; ("host", port). Unused by any
    #: builtin today (all four have an http/systemd/comfyui probe already) —
    #: present for a future extension whose only signal is "port open".
    probe_tcp: tuple[str, int] | None = None
    #: Lifecycle verbs the API may run for this service (subset of
    #: LIFECYCLE_ACTIONS). Empty = read-only.
    actions: tuple[str, ...] = ()
    #: Advertise via avahi/mDNS when the operator enables addon
    #: advertisement. Only meaningful for LAN-published ports; routes ask
    #: :func:`is_mdns_capable`, which also knows the one service whose LAN
    #: publication is a config knob (ComfyUI).
    mdns: bool = False

    #: Loopback bind port, informational only (shown in the UI so operators
    #: know where a loopback-only service lives).
    loopback_port: int | None = None
    #: Extra UI hints (e.g. where deeper controls live).
    hints: tuple[str, ...] = field(default=())
    #: Grouping for a future Services page section header / filter chip.
    category: str = "companion"
    #: Where this row came from — a hand-declared builtin (below) or a
    #: parsed extension manifest (w2b). Every builtin is "builtin"; nothing
    #: in this repo produces "extension" rows yet.
    source: str = "builtin"
    #: Modality facts this service serves (closed taxonomy in
    #: :mod:`hal0.model_meta.modality` — "image"/"tts"/"transcription"/
    #: "embeddings"/"reranking"/"vision"), for a future surface that groups
    #: services by what they can do rather than by identity. Empty for a
    #: service with no single modality (hermes/hindsight are general-purpose).
    modalities: tuple[str, ...] = field(default=())


SERVICES: tuple[ServiceDef, ...] = (
    ServiceDef(
        id="openwebui",
        name="OpenWebUI",
        description="Chat UI companion (podman container, LAN :3001).",
        unit="hal0-openwebui.service",
        port=3001,
        public_url_key="openwebui_public_url",
        public_url_env="HAL0_OPENWEBUI_PUBLIC_URL",
        probe="http",
        probe_url="http://127.0.0.1:3001/health",
        probe_url_env="HAL0_OPENWEBUI_PROBE_URL",
        actions=_FULL,
        mdns=True,
        category="chat",
    ),
    ServiceDef(
        id="comfyui",
        name="ComfyUI",
        description="Image generation engine (img slot container, LAN :8188 by default).",
        unit="hal0-slot@img.service",
        port=8188,
        public_url_key="comfyui_public_url",
        public_url_env="HAL0_COMFYUI_PUBLIC_URL",
        probe="comfyui",
        # "start" here does NOT run `systemctl start` — the route special-cases
        # it into the GPU-arbiter switchover (drain LLM slots, hand the iGPU
        # over), the only honest way to bring ComfyUI up (#1590). "restart"
        # stays the raw unit bounce the FirstRun repair button uses.
        actions=("start", "restart"),
        # mDNS-capable while the editor binds the LAN ([network].comfyui_listen = "lan", the
        # default, ADR-0041). With "loopback" the host-net fence in providers/container.py keeps
        # :8188 on 127.0.0.1 and :func:`is_mdns_capable` says no, so Announce writes no file
        # that would send other machines to a refused connection; the browser link then opens
        # on the box itself or through an SSH tunnel (the dashboard decides; see
        # ui/src/dash/image/editor-reach.ts).
        mdns=True,
        hints=("stop is GPU-arbiter managed — switch back to inference in the Image-Gen pane",),
        category="image",
        modalities=("image",),
    ),
    ServiceDef(
        id="hermes",
        name="Hermes",
        description="Bundled agent + dashboard (loopback :9119).",
        unit="hal0-agent@hermes.service",
        public_url_key="hermes_public_url",
        public_url_env="HAL0_HERMES_PUBLIC_URL",
        probe="systemd",
        actions=_FULL,
        loopback_port=9119,
        category="agent",
    ),
    ServiceDef(
        id="hindsight",
        name="Hindsight",
        description="Memory engine (native daemon, loopback :9177).",
        unit="hindsight-api.service",
        probe="systemd",
        actions=_FULL,
        category="memory",
        loopback_port=9177,
    ),
)


def service_by_id(service_id: str) -> ServiceDef | None:
    """Look up a service definition, or None for unknown ids."""
    for sdef in SERVICES:
        if sdef.id == service_id:
            return sdef
    return None


def is_mdns_capable(sdef: ServiceDef) -> bool:
    """Whether Announce may write an avahi file for *sdef* right now.

    ``mdns`` on the definition says the service CAN be LAN-published; this says
    it IS. The two differ for ComfyUI alone: its editor binds the LAN under
    ``[network].comfyui_listen = "lan"`` (the default) and the box's loopback
    under ``"loopback"`` (ADR-0041), and an announced port nothing answers on
    would send other machines to a refused connection.
    """
    if not sdef.mdns or sdef.port is None:
        return False
    if sdef.id == "comfyui":
        from hal0.comfyui.reach import editor_on_lan

        return editor_on_lan()
    return True


def mdns_services() -> list[ServiceDef]:
    """The services Announce advertises right now (see :func:`is_mdns_capable`)."""
    return [s for s in SERVICES if is_mdns_capable(s)]


__all__ = [
    "LIFECYCLE_ACTIONS",
    "SERVICES",
    "ServiceDef",
    "is_mdns_capable",
    "mdns_services",
    "service_by_id",
]
