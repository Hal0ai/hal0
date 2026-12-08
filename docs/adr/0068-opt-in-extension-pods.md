# ADR-0068: Third-party apps are opt-in and each managed app has its own pod

## Status

**ACCEPTED (2026-12-07) for hal0 2.0.** The operator accepted this record on
2026-12-07; the Decision comment is on #4033. It records the operator's
2026-12-03 decisions for the extension pod and Hub work. Nothing below is
built yet. Each open decision listed at the end is settled, with its evidence,
before the work it gates is built.
[Extension pod decision (#4033)](https://github.com/Hal0ai/hal0/issues/4033)
and [Hub epic (#4384)](https://github.com/Hal0ai/hal0/issues/4384).

**Superseded in part (2026-12-07).** The operator set a new direction for
2.0; the Decision comments are on #3391. Decision 1 is reversed for 2.0: a
fresh 2.0 install ships Hermes and memory, wired. Installing apps is not part
of 2.0, so the pod and Hub plan in decisions 2 to 5 is not a 2.0 gate and
moves to after 2.0. Decisions 2 to 5 and the 2026-12-07 additions remain the
starting point for that later work. The design keeps room for two types of
app: one hal0 installs and runs, and one that connects with an endpoint and a
key.

**Its 2.0 parts are superseded by [ADR-0069](0069-what-2-0-is.md)
(2026-12-08),** which says what 2.0 is and how each section here stands.

## Context

In 1.x, a hal0 release carries pins for applications whose configuration
hal0 also maintains. An upstream fix can wait for a hal0 release, and a
pin bump can break integration even when the app itself starts. Hermes,
for example, needs the configured messaging extras as well as its MCP
wiring. The 2.0 extension plan separates the app's release, its persistent
data and the settings that connect it to hal0.
[Parent decision and examples (#3391)](https://github.com/Hal0ai/hal0/issues/3391).

## Decision

1. **Start with zero third-party apps.** A fresh 2.0 install provides hal0
   itself. The operator chooses each app in the Hub before hal0 downloads
   or starts it. This applies to Hindsight, Hermes, Open WebUI and
   ComfyUI, and to Pi if it is offered as a managed Hub app. Selecting
   memory or a model in an integration must never silently install
   another application.
2. **Give each hal0-managed app its own Podman pod.** hal0 owns the
   manifest, network configuration, credentials and lifecycle. The pod
   contains the app runtime and has its own identity, resource limits and
   persistent volumes. Reserve the `hal0-ext-<id>` name family so an app
   and an inference slot with the same id can coexist. Keep operator data
   outside the replaceable image. Imported hooks must never execute on
   the host. Any supported imported hook runs inside the app's confinement.
   [Extension prerequisites (#2305)](https://github.com/Hal0ai/hal0/issues/2305).
3. **Install and bootstrap are separate, repeatable operations.** Install
   creates the pod and volumes at a compatible digest using the app's
   supported layout. A repeat with the same inputs reuses them. An installed
   app can wait for the operator to select its connections. Bootstrap then
   applies those selections through supported upstream configuration or
   plugin interfaces. It owns only its integration entries. Retrying a
   failed bootstrap reuses the identity and converges those entries without
   reinstalling, duplicating registrations or overwriting user settings.
   The Hub may offer one explicit "Install and connect" action that runs
   these phases in order. Report installation, connection and health
   separately so the operator can retry the phase that failed.
4. **Authorize only the selected connections.** Bootstrap records the MCP
   components and tools, inference slots and models, and memory namespace
   and access the operator grants. Give each app scoped, revocable
   credentials. hal0 must enforce those grants at the gateway, including
   memory identity, even if the app edits its own configuration. Keep the
   platform admin key out of the pod. Route inference through hal0-api so
   a slot port change does not require editing every app. Validate the
   selected routes and verify that ungranted access is denied. Disconnect
   revokes the integration's access and preserves the app's data.
   [Memory identity (ADR-0062)](0062-memory-identity-from-a-credential.md).
5. **Publish pins in an independent compatibility catalog.** Each managed
   release has an immutable image digest, a compatible hal0 version range
   and a versioned integration manifest. Publish a candidate pin after its
   wiring tests pass, including a memory round trip or MCP call where
   applicable. Operators can update an app without waiting for a core
   release. If no compatible pin exists, keep the installed version and
   report the incompatibility. After an update, rerun bootstrap and verify
   the integration. Snapshot state before a schema migration so failed
   verification can restore matching data and digest together.
   [Catalog and bump bot (#4037)](https://github.com/Hal0ai/hal0/issues/4037).

   **Follow-up (operator, 2026-12-07; the Decision comment is on #4037).**
   The catalog is a signed file in its own repository that boxes fetch. A
   pin moves only after an automated install, connect and smoke run passes
   on real hardware. Scheduled windows on the test guests serve until a
   dedicated gate box exists; whether to buy one is a separate decision.

## Upgrading a 1.x installation

The 2.0 updater detects existing apps and lists them in the Hub with migration
available. They keep serving from their existing installations. Moving any
one of them to a managed pod requires an explicit operator action for that
app. A core upgrade cannot stop or replace it, claim its volumes or discard
its data as a side effect of the new fresh-install default.

Before cutover, the migration must inventory the app's state and establish
a recoverable snapshot. That includes the Hindsight database, Hermes profiles
and sessions under `HERMES_HOME`, and Open WebUI's data volume. Verify both
app data and the selected hal0 connections before retiring the old service.
A failed cutover must allow the previous version to resume with its original
state. Validate each migration against a populated 1.x fixture, including
the case where the operator defers migration and the case where cutover fails.

**How long an unmigrated 1.x app is kept (operator, 2026-12-07; the Decision
comment is on #4038).** 2.0 runs an app the operator has not migrated
unchanged, and still moves its pin. From 2.1 an unmigrated app keeps running
but is frozen: its pin no longer moves, and the Hub shows "migrate to update"
for it. The 1.x install code for apps is deleted at the next major release.

## Relationship to existing decisions

For a migrated Hermes installation, the managed pod replaces the host-side
pinned editable checkout in [ADR-0032](0032-hermes-install-posture.md),
including decision 2's rejection of an image. The dependency lock and
platform extras in [ADR-0034](0034-hermes-lockfile-installs-and-v022-posture.md)
remain compatibility inputs when producing and testing that image. These
changes take effect for Hermes at migration or fresh opt-in.

An app pod packages one workload. The control plane still follows the install
shapes in [ADR-0050](0050-no-oci-appliance-unprivileged-lxc-is-the-wrapper.md)
and [ADR-0051](0051-rootless-podman-box-install.md). An extension grants
no access to the host's Podman socket and requires no change to the
operator's LAN exposure policy.

## Open decisions and evidence needed

- **Unit scope and reachability.** Choose between a confined system-scope
  extension unit and a new user-scope management path. The existing
  [systemctl wrapper](../../installer/wrappers/hal0-systemctl) writes system
  Quadlets for slots. Before choosing, demonstrate an app reaching the
  authenticated gateway under the supported bind policies, including a
  loopback-only configuration, without exposing a slot port to the LAN.
- **Nested pods under `--box`.** ADR-0051 measured slot inference and TCP
  through the box. The app-to-gateway-to-slot path still needs a comparable
  run on a direct install and inside the box. Record the network setup,
  request latency and throughput, and exercise MCP and memory round trips
  before declaring support or quoting an overhead.
- **External, self-managed apps.** Whether the Hub can connect an app
  installed outside hal0 remains open. Review how consent, credential
  delivery and revocation would work, and which configuration the external
  owner would permit hal0 to change.
- **App-specific contracts.** Define the manifest fields for permissions,
  endpoints, health and rollback. Resolve how to package Hermes's
  platform-specific extras, map each app's 1.x data into volumes, and
  enforce selected inference and MCP permissions with the available
  credential types. A terminal-based app such as Pi must meet the pod
  isolation and usable terminal contracts before it is offered as a
  managed Hub install; otherwise its Hub launch waits. The Hub epic
  tracks Pi as an app and leaves further candidates to the operator.
  [Manifest schema (#4374)](https://github.com/Hal0ai/hal0/issues/4374).
