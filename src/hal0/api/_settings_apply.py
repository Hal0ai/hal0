"""Typed apply-plan registry for hal0 settings (issue #552).

Per-key immediate-vs-deferred taxonomy for the whole settings surface.
The UI needs to know what will happen on save before the user commits —
"live", "⟳ restart <service>", or "⚠ manual restart" — so it can render
the right badge and gate the confirm affordance.

Slot-affecting keys map to ``service-restart`` with the symbolic
``slots`` service: the affected slot units (``hal0-slot@<name>``) need
a restart to observe the new value (the unit re-renders from config on
load).

The registry covers the hal0 ``Hal0Config`` fields the operator
edits through Settings. Each key is annotated with the
``apply_class`` + ``services`` it affects; ``apply_plan()`` partitions
a set of touched keys into the three buckets the UI renders.

Apply-class semantics
---------------------

``immediate``
  The value is observed by the running service the next time it
  consults the config (e.g. on the next event, request, or refresh).
  No restart required.

``service-restart``
  The service must be bounced (``systemctl restart <name>``) — or
  re-loaded by the platform — to pick up the new value. The list of
  services is the *minimum* bounce set; hal0-api restart may be
  needed alongside, depending on what the value controls.

``manual-restart``
  The value can't be applied without a manual operator action beyond
  ``systemctl restart`` (port changes that would clash with the live
  listener, a schema bump that requires a migrator run, etc.). The
  confirm dialog MUST appear on save; the UI gates the save affordance
  on this.
"""

from __future__ import annotations

from typing import NotRequired, TypedDict

# Apply-class enum. Kept as plain string literals so JSON round-trips
# without an extra enum adapter and the type checker accepts the
# union at every registry site.
APPLY_CLASSES: tuple[str, ...] = ("immediate", "service-restart", "manual-restart")
SERVICE_SLOTS: str = "slots"
SERVICE_HAL0_API: str = "hal0-api"

# ── hal0.toml Hal0Config fields ──────────────────────────────────────────────
#
# Mapping rules:
#   * ``[telemetry].{enabled,channel}``    → immediate (read on each save +
#                                            event bus emit; the channel
#                                            picker hot-reloads on next
#                                            check).
#   * ``[dispatcher].*``                    → immediate (dispatcher reads
#                                            these on each call).
#   * ``[slots].max_slots``                 → service-restart[hal0-api]
#                                            (SlotManager holds the count
#                                            in-memory; a new bound needs
#                                            a process bounce).
#   * ``[slots].port_range_*``              → manual-restart (existing slot
#                                            listeners would clash with the
#                                            new pool; require a clean
#                                            restart with the new range).
#   * ``[models].roots``                    → service-restart[hal0-api]
#                                            (auto-scan runs on startup).
#   * ``[models].auto_scan_on_start``       → immediate (the flag is read
#                                            at next scan; not yet
#                                            consulted, so safe).
#   * ``[models].file_extensions``          → service-restart[hal0-api]
#                                            (scanner iterates extensions
#                                            from the loaded config).
#   * ``[models].{store,pull_root}``        → service-restart[slots]
#                                            (the slot containers mount
#                                            the store path; the dedicated
#                                            /api/settings/models/store
#                                            endpoint handles the migrate
#                                            plumbing, but the generic PUT
#                                            still tags the class so the
#                                            UI renders the right badge).
#   * ``[memory.models].{embeddings_provider, → manual-restart (#3518: the
#     embeddings_model}``                    embedder belongs to the store.
#                                            The engine environment is
#                                            rendered from the store's
#                                            embedder record, not these keys,
#                                            so a save is kept in hal0.toml
#                                            and changes nothing the engine
#                                            runs; only re-embedding the
#                                            store moves it. Swapping either
#                                            under stored vectors degrades
#                                            recall with no error. The rows
#                                            carry a ``note`` saying so,
#                                            because "restart" is not what
#                                            applies them).
#   * ``[memory.embedding].{rerank_*}``     → immediate (consumed on each
#                                            ``memory_search`` call).
#   * ``[memory.graph].{enabled,extraction_slot}`` → immediate (ADR-0023: the
#                                            /api/memory/graph PUT handler owns
#                                            the drop-in write + hindsight-api
#                                            restart; the registry only tags the
#                                            keys as valid).
#   * ``[meta].schema_version``             → manual-restart (migrations
#                                            run on next hal0-api boot
#                                            after the value is bumped).
#   * ``[security].{require_auth,          → immediate (api/auth.py reads
#     trust_forwarded_for}``                  both live off hal0.toml, cached
#                                            on (path, mtime) — a Settings
#                                            save bumps the mtime so the very
#                                            next request picks it up, no
#                                            restart needed).
#   * ``[network].{public_url,              → immediate (allowed_origins() in
#     extra_origins}``                        api/agents/_auth.py reads both
#                                            live off hal0.toml, cached on the
#                                            file's mtime, inode and size,
#                                            #2382).
#   * ``[network].comfyui_listen``          → service-restart[slots] (baked
#                                            into the img slot's rendered
#                                            bind, ADR-0041).
#   * ``[slots].network_mode``              → service-restart[slots] (same

#                                            "baked into the rendered
#                                            quadlet unit" pattern as
#                                            publish_host — existing slot
#                                            units must be restarted to
#                                            observe a new podman network
#                                            mode).
#   * ``[slots].{preload_evict_enabled,    → service-restart[hal0-api]
#     preload_evict_headroom_mb}``           (constructor args to
#                                            SlotManager, built once at
#                                            create_app time).
#   * ``[dispatcher].direct_read_timeout_s`` → service-restart[hal0-api]
#                                            (threaded into the dispatcher
#                                            Router at create_app time,
#                                            same as the other two
#                                            dispatcher knobs above).
#   * ``[dispatcher].{stream_total_timeout_s, → service-restart[hal0-api]
#     stream_idle_timeout_s}``                (stall-guard bounds, same
#                                            create_app-time wiring).
#   * ``[memory].{bank,private_bank}``      → service-restart[hal0-api]
#                                            (constructor arg to
#                                            HindsightProvider, built once
#                                            at create_app time — same
#                                            pattern as memory.enabled /
#                                            memory.engine above).
#   * ``[realtime].*``                      → immediate (routes/realtime.py
#                                            reads ``app.state.hal0_config
#                                            .realtime`` fresh on every WS
#                                            connect; the settings PUT
#                                            refreshes app.state.hal0_config
#                                            in place, same as brain_chat.*
#                                            above — no restart needed).
#
# Nested field names are written dot-notation (``slots.max_slots``)
# because the registry is keyed off the path the PUT body uses. The
# ``_KEY_TO_ENTRY`` projection below expands each dotted entry into
# per-leaf entries so callers can pass either form.

#: The ``note`` on the two embedder rows (#3518). Their class is
#: ``manual-restart`` because that is the class for "a service restart will
#: not apply this", but no restart of any kind applies them either.
EMBEDDER_KEYS_NOTE = "saved; takes effect only through an embedder switch"

_HAL0_REGISTRY: dict[str, ApplyPlanEntry] = {
    # [telemetry]
    "telemetry.enabled": {"apply_class": "immediate", "services": []},
    "telemetry.channel": {"apply_class": "immediate", "services": []},
    # [updates] — read once by the post-start image-drift pass (#2096).
    "updates.auto_restart_image_drift": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # [dispatcher] — both knobs are threaded into the Dispatcher at
    # create_app time (timeout bounds the fanout, parallel_cap bounds its
    # concurrency), so a change lands on the next hal0-api restart.
    "dispatcher.prefetch_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "dispatcher.prefetch_parallel_cap": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # [slots] — max_slots (creation gate) and the port pool are read from
    # the LIVE config on every POST /api/slots, so they apply immediately.
    "slots.max_slots": {"apply_class": "immediate", "services": []},
    "slots.port_range_start": {"apply_class": "immediate", "services": []},
    "slots.port_range_end": {"apply_class": "immediate", "services": []},
    "slots.idle_timeout_s": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "slots.evict_pressure_mb": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    # publish_host is baked into each slot's rendered ExecStart --publish; the
    # unit re-renders from config on load, so the affected slot units must be
    # restarted to observe the new bind address.
    "slots.publish_host": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    # [models]
    "models.roots": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "models.auto_scan_on_start": {"apply_class": "immediate", "services": []},
    "models.file_extensions": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "models.store": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    "models.pull_root": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    # The NPU slot bind-mounts this dir; the unit re-renders (and the dir is
    # created) on the next slot load, so a restart of the slot picks it up.
    "models.flm_store": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    # [memory]
    # enabled + engine are both consumed once at create_app when the memory
    # provider is constructed (api/__init__.py) — a change only lands on
    # restart. enabled replaced the old HAL0_MEMORY_ENABLED env var.
    "memory.enabled": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "memory.engine": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    # [memory.embedding] — hindsight-era reranker knobs, all threaded into
    # Hal0Reranker at startup (memory/__init__.py), hence service-restart.
    "memory.embedding.rerank_fallback": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "memory.embedding.rerank_gateway_url": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "memory.embedding.rerank_model": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "memory.embedding.rerank_connect_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "memory.embedding.rerank_read_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # [memory.priority] — persisted immediately; scheduling is a later stage.
    "memory.priority.enabled": {"apply_class": "immediate", "services": []},
    "memory.priority.quiet_gap_s": {"apply_class": "immediate", "services": []},
    "memory.priority.max_defer_s": {"apply_class": "immediate", "services": []},
    # [memory.graph] — ADR-0023: extraction_slot + llm_timeout_s propagate to
    # hindsight-api via a systemd drop-in + restart (handled in the
    # /api/memory/graph PUT handler, which is the sole writer; the generic
    # PUT /api/settings REFUSES these keys with settings.use_memory_graph_route
    # so a persist-only write can never report an apply the daemon never saw).
    # Listed here so the schema-driven field registry still classifies them.
    "memory.graph.enabled": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_slot": {"apply_class": "immediate", "services": []},
    # #2919: the upstream model the hal0/memory alias resolves to — read by
    # the /v1 hot path from app.state.hal0_config, so a PUT applies at once.
    "memory.graph.extraction_model": {"apply_class": "immediate", "services": []},
    "memory.graph.llm_timeout_s": {"apply_class": "immediate", "services": []},
    # #1834 extraction limits: same drop-in + restart, same sole writer.
    "memory.graph.extraction_max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_max_tokens": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_llm_retries": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_task_retries": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_retry_backoff_s": {"apply_class": "immediate", "services": []},
    "memory.graph.extraction_worker_slots": {"apply_class": "immediate", "services": []},
    # #3700 worker-slot reservations: the same drop-in + restart, same writer.
    "memory.graph.retain_reserved_slots": {"apply_class": "immediate", "services": []},
    "memory.graph.consolidation_reserved_slots": {"apply_class": "immediate", "services": []},
    "memory.graph.refresh_reserved_slots": {"apply_class": "immediate", "services": []},
    # [memory.models] / [memory.decision] / [memory.lanes] — Hindsight 1.2
    # showcase. PUT /api/settings re-renders hindsight-api's showcase-lanes.conf
    # drop-in through the privileged seam and restarts the engine before it
    # responds (#3492, settings._apply_showcase_dropin) — so the save IS the
    # apply. A failed write/restart is reported in _hal0.showcase_dropin.
    # #3518: the two showcase keys a save does NOT apply. Provider and model
    # are one fact, the embedder, and the drop-in carries the pair the store
    # was built with (hal0.memory.embedder_record). The values wait in
    # hal0.toml until the store is re-embedded: manual-restart, the class for
    # "a service restart will not apply this", with a note that says what does.
    # On a box with no store the save does take effect, and PUT /api/settings
    # reports the key under ``immediate`` for that save.
    "memory.models.embeddings_provider": {
        "apply_class": "manual-restart",
        "services": [],
        "note": EMBEDDER_KEYS_NOTE,
    },
    "memory.models.embeddings_model": {
        "apply_class": "manual-restart",
        "services": [],
        "note": EMBEDDER_KEYS_NOTE,
    },
    "memory.models.reranker_provider": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_model": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_bucket_batching": {"apply_class": "immediate", "services": []},
    # #3717: reranker caps, local knobs and the remote-provider endpoint —
    # same showcase drop-in re-render + engine restart as the siblings above.
    "memory.models.reranker_max_candidates": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_max_candidates_low": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_max_candidates_mid": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_max_candidates_high": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_local_max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_local_batch_size": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_local_timeout_s": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_base_url": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_api_model": {"apply_class": "immediate", "services": []},
    "memory.models.reranker_timeout_s": {"apply_class": "immediate", "services": []},
    "memory.decision.enabled": {"apply_class": "immediate", "services": []},
    "memory.decision.provider": {"apply_class": "immediate", "services": []},
    "memory.decision.model": {"apply_class": "immediate", "services": []},
    "memory.decision.threads": {"apply_class": "immediate", "services": []},
    "memory.decision.max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.decision.max_request_tokens": {"apply_class": "immediate", "services": []},
    "memory.decision.timeout_s": {"apply_class": "immediate", "services": []},
    "memory.decision.port": {"apply_class": "immediate", "services": []},
    "memory.decision.base_url": {"apply_class": "immediate", "services": []},
    "memory.lanes.llm_max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.lanes.timeout_s": {"apply_class": "immediate", "services": []},
    "memory.lanes.reasoning_effort": {"apply_class": "immediate", "services": []},
    "memory.lanes.strict_schema": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.virtual_model": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.timeout_s": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.reasoning_effort": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.strict_schema": {"apply_class": "immediate", "services": []},
    "memory.lanes.retain.max_completion_tokens": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.virtual_model": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.timeout_s": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.reasoning_effort": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.consolidation.strict_schema": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.batch_size": {"apply_class": "immediate", "services": []},
    "memory.lanes.consolidation.max_completion_tokens": {
        "apply_class": "immediate",
        "services": [],
    },
    "memory.lanes.reflect.max_concurrent": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.virtual_model": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.timeout_s": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.reasoning_effort": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.strict_schema": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.max_completion_tokens": {"apply_class": "immediate", "services": []},
    "memory.lanes.reflect.wall_timeout_s": {"apply_class": "immediate", "services": []},
    "memory.lanes.mental_model_refresh.max_concurrent": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.mental_model_refresh.virtual_model": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.mental_model_refresh.timeout_s": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.mental_model_refresh.reasoning_effort": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.mental_model_refresh.strict_schema": {
        "apply_class": "manual-restart",
        "services": [],
    },
    "memory.lanes.mental_model_refresh.max_completion_tokens": {
        "apply_class": "manual-restart",
        "services": [],
    },
    # [memory.console] + memory.public_url — read per request by
    # GET /api/memory/agents (console_url, install one-liner): immediate.
    # Installing/running the console service itself is the installer's job.
    "memory.console.enabled": {"apply_class": "immediate", "services": []},
    "memory.console.port": {"apply_class": "immediate", "services": []},
    "memory.console.bind": {"apply_class": "immediate", "services": []},
    "memory.public_url": {"apply_class": "immediate", "services": []},
    # [activity] — the AuditStore is constructed once at create_app
    # (api/__init__.py); retention/max_rows/enabled land on restart.
    "activity.enabled": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "activity.retention_days": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "activity.max_rows": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    # [brain_chat] — every key is read live per chat turn via
    # board_chat._brain_chat_config() off app.state.hal0_config, which the
    # settings PUT refreshes in place, so all of them apply immediately.
    "brain_chat.enabled": {"apply_class": "immediate", "services": []},
    "brain_chat.read_only": {"apply_class": "immediate", "services": []},
    "brain_chat.model": {"apply_class": "immediate", "services": []},
    # Was missing, so a settings PUT touching it came back badged "unknown key"
    # even though BrainChatConfig has declared it since spec-p3-brain §5a.
    "brain_chat.tool_model": {"apply_class": "immediate", "services": []},
    "brain_chat.max_rounds": {"apply_class": "immediate", "services": []},
    "brain_chat.completion_timeout_s": {"apply_class": "immediate", "services": []},
    # [meta]
    "meta.schema_version": {"apply_class": "manual-restart", "services": []},
    # [security] — both toggles are read live off hal0.toml with an
    # (path, mtime) cache in api/auth.py; a Settings save rewrites the
    # file (bumping mtime), so the very next request observes the change.
    "security.require_auth": {"apply_class": "immediate", "services": []},
    "security.trust_forwarded_for": {"apply_class": "immediate", "services": []},
    # [network] — merged into the browser-origin allowlist by
    # api/agents/_auth.allowed_origins(), read live off hal0.toml (cached on
    # the file's mtime, inode and size), so the next request sees the change
    # (#2382).
    "network.public_url": {"apply_class": "immediate", "services": []},
    "network.extra_origins": {"apply_class": "immediate", "services": []},
    # The companion apps' addresses behind a reverse proxy (#4185): link
    # targets read live by services/public_url.declared_public_url(), cached
    # on the same file key, so the next request sees a save.
    "network.openwebui_public_url": {"apply_class": "immediate", "services": []},
    "network.comfyui_public_url": {"apply_class": "immediate", "services": []},
    "network.hermes_public_url": {"apply_class": "immediate", "services": []},
    # comfyui_listen is baked into the img slot's rendered Exec= bind (the
    # host-net fence leaves ``--listen 0.0.0.0`` alone only when the plan says
    # lan_bind, ADR-0041), so the slot must restart to observe it. The mDNS
    # eligibility and /api/config/urls read it live.
    "network.comfyui_listen": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    # [bridge] (ADR-0043) — enabled decides at create_app time whether the
    # bridge MCP server is mounted and /api/bridge/* answers; the three limits
    # are consulted per start request, question or maintenance pass, so they
    # apply immediately.
    "bridge.enabled": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "bridge.max_concurrent_runs_per_client": {"apply_class": "immediate", "services": []},
    "bridge.run_retention_days": {"apply_class": "immediate", "services": []},
    "bridge.clarify_timeout_s": {"apply_class": "immediate", "services": []},
    # [openwebui] — read per /v1 request off app.state.hal0_config, which the
    # settings PUT refreshes in place.
    "openwebui.hermes_session_from_chat_id": {"apply_class": "immediate", "services": []},
    # [slots] — network_mode is baked into each slot's rendered quadlet
    # unit the same way publish_host is; preload_evict_* are SlotManager
    # constructor args fixed at create_app time.
    "slots.network_mode": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    # Per-runner-family default-image overrides are read by
    # _resolve_image_ref when a slot's container spec is rendered; a change
    # only affects the next slot (re)start, same as network_mode/publish_host.
    "slots.default_images": {"apply_class": "service-restart", "services": [SERVICE_SLOTS]},
    "slots.preload_evict_enabled": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "slots.preload_evict_headroom_mb": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # Read once when SlotManager is constructed (api/__init__.py), so a
    # change needs the API process to come back up.
    "slots.fabric_clock_guard": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # Same create_app-time SlotManager constructor arg (#3724).
    "slots.port_dnat_auto_repair": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # [dispatcher] — same create_app-time wiring as the other two entries.
    "dispatcher.direct_read_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "dispatcher.stream_total_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "dispatcher.stream_idle_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # ADR-0056 serial admission: the Router takes the wait bound as a
    # constructor arg at create_app time (/v1/systemone reads the live value,
    # but the chat path does not), so it lands on the next hal0-api restart.
    "dispatcher.admission_wait_timeout_s": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # Read from the live config on every dispatched request (#4017).
    "dispatcher.unknown_model": {"apply_class": "immediate", "services": []},
    # [memory] — HindsightProvider constructor arg, built once at boot.
    "memory.private_bank": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "memory.bank": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    # [memory.projects] — the project registry is also a HindsightProvider
    # constructor arg (provider_from_config); the doctor row reads hal0.toml.
    "memory.projects.aliases": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    "memory.projects.deny": {"apply_class": "service-restart", "services": [SERVICE_HAL0_API]},
    "memory.projects.registered": {
        "apply_class": "service-restart",
        "services": [SERVICE_HAL0_API],
    },
    # [memory.compat] — read off app.state.hal0_config on every request to the
    # engine-compatible endpoint (routes/memory_compat.py, ``_settings``),
    # which the settings PUT refreshes in place.
    "memory.compat.shared_document_prefixes": {"apply_class": "immediate", "services": []},
    "memory.compat.max_concurrent_reflects": {"apply_class": "immediate", "services": []},
    "memory.compat.max_concurrent_recalls": {"apply_class": "immediate", "services": []},
    "memory.compat.max_outstanding_operations": {"apply_class": "immediate", "services": []},
    "memory.compat.max_outstanding_bytes": {"apply_class": "immediate", "services": []},
    "memory.compat.max_item_bytes": {"apply_class": "immediate", "services": []},
    "memory.compat.gitlog_min_interval_s": {"apply_class": "immediate", "services": []},
    # [memory.refresh] — ADR-0060. A save that changes one of these starts the
    # refresh-policy reconciler in hal0-api (routes/settings.py), which writes
    # the page triggers and bank config to the engine; the consolidation
    # schedule is read off app.state.hal0_config on every tick.
    "memory.refresh.pages": {"apply_class": "immediate", "services": []},
    "memory.refresh.schedule": {"apply_class": "immediate", "services": []},
    "memory.refresh.min_interval_s": {"apply_class": "immediate", "services": []},
    "memory.refresh.consolidation": {"apply_class": "immediate", "services": []},
    "memory.refresh.consolidation_schedule": {"apply_class": "immediate", "services": []},
    # [realtime] — every key is read live off app.state.hal0_config.realtime
    # on each WS connect (routes/realtime.py), which the settings PUT
    # refreshes in place, so all of them apply immediately.
    "realtime.enabled": {"apply_class": "immediate", "services": []},
    "realtime.sample_rate": {"apply_class": "immediate", "services": []},
    "realtime.default_model": {"apply_class": "immediate", "services": []},
    "realtime.stt_model": {"apply_class": "immediate", "services": []},
    "realtime.tts_model": {"apply_class": "immediate", "services": []},
    "realtime.tts_voice": {"apply_class": "immediate", "services": []},
    "realtime.vad_energy_threshold": {"apply_class": "immediate", "services": []},
    "realtime.vad_silence_ms": {"apply_class": "immediate", "services": []},
    "realtime.vad_min_speech_ms": {"apply_class": "immediate", "services": []},
    "realtime.vad_window_ms": {"apply_class": "immediate", "services": []},
    "realtime.frame_ms": {"apply_class": "immediate", "services": []},
    "realtime.approval_wait_s": {"apply_class": "immediate", "services": []},
    "realtime.max_buffer_seconds": {"apply_class": "immediate", "services": []},
}


# The single source of truth. Read-only by convention — callers must go
# through :func:`apply_plan` or :func:`get_registry` to inspect.
REGISTRY: dict[str, ApplyPlanEntry] = {
    **_HAL0_REGISTRY,
}


class ApplyPlanEntry(TypedDict):
    """One row of the apply plan.

    ``apply_class`` is one of :data:`APPLY_CLASSES`. ``services`` lists
    the services a ``service-restart`` entry needs bounced; the list
    is empty for ``immediate`` and ``manual-restart`` (those have no
    platform-level restart the operator can fire). ``note`` is optional:
    one line for a row whose class name does not say what applies it.
    It rides along wherever the row does (``GET /api/settings/apply-plan``,
    the settings field list, a changeset entry) and only when set.
    """

    apply_class: str
    services: list[str]
    note: NotRequired[str]


class ApplyPlanResult(TypedDict, total=False):
    """The partition :func:`apply_plan` returns.

    All four lists/dicts are sorted deterministically so the response
    shape is stable for both the dashboard and snapshot tests.
    ``unknown`` is non-empty when the caller passed keys the registry
    doesn't know about — typically a typo or a brand-new field whose
    apply class hasn't been decided yet. The route surfaces the list
    verbatim; the UI can render an informational chip rather than
    guess at the class.
    """

    immediate: list[str]
    service_restart: dict[str, list[str]]
    manual_restart: list[str]
    unknown: list[str]


def get_registry() -> dict[str, ApplyPlanEntry]:
    """Return a copy of the registry keyed by settings path.

    The dashboard's Settings view fetches this once on mount so each
    row can render the right apply badge without a per-save server
    round-trip. Returns a fresh dict so callers can mutate without
    corrupting the module-level constant.
    """
    out: dict[str, ApplyPlanEntry] = {}
    for k, v in REGISTRY.items():
        row: ApplyPlanEntry = {"apply_class": v["apply_class"], "services": list(v["services"])}
        if "note" in v:
            row["note"] = v["note"]
        out[k] = row
    return out


def apply_plan(touched_keys: list[str] | tuple[str, ...]) -> ApplyPlanResult:
    """Partition a set of touched keys into the three apply classes.

    Args:
        touched_keys: Setting paths the caller is about to write, in
            the dotted hal0 form (``slots.max_slots``).

    Returns:
        An :class:`ApplyPlanResult` with the keys split into
        ``immediate`` (no restart), ``service_restart`` (one entry per
        affected service, mapping to the keys that need that service
        bounced), ``manual_restart`` (operator action required), and
        ``unknown`` (keys the registry has no class for).

    Examples:
        >>> apply_plan(["models.store"])
        {'immediate': [], 'service_restart': {'slots': ['models.store']}, 'manual_restart': [], 'unknown': []}

        >>> apply_plan(["slots.port_range_start"])
        {'immediate': [], 'service_restart': {}, 'manual_restart': ['slots.port_range_start'], 'unknown': []}
    """
    immediate: list[str] = []
    by_service: dict[str, list[str]] = {}
    manual: list[str] = []
    unknown: list[str] = []

    for key in touched_keys:
        entry = REGISTRY.get(key)
        if entry is None:
            unknown.append(key)
            continue
        cls = entry["apply_class"]
        services = entry.get("services") or []
        if cls == "immediate":
            immediate.append(key)
        elif cls == "service-restart":
            for svc in services:
                by_service.setdefault(svc, []).append(key)
        elif cls == "manual-restart":
            manual.append(key)
        else:
            # Defensive: an unrecognised class shouldn't appear because
            # the registry is built from a closed enum, but if a
            # future entry slips through we surface it as unknown
            # rather than silently dropping it.
            unknown.append(key)

    return {
        "immediate": sorted(immediate),
        "service_restart": {svc: sorted(ks) for svc, ks in sorted(by_service.items())},
        "manual_restart": sorted(manual),
        "unknown": sorted(unknown),
    }


__all__ = [
    "APPLY_CLASSES",
    "EMBEDDER_KEYS_NOTE",
    "REGISTRY",
    "SERVICE_HAL0_API",
    "SERVICE_SLOTS",
    "ApplyPlanEntry",
    "ApplyPlanResult",
    "apply_plan",
    "get_registry",
]
