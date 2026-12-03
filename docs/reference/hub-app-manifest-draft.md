# Hub app manifest — draft contract proposal (Open WebUI pilot)

**Status: proposal for review.** Nothing here is implemented and no shipped
behaviour changes with this file. The schema id `hal0.app.v1` is provisional:
the schema stays a draft until the open questions below are closed.

This is the field contract a Hub app manifest would have to satisfy for
[#4374](https://github.com/Hal0ai/hal0/issues/4374), with Open WebUI as the
pilot: what an app publishes, and — for each thing an app might want to
control — whether hal0 lets it. It refines the shape proposed in the ODS field
study ([§D.2](../research/ods-field-study-2026-09/reports/02-extensions.md))
under [ADR-0068](../adr/0068-opt-in-extension-pods.md). It is a declarative
proposal, not an implementation and not a privilege policy; the open questions
at the end carry both.

## Constraints, and the field that carries each

- **Declarative only.** No hook, script, unit body or compose file; hal0
  renders the unit from typed fields.
- **No arbitrary host mounts.** hal0 derives the host state root from the
  validated `app.id` and owns the host-to-container volume mapping. The
  manifest names no host path and no mount.
- **One Podman pod per app.** hal0 derives the pod and its identity; the app
  names a workload, never a unit or a pod.
- **Checksummed image pin.** One digest-pinned `image.ref`; the catalog
  records the manifest's own checksum.
- **Requested capabilities separated from grants.** `capabilities.requested`
  declares; hal0's grant state decides.
- **hal0-owned install and connect.** The manifest declares what an app needs;
  hal0 wires it from hal0's allowlist for that app.
- **Explicit compatible version and pin.** The pin is `image.ref`; which
  digest is compatible with which hal0 version is catalog state.
- **Endpoint and health metadata.** `endpoint.container_port`, `health.*`.
- **State preserved during rollback.** hal0-owned, with an explicit operator
  workflow (see *Rollback*). A manifest cannot waive it.

## The manifest: fields

Everything in this table is published by the app. Everything else in a running
app is hal0's.

| Field | Shape | Required | Notes |
|---|---|---|---|
| `schema_version` | `"hal0.app.v1"` | yes | Version of this contract, not of the app. Provisional while this is a draft. |
| `app.id` | `[a-z0-9][a-z0-9-]*` | yes | Validated before use; hal0 derives every host-side name from it. |
| `app.name` | string | yes | Display name. |
| `app.summary` | string | no | One line for the Hub card. |
| `app.version` | string | yes | Upstream app version this pin carries. The digest is the authority. |
| `image.ref` | `<repo>@sha256:<64 hex>` | yes | The only image reference. Digest-pinned and tagless; hal0 never resolves a tag, and never carries a second digest field to disagree with. |
| `endpoint.container_port` | int | yes | The port the app listens on inside its pod. Which host address and port it is published on is hal0's. |
| `health.kind` | `http` \| `tcp` | yes | Probe family. |
| `health.path` | path | when `kind = "http"` | yes | The app's own health endpoint. |
| `health.timeout_s` | int | yes | Probe bound. |
| `capabilities.requested` | list of ids | yes | What the app *asks* for. A declaration, never a grant. |

Of the five things #4374 names, four are fields here: the digest is
`image.ref`, the permissions asked for are `capabilities.requested`, the
endpoints and health check are `endpoint.*` and `health.*`. Rollback is
deliberately **not** a manifest field — see *Rollback*.

### What hal0 owns, and therefore is absent from the manifest

- **Host state and volumes.** The host state root is derived from the validated
  `app.id`; hal0 owns the host-to-container volume mapping.
- **Host exposure.** The address and port an app is published on, and whether
  it is advertised at all, are hal0 policy. No app-controlled networking,
  public-URL key or mDNS switch.
- **Wiring.** The connection between the app and hal0 — which environment keys
  are written, with what values, and which credentials are delivered — comes
  from hal0's allowlist for that app. The manifest names no bindings.
- **Grants.** Operator approvals live in hal0's state and are enforced at the
  gateway (ADR-0068 decision 4). An app that edits its own manifest cannot
  widen them.
- **Install and connect.** hal0 performs both, as separate repeatable phases
  (ADR-0068 decision 3). No hook or script field exists.
- **Pin selection.** Which digest is compatible with which hal0 version, and
  the checksum of the manifest document, live in the catalog
  ([#4037](https://github.com/Hal0ai/hal0/issues/4037), ADR-0068 decision 5).

Also absent by decision: `hooks` (ODS §D.2 carried `[hooks] post_install`;
the ODS report's own conclusion is never to accept an author-written unit body,
ODS §E.8), `compose_file`/`unit`/`quadlet`, `devices`/`group_add` (ODS §D.6
refuses device passthrough for user extensions), and any `volumes` table.

## Illustrative manifest — Open WebUI

Illustrative, not shipped.

```toml
# Illustrative only — the shape under review, not a shipped file.
schema_version = "hal0.app.v1"

[app]
id = "openwebui"
name = "Open WebUI"
summary = "Chat web UI for your models"
version = "0.13.5"

[image]
# The only image reference: digest-pinned, tagless.
ref = "ghcr.io/open-webui/open-webui@sha256:e0dc5a8bf5c71cadf339d1e7b9408b357da75fb2854f82cad57a1609fadf2a22"

[endpoint]
container_port = 8080

[health]
kind = "http"
path = "/health"
timeout_s = 15

[capabilities]
# A declaration, not a grant. The id strings are proposed; the behaviours
# behind them are shipped.
requested = [
  "llm.chat",        # chat upstream
  "embed.rag",       # the wired embed slot
  "image.generate",  # the wired img slot
  "audio.stt",       # speech to text
  "audio.tts",       # text to speech
  "mcp.tools",       # the managed "openwebui" bridge client
  "memory.recall",   # the bundled Hindsight RAG function
]
```

The host port (3001 today), the bind address, the volume mapping and the
environment wiring do not appear above because hal0 decides them.

## Rollback

Rollback is hal0's, not the app's. To move an app back to a prior digest, the
prior data must be compatible with that digest, **or** a hal0-managed snapshot
must exist and the operator must explicitly choose the restore. A manifest
cannot declare a snapshot unnecessary, cannot switch a safeguard off, and
cannot say where a restore comes from.

Open WebUI v0.13.5 is the concrete case: it rewrites the chat history in its
database on the first start, the upgrade needs a backup of the data directory
first, and hal0 does not copy that directory (`CHANGELOG.md`). A digest change
that carries a schema change therefore needs the snapshot, and a restore has to
bring the data and the digest back as a pair. How hal0 obtains a snapshot that
survives a failed update is an open implementation question below.

## Evidence and gaps

Verified against shipped metadata:

- **Digest and upstream version** (v0.13.5) — `src/hal0/openwebui/image_pin.py:53`,
  `CHANGELOG.md`.
- **Container port 8080, host port 3001 today** —
  `packaging/systemd/hal0-openwebui.service` (`-p ${HAL0_OWUI_BIND_HOST}:3001:8080`),
  `src/hal0/api/routes/config.py`.
- **Health path `/health`, 200 when up** —
  `src/hal0/api/routes/services_health.py`, `src/hal0/services/registry.py`.
- **Behaviours behind the requested ids** — wired slots `embed` and `img`
  (`src/hal0/api/routes/capabilities.py`), bridge client named `openwebui`
  (`src/hal0/api/routes/bridge.py`), memory through the bundled Hindsight RAG
  function (`src/hal0/openwebui/functions/hal0_hindsight_rag.py`), chat and
  audio through the rendered environment keys
  (`src/hal0/openwebui/env_writer.py`).
- **1.x state directory `/var/lib/hal0/openwebui`** —
  `packaging/systemd/hal0-openwebui.service` (`-v /var/lib/hal0/openwebui:/app/backend/data`).
  This is migration evidence, not a manifest value and not an automatic claim:
  a migrated app adopts that directory through an explicit operator action,
  while the host state root hal0 derives comes from the validated `app.id`.

Gaps — values that are proposed, symbolic, or unmeasured:

- The **capability id strings** are proposed vocabulary; nothing in hal0 names
  them yet.
- **`health.timeout_s = 15`** is an ODS example value, not a measured one.
- **No pod precedent** in this repo: slots run plain `podman run` containers,
  so ADR-0068 decision 2's pod has nothing to copy from.
- **No verified compatibility range.** The shipped catalog precedent is a
  floor (`min_hal0_version`, `src/hal0/profiles/addon_catalog.py`), while
  #4037 asks for "the hal0 versions it is compatible with".

## Open questions

1. **Privilege policy.** What may an app ask for beyond these fields — host
   networking, device access, resource limits — and whether such a request is a
   manifest field at all or an operator grant beside it.
2. **Where grants are recorded**: hal0 state file, catalog row, or API record.
3. **Range or floor** for compatibility, and where pin selection lives in the
   catalog.
4. **Catalog trust model** (implementation). How a Hub-installed manifest is
   obtained and trusted: ODS §D.1 proposes two local roots, a Hub app arrives
   from a catalog, and the catalog's per-row checksum precedent
   (`src/hal0/profiles/addon_catalog.py`) says nothing yet about who fetches or
   signs it.
5. **Durable rollback evidence** (implementation). How hal0 obtains a snapshot
   that survives a failed update and a reboot — where it is written, how it is
   produced before a schema migration, and how the operator verifies that a
   restore pairs the right data with the right digest.
6. **Pod shape.** ADR-0068 decision 2 commits to one pod per app with no
   implementation precedent in this repo.

## Out of scope

- **ComfyUI's boundary.** This proposal does not resolve how ComfyUI appears in
  the component catalog — whether it is one row, and how its image models
  relate to the ComfyUI-owned catalog under
  [ADR-0037](../adr/0037-image-models-are-a-comfyui-catalog.md) — and it does
  not migrate ComfyUI's `img` GPU slot: that slot's runtime shape, device
  access and model handling stay as they are. #4036 keeps its scope, unchanged;
  this proposal only says what an Open WebUI manifest would have to look like
  if that issue picks it up.
- **A flagged conflict, not fixed here.** The 1.x first-run extension catalog
  marks both apps `default_enabled=True` (`src/hal0/install/extensions.py`),
  while ADR-0068 decision 1 says a fresh 2.0 install starts with zero
  third-party apps. That is a fresh-install default question, not a manifest
  question.
