"""Route -> :class:`AuthClass` classification table (KB-1 / §1, seam S9).

Single source of truth for "how much auth does this endpoint need". Three
consumers bind to :func:`classify` / :data:`RULES` (hal0-rework-plan.md
§23.2 S9): the runtime enforcement middleware (:mod:`hal0.api.auth`), the
``tests/security/test_exposure.py`` exposure-CI ratchet (§21.11), and —
later — the §22 Settings Security page.

Design (full rationale: ``hal0-specs/spec-kb1-auth.md``):

- **OPEN** — no auth, ever. Kept deliberately tiny and enumerated exactly:
  the ``/v1/models`` SDK probe, the Prometheus scrape endpoint, the
  liveness checks hit by the installer/systemd watchdog before any
  credential exists, the dashboard's network-shape bootstrap endpoint,
  the login/status endpoints themselves, and the static SPA shell (which
  carries no server data — it's the same HTML/JS bundle for every
  visitor).
- **BOOTSTRAP** — open *only* until an admin key is configured (the
  installer surface). Once ``HAL0_ADMIN_KEY`` is set, the enforcement
  middleware treats BOOTSTRAP the same as ADMIN; while enforcement is off,
  the LAN admin gate (:func:`hal0.api.auth._lan_admin_gate`) applies the same
  rule to requests from another machine on a box bound past loopback. See ``spec-kb1-auth.md``
  risk #3 for why this three-state (unconfigured / configured / dev-open)
  design is required to avoid a first-run chicken-egg lockout.
- **CLIENT** — the inference surface (``/v1/*`` writer routes) plus a
  short, explicit list of genuinely read-only introspection ``GET``s
  (models/slots listing, stats, hardware, meta/enums, backends, npu,
  ports, profiles, hf search).
- **ADMIN** — everything else, including every mutating route and every
  route that can return secrets/config. **Unclassified paths fall back to
  ADMIN** — deny-by-default. A newly added router is locked out until a
  rule is added here (that's the whole point of the ratchet).
- **BRIDGE** — the agent bridge's own surfaces (ADR-0043): the
  ``/mcp/agents`` mount, ``GET /api/bridge/me`` and the engine-compatible
  memory endpoint under ``/api/memory/compat`` (ADR-0058 decision 4b). A
  bridge client key or the admin credential opens them; nothing else does,
  and the middleware never lets one ride the dev-open bypass. The class
  itself checks no scope, so the memory endpoint's handlers require the
  ``memory`` scope themselves. A bridge key is held to its scopes everywhere
  else (:func:`hal0.api.auth.bridge_scope_admits`).

The ``agent`` tier (ADR-0065) is not a class. The key of one of the box's own
agents opens every CLIENT route, the ``/mcp/admin`` and ``/mcp/memory`` mounts,
and the requests the bundled memory plugin makes, which are listed in
:data:`AGENT_MEMORY_ROUTES` and keep their ADMIN class for every other caller
(:func:`hal0.api.auth.agent_admits`). It opens nothing else.

Ordering matters: rules are evaluated first-match-wins, so more specific
rules (exact paths, narrow method sets) must precede the broader prefix
rules that share their namespace (e.g. the ``/api/config/urls`` OPEN
exact-match must precede the ``/api/config`` ADMIN prefix rule).

A handful of routes aren't named anywhere in the KB-1 spec's explicit
OPEN/CLIENT bucket lists (``/api/status``, JSON ``/api/metrics``,
``/api/features``, ``/api/logs``, ``/api/events``, ``/api/activity``,
``/api/journal``, the dashboard-plugin manifest). Per "when unsure, choose
the more restrictive class", those default to ADMIN except where reasoned
analogy to an explicitly-CLIENT bucket is very close (``/api/status``
mirrors the CLIENT ``slots list`` / ``hardware`` bucket; JSON
``/api/metrics`` mirrors the OPEN ``/api/metrics/prometheus`` sibling).
See the KB-1 delivery report for the full "UNSURE — please review" list.

**Reviewed for 1.0 (#2109): ADMIN confirmed for the three streaming
surfaces.** ``/api/events``, ``/api/activity`` and ``/api/journal`` each
carried a docstring asserting they were deliberately auth-free so their
dashboard panel could render during first-run — a claim this table has
always contradicted, since enforcement is central and the absence of a
route-level ``dependencies=`` decides nothing. The tier is right and the
docstrings were wrong: all three narrate box state (every slot
transition, every pull, and — for ``/api/activity`` — the before/after
of every config mutation), which is squarely the "can return
secrets/config" bucket. Nothing regresses for first-run either, because
``require_auth`` ships off (:func:`hal0.api.auth.require_auth_enabled`)
and an operator who enables it does so from a dashboard session that
already resolves to the admin tier. The three docstrings now say this.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

Matcher = Callable[[str], bool]


class AuthClass(Enum):
    """The five classes a route can resolve to. See module docstring."""

    OPEN = "open"
    CLIENT = "client"
    ADMIN = "admin"
    BOOTSTRAP = "bootstrap"
    BRIDGE = "bridge"


def _exact(path: str) -> Matcher:
    """Match ``path`` only (no trailing-slash / sub-path variants)."""

    def _match(candidate: str) -> bool:
        return candidate == path

    # Introspectable pattern metadata -- lets GET /api/auth/exposure
    # (routes/auth.py) serialize RULES without duplicating the literal
    # path strings a second time. Read-only attributes on the closure;
    # never consulted by match()/applies() itself.
    _match.pattern = path  # type: ignore[attr-defined]
    _match.kind = "exact"  # type: ignore[attr-defined]
    return _match


_TEMPLATE_PARAM_RE = re.compile(r"^\{[A-Za-z_][A-Za-z0-9_]*\}$")


def _template(template: str) -> Matcher:
    """Match a FastAPI-style path template, one segment per ``{param}``.

    ``_template("/api/oauth/{provider_id}/callback")`` matches
    ``/api/oauth/google/callback`` (and the literal template itself, which
    is how the exposure-CI ratchet enumerates routes). Deliberately narrow,
    because every rule built on it has so far been an OPEN carve-out:

    - each ``{param}`` matches exactly ONE non-empty path segment -- never a
      ``/``, never an empty segment (``/api/oauth//callback``), never a
      dot segment (``.`` / ``..``);
    - literal segments compare exactly;
    - the segment count must be identical, so there are no sub-path
      (``.../callback/extra``) or trailing-slash (``.../callback/``)
      variants. The latter only holds because :func:`match_rule` hands this
      matcher the raw, un-normalized path (``raw_path`` below) instead of
      the trailing-slash-stripped one the other matchers see.

    Only whole-segment ``{name}`` params are accepted; converter syntax
    (``{x:path}``) or a param embedded in a literal (``v{n}``) raises at
    import time instead of silently widening the match.
    """
    if not template.startswith("/"):
        raise ValueError(f"template must be absolute: {template!r}")
    parts = template.split("/")[1:]
    params: list[bool] = []
    for part in parts:
        if _TEMPLATE_PARAM_RE.match(part):
            params.append(True)
        elif "{" in part or "}" in part or part == "":
            raise ValueError(f"unsupported template segment {part!r} in {template!r}")
        else:
            params.append(False)

    def _match(candidate: str) -> bool:
        if not candidate.startswith("/"):
            return False
        segments = candidate.split("/")[1:]
        if len(segments) != len(parts):
            return False
        for segment, part, is_param in zip(segments, parts, params, strict=True):
            if is_param:
                if segment in ("", ".", ".."):
                    return False
            elif segment != part:
                return False
        return True

    _match.pattern = template  # type: ignore[attr-defined]
    _match.kind = "template"  # type: ignore[attr-defined]
    # Tells match_rule() to pass the raw request path, not the
    # trailing-slash-normalized one (see docstring).
    _match.raw_path = True  # type: ignore[attr-defined]
    return _match


def _prefix(prefix: str) -> Matcher:
    """Match ``prefix`` itself or any ``prefix/...`` sub-path.

    Boundary-safe: ``_prefix("/api/meta")`` does NOT match
    ``/api/metrics`` (a real near-miss in this codebase's route table —
    ``/api/meta/enums`` vs. ``/api/metrics``/``/api/metrics/prometheus``).
    """

    def _match(candidate: str) -> bool:
        return candidate == prefix or candidate.startswith(prefix + "/")

    _match.pattern = prefix  # type: ignore[attr-defined]
    _match.kind = "prefix"  # type: ignore[attr-defined]
    return _match


def _outside_api_v1_mcp(candidate: str) -> bool:
    """True for any path NOT under ``/api``, ``/v1``, or ``/mcp``.

    This is the static-SPA / docs-helper catch-all: it mirrors the exact
    same "not /api, not /v1" test ``_mount_dashboard``'s own SPA-fallback
    route already applies (``api/__init__.py::_spa``), so classification
    agrees with the app's existing public/private boundary instead of
    inventing a second one. Covers ``/``, ``/assets/*``, ``/brand/*``,
    ``/favicon.svg``, the Hermes dashboard-plugin static asset proxy
    (``/dashboard-plugins/...``), and any other bare SPA client-route.
    """
    return not (
        candidate.startswith("/api") or candidate.startswith("/v1") or candidate.startswith("/mcp")
    )


_outside_api_v1_mcp.pattern = None  # type: ignore[attr-defined]
_outside_api_v1_mcp.kind = "catchall"  # type: ignore[attr-defined]


@dataclass(frozen=True)
class _Rule:
    label: str
    match: Matcher
    auth_class: AuthClass
    methods: frozenset[str] | None = None  # None == any method

    def applies(self, method: str, path: str) -> bool:
        if self.methods is not None and method.upper() not in self.methods:
            return False
        return self.match(path)


#: Where the engine-compatible memory endpoint is mounted (ADR-0058 decision
#: 4b). The one spelling of that prefix: the rule below, the router mount in
#: ``hal0.api`` and the ratchet tests all read it. Every route under it is
#: BRIDGE, and none of them belongs in :data:`DESTRUCTIVE_MEMORY_ROUTES`,
#: whose rows are ADMIN: ``tests/security/test_memory_delete_auth.py`` holds
#: both halves against the live route table.
COMPAT_MEMORY_PREFIX = "/api/memory/compat"

_GET: frozenset[str] = frozenset({"GET", "HEAD"})
_POST: frozenset[str] = frozenset({"POST"})
_PUT: frozenset[str] = frozenset({"PUT"})
_DELETE: frozenset[str] = frozenset({"DELETE"})

# Ordered, first-match-wins. See the module docstring for the full design
# rationale and hal0-rework-plan.md §23.5 for the architecture this
# implements. Keep additions grouped by router/prefix with a one-line
# reason a human can audit; don't reorder rules across namespaces.
RULES: tuple[_Rule, ...] = (
    # ── OPEN: the tiny, explicit allowlist (spec-kb1-auth.md) ──────────
    _Rule("v1 models probe (list)", _exact("/v1/models"), AuthClass.OPEN, _GET),
    _Rule("v1 models probe (by id)", _prefix("/v1/models"), AuthClass.OPEN, _GET),
    _Rule("prometheus scrape", _exact("/api/metrics/prometheus"), AuthClass.OPEN, _GET),
    _Rule("liveness (shallow)", _exact("/api/health"), AuthClass.OPEN, _GET),
    _Rule("liveness (deep)", _exact("/api/health/system"), AuthClass.OPEN, _GET),
    _Rule("dashboard bootstrap urls", _exact("/api/config/urls"), AuthClass.OPEN, _GET),
    # 2.0 identity routes authenticate in their own dependencies
    # (hal0.identity.caller): an install key is not a 1.x credential, so the
    # 1.x gate cannot judge it. Each route there requires an operator or an
    # agent and answers 401/403 itself.
    _Rule("identity api", _prefix("/api/identity"), AuthClass.OPEN),
    _Rule("identity me", _exact("/api/me"), AuthClass.OPEN, _GET),
    # 2.0 projects and merge gate: every route there requires an operator or an
    # agent in its own dependency and answers 401/403 itself.
    _Rule("projects api", _prefix("/api/projects"), AuthClass.OPEN),
    # 2.0 delegated runs: each route authenticates in its own dependency.
    _Rule("runs api", _prefix("/api/runs"), AuthClass.OPEN),
    # 2.0 chat conversations: each route requires the operator in its own dependency.
    _Rule("chat sessions api", _prefix("/api/chat/sessions"), AuthClass.OPEN),
    _Rule(
        "mcp sign-in discovery",
        _prefix("/.well-known/oauth-protected-resource"),
        AuthClass.OPEN,
        _GET,
    ),
    _Rule(
        "mcp sign-in server document",
        _exact("/.well-known/oauth-authorization-server"),
        AuthClass.OPEN,
        _GET,
    ),
    _Rule("mcp sign-in authorize", _exact("/oauth/authorize"), AuthClass.OPEN, _GET),
    _Rule("mcp sign-in consent", _exact("/oauth/consent"), AuthClass.OPEN, _POST),
    _Rule("mcp sign-in token", _exact("/oauth/token"), AuthClass.OPEN, _POST),
    # 2.0 memory routes: the same reasoning, each route requires an agent.
    _Rule("memory2 api", _prefix("/api/memory2"), AuthClass.OPEN),
    # 2.0 plugin bundle reports: each route requires an agent and answers
    # 401/403 itself. Both sit ahead of the /api/agents and /api/activity
    # ADMIN prefixes, so they are exact templates, not prefixes.
    _Rule(
        "plugin health report",
        _template("/api/agents/{name}/plugin-health"),
        AuthClass.OPEN,
        _POST,
    ),
    _Rule("plugin activity events", _exact("/api/activity/events"), AuthClass.OPEN, _POST),
    _Rule("login", _exact("/api/auth/login"), AuthClass.OPEN, _POST),
    _Rule("auth status", _exact("/api/auth/status"), AuthClass.OPEN, _GET),
    # Clearing your own HttpOnly session cookie is harmless and must work at
    # any posture (the cookie is the only session end the browser has).
    _Rule("logout", _exact("/api/auth/logout"), AuthClass.OPEN, _POST),
    # Persist the enforcement toggle. ADMIN: only the operator may flip the
    # posture once auth is on (while it's off the middleware isn't enforcing,
    # so the first enable rides through — the intended "turn it on" path).
    _Rule("auth require toggle", _exact("/api/auth/require"), AuthClass.ADMIN, _PUT),
    # Rotate the admin/client box key — destructive, writes /etc/hal0/api.env.
    # ADMIN: only the operator may mint a new key. Same posture as the require
    # toggle (rides through while auth is OFF; admin-only once it's ON). Rate-
    # limited like login (routes/auth.py reuses app.state.login_limiter).
    _Rule("auth key rotate", _exact("/api/auth/rotate"), AuthClass.ADMIN, _POST),
    # Serializes RULES + OPEN_ALLOWLIST (the whole deny-by-default table) for
    # the Settings ▸ Security page's live exposure table (ExposureTable.jsx
    # stub-with-reason). ADMIN: the rule table is itself a map of the API's
    # full auth posture — same "surface map is sensitive-ish" reasoning this
    # module already applies to /api/docs and /api/openapi.json below.
    _Rule("auth exposure table (GET)", _exact("/api/auth/exposure"), AuthClass.ADMIN, _GET),
    # Which accounts on the box connect, and the keyless ADMIN requests they
    # make (ADR-0065 section 5, #4184). ADMIN: the account names are not for
    # a caller who does not already hold the admin tier.
    _Rule("auth local callers report", _exact("/api/auth/local-callers"), AuthClass.ADMIN, _GET),
    # ── BOOTSTRAP: installer, open only until an admin key exists ──────
    _Rule("installer", _prefix("/api/install"), AuthClass.BOOTSTRAP, None),
    # ── explicit ADMIN for FastAPI's own docs/meta routes ──────────────
    # (Explicit, not fallback — these must not trip the "unclassified"
    # ratchet, and the KB-1 OPEN allowlist is meant to stay exactly the
    # 8 routes above; the API surface map is itself sensitive-ish info.)
    _Rule("openapi docs ui", _exact("/api/docs"), AuthClass.ADMIN, _GET),
    _Rule("openapi redoc ui", _exact("/api/redoc"), AuthClass.ADMIN, _GET),
    _Rule("openapi schema", _exact("/api/openapi.json"), AuthClass.ADMIN, _GET),
    _Rule("swagger oauth2 redirect", _exact("/docs/oauth2-redirect"), AuthClass.ADMIN, _GET),
    # ── CLIENT: /v1 inference + writer surface (rest of /v1/*) ─────────
    # Realtime WS (HP-realtime inc-1): a spoken inference surface, CLIENT like
    # chat. Pinned by name before the generic /v1 rule so the Settings Security
    # page + exposure CI resolve it to an explicit "realtime" rule (the generic
    # /v1 prefix below would already classify it CLIENT; this documents intent).
    _Rule("realtime ws (inference)", _prefix("/v1/realtime"), AuthClass.CLIENT, None),
    _Rule("v1 inference/writer", _prefix("/v1"), AuthClass.CLIENT, None),
    # ── CLIENT: explicit read-only introspection GETs ──────────────────
    _Rule("models list/introspection (GET)", _prefix("/api/models"), AuthClass.CLIENT, _GET),
    # Hermes provider discovery probes the OpenAI-style and Ollama-style listings
    # under /api (#4598); same exposure as GET /v1/models.
    _Rule("models listing, /api/v1 alias (GET)", _prefix("/api/v1/models"), AuthClass.CLIENT, _GET),
    _Rule("models listing, ollama alias (GET)", _exact("/api/tags"), AuthClass.CLIENT, _GET),
    # Set/clear a model's per-type default marker (POST /api/models/{id}/default)
    # — a registry mutation. Explicitly ADMIN, matching every other model
    # mutation; the generic "models mutations" rule below would already catch it,
    # but pinning it by name documents the intent.
    _Rule(
        "model set-default (POST)",
        _prefix("/api/models"),
        AuthClass.ADMIN,
        _POST,
    ),
    _Rule("models mutations", _prefix("/api/models"), AuthClass.ADMIN, None),
    # ── Runner Image catalogue (feat/runner-image-catalogue) ───────────
    # Same shape as the models block above: read-only listing/detail is
    # CLIENT (dashboard needs it just to render the page); sync + every
    # pull mutation (start/cancel) is ADMIN, matching the model-pull
    # surface's mutation classification.
    _Rule("runner images list/detail (GET)", _prefix("/api/runner-images"), AuthClass.CLIENT, _GET),
    _Rule(
        "runner images sync/pull mutations", _prefix("/api/runner-images"), AuthClass.ADMIN, None
    ),
    # xdna runner knob schema (ADR-0057): a static description of the
    # GGML_XDNA_* env set, pmode values and host_xrt doc string, read off
    # hal0.runners.knobs. No box state, no mutation; the dashboard needs it
    # to render the slot drawer, same as the runner-images listing above.
    _Rule(
        "xdna runner knob schema (GET)",
        _exact("/api/runners/xdna/knobs"),
        AuthClass.CLIENT,
        _GET,
    ),
    # xdna per-model fit: read-only verdict per registry model, no mutation.
    # Same exposure as the models list GET (/api/models is CLIENT and its
    # rows already carry model paths and ids); the dashboard needs it to
    # render model pickers.
    _Rule(
        "xdna runner model fit (GET)",
        _exact("/api/runners/xdna/fit"),
        AuthClass.CLIENT,
        _GET,
    ),
    _Rule("slots list (GET, exact)", _exact("/api/slots"), AuthClass.CLIENT, _GET),
    _Rule("slots (everything else)", _prefix("/api/slots"), AuthClass.ADMIN, None),
    _Rule("hf search (GET)", _prefix("/api/hf"), AuthClass.CLIENT, _GET),
    _Rule("hf (other methods)", _prefix("/api/hf"), AuthClass.ADMIN, None),
    _Rule("hardware (GET)", _prefix("/api/hardware"), AuthClass.CLIENT, _GET),
    _Rule("hardware (mutations)", _prefix("/api/hardware"), AuthClass.ADMIN, None),
    _Rule("stats (GET)", _prefix("/api/stats"), AuthClass.CLIENT, _GET),
    _Rule("stats (other)", _prefix("/api/stats"), AuthClass.ADMIN, None),
    _Rule("meta enums (GET)", _prefix("/api/meta"), AuthClass.CLIENT, _GET),
    _Rule("meta (other)", _prefix("/api/meta"), AuthClass.ADMIN, None),
    _Rule("backends (GET)", _prefix("/api/backends"), AuthClass.CLIENT, _GET),
    _Rule("backends (mutations)", _prefix("/api/backends"), AuthClass.ADMIN, None),
    _Rule("npu (GET)", _prefix("/api/npu"), AuthClass.CLIENT, _GET),
    _Rule("npu (other)", _prefix("/api/npu"), AuthClass.ADMIN, None),
    _Rule("ports (GET)", _prefix("/api/ports"), AuthClass.CLIENT, _GET),
    _Rule("ports (other)", _prefix("/api/ports"), AuthClass.ADMIN, None),
    _Rule("profiles (GET)", _prefix("/api/profiles"), AuthClass.CLIENT, _GET),
    _Rule("profiles (mutations)", _prefix("/api/profiles"), AuthClass.ADMIN, None),
    # The import catalog is a read: public addon rows, plus which of their
    # names this box already uses (the same names GET /api/profiles lists).
    # ``refresh=true`` makes the box re-read the published index, which is
    # why that is rate-limited in hal0.profiles.addon_catalog. Installing a
    # row is POST /api/profiles/import (ADMIN, above).
    _Rule("profile addon catalog (GET)", _prefix("/api/profile-addons"), AuthClass.CLIENT, _GET),
    # ── judgment calls: not named in either explicit spec bucket -------
    # (analogy-classified; see module docstring + KB-1 report UNSURE list)
    _Rule("status summary (GET)", _exact("/api/status"), AuthClass.CLIENT, _GET),
    # OBS-1 (§13/§21.3): read-only fleet metrics over the SQLite tables.
    _Rule("system stats (GET)", _exact("/api/system-stats"), AuthClass.CLIENT, _GET),
    _Rule("system info (GET)", _exact("/api/system-info"), AuthClass.CLIENT, _GET),
    _Rule("metrics json (GET)", _exact("/api/metrics"), AuthClass.CLIENT, _GET),
    _Rule("features (GET)", _exact("/api/features"), AuthClass.CLIENT, _GET),
    _Rule("features (mutations)", _prefix("/api/features"), AuthClass.ADMIN, None),
    # Doctor verdict feed (D6 diagnostics panel) — a GET, but classified
    # ADMIN rather than CLIENT: it aggregates + re-surfaces details from
    # ADMIN-only subsystems (capability slots, memory engine, services
    # health), same "when unsure, more restrictive" default this module's
    # docstring names. Mirrors `hal0 doctor verify --json` (operator-only).
    _Rule("doctor verdict feed (GET)", _exact("/api/doctor"), AuthClass.ADMIN, _GET),
    # The support bundle: box facts, masked config and, when asked, logs.
    _Rule("doctor bundle (POST)", _exact("/api/doctor/bundle"), AuthClass.ADMIN, _POST),
    # ── ADMIN: everything mutating / config / secret ────────────────────
    _Rule("comfyui", _prefix("/api/comfyui"), AuthClass.ADMIN, None),
    _Rule("services", _prefix("/api/services"), AuthClass.ADMIN, None),
    _Rule("settings", _prefix("/api/settings"), AuthClass.ADMIN, None),
    _Rule("secrets", _prefix("/api/secrets"), AuthClass.ADMIN, None),
    # ── memory: the engine-compatible endpoint for coding agents ───────────
    #
    # ADR-0058 decision 4b: the Hindsight coding-agents plugin is pointed here
    # instead of at the engine's own port. BRIDGE, every method: a bridge
    # client key or the admin credential, whatever the auth posture, and never
    # the dev-open bypass. The class admits any bridge key; the handlers hold
    # the caller to the ``memory`` scope
    # (:func:`hal0.api.routes.memory_compat.require_memory_bridge`).
    #
    # It sits ABOVE the destructive rows on purpose. A plugin deletes its own
    # documents through this prefix, and the handler decides which ones; under
    # the ``any DELETE`` row below that call would be ADMIN and no bridge key
    # could make it. Nothing here reaches a bank-scoped delete: the handlers
    # refuse ``DELETE`` on a bank outright (see COMPAT_MEMORY_PREFIX).
    _Rule(
        "memory compat endpoint (bridge key, memory scope)",
        _prefix(COMPAT_MEMORY_PREFIX),
        AuthClass.BRIDGE,
        None,
    ),
    # ── memory: the irreversible subset, pinned AHEAD of the generic rule ──
    #
    # Issues #1024 (a single unauthenticated `DELETE /api/memory/banks/{id}`
    # cascade-deleted ~632 live records) and #1302 (delete surface hardening).
    # The whole `/api/memory` prefix is ADMIN (rule immediately below), so
    # these two rows change nothing today — that is the point. They exist so
    # the classification of the *destructive* memory routes cannot be widened
    # by accident: #1024's own follow-up comment proposes "keep reads open if
    # desired", and the natural expression of that ("/api/memory reads are
    # CLIENT") is a `_prefix("/api/memory")` rule which, written without a
    # method filter or placed above the generic row, would silently take the
    # bank wipe with it. First-match-wins means these resolve ADMIN before any
    # such rule is consulted, and DESTRUCTIVE_MEMORY_ROUTES (below, next to
    # OPEN_ALLOWLIST) is the CI ratchet that forces a conscious diff.
    _Rule("memory destructive (any DELETE)", _prefix("/api/memory"), AuthClass.ADMIN, _DELETE),
    _Rule("memory namespace bulk delete", _exact("/api/memory/delete"), AuthClass.ADMIN, _POST),
    # Open WebUI presents the ordinary box client key. This route is a
    # bounded shared-only read with no caller-controlled namespace/identity.
    _Rule("memory shared RAG context", _exact("/api/memory/context"), AuthClass.CLIENT, _POST),
    _Rule("memory", _prefix("/api/memory"), AuthClass.ADMIN, None),
    _Rule("board", _prefix("/api/board"), AuthClass.ADMIN, None),
    _Rule("providers", _prefix("/api/providers"), AuthClass.ADMIN, None),
    _Rule("upstreams", _prefix("/api/upstreams"), AuthClass.ADMIN, None),
    # OAuth passthrough (agent-driven skill connect, study 3.3). The provider
    # redirect target MUST be reachable with no session/bearer — a provider's
    # 302 back to hal0 carries no auth of ours, only its own `state` nonce
    # (validated inside the route, single-use — see hal0.oauth.state). Pinned
    # BEFORE the ADMIN catch-all below so it isn't swallowed by the prefix
    # rule. Every other /api/oauth/* route (start/status/disconnect/registry
    # edits) is ADMIN — same posture as /api/providers and /api/secrets,
    # which this feature composes. `_template`, not `_exact`: the middleware
    # classifies the concrete request path (/api/oauth/google/callback), so a
    # literal compare against the `{provider_id}` placeholder never matched a
    # real redirect and it fell through to the ADMIN prefix below (#2266).
    _Rule(
        "oauth callback (public redirect target)",
        _template("/api/oauth/{provider_id}/callback"),
        AuthClass.OPEN,
        _GET,
    ),
    _Rule("oauth (start/status/disconnect/registry)", _prefix("/api/oauth"), AuthClass.ADMIN, None),
    _Rule("updates", _prefix("/api/updates"), AuthClass.ADMIN, None),
    _Rule("capabilities", _prefix("/api/capabilities"), AuthClass.ADMIN, None),
    _Rule("stacks", _prefix("/api/stacks"), AuthClass.ADMIN, None),
    _Rule("benchmarks", _prefix("/api/benchmarks"), AuthClass.ADMIN, None),
    _Rule("chat-templates", _prefix("/api/chat-templates"), AuthClass.ADMIN, None),
    _Rule("agent approvals", _prefix("/api/agent/approvals"), AuthClass.ADMIN, None),
    _Rule(
        "agents (lifecycle/personas/restart/memory stats)",
        _prefix("/api/agents"),
        AuthClass.ADMIN,
        None,
    ),
    # Agent bridge (ADR-0043): a bridge client may read only its own record;
    # client management and delegated runs are the operator's.
    _Rule("bridge: caller self-check", _exact("/api/bridge/me"), AuthClass.BRIDGE, _GET),
    _Rule("bridge: clients and runs (operator)", _prefix("/api/bridge"), AuthClass.ADMIN, None),
    _Rule("mcp introspection", _prefix("/api/mcp"), AuthClass.ADMIN, None),
    # 2.0 image list and delete: each route resolves the caller itself (the operator
    # sees every record, an agent its own; delete is the operator's, 403 otherwise).
    _Rule("images list", _exact("/api/images"), AuthClass.OPEN, _GET),
    _Rule("images delete", _template("/api/images/{name}"), AuthClass.OPEN, _DELETE),
    _Rule("images cache", _prefix("/api/images"), AuthClass.ADMIN, None),
    _Rule("config (rest, may hold secrets)", _prefix("/api/config"), AuthClass.ADMIN, None),
    _Rule(
        "openrouter oauth (already loopback-gated)",
        _prefix("/api/openrouter"),
        AuthClass.ADMIN,
        None,
    ),
    _Rule("dashboard plugin manifest", _exact("/api/dashboard/plugins"), AuthClass.ADMIN, _GET),
    _Rule("logs", _prefix("/api/logs"), AuthClass.ADMIN, None),
    # #2109: ADMIN here is reviewed and intended, not a leftover "when unsure"
    # default — see the module docstring. Each of these three narrates box
    # state; /api/activity additionally replays the before/after of every
    # config mutation. Their route docstrings say the same.
    _Rule("events", _prefix("/api/events"), AuthClass.ADMIN, None),
    _Rule("activity", _prefix("/api/activity"), AuthClass.ADMIN, None),
    _Rule("journal", _prefix("/api/journal"), AuthClass.ADMIN, None),
    # ── mcp raw JSON-RPC mounts (agents, admin + memory tool servers) ──
    # The agents mount is the bridge's delegation surface (ADR-0043): a bridge
    # client key or the admin credential, whatever the auth posture.
    _Rule("mcp agents bridge mount", _prefix("/mcp/agents"), AuthClass.BRIDGE, None),
    # The memory mount is CLIENT, not ADMIN: it is the surface agents use
    # for their own long-term memory, its blast radius is bounded by the
    # fail-closed namespace ACL (memory/namespace.py) plus the approval
    # gate on destructive tools (mcp/memory.py), and no bank-scoped wipe
    # is reachable through it. Requiring the admin key here forced every
    # memory-only agent to carry full platform-admin credentials — the
    # opposite of least privilege. The admin mount (and any future /mcp/*
    # mount, via the prefix rule below) stays ADMIN.
    _Rule("mcp memory tool-server mount", _prefix("/mcp/memory"), AuthClass.CLIENT, None),
    # 2.0 agent endpoint: authenticates each request itself (401 + sign-in header).
    _Rule("mcp 2.0 endpoint", _exact("/mcp"), AuthClass.OPEN, None),
    _Rule("mcp tool-server mounts", _prefix("/mcp"), AuthClass.ADMIN, None),
    # ── static SPA / assets / favicon / plugin-asset proxy ─────────────
    _Rule("static SPA shell", _outside_api_v1_mcp, AuthClass.OPEN, _GET),
)


def match_rule(method: str, path: str) -> _Rule | None:
    """Return the first :class:`_Rule` matching ``(method, path)``, or ``None``.

    ``None`` means the path fell all the way through the table without an
    explicit classification — the deny-by-default ratchet. Callers that
    only need the resolved class should use :func:`classify`; the exposure
    CI test uses this to distinguish "explicitly ADMIN" from "ADMIN by
    silent fallback" (the latter should never happen for a route that
    already exists in the app).
    """
    normalized = path if path == "/" else path.rstrip("/") or "/"
    for rule in RULES:
        candidate = path if getattr(rule.match, "raw_path", False) else normalized
        if rule.applies(method, candidate):
            return rule
    return None


def classify(method: str, path: str) -> AuthClass:
    """Classify ``(method, path)`` against :data:`RULES`.

    First-match-wins; an unmatched path denies-by-default to
    :data:`AuthClass.ADMIN` (deny-by-default ratchet — S9): a newly added
    route stays locked out until someone adds an explicit rule above.
    """
    rule = match_rule(method, path)
    return rule.auth_class if rule is not None else AuthClass.ADMIN


# The exact OPEN allowlist tests/security/test_exposure.py asserts against
# (as (method, path) pairs, using FastAPI's own path *templates* — e.g.
# ``/v1/models/{model_id}`` — the same identity a route has regardless of
# which concrete id gets substituted at request time). Kept here, next to
# RULES, so a widening PR has to touch both the rule and this allowlist in
# the same diff.
OPEN_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/v1/models"),
        ("GET", "/v1/models/{model_id:path}"),
        ("GET", "/api/metrics/prometheus"),
        ("GET", "/api/health"),
        ("GET", "/api/health/system"),
        ("GET", "/api/config/urls"),
        ("POST", "/api/auth/login"),
        ("GET", "/api/auth/status"),
        ("POST", "/api/auth/logout"),
        # 2.0 identity: each route authenticates in its own dependency.
        ("GET", "/api/me"),
        # MCP sign-in discovery documents: public by design (RFC 9728, RFC 8414).
        ("GET", "/.well-known/oauth-protected-resource"),
        ("GET", "/.well-known/oauth-protected-resource/mcp"),
        ("GET", "/.well-known/oauth-authorization-server"),
        # MCP sign-in: authorize and consent need an operator session in the
        # handler; token is public by design and checks code + PKCE verifier.
        ("GET", "/oauth/authorize"),
        ("POST", "/oauth/consent"),
        ("POST", "/oauth/token"),
        ("GET", "/mcp"),
        ("POST", "/mcp"),
        ("DELETE", "/mcp"),
        ("GET", "/api/identity/agents"),
        ("POST", "/api/identity/agents"),
        ("POST", "/api/identity/agents/hermes-profile"),
        ("PATCH", "/api/identity/agents/{name}/grants"),
        ("GET", "/api/identity/agents/{name}/instructions"),
        ("PUT", "/api/identity/agents/{name}/instructions"),
        ("GET", "/api/identity/agents/{name}/installs"),
        ("POST", "/api/identity/agents/{name}/installs"),
        ("POST", "/api/identity/installs/{install_id}/revoke"),
        ("POST", "/api/identity/installs/{install_id}/rotate"),
        # 2.0 projects: each route authenticates in its own dependency.
        ("GET", "/api/projects"),
        ("POST", "/api/projects"),
        ("PATCH", "/api/projects/{slug}"),
        ("DELETE", "/api/projects/{slug}"),
        ("GET", "/api/projects/{slug}/files"),
        ("POST", "/api/projects/{slug}/runs/{run_id}/merge-request"),
        ("GET", "/api/projects/{slug}/runs/{run_id}/merge-request"),
        ("POST", "/api/projects/{slug}/runs/{run_id}/decline"),
        ("POST", "/api/projects/{slug}/runs/{run_id}/merge"),
        ("POST", "/api/projects/{slug}/undo"),
        # 2.0 delegated runs: each route authenticates in its own dependency.
        ("POST", "/api/runs"),
        ("GET", "/api/runs"),
        ("GET", "/api/images"),
        ("DELETE", "/api/images/{name}"),
        ("GET", "/api/runs/{run_id}"),
        ("GET", "/api/runs/{run_id}/tree"),
        ("GET", "/api/runs/{run_id}/events"),
        ("POST", "/api/runs/{run_id}/steer"),
        ("POST", "/api/runs/{run_id}/answer"),
        ("POST", "/api/runs/{run_id}/stop"),
        ("GET", "/api/runs/{run_id}/wait"),
        ("GET", "/api/runs/{run_id}/approvals"),
        ("POST", "/api/runs/approvals/{approval_id}"),
        ("GET", "/api/chat/sessions"),
        ("GET", "/api/chat/sessions/{sid}"),
        ("PATCH", "/api/chat/sessions/{sid}"),
        ("DELETE", "/api/chat/sessions/{sid}"),
        # 2.0 memory: each route requires an agent (hal0.identity.caller).
        ("POST", "/api/memory2/save"),
        ("POST", "/api/memory2/recall"),
        ("GET", "/api/memory2/{memory_id}"),
        ("POST", "/api/memory2/{memory_id}/promote"),
        ("POST", "/api/memory2/session"),
        # 2.0 plugin bundle reports: each route requires an agent.
        ("POST", "/api/agents/{name}/plugin-health"),
        ("POST", "/api/activity/events"),
        # OAuth passthrough callback — the provider's redirect target, has
        # no auth of ours to check (see the RULES entry above).
        ("GET", "/api/oauth/{provider_id}/callback"),
        # Hermes dashboard-plugin static asset proxy (kanban plugin JS/CSS
        # bundles) -- not under /api or /v1, so it hits the same
        # not-api/v1/mcp catch-all the SPA shell itself uses. No secrets:
        # SRI-verified static assets, traversal-guarded (manifest_proxy.py).
        ("GET", "/dashboard-plugins/{plugin_name}/{file_path:path}"),
    }
)


# The memory routes that destroy stored data irreversibly (issues #1024,
# #1302), as (method, FastAPI path template) pairs. Every one of these MUST
# classify ADMIN and MUST NOT appear in OPEN_ALLOWLIST;
# ``tests/security/test_memory_delete_auth.py`` asserts both against the
# live route table AND asserts this set is exactly the destructive memory
# surface the app actually serves — so adding a new memory delete route, or
# reclassifying an existing one, has to touch this constant in the same diff.
# The engine-compatible endpoint under COMPAT_MEMORY_PREFIX is outside this
# set: it is BRIDGE, and the same test file holds its routes to that class.
#
# ``POST /api/memory/delete`` is here because it is a *bulk* id-scoped delete
# (body ``{"ids": [...]}``), not a create — the verb hides the blast radius.
DESTRUCTIVE_MEMORY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # The #1024 incident route: cascade-drops every memory, document and
        # entity in the bank.
        ("DELETE", "/api/memory/banks/{bank_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/config"),
        ("DELETE", "/api/memory/banks/{bank_id}/directives/{directive_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/documents/{document_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/memories"),
        ("DELETE", "/api/memory/banks/{bank_id}/mental-models/{model_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/operations/{operation_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/operations/{operation_id}/delete"),
        ("POST", "/api/memory/delete"),
        # Engine passthrough (Hindsight 1.2 showcase). DELETE is narrowed in
        # memory_lanes._check_method to a single directive / mental model;
        # bank-scoped deletes are refused there with 403.
        ("DELETE", "/api/memory/engine/{path:path}"),
    }
)

#: The subset of :data:`DESTRUCTIVE_MEMORY_ROUTES` whose blast radius is a
#: whole bank, and which therefore must carry the #1024 echoed-``?confirm=``
#: gate + dry-run preview rather than riding the generic passthrough table.
#:
#: Classification is not a guard (#1457). ``DELETE
#: /api/memory/banks/{bank_id}/memories`` was already pinned ADMIN above and
#: was still a one-call, no-friction wipe of every memory unit in the bank,
#: because in the default posture (``auth_required=false``) an ADMIN
#: classification decides nothing. This constant states the *behavioural*
#: requirement, and ``tests/security/test_memory_bank_wipe_guard.py`` drives
#: every entry against the live app — so a bank-scoped delete cannot be added
#: to ``memory_admin._FORWARDS`` and inherit the passthrough by default.
CONFIRM_GUARDED_MEMORY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("DELETE", "/api/memory/banks/{bank_id}"),
        ("DELETE", "/api/memory/banks/{bank_id}/memories"),
    }
)


#: The ADMIN-class memory routes an ``agent`` principal is admitted on
#: (ADR-0065 section 4), as exact ``(method, path)`` pairs: the six requests
#: the bundled Hermes memory plugin makes
#: (``hal0.agents.hermes.plugins.memory_hindsight._client``). Each keeps its
#: ADMIN class, so every other caller is judged as before, and
#: ``POST /api/memory/delete`` stays in :data:`DESTRUCTIVE_MEMORY_ROUTES`. The
#: agent tier opens no other ``/api/memory`` route.
#: ``tests/api/test_auth_agent_tier.py`` holds this set to the plugin's calls
#: and to the live route table.
AGENT_MEMORY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/memory/add"),
        ("POST", "/api/memory/search"),
        ("POST", "/api/memory/recall"),
        ("POST", "/api/memory/reflect"),
        ("GET", "/api/memory/list"),
        ("POST", "/api/memory/delete"),
    }
)


def agent_memory_route(method: str, path: str) -> bool:
    """True iff ``(method, path)`` is one of :data:`AGENT_MEMORY_ROUTES`.

    The path is compared exactly, after the same trailing-slash normalization
    :func:`match_rule` applies; the method is compared upper-cased.
    """
    normalized = path if path == "/" else path.rstrip("/") or "/"
    return (method.upper(), normalized) in AGENT_MEMORY_ROUTES


__all__ = [
    "AGENT_MEMORY_ROUTES",
    "COMPAT_MEMORY_PREFIX",
    "CONFIRM_GUARDED_MEMORY_ROUTES",
    "DESTRUCTIVE_MEMORY_ROUTES",
    "OPEN_ALLOWLIST",
    "RULES",
    "AuthClass",
    "agent_memory_route",
    "classify",
    "match_rule",
]
