# Roadmap to Hal0 2.0

> **Out of date (2026-12-07).** The operator has set a new direction for 2.0,
> recorded on [#3391](https://github.com/Hal0ai/hal0/issues/3391) and in the
> [v2.0.0 milestone](https://github.com/Hal0ai/hal0/milestone/16). The headline
> is that slots are the switchboard: apps call a slot name, never a model name.
> The chat is chat-first and aimed at Hermes, and a fresh install ships Hermes
> and memory. Installing other apps is not part of 2.0, and
> [ADR-0068](docs/adr/0068-opt-in-extension-pods.md) is superseded in part. The
> native Brain chat engine, Memory Core, routed virtual model ids as a 2.0 gate,
> and the Extension Store below no longer describe the plan. Until this file is
> rewritten, the issues are the plan.

Hal0 2.0 should let a home-lab operator discover and install a model that fits
their hardware, chat with it in Hal0, route requests across local capabilities,
and optionally connect shared memory and coding agents. AMD Strix Halo is the
reference platform. Other supported hardware should keep its existing fallback
paths.

This roadmap translates the product design into implementation waves. GitHub
milestones and tracking issues own release scope and dates. The waves are
dependency ordered and can span several minor releases.

## Release sequence

| Release | Scope |
| --- | --- |
| [v1.9.0](https://github.com/Hal0ai/hal0/issues/4041) | Continue hardening, including slot, dispatch, installer and memory work already tracked for this release. |
| [v1.10.0](https://github.com/Hal0ai/hal0/issues/4337) | Continue the installer overhaul and first-run work. Use its state and upgrade fixtures as inputs to 2.0. |
| [v1.11.0](https://github.com/Hal0ai/hal0/issues/4388) | Ship the tracked client dialects against verified runner builds. Keep their typed refusal and access rules. |
| Subsequent 1.x integration waves | Land compatible contracts first, then expose Model Hub, virtual models, Brain and extension previews incrementally as their gates pass. Assign versions in the tracker when scope is agreed. |
| v2.0.0 | Make the native experience the default for new installations. Validate upgrades, rollback, core memory portability, the first advanced memory provider and the initial extension integrations. |

## Architecture and contracts

Reviewed against [f38e97c](https://github.com/Hal0ai/hal0/tree/f38e97cd7f6c911cffefbbae8cbe5485a62a6644).
The existing [architecture](ARCHITECTURE.md) owns the current design.
Keep systemd and Podman slots, SlotManager, dispatcher admission and GPU/NPU
arbitration as the single lifecycle and scheduling path. Keep the installed
registry, profiles and slot placement distinct under
[ADR-0029](docs/adr/0029-profile-centric-config.md) and
[ADR-0045](docs/adr/0045-slots-carry-a-sparse-tune-override-table.md).
Lemonade can supply catalog hints and act as an off-box upstream. Its runtime
stays outside the core serving path.

Before parallel implementation, agree on versioned fixtures for catalog
identity and artifact plans, capability evidence, virtual models and routing
decisions, memory records and provider capabilities, extension manifests and
runner descriptors. Start public virtual model design with
[#4379](https://github.com/Hal0ai/hal0/issues/4379). Assign one integration
owner for shared schemas, route registration, generated clients, installer
defaults and state migrations. Update existing ADRs where behavior changes.

## Parallel implementation waves

| Lane | Start here | Deliverable and acceptance gate |
| --- | --- | --- |
| Model Hub | [Registry](src/hal0/registry), [model metadata](src/hal0/model_meta), [ComfyUI](src/hal0/comfyui), [slot fit](src/hal0/slots/model_fit.py), [#4382](https://github.com/Hal0ai/hal0/issues/4382) | Add a discovery layer above the installed registry. Start with Hugging Face, then add ModelScope and a pinned, license-reviewed Lemonade import. Normalize capability evidence and show family, variant, quantization, dependencies and estimated fit. Verify resume, cancellation, disk preflight, digest failure and deduplication before registering artifacts. |
| Routing and residency | [Dispatcher](src/hal0/dispatcher), [slot manager](src/hal0/slots/manager.py), [#4386](https://github.com/Hal0ai/hal0/issues/4386), [#4385](https://github.com/Hal0ai/hal0/issues/4385) | Expose opt-in virtual IDs through the existing OpenAI-compatible surface. Filter by locality, credentials, capability, context fit and availability before any classifier ranks targets. Emit a route trace and support explicit model lock. Benchmark sticky routing and bounded warm helpers. Unavailable NPU falls back within policy and active workloads keep their admission protection. Unknown concrete IDs retain their typed error. |
| Omni | [Omni router](src/hal0/omni_router), [#4381](https://github.com/Hal0ai/hal0/issues/4381), [#4349](https://github.com/Hal0ai/hal0/issues/4349) | Validate declarative tool collections and their dependencies. Stream through multiple tool turns, propagate cancellation and re-enter dispatcher admission for every inference call. Run against missing and renamed slots and mixed text, vision, image and speech fixtures. |
| Native Brain | [Brain route](src/hal0/api/routes/brain.py), [chat service](src/hal0/brain/chat.py), [dashboard](ui/src/dash) | Keep the compact chat entrance and add a full workspace with conversations, attachments, model selection and route/tool status. Use the existing authorization and approval flows. Verify that a fresh installation can complete a local conversation and stream a tool turn without Open WebUI. |
| Memory | [Provider interface](src/hal0/memory/provider.py), [pgvector provider](src/hal0/memory/pgvector_provider.py), [Hindsight adapter](src/hal0/memory/hindsight_provider.py), [ADR-0058](docs/adr/0058-memory-v3-one-surface-guarded-embedder.md), [ADR-0062](docs/adr/0062-memory-identity-from-a-credential.md) | Build on the existing providers. Give canonical records stable IDs, provenance, namespace and ACLs. Treat embeddings as rebuildable pgvector indexes. Add portable JSONL export/import, a readable Markdown projection, an idempotent outbox with tombstones and a separate path for provider-derived facts. Start with Hindsight. Verify export to a fresh store, provider disconnect, retry and restore from a native snapshot. Decide bundled versus lazy PostgreSQL after footprint and upgrade measurements. Capture is opt-in on clean installs. |
| Extension Store | [Components](src/hal0/components), [services UI](ui/src/dash/services.jsx), [updater](src/hal0/updater), [#4384](https://github.com/Hal0ai/hal0/issues/4384), [#3391](https://github.com/Hal0ai/hal0/issues/3391) | Publish a versioned, independently updated catalog. Separate install, connect, health, update, re-bootstrap, disconnect and remove. Reuse service cards and expose installed, connected and degraded states. Reconcile pinned Hal0-managed pods with supported externally managed installs in the extension ADR. Ship reference integrations for Hindsight, Hermes, OpenCode and Oh My Pi. Carry Open WebUI and ComfyUI through the existing catalog work in [#4036](https://github.com/Hal0ai/hal0/issues/4036). Verify isolated credentials, idempotent bootstrap, update and rollback with user data intact. |
| Runners and compatibility | [Runners](src/hal0/runners), [providers](src/hal0/providers), [#4383](https://github.com/Hal0ai/hal0/issues/4383), [#4380](https://github.com/Hal0ai/hal0/issues/4380) | Declare launch, formats, capabilities, health, metrics, digest and exclusivity in runner descriptors. Test optional Gufo under [#3994](https://github.com/Hal0ai/hal0/issues/3994) with matched quantization, hardware, context and decoding. Apply the same dispatcher and admission rules to compatibility adapters. |

### Integration order

1. Land the shared contract fixtures and ownership decisions. Review the
   virtual-ID ADR before exposing any new public model identifier.
2. Run catalog adapters, deterministic routing, extension runtime and memory
   storage in separate branches. Capability normalization feeds both Model Hub
   and routing. NPU helper work starts after the admission contract is agreed.
3. Build artifact resolution and fit evidence against catalog fixtures, Omni
   against virtual model fixtures and Brain against API fixtures. Split
   extension adapters by application and bring Hindsight up against the memory
   outbox and restore contract.
4. Integrate using one owner per shared seam. Preserve plain OpenAI-compatible
   calls, concrete model selection, credential scopes and admission behavior.
   Record owed hardware proof in the release tracker.
5. Rehearse clean install, representative supported 1.x upgrades and rollback.
   Keep older state fixtures for import tests, even where the in-place upgrade
   floor has risen.

## What makes 2.0 ready

- A clean Strix Halo install discovers a model family, explains known or
  unknown fit, pulls the required artifacts and completes a routed Brain
  conversation. Stream an Omni request across tool turns and verify local-only
  policy even when an upstream is configured.
- Verify helper fallback under pressure and record first-token latency, queue
  depth, peak residency and reloads against a matched baseline.
- Enable Memory Core, retain and recall with scoped credentials, export and
  import canonical records, switch Hindsight off and restore its native
  snapshot. Account for deletions and provider-derived records.
- Install, connect and independently update the initial coding agents. Verify
  provider and MCP wiring with least-privilege credentials after re-bootstrap.
- New installs provision the core and essential slots. Upgrades discover
  existing integrations and preserve enabled state, credentials, sessions and
  data. Verify a failed update rolls back before changing defaults.
- Keep embeddable runtimes, simultaneous advanced memory providers, a broad
  marketplace, wider generation modalities and exhaustive client dialect
  parity outside the 2.0 gate.

For release tracking, use [CONTRIBUTING.md](CONTRIBUTING.md#planning-a-release)
and the linked epics. Record candidate scope in the tracker before moving work
between release milestones.
