"""Tests for the settings apply-plan registry + endpoint (issue #552).

The registry declares a per-key immediate-vs-deferred taxonomy for the
whole settings surface. The registry + the GET endpoint are the single
source of truth the UI's ``settings.jsx`` fetches once on mount to
render per-row effect badges (live / ⟳ restart <service> / ⚠ manual
restart).

Coverage:

  * Registry entries — every known key maps to the expected
    ``{apply_class, services}`` shape. Slot-affecting keys
    (``models.store`` / ``models.pull_root``) map to ``service-restart``
    on the symbolic ``slots`` service.

  * :func:`apply_plan` partition — a list of touched keys splits
    deterministically into ``immediate`` / ``service_restart`` /
    ``manual_restart`` / ``unknown`` buckets, sorted, and the
    service→keys map is alphabetised so two calls with the same
    input return byte-identical results.

  * :func:`get_registry` — returns a defensive copy so callers can
    mutate without corrupting the module-level constant.

  * ``GET /api/settings/apply-plan`` — returns the full registry
    shape so the dashboard can render badges without a per-save
    round-trip. ``PUT /api/settings`` response carries
    ``_hal0.apply_plan`` so the success toast can show the precise
    effect split for just the keys that were touched (#545).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.api._settings_apply import (
    APPLY_CLASSES,
    REGISTRY,
    SERVICE_HAL0_API,
    SERVICE_SLOTS,
    apply_plan,
    get_registry,
)

# ── registry shape ────────────────────────────────────────────────────


def test_registry_declares_three_apply_classes() -> None:
    """The closed enum never gains a fourth class without a deliberate
    registry upgrade — tests pin the surface."""
    assert APPLY_CLASSES == ("immediate", "service-restart", "manual-restart")


@pytest.mark.parametrize(
    "key, expected_class, expected_services",
    [
        # [memory.priority] — saved immediately; scheduling follows in H0-196.
        ("memory.priority.enabled", "immediate", []),
        ("memory.priority.quiet_gap_s", "immediate", []),
        ("memory.priority.max_defer_s", "immediate", []),
        # [telemetry]
        ("telemetry.enabled", "immediate", []),
        ("telemetry.channel", "immediate", []),
        # [dispatcher] — both knobs are threaded into the Dispatcher at
        # create_app time; a change lands on the next hal0-api restart.
        ("dispatcher.prefetch_timeout_s", "service-restart", [SERVICE_HAL0_API]),
        ("dispatcher.prefetch_parallel_cap", "service-restart", [SERVICE_HAL0_API]),
        # [slots] — max_slots + the port pool are read from the live config
        # on every POST /api/slots, so they apply immediately.
        ("slots.max_slots", "immediate", []),
        ("slots.port_range_start", "immediate", []),
        ("slots.port_range_end", "immediate", []),
        ("slots.idle_timeout_s", "service-restart", [SERVICE_HAL0_API]),
        ("slots.evict_pressure_mb", "service-restart", [SERVICE_HAL0_API]),
        # publish_host is baked into each slot's rendered --publish; the slot
        # units must be restarted to re-render with the new bind address.
        ("slots.publish_host", "service-restart", [SERVICE_SLOTS]),
        # [models]
        ("models.roots", "service-restart", [SERVICE_HAL0_API]),
        ("models.auto_scan_on_start", "immediate", []),
        ("models.file_extensions", "service-restart", [SERVICE_HAL0_API]),
        ("models.store", "service-restart", [SERVICE_SLOTS]),
        ("models.pull_root", "service-restart", [SERVICE_SLOTS]),
        # [memory] — engine is consumed once when the provider is built at
        # create_app; the rerank timeouts feed Hal0Reranker at startup.
        ("memory.engine", "service-restart", [SERVICE_HAL0_API]),
        # [memory.embedding] — hindsight-era reranker knobs (the cognee-era
        # keys were deleted from the schema with the cognee wrapper).
        ("memory.embedding.rerank_fallback", "service-restart", [SERVICE_HAL0_API]),
        ("memory.embedding.rerank_gateway_url", "service-restart", [SERVICE_HAL0_API]),
        ("memory.embedding.rerank_model", "service-restart", [SERVICE_HAL0_API]),
        ("memory.embedding.rerank_connect_timeout_s", "service-restart", [SERVICE_HAL0_API]),
        ("memory.embedding.rerank_read_timeout_s", "service-restart", [SERVICE_HAL0_API]),
        # [memory.graph] — ADR-0023: route/upstream replaced by extraction_slot
        ("memory.graph.enabled", "immediate", []),
        ("memory.graph.extraction_slot", "immediate", []),
        ("memory.graph.extraction_model", "immediate", []),
        ("memory.graph.llm_timeout_s", "immediate", []),
        # [memory.lanes] — rendered into the engine drop-in on apply (#3758, #3759).
        ("memory.lanes.llm_max_concurrent", "immediate", []),
        ("memory.lanes.reflect.wall_timeout_s", "immediate", []),
        ("memory.lanes.consolidation.batch_size", "immediate", []),
        # [updates] — read once by the post-start image-drift pass (#2096).
        ("updates.auto_restart_image_drift", "service-restart", [SERVICE_HAL0_API]),
        # [activity] — AuditStore is constructed once at create_app.
        ("activity.enabled", "service-restart", [SERVICE_HAL0_API]),
        ("activity.retention_days", "service-restart", [SERVICE_HAL0_API]),
        ("activity.max_rows", "service-restart", [SERVICE_HAL0_API]),
        # [meta]
        ("meta.schema_version", "manual-restart", []),
        # [security] — both read live off hal0.toml, (path, mtime)-cached
        # in api/auth.py; a Settings save bumps mtime so the next request
        # picks it up.
        ("security.require_auth", "immediate", []),
        ("security.trust_forwarded_for", "immediate", []),
        # [slots] — network_mode is baked into the rendered quadlet unit
        # like publish_host; preload_evict_* are SlotManager constructor
        # args fixed at create_app time.
        ("slots.network_mode", "service-restart", [SERVICE_SLOTS]),
        ("slots.default_images", "service-restart", [SERVICE_SLOTS]),
        ("slots.preload_evict_enabled", "service-restart", [SERVICE_HAL0_API]),
        ("slots.preload_evict_headroom_mb", "service-restart", [SERVICE_HAL0_API]),
        # #3724: SlotManager constructor arg, fixed at create_app time.
        ("slots.port_dnat_auto_repair", "service-restart", [SERVICE_HAL0_API]),
        # [dispatcher] — same create_app-time wiring as the other two knobs.
        ("dispatcher.direct_read_timeout_s", "service-restart", [SERVICE_HAL0_API]),
        # [memory] — HindsightProvider constructor arg, built once at boot.
        ("memory.private_bank", "service-restart", [SERVICE_HAL0_API]),
        ("memory.bank", "service-restart", [SERVICE_HAL0_API]),
        # [realtime] — read live off app.state.hal0_config.realtime on
        # every WS connect; the settings PUT refreshes app.state in place.
        ("realtime.enabled", "immediate", []),
        ("realtime.sample_rate", "immediate", []),
        ("realtime.default_model", "immediate", []),
        ("realtime.stt_model", "immediate", []),
        ("realtime.tts_model", "immediate", []),
        ("realtime.tts_voice", "immediate", []),
        ("realtime.vad_energy_threshold", "immediate", []),
        ("realtime.vad_silence_ms", "immediate", []),
        ("realtime.vad_min_speech_ms", "immediate", []),
        ("realtime.vad_window_ms", "immediate", []),
        ("realtime.frame_ms", "immediate", []),
        ("realtime.approval_wait_s", "immediate", []),
        ("realtime.max_buffer_seconds", "immediate", []),
    ],
)
def test_registry_hal0_keys_have_expected_class(
    key: str, expected_class: str, expected_services: list[str]
) -> None:
    """Every dotted hal0 ``Hal0Config`` path is annotated with the
    class the operator-facing settings form will surface. If a new
    field lands in ``Hal0Config`` without a registry entry, this
    parametrised list is where to add the assertion first — the UI
    badge for that key is the user-facing consequence."""
    entry = REGISTRY.get(key)
    assert entry is not None, f"hal0 key {key!r} missing from registry"
    assert entry["apply_class"] == expected_class, key
    assert list(entry["services"]) == expected_services, key


def test_registry_store_keys_target_slots_service() -> None:
    """The slot containers mount the model-store path — a store change
    needs the slot units bounced, which the registry encodes as
    ``service-restart`` on the symbolic ``slots`` service. A drift
    here would render the wrong badge next to the storage picker."""
    for key in ("models.store", "models.pull_root"):
        entry = REGISTRY.get(key)
        assert entry is not None, f"key {key!r} missing from registry"
        assert entry["apply_class"] == "service-restart", key
        assert entry["services"] == [SERVICE_SLOTS], key


def test_registry_service_restart_entries_have_at_least_one_service() -> None:
    """A ``service-restart`` with an empty services list is a bug —
    it would render as "⟳ restart" with no service name, which is
    not actionable. The parametrised tests above pin the service for
    each entry; this is the catch-all so a future addition can't
    sneak through with ``services: []``."""
    for key, entry in REGISTRY.items():
        if entry["apply_class"] == "service-restart":
            assert entry["services"], f"service-restart key {key!r} has no services"


def test_registry_manual_restart_entries_have_no_services() -> None:
    """``manual-restart`` means *operator* action, not a service
    bounce — the services list is empty by design. A non-empty list
    here would render a misleading "⟳ restart <service>" badge
    next to a port-change warning."""
    for key, entry in REGISTRY.items():
        if entry["apply_class"] == "manual-restart":
            assert entry["services"] == [], f"manual-restart key {key!r} should have empty services"


def test_registry_immediate_entries_have_no_services() -> None:
    """Symmetric to manual-restart — ``immediate`` keys take effect
    on the next consult, no service bounce needed."""
    for key, entry in REGISTRY.items():
        if entry["apply_class"] == "immediate":
            assert entry["services"] == [], f"immediate key {key!r} should have empty services"


def test_registry_every_entry_uses_a_known_apply_class() -> None:
    """Every registry row carries one of the three declared classes —
    a typo'd class would fall through ``apply_plan`` into the
    ``unknown`` bucket and badge wrong in the UI."""
    for key, entry in REGISTRY.items():
        assert entry["apply_class"] in APPLY_CLASSES, key


# ── apply_plan partition ─────────────────────────────────────────────


def test_apply_plan_partitions_immediate_service_and_manual() -> None:
    """A heterogeneous input lands in the right three buckets. The
    partition is the response shape the UI's success toast
    renders — a regression here would silently mis-label keys."""
    plan = apply_plan(
        [
            "telemetry.enabled",  # immediate
            "models.store",  # service-restart[slots]
            "slots.idle_timeout_s",  # service-restart[hal0-api]
            "meta.schema_version",  # manual-restart
        ]
    )
    assert plan["immediate"] == ["telemetry.enabled"]
    assert plan["service_restart"] == {
        SERVICE_SLOTS: ["models.store"],
        SERVICE_HAL0_API: ["slots.idle_timeout_s"],
    }
    assert plan["manual_restart"] == ["meta.schema_version"]
    assert plan["unknown"] == []


def test_apply_plan_unknown_keys_segregated() -> None:
    """Keys the registry has no class for land in ``unknown`` rather
    than being silently dropped or guessed. The UI renders an
    informational chip for them; the route surfaces the list
    verbatim so a future schema change can't lose a key
    invisibly."""
    plan = apply_plan(["telemetry.enabled", "not_a_real_key", "another_typo"])
    assert plan["immediate"] == ["telemetry.enabled"]
    assert plan["service_restart"] == {}
    assert plan["manual_restart"] == []
    assert plan["unknown"] == ["another_typo", "not_a_real_key"]


def test_apply_plan_output_is_deterministically_sorted() -> None:
    """Two calls with the same input (different ordering) return
    byte-identical results — the response shape is the wire
    contract and the snapshot tests depend on it."""
    a = apply_plan(["slots.port_range_start", "telemetry.enabled", "models.store"])
    b = apply_plan(["models.store", "telemetry.enabled", "slots.port_range_start"])
    assert a == b
    # Each bucket is sorted ascending.
    assert a["immediate"] == sorted(a["immediate"])
    assert a["manual_restart"] == sorted(a["manual_restart"])
    assert a["unknown"] == sorted(a["unknown"])
    for keys in a["service_restart"].values():
        assert keys == sorted(keys)


def test_apply_plan_accepts_tuple_input() -> None:
    """Callers may pass a tuple (e.g. the keys enumerated from a
    dict's ``keys()`` view). The function signature uses
    ``list[str] | tuple[str, ...]`` to be explicit about that
    acceptance."""
    plan = apply_plan(("telemetry.enabled", "models.store"))
    assert plan["immediate"] == ["telemetry.enabled"]
    assert plan["service_restart"] == {SERVICE_SLOTS: ["models.store"]}


def test_apply_plan_empty_input_returns_empty_buckets() -> None:
    """A empty PATCH (no keys touched) returns the empty-bucket
    shape — the route never 500s on this even though the deeper
    ``update_settings`` rejects an empty body earlier."""
    plan = apply_plan([])
    assert plan == {
        "immediate": [],
        "service_restart": {},
        "manual_restart": [],
        "unknown": [],
    }


def test_apply_plan_collapses_to_one_service_bucket_per_service() -> None:
    """Two keys both needing ``slots`` bounced land in the same
    ``slots`` bucket — the UI's success toast would say "⟳
    restart slots (models.pull_root, models.store)" rather than
    rendering two separate restart rows."""
    plan = apply_plan(["models.store", "models.pull_root"])
    assert plan["service_restart"] == {SERVICE_SLOTS: ["models.pull_root", "models.store"]}


# ── get_registry defensive copy ──────────────────────────────────────


def test_get_registry_returns_defensive_copy() -> None:
    """Mutating the returned dict must not corrupt the module-level
    constant — a careless UI shouldn't be able to alter the
    server's view of the registry mid-session."""
    snapshot = get_registry()
    snapshot["__rogue_key__"] = {"apply_class": "immediate", "services": []}
    snapshot["models.store"]["services"].append("rogue-service")
    # Re-fetch — the module constant is untouched.
    fresh = get_registry()
    assert "__rogue_key__" not in fresh
    assert "rogue-service" not in fresh["models.store"]["services"]


# ── HTTP endpoints ───────────────────────────────────────────────────


@pytest.fixture
def isolated_client(tmp_hal0_home: str) -> Iterator[TestClient]:
    app: FastAPI = create_app()
    with TestClient(app) as c:
        yield c


def test_get_apply_plan_returns_full_registry(isolated_client: TestClient) -> None:
    """The dashboard fetches this once on mount. The shape has to
    carry every key the UI might badge — and the apply-classes
    enum — so the renderer can pick the right colour without a
    second request."""
    r = isolated_client.get("/api/settings/apply-plan")
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["apply_classes"] == list(APPLY_CLASSES)
    assert "registry" in body
    registry = body["registry"]

    # Spot-check a few representative entries from each class so a
    # silent typo in the registry dict doesn't slip past.
    assert registry["telemetry.enabled"]["apply_class"] == "immediate"
    assert registry["models.store"]["apply_class"] == "service-restart"
    assert registry["models.store"]["services"] == [SERVICE_SLOTS]
    assert registry["slots.idle_timeout_s"]["services"] == [SERVICE_HAL0_API]
    # max_slots + the port pool are read live on every POST /api/slots.
    assert registry["slots.max_slots"]["apply_class"] == "immediate"
    assert registry["meta.schema_version"]["apply_class"] == "manual-restart"

    # Every entry has the right TypedDict shape.
    for key, entry in registry.items():
        assert "apply_class" in entry, key
        assert "services" in entry, key
        assert entry["apply_class"] in APPLY_CLASSES, key
        assert isinstance(entry["services"], list), key


def test_put_settings_response_includes_apply_plan(isolated_client: TestClient) -> None:
    """The PUT response carries ``_hal0.apply_plan`` so the success
    toast can render the per-save effect split without a follow-up
    round-trip (#545).

    The nested PATCH body is flattened into the dotted leaf paths the
    registry keys on (``telemetry.enabled``), so a normal nested PUT
    yields a populated partition — previously only top-level body keys
    were matched, which left every bucket empty for real-world saves."""
    r = isolated_client.put(
        "/api/settings",
        json={"telemetry": {"enabled": True}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Existing top-level shape preserved.
    assert body["telemetry"]["enabled"] is True
    # New: per-save apply plan rides along, keyed on flattened leaf paths.
    assert "_hal0" in body
    plan = body["_hal0"]["apply_plan"]
    assert plan == {
        "immediate": ["telemetry.enabled"],
        "service_restart": {},
        "manual_restart": [],
        "unknown": [],
    }


def test_put_settings_apply_plan_flattens_nested_keys(
    isolated_client: TestClient,
) -> None:
    """A nested body touching a service-restart key surfaces that key in
    the plan's ``service_restart`` bucket keyed by service name."""
    r = isolated_client.put(
        "/api/settings",
        json={"slots": {"idle_timeout_s": 120}},
    )
    assert r.status_code == 200, r.text
    plan = r.json()["_hal0"]["apply_plan"]
    assert plan["immediate"] == []
    assert plan["service_restart"] == {"hal0-api": ["slots.idle_timeout_s"]}
    assert plan["manual_restart"] == []
    assert plan["unknown"] == []


def test_put_settings_surfaces_unknown_keys(isolated_client: TestClient) -> None:
    """A touched key the registry has no class for must land in the PUT
    response's ``unknown`` bucket, not be silently dropped (issue #1666).

    ``update_settings`` used to pre-filter the touched-key list with
    ``if k in REGISTRY`` before calling ``apply_plan``, so
    ``ApplyPlanResult.unknown`` was structurally always ``[]`` on this
    route -- contradicting the documented contract that the route
    "surfaces the list verbatim" for the UI's informational chip.
    ``Hal0Config`` has ``extra="allow"`` at the top level, so a
    forward-compat key validates fine but has no registry row."""
    r = isolated_client.put(
        "/api/settings",
        json={"telemetry": {"enabled": True}, "totally_new_field": {"foo": "bar"}},
    )
    assert r.status_code == 200, r.text
    plan = r.json()["_hal0"]["apply_plan"]
    assert plan["immediate"] == ["telemetry.enabled"]
    assert plan["unknown"] == ["totally_new_field.foo"]


def test_put_settings_response_preserves_existing_top_level_shape(
    isolated_client: TestClient,
) -> None:
    """The existing PUT contract (response is the merged config
    dict at the top level) is unchanged. Only ``_hal0`` is added.
    Test asserts every previously-returned key is still present
    so a future refactor can't silently swallow them."""
    r = isolated_client.put(
        "/api/settings",
        json={
            "telemetry": {"enabled": True},
            "dispatcher": {"prefetch_timeout_s": 12.0},
        },
    )
    body = r.json()
    # The Hal0Config top-level tables are present (existing contract).
    for table in ("meta", "slots", "dispatcher", "telemetry", "models", "memory"):
        assert table in body, f"existing top-level {table!r} missing from PUT response"
    # And the new envelope is added without clobbering anything.
    assert body["_hal0"]["apply_plan"]["unknown"] == []


# ── #3518: the embedder keys are saved, not applied ──────────────────────────

_EMBEDDER_ROW = {
    "apply_class": "manual-restart",
    "services": [],
    "note": "saved; takes effect only through an embedder switch",
}


@pytest.mark.parametrize(
    "key", ["memory.models.embeddings_provider", "memory.models.embeddings_model"]
)
def test_registry_classes_both_embedder_keys_as_manual_restart_with_a_note(key: str) -> None:
    """Provider and model are one fact. The class is the existing one for "a
    service restart will not apply this"; the note says what does, because the
    class name alone reads as "restart something"."""
    assert REGISTRY[key] == _EMBEDDER_ROW
    assert apply_plan([key])["manual_restart"] == [key]


def test_the_other_model_keys_still_apply_on_save() -> None:
    assert REGISTRY["memory.models.reranker_model"] == {"apply_class": "immediate", "services": []}
    plan = apply_plan(["memory.models.embeddings_model", "memory.models.reranker_model"])
    assert plan["manual_restart"] == ["memory.models.embeddings_model"]
    assert plan["immediate"] == ["memory.models.reranker_model"]


def test_the_note_rides_along_wherever_the_registry_row_does(isolated_client: TestClient) -> None:
    """The apply-plan route, the field list and a preview all carry it, and
    only the rows that have one do."""
    key = "memory.models.embeddings_provider"
    assert get_registry()[key] == _EMBEDDER_ROW
    assert "note" not in get_registry()["memory.models.reranker_model"]

    registry = isolated_client.get("/api/settings/apply-plan").json()["registry"]
    assert registry[key] == _EMBEDDER_ROW
    assert "note" not in registry["telemetry.enabled"]

    fields = {f["path"]: f for f in isolated_client.get("/api/settings/fields").json()["fields"]}
    assert fields[key]["note"] == _EMBEDDER_ROW["note"]
    assert fields[key]["apply_class"] == "manual-restart"
    assert "note" not in fields["memory.models.reranker_model"]

    preview = isolated_client.post(
        "/api/settings/preview", json={"memory": {"models": {"embeddings_provider": "openai"}}}
    ).json()
    (change,) = preview["changeset"]["changes"]
    assert (change["path"], change["apply_class"], change["note"]) == (
        key,
        "manual-restart",
        _EMBEDDER_ROW["note"],
    )


def test_agents_helper_slot_is_listed_validated_and_immediate(
    isolated_client: TestClient,
) -> None:
    """``agents.helper_slot`` (#4535) is a registered field; a name no text slot has is refused."""
    fields = isolated_client.get("/api/settings/fields").json()["fields"]
    assert "agents.helper_slot" in {f["path"] for f in fields}
    ok = isolated_client.put("/api/settings", json={"agents": {"helper_slot": "off"}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["_hal0"]["apply_plan"]["immediate"] == ["agents.helper_slot"]
    bad = isolated_client.put("/api/settings", json={"agents": {"helper_slot": "no-such-slot"}})
    assert bad.status_code == 400, bad.text
    worse = isolated_client.put("/api/settings", json={"agents": {"helper_slot": "bad name!"}})
    assert worse.status_code in (400, 422), worse.text


def test_saving_helper_slot_restarts_nothing(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4535: memory follows the helper slot on its next call; no restart, no drop-in rewrite."""
    from hal0.memory import extraction_env as ee

    def _boom(*a: object, **k: object) -> object:
        raise AssertionError("helper_slot save must not touch the engine unit")

    monkeypatch.setattr(ee, "apply_extraction_slot", _boom)
    monkeypatch.setattr(ee, "reconcile_extraction_drop_in", _boom, raising=False)
    r = isolated_client.put("/api/settings", json={"agents": {"helper_slot": "off"}})
    assert r.status_code == 200, r.text
    assert r.json()["_hal0"]["apply_plan"]["immediate"] == ["agents.helper_slot"]
