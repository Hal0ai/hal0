"""Unit tests for :mod:`hal0.mcp.admin` tool catalog + dispatch.

* Tool registration — every ADR-0004 §4 tool ends up on the FastMCP
  instance with the right description.
* Autonomous read tool calls dispatch httpx with the agent's Bearer.
* Autonomous write tool runs immediately (no approval enqueue).
* Gated tool returns ``{status:"pending_approval", approval_id:...}``
  and an entry lands in the queue.
* ``memory_delete`` is gated only when ``len(ids) > 1``.
"""

from __future__ import annotations

import json as json_module
import re
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from hal0.mcp import admin
from hal0.mcp.approval_queue import ApprovalQueue


@pytest.fixture
def queue() -> ApprovalQueue:
    return ApprovalQueue()


@pytest.fixture
def mock_transport(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch httpx.AsyncClient so REST calls are observable + no network."""

    captured: dict[str, Any] = {"calls": []}

    class _MockResponse:
        status_code = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload
            self.text = ""

        def json(self) -> dict[str, Any]:
            return self._payload

    class _MockClient:
        def __init__(self, *, base_url: str, timeout: httpx.Timeout | float, **_: Any) -> None:
            captured["base_url"] = base_url
            # ``_call_rest`` splits the budget per phase (#1832): the lifecycle
            # budget is the READ bound, connect stays short. Record both, and
            # keep ``timeout`` meaning "the read budget" so the existing
            # per-tool assertions still read naturally.
            if isinstance(timeout, httpx.Timeout):
                captured["timeout"] = timeout.read
                captured["connect_timeout"] = timeout.connect
            else:
                captured["timeout"] = timeout
                captured["connect_timeout"] = timeout

        async def __aenter__(self) -> _MockClient:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def get(self, url: str, params: Any = None, headers: Any = None) -> _MockResponse:
            captured["calls"].append(("GET", url, params, dict(headers or {})))
            return _MockResponse({"ok": "get"})

        async def post(self, url: str, json: Any = None, headers: Any = None) -> _MockResponse:
            captured["calls"].append(("POST", url, json, dict(headers or {})))
            return _MockResponse({"ok": "post"})

        async def delete(self, url: str, params: Any = None, headers: Any = None) -> _MockResponse:
            captured["calls"].append(("DELETE", url, params, dict(headers or {})))
            return _MockResponse({"ok": "delete"})

        async def put(self, url: str, json: Any = None, headers: Any = None) -> _MockResponse:
            captured["calls"].append(("PUT", url, json, dict(headers or {})))
            return _MockResponse({"ok": "put"})

        async def patch(self, url: str, json: Any = None, headers: Any = None) -> _MockResponse:
            captured["calls"].append(("PATCH", url, json, dict(headers or {})))
            return _MockResponse({"ok": "patch"})

    monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
    return captured


def test_classification_buckets_match_adr_0004() -> None:
    """Every documented ADR-0004 §4 tool lives in exactly one bucket."""
    read = admin.AUTONOMOUS_READ_TOOLS
    write = admin.AUTONOMOUS_WRITE_TOOLS
    gated = admin.GATED_TOOLS
    # No overlap.
    assert read.isdisjoint(write)
    assert read.isdisjoint(gated)
    # memory_delete is in autonomous_write (the gating branches on args).
    assert "memory_delete" in write
    # ADR-0004 §4 destructives.
    for t in (
        "model_pull",
        "model_delete",
        "slot_create",
        "slot_delete",
        "slot_restart",
        "capability_set",
        "config_write",
        "provider_credential_write",
    ):
        assert t in gated
    # `logs_tail` was promoted from autonomous-read to GATED per
    # security review MED-1 — it stays gated until the journald
    # redactor in routes/logs.py covers Bearer + X-API-Key + provider
    # keys per ADR-0004 §7. slot_logs proxies the same journald
    # surface per-unit, so it carries the same classification.
    assert "logs_tail" in gated
    assert "slot_logs" in gated
    # ADR-0004 §4 reads.
    for t in (
        "slot_list",
        "slot_status",
        "model_list",
        "hardware_probe",
        "capability_list",
        "provider_list",
        "version_info",
    ):
        assert t in read


def test_component_update_tools_classified_per_spec_1b() -> None:
    """Component-updates spec (2026-08-30 §1b): three MCP tools ride the
    admin route-alias map — component_status/update_check (autonomous read)
    and component_converge (gated). `update_apply` was ruled OUT during
    implementation: EXCLUDED_TOOLS["updater_apply"] stands as-is (self-update
    needs its own POLICY_NO_LOOSEN + operator-confirmation design), so no
    tool or alias by that name should ever appear."""
    alias_tools = {t for names in admin.TOOL_NAME_ALIASES.values() for t in names}
    for t in ("component_status", "update_check", "component_converge"):
        assert t in alias_tools, f"{t} missing a TOOL_NAME_ALIASES entry"

    assert {"component_status", "update_check"} <= admin.AUTONOMOUS_READ_TOOLS
    assert "component_converge" in admin.GATED_TOOLS

    # No tool lives in two tiers.
    assert admin.AUTONOMOUS_READ_TOOLS.isdisjoint(admin.GATED_TOOLS)
    assert admin.AUTONOMOUS_READ_TOOLS.isdisjoint(admin.AUTONOMOUS_WRITE_TOOLS)
    assert admin.GATED_TOOLS.isdisjoint(admin.AUTONOMOUS_WRITE_TOOLS)

    # update_apply intentionally never shipped as a tool or a route alias.
    catalog = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    assert "update_apply" not in alias_tools
    assert "update_apply" not in catalog
    assert "updater_apply" in admin.EXCLUDED_TOOLS


def test_is_gated_memory_delete_branches_on_id_count() -> None:
    assert admin.is_gated("memory_delete", {"ids": ["a"]}) is False
    assert admin.is_gated("memory_delete", {"ids": ["a", "b"]}) is True
    assert admin.is_gated("memory_add", {"text": "x", "dataset": "d"}) is False
    assert admin.is_gated("model_pull", {"model_id": "x"}) is True


def test_is_gated_memory_delete_single_id_gates_on_dataset() -> None:
    """Diagnosis #8: a single-id delete stays autonomous with no dataset or
    a known/own namespace, but gates when directed at a foreign namespace
    or a multi-bank dataset list — closing the "guessed foreign namespace
    runs unattended" hole."""
    # No dataset at all — unaffected, stays autonomous.
    assert admin.is_gated("memory_delete", {"ids": ["a"]}) is False
    # Known, closed-set namespace (not private) — autonomous regardless of
    # client_id ownership (shared is not identity-scoped).
    assert (
        admin.is_gated("memory_delete", {"ids": ["a"], "dataset": "shared"}, client_id="pi")
        is False
    )
    # Retired namespaces (ADR 0005) are unknown now — they gate like any
    # foreign namespace instead of running unattended.
    assert (
        admin.is_gated("memory_delete", {"ids": ["a"], "dataset": "project:apollo"}, client_id="pi")
        is True
    )
    # The caller's own private namespace — autonomous.
    assert (
        admin.is_gated("memory_delete", {"ids": ["a"], "dataset": "private:pi"}, client_id="pi")
        is False
    )
    # A foreign private namespace — gate.
    assert (
        admin.is_gated(
            "memory_delete", {"ids": ["a"], "dataset": "private:someone-else"}, client_id="pi"
        )
        is True
    )
    # An unrecognized/guessed namespace string — gate.
    assert (
        admin.is_gated("memory_delete", {"ids": ["a"], "dataset": "guessed-bank"}, client_id="pi")
        is True
    )
    # A dataset list (multi-bank sweep) — gate even for a single id.
    assert (
        admin.is_gated(
            "memory_delete", {"ids": ["a"], "dataset": ["shared", "agents"]}, client_id="pi"
        )
        is True
    )


@pytest.mark.asyncio
async def test_build_server_registers_full_catalog(queue: ApprovalQueue) -> None:
    server = admin.build_server(approval_queue=queue, base_url="http://t")
    tools = await server.list_tools()
    registered = {t.name for t in tools}
    expected = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    assert expected.issubset(registered)


def test_every_tool_has_annotations() -> None:
    """Every tool registered with FastMCP must carry the four MCP hints
    (readOnly / destructive / idempotent / openWorld). New tools added
    to the catalog without an annotation row trip this guard."""
    catalog = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    missing = catalog - admin._ANNOTATIONS.keys()
    assert not missing, f"tools missing MCP annotations: {sorted(missing)}"
    for name, ann in admin._ANNOTATIONS.items():
        assert ann.readOnlyHint is not None, f"{name}: readOnlyHint unset"
        assert ann.destructiveHint is not None, f"{name}: destructiveHint unset"
        assert ann.idempotentHint is not None, f"{name}: idempotentHint unset"
        assert ann.openWorldHint is not None, f"{name}: openWorldHint unset"


def test_destructive_tools_match_gated_destructive_set() -> None:
    """ADR-0004 §4's "destructive" classification must match the
    destructiveHint annotations exactly. The annotation is the
    client-facing surface; ADR-0004 is the policy. They cannot drift."""
    destructive_per_adr = {
        "model_delete",
        "slot_delete",
        "memory_delete",
        "stack_delete",
        "profile_delete",
        "upstream_delete",
        # §4.3 tier-a buildout: both remove a resource outright.
        # model_pull_delete stays autonomous (clears a TERMINAL job's
        # bookkeeping only, re-pullable); bench_queue_delete is gated
        # (drops a pending cell before it runs).
        "model_pull_delete",
        "bench_queue_delete",
        # Platform-management expansion (§4.3 follow-on buildout): each
        # removes a resource outright. mcp_server_uninstall drops an
        # installed-server record; comfyui_render_cancel clears the render
        # queue outright; npu_backend_unload deletes the dynamic slot.
        "mcp_server_uninstall",
        "comfyui_render_cancel",
        "npu_backend_unload",
        # Hindsight 0.8.4 parity buildout: mental-model/directive deletion is
        # destructive, same tier as memory_delete's bulk path.
        "memory_mental_model_delete",
        "memory_directive_delete",
        # Image-model removal deletes the weight files outright; so does deleting
        # one file of the ComfyUI models tree.
        "comfyui_model_remove",
        "comfyui_file_delete",
        # FLM model removal deletes the model's directory in the NPU store.
        "flm_model_remove",
    }
    destructive_per_annotation = {
        name for name, ann in admin._ANNOTATIONS.items() if ann.destructiveHint
    }
    assert destructive_per_annotation == destructive_per_adr


def test_open_world_tools_are_the_documented_set() -> None:
    """Every tool that reaches outside hal0's own surface is enumerated
    here explicitly. The original three are HuggingFace-facing (pull
    downloads weights, update re-pulls in place, inspect fetches repo
    metadata); the platform-management expansion adds: updater_check
    (fetches the release manifest), hf_search (HF Hub search API),
    comfyui_model_install (background Hugging Face weight downloads),
    slot_pull_image (container-image pull from a registry),
    runner_image_sync (GHCR discovery probe), mcp_server_install
    (may fetch a manifest from an arbitrary URL), and profile_generate
    (reaches HuggingFace when given hf_repo, like model_inspect). model_inspect_draft
    reads GGUF headers from the Hub by range (ADR-0031 §2). provider_probe
    requests a caller-chosen base URL.
    Component-updates spec (2026-08-30 §1b) adds update_check — same
    GET /api/updates/check route as updater_check, so the same release-
    manifest fetch applies.
    Anything else with openWorldHint=True needs a deliberate ADR update."""
    open_world = {name for name, ann in admin._ANNOTATIONS.items() if ann.openWorldHint}
    assert open_world == {
        "model_pull",
        "model_update",
        "model_inspect",
        "model_inspect_draft",
        "updater_check",
        "update_check",
        "hf_search",
        "comfyui_model_install",
        "slot_pull_image",
        "runner_image_sync",
        "mcp_server_install",
        "profile_generate",
        "provider_probe",
    }


@pytest.mark.asyncio
async def test_registered_tools_carry_their_annotations(queue: ApprovalQueue) -> None:
    """The annotation table must actually reach FastMCP's tool list —
    not just sit in a dict no one looks at."""
    server = admin.build_server(approval_queue=queue, base_url="http://t")
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}
    sample = "model_delete"  # destructive — easiest to spot a regression on
    assert by_name[sample].annotations is not None
    assert by_name[sample].annotations.destructiveHint is True
    assert by_name[sample].annotations.readOnlyHint is False


def test_tool_param_schema_is_the_shared_flat_shape() -> None:
    """The shared builder yields path args as required strings, merges
    curated body hints, and stays open for undeclared fields — the exact
    shape the dashboard agent chat pins on its side."""
    pull = admin.tool_param_schema("model_pull")
    assert pull["required"] == ["model_id"]
    assert pull["properties"]["model_id"]["type"] == "string"
    # Curated body hint from TOOL_PARAM_HINTS reached the schema.
    assert "hf_repo" in pull["properties"]
    assert pull["additionalProperties"] is True
    # A no-arg read has empty properties/required but still open.
    reads = admin.tool_param_schema("profile_list")
    assert reads["required"] == []
    assert reads["properties"] == {}


@pytest.mark.asyncio
async def test_build_server_advertises_shared_param_schema(queue: ApprovalQueue) -> None:
    """tools/list must carry the shared per-tool schema under the nested
    ``args`` object — not the opaque ``{args: object}`` FastMCP derives
    from the passthrough signature. Same source of truth as the chat."""
    server = admin.build_server(approval_queue=queue, base_url="http://t")
    by_name = {t.name: t for t in await server.list_tools()}

    pull = by_name["model_pull"].inputSchema
    inner = pull["properties"]["args"]
    assert inner["properties"]["model_id"]["type"] == "string"
    assert "hf_repo" in inner["properties"]
    assert inner["required"] == ["model_id"]
    assert inner["additionalProperties"] is True
    # A tool with a required field makes the nested ``args`` object required.
    assert pull["required"] == ["args"]

    # A no-arg read leaves ``args`` optional.
    assert by_name["profile_list"].inputSchema["required"] == []


def test_catalog_validation_catches_param_hint_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TOOL_PARAM_HINTS entry naming a non-catalog tool must fail import
    validation rather than advertise a schema for a tool that isn't there."""
    monkeypatch.setitem(admin.TOOL_PARAM_HINTS, "ghost_tool", {"properties": {}})
    with pytest.raises(RuntimeError, match="ghost_tool"):
        admin._validate_catalog()


@pytest.mark.asyncio
async def test_autonomous_read_dispatches_get_with_bearer(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="slot_list",
        args={},
        client_id="pi",
        bearer="token-abc",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"ok": "get"}
    call = mock_transport["calls"][-1]
    method, url, _params, headers = call
    assert method == "GET"
    assert url == "http://t/api/slots"
    assert headers["Authorization"] == "Bearer token-abc"
    assert headers["X-Requested-With"] == "XMLHttpRequest"


@pytest.mark.asyncio
async def test_autonomous_path_arg_resolution(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """slot_status carries ``name`` as a URL path arg."""
    await admin.dispatch(
        tool="slot_status",
        args={"name": "primary"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    _, url, _, _ = mock_transport["calls"][-1]
    assert url == "http://t/api/slots/primary"


@pytest.mark.asyncio
async def test_autonomous_write_runs_now_not_queued(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """model_swap is autonomous; it goes through REST immediately."""
    result = await admin.dispatch(
        tool="model_swap",
        args={"name": "primary", "model_id": "qwen3:0.6b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"ok": "post"}
    # Queue stays empty.
    assert queue.list_pending() == []
    # POST hits the live slot-swap route (see admin.py drift note).
    method, url, payload, _ = mock_transport["calls"][-1]
    assert method == "POST"
    assert url == "http://t/api/slots/primary/swap"
    assert payload == {"model_id": "qwen3:0.6b"}


@pytest.mark.asyncio
async def test_gated_tool_returns_pending_approval_and_enqueues(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "qwen3:0.6b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    assert isinstance(result["approval_id"], str)
    pending = queue.list_pending()
    assert len(pending) == 1
    assert pending[0]["tool"] == "model_pull"
    # REST was NOT hit while the call sits pending.
    assert mock_transport["calls"] == []


@pytest.mark.asyncio
async def test_gated_executor_hits_rest_on_approve(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="slot_delete",
        args={"name": "scratch"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    aid = result["approval_id"]
    await queue.approve(aid)
    method, url, _params, headers = mock_transport["calls"][-1]
    assert method == "DELETE"
    assert url == "http://t/api/slots/scratch"
    assert headers["Authorization"] == "Bearer t"


@pytest.mark.asyncio
async def test_memory_delete_single_id_autonomous(queue: ApprovalQueue) -> None:
    """Single-id memory_delete must run through the dispatcher, not enqueue."""
    dispatcher = AsyncMock(return_value={"status": "ok", "deleted": 1})
    result = await admin.dispatch(
        tool="memory_delete",
        args={"ids": ["a"]},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result == {"status": "ok", "deleted": 1}
    assert queue.list_pending() == []
    dispatcher.assert_awaited_once()


@pytest.mark.asyncio
async def test_memory_delete_single_id_foreign_dataset_gated(queue: ApprovalQueue) -> None:
    """Diagnosis #8: a single-id delete aimed at a guessed/foreign
    namespace must enqueue for approval, not run autonomously."""
    dispatcher = AsyncMock(return_value={"status": "ok", "deleted": 1})
    result = await admin.dispatch(
        tool="memory_delete",
        args={"ids": ["a"], "dataset": "guessed-foreign-bank"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result["status"] == "pending_approval"
    assert queue.list_pending()[0]["tool"] == "memory_delete"
    dispatcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_memory_delete_bulk_gated(queue: ApprovalQueue) -> None:
    dispatcher = AsyncMock(return_value={"status": "ok", "deleted": 2})
    result = await admin.dispatch(
        tool="memory_delete",
        args={"ids": ["a", "b"]},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result["status"] == "pending_approval"
    assert queue.list_pending()[0]["tool"] == "memory_delete"
    dispatcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_tool_returns_typed_error(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="rm_rf_root",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "mcp.unknown_tool"


@pytest.mark.asyncio
async def test_missing_path_arg_returns_typed_error(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="slot_status",
        args={},  # missing 'name'
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "mcp.missing_arg"


@pytest.fixture
def list_transport(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch httpx.AsyncClient so GET returns a bare JSON *list*.

    Mirrors the real /api/slots and /api/providers routes, which return
    ``list[dict]`` rather than a top-level object. Used to prove the MCP
    wrapper wraps the list into a dict (the DictModel-validation fix).
    """
    captured: dict[str, Any] = {"payload": [{"name": "primary"}, {"name": "embed"}]}

    class _MockResponse:
        status_code = 200

        def __init__(self, payload: Any) -> None:
            self._payload = payload
            self.text = ""

        def json(self) -> Any:
            return self._payload

    class _MockClient:
        def __init__(self, *, base_url: str, timeout: float, **_: Any) -> None:
            pass

        async def __aenter__(self) -> _MockClient:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def get(self, url: str, params: Any = None, headers: Any = None) -> _MockResponse:
            return _MockResponse(captured["payload"])

    monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
    return captured


@pytest.mark.asyncio
async def test_slot_list_wraps_bare_list_into_dict(
    queue: ApprovalQueue, list_transport: dict[str, Any]
) -> None:
    """slot_list's REST route returns a bare list; the MCP tool must
    return a top-level dict (FastMCP's result model rejects lists with
    'Input should be a valid dictionary')."""
    result = await admin.dispatch(
        tool="slot_list",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert isinstance(result, dict)
    assert result == {"slots": [{"name": "primary"}, {"name": "embed"}], "count": 2}


@pytest.mark.asyncio
async def test_provider_list_wraps_bare_list_into_dict(
    queue: ApprovalQueue, list_transport: dict[str, Any]
) -> None:
    """provider_list's REST route returns a bare list; same dict-wrap
    requirement as slot_list."""
    list_transport["payload"] = [{"name": "openrouter"}]
    result = await admin.dispatch(
        tool="provider_list",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert isinstance(result, dict)
    assert result == {"providers": [{"name": "openrouter"}], "count": 1}


@pytest.mark.asyncio
async def test_list_wrap_does_not_touch_dict_payloads(
    queue: ApprovalQueue, list_transport: dict[str, Any]
) -> None:
    """A non-list REST payload (e.g. an error envelope) for slot_list
    round-trips unchanged — the wrapper never masks a dict response."""
    list_transport["payload"] = {"status": "error", "http_status": 503}
    result = await admin.dispatch(
        tool="slot_list",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"status": "error", "http_status": 503}


def test_wrap_list_payload_generic_fallback_and_dict_passthrough() -> None:
    """Any bare-list payload wraps (named key when mapped, ``items``
    otherwise) so a newly-mapped bare-list route can't crash FastMCP's
    dict result model; dict payloads always pass through untouched."""
    data = [{"id": "x"}]
    assert admin._wrap_list_payload("upstream_list", data) == {"upstreams": data, "count": 1}
    assert admin._wrap_list_payload("bench_runs", data) == {"items": data, "count": 1}
    assert admin._wrap_list_payload("hardware_probe", {"ok": 1}) == {"ok": 1}
    assert admin._wrap_list_payload("model_list", {"data": data}) == {"data": data}


def test_catalog_validation_catches_rest_map_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """A classified tool losing its _REST_MAP row must fail at import
    validation, not at call time with an opaque envelope."""
    admin._validate_catalog()  # coherent as shipped
    monkeypatch.delitem(admin._REST_MAP, "slot_list")
    with pytest.raises(RuntimeError, match="slot_list"):
        admin._validate_catalog()


def test_catalog_validation_catches_path_arg_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """_PATH_ARGS must mirror the {placeholders} in each route template."""
    monkeypatch.delitem(admin._PATH_ARGS, "model_pull")
    with pytest.raises(RuntimeError, match="model_pull"):
        admin._validate_catalog()


def test_catalog_validation_catches_unsupported_http_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A _REST_MAP entry whose method _call_rest can't forward (typo, or
    a new verb nobody wired a branch for) must fail import validation —
    this is the guard that would have caught upstream_update's PATCH
    route shipping mapped but unforwardable, instead of the gated tool
    surviving operator approval and raising deep in ``_call_rest``."""
    admin._validate_catalog()  # coherent as shipped
    monkeypatch.setitem(admin._REST_MAP, "slot_list", ("TRACE", "/api/slots"))
    with pytest.raises(RuntimeError, match="slot_list"):
        admin._validate_catalog()


def test_catalog_validation_catches_description_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool classified but missing from TOOL_DESCRIPTIONS (or vice
    versa) fails import validation — registration iterates that dict, so
    a gap would otherwise silently drop the tool from tools/list."""
    monkeypatch.setattr(admin, "GATED_TOOLS", admin.GATED_TOOLS | {"ghost_tool"})
    with pytest.raises(RuntimeError, match="ghost_tool"):
        admin._validate_catalog()


async def test_upstream_update_forwards_as_patch(
    mock_transport: dict[str, Any],
) -> None:
    """upstream_update maps to a PATCH route (_REST_MAP). Regression for
    the bug where _REST_MAP declared PATCH but _call_rest only knew
    GET/DELETE/POST/PUT — the gated tool survived operator approval and
    then raised ``ValueError: unsupported HTTP method`` inside the
    executor. Exercised via _execute_tool, the same entry point the
    approval-queue executor calls once an operator approves."""
    result = await admin._execute_tool(
        tool="upstream_update",
        args={"name": "openai", "base_url": "https://api.openai.com"},
        bearer="t",
        base_url="http://t",
        memory_dispatcher=None,
    )
    assert result == {"ok": "patch"}
    method, url, body, _headers = mock_transport["calls"][-1]
    assert method == "PATCH"
    assert url == "http://t/api/upstreams/openai"
    assert body == {"base_url": "https://api.openai.com"}


def test_model_edit_and_model_update_route_to_distinct_endpoints() -> None:
    """model_edit is the metadata PUT; model_update is the in-place HF
    re-pull POST. The two are easy to cross-wire — pin them apart."""
    assert admin._REST_MAP["model_edit"] == ("PUT", "/api/models/{model_id}")
    assert admin._REST_MAP["model_update"] == ("POST", "/api/models/{model_id}/update")


def test_model_scan_is_a_write_and_preview_is_a_read() -> None:
    """Scanning registers new files (a mutation); only the dry-run
    preview classifies as an autonomous read."""
    assert "model_scan" in admin.AUTONOMOUS_WRITE_TOOLS
    assert "model_scan_preview" in admin.AUTONOMOUS_READ_TOOLS
    assert "model_scan" not in admin.AUTONOMOUS_READ_TOOLS


# ── per-persona ToolPolicy overlay ───────────────────────────────────────────


def _policy(**kw: Any) -> admin.ToolPolicy:
    return admin.ToolPolicy(**kw)


def test_policy_classify_default_ask_mirrors_server_verdict() -> None:
    p = _policy()
    assert p.classify("slot_load", server_gated=False) == "run"
    assert p.classify("model_pull", server_gated=True) == "gated"


def test_policy_tools_allowed_hides_everything_else() -> None:
    p = _policy(tools_allowed=("slot_*", "model_list"))
    assert p.allows("slot_create")
    assert p.allows("model_list")
    assert not p.allows("model_pull")
    assert p.classify("model_pull", server_gated=True) == "denied"


def test_policy_require_approval_tightens_autonomous_tool() -> None:
    p = _policy(require_approval=("slot_load",))
    assert p.classify("slot_load", server_gated=False) == "gated"


def test_policy_auto_approve_loosens_gated_tool_but_not_floor() -> None:
    p = _policy(auto_approve=("model_pull", "model_delete"))
    assert p.classify("model_pull", server_gated=True) == "run"
    # model_delete is on POLICY_NO_LOOSEN — the grant is ignored.
    assert p.classify("model_delete", server_gated=True) == "gated"


def test_policy_default_auto_approve_respects_floor() -> None:
    p = _policy(default_policy="auto-approve")
    assert p.classify("stack_apply", server_gated=True) == "run"
    assert p.classify("config_write", server_gated=True) == "gated"


def test_policy_require_approval_beats_auto_approve() -> None:
    p = _policy(auto_approve=("slot_*",), require_approval=("slot_edit",))
    assert p.classify("slot_edit", server_gated=False) == "gated"


def test_policy_never_refuses_gated_and_runs_autonomous() -> None:
    p = _policy(default_policy="never")
    assert p.classify("model_pull", server_gated=True) == "refused"
    assert p.classify("slot_list", server_gated=False) == "run"


def test_policy_from_persona_duck_types() -> None:
    class _Approval:
        default_policy = "ask"
        auto_approve = ("model_pull",)
        require_approval = ("slot_load",)

    class _Persona:
        tools_allowed = ("slot_*", "model_*")
        approval = _Approval()

    p = admin.ToolPolicy.from_persona(_Persona())
    assert p.classify("model_pull", server_gated=True) == "run"
    assert p.classify("slot_load", server_gated=False) == "gated"
    assert p.classify("stack_apply", server_gated=True) == "denied"


@pytest.mark.asyncio
async def test_dispatch_policy_denied_returns_typed_error(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "m"},
        client_id="brain",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(tools_allowed=("slot_*",)),
    )
    assert result["error"]["code"] == "mcp.tool_not_allowed"
    assert queue.list_pending() == []


@pytest.mark.asyncio
async def test_dispatch_policy_never_refuses_instead_of_queueing(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "m"},
        client_id="brain",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(default_policy="never"),
    )
    assert result["error"]["code"] == "mcp.gated_tool_refused"
    assert queue.list_pending() == []


@pytest.mark.asyncio
async def test_dispatch_policy_loosened_pull_runs_immediately(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """auto_approve=model_pull → no approval hop; REST POST fires now."""
    result = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "m"},
        client_id="brain",
        bearer="tok",
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(auto_approve=("model_pull",)),
    )
    assert result == {"ok": "post"}
    assert queue.list_pending() == []
    methods = [c[0] for c in mock_transport["calls"]]
    assert methods == ["POST"]


@pytest.mark.asyncio
async def test_dispatch_policy_floor_still_queues_despite_grant(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="model_delete",
        args={"model_id": "m"},
        client_id="brain",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(auto_approve=("model_delete",)),
    )
    assert result["status"] == "pending_approval"
    assert [p["tool"] for p in queue.list_pending()] == ["model_delete"]


@pytest.mark.asyncio
async def test_dispatch_policy_tightened_autonomous_tool_queues(queue: ApprovalQueue) -> None:
    result = await admin.dispatch(
        tool="slot_load",
        args={"name": "agent"},
        client_id="brain",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(require_approval=("slot_load",)),
    )
    assert result["status"] == "pending_approval"
    assert [p["tool"] for p in queue.list_pending()] == ["slot_load"]


@pytest.mark.asyncio
async def test_dispatch_policy_bulk_memory_delete_stays_gated(queue: ApprovalQueue) -> None:
    """memory_delete is on the floor — a grant can't disarm the bulk gate."""
    result = await admin.dispatch(
        tool="memory_delete",
        args={"ids": ["a", "b"]},
        client_id="brain",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
        policy=_policy(auto_approve=("memory_delete",)),
    )
    assert result["status"] == "pending_approval"


# ── §4.3 tier-a buildout: rename/by-id/by-name/resolved/state/defaults, ─────
# model default, pulls delete, system-info, bench queue delete,
# memory_recall, and the memory_search/memory_list read reclassification.


def test_memory_reads_are_autonomous_read_not_write() -> None:
    """memory_search/memory_list have always carried readOnlyHint=True —
    the classification bucket just hadn't caught up (spec §4.3)."""
    assert "memory_search" in admin.AUTONOMOUS_READ_TOOLS
    assert "memory_list" in admin.AUTONOMOUS_READ_TOOLS
    assert "memory_search" not in admin.AUTONOMOUS_WRITE_TOOLS
    assert "memory_list" not in admin.AUTONOMOUS_WRITE_TOOLS


def test_memory_recall_is_catalogued_as_autonomous_read() -> None:
    """memory_recall's handler already existed in hal0.mcp.memory —
    §4.3 adds it to the admin catalog so tools/list actually advertises
    it (the module docstring already promised 'every tool')."""
    assert "memory_recall" in admin.AUTONOMOUS_READ_TOOLS
    assert admin._ANNOTATIONS["memory_recall"].readOnlyHint is True


@pytest.mark.asyncio
async def test_memory_recall_dispatches_through_memory_dispatcher(queue: ApprovalQueue) -> None:
    """memory_recall bypasses REST entirely — same in-process path as
    the other memory_* tools."""
    dispatcher = AsyncMock(return_value={"status": "ok", "results": []})
    result = await admin.dispatch(
        tool="memory_recall",
        args={"query": "what did we decide about ports"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result == {"status": "ok", "results": []}
    dispatcher.assert_awaited_once_with(
        "memory_recall", {"query": "what did we decide about ports"}
    )


# ── Hindsight 0.8.4 parity buildout: memory catalog sync (26 tools total) ───

_MEMORY_EXTENDED_READ_TOOLS = (
    "memory_reflect",
    "memory_history",
    "memory_mental_model_list",
    "memory_mental_model_get",
    "memory_directive_list",
    "memory_directive_get",
    "memory_operation_list",
    "memory_operation_get",
    "memory_tags_list",
    "memory_bank_stats",
)

_MEMORY_EXTENDED_WRITE_TOOLS = (
    "memory_curate",
    "memory_mental_model_create",
    "memory_mental_model_update",
    "memory_mental_model_refresh",
    "memory_directive_create",
    "memory_directive_update",
    "memory_operation_cancel",
    "memory_operation_retry",
    "memory_bank_consolidate",
)

_MEMORY_EXTENDED_GATED_TOOLS = (
    "memory_mental_model_delete",
    "memory_directive_delete",
)


def test_memory_extended_toolset_is_fully_classified() -> None:
    """All 21 new hal0.mcp.memory tools (Hindsight 0.8.4 parity) land in
    exactly one classification bucket, matching hal0.mcp.memory's own
    read-only/destructive annotations."""
    for t in _MEMORY_EXTENDED_READ_TOOLS:
        assert t in admin.AUTONOMOUS_READ_TOOLS, f"{t} must be classified AUTONOMOUS_READ"
        assert admin._ANNOTATIONS[t].readOnlyHint is True
    for t in _MEMORY_EXTENDED_WRITE_TOOLS:
        assert t in admin.AUTONOMOUS_WRITE_TOOLS, f"{t} must be classified AUTONOMOUS_WRITE"
        assert admin._ANNOTATIONS[t].readOnlyHint is False
        assert admin._ANNOTATIONS[t].destructiveHint is False
    for t in _MEMORY_EXTENDED_GATED_TOOLS:
        assert t in admin.GATED_TOOLS, f"{t} must be classified GATED"
        assert admin._ANNOTATIONS[t].destructiveHint is True
    catalog = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    all_memory = {t for t in catalog if t.startswith("memory_")}
    # legacy 5 + the 21 above + 4 Hindsight 1.2 showcase reads (kb/documents)
    assert len(all_memory) == 30
    for t in ("memory_kb_tree", "memory_kb_read", "memory_documents_list", "memory_documents_get"):
        assert t in admin.AUTONOMOUS_READ_TOOLS, f"{t} must be classified AUTONOMOUS_READ"
        assert admin._ANNOTATIONS[t].readOnlyHint is True


def test_memory_extended_annotations_match_the_memory_mount_verbatim() -> None:
    """admin._ANNOTATIONS is not a hand-copied divergent table for the
    memory catalog — it is hal0.mcp.memory's own _ANNOTATIONS merged in."""
    from hal0.mcp import memory as memory_mod

    for name, ann in memory_mod._ANNOTATIONS.items():
        assert admin._ANNOTATIONS[name] is ann


def test_memory_extended_gated_tools_are_static_not_arg_dependent() -> None:
    """Unlike memory_delete, the two new gated memory tools gate on tool
    name alone — no args-dependent carve-out."""
    for t in _MEMORY_EXTENDED_GATED_TOOLS:
        assert admin.is_gated(t, {}) is True
        assert admin.is_gated(t, {"id": "mm-1"}) is True


def test_memory_extended_gated_tools_are_on_the_no_loosen_floor() -> None:
    """Destructive memory tools can't be auto-approved by a persona TOML,
    same posture as memory_delete/model_delete/slot_delete/etc."""
    for t in _MEMORY_EXTENDED_GATED_TOOLS:
        assert t in admin.POLICY_NO_LOOSEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args",
    [
        ("memory_reflect", {"query": "what do we know about ports"}),
        ("memory_curate", {"id": "f-1", "state": "invalidated"}),
        ("memory_mental_model_get", {"id": "mm-1"}),
        ("memory_operation_cancel", {"id": "op-1"}),
    ],
)
async def test_memory_extended_tools_dispatch_through_memory_dispatcher(
    queue: ApprovalQueue, tool: str, args: dict[str, Any]
) -> None:
    """A representative read + write + gated-adjacent sample of the new
    catalog bypasses REST entirely — same in-process path as the legacy 5."""
    dispatcher = AsyncMock(return_value={"status": "ok"})
    result = await admin.dispatch(
        tool=tool,
        args=args,
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result == {"status": "ok"}
    dispatcher.assert_awaited_once_with(tool, args)


@pytest.mark.asyncio
async def test_memory_mental_model_delete_enqueues_and_forwards_on_approve(
    queue: ApprovalQueue,
) -> None:
    """The new destructive memory tools gate through the SAME ApprovalQueue
    -> executor path as every other gated tool, and still hit the in-process
    memory_dispatcher (not REST) once approved."""
    dispatcher = AsyncMock(return_value={"status": "ok", "deleted": True})
    result = await admin.dispatch(
        tool="memory_mental_model_delete",
        args={"id": "mm-1"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    assert result["status"] == "pending_approval"
    dispatcher.assert_not_awaited()
    approved = await queue.approve(result["approval_id"])
    assert approved["result"] == {"status": "ok", "deleted": True}
    dispatcher.assert_awaited_once_with("memory_mental_model_delete", {"id": "mm-1"})


@pytest.mark.asyncio
async def test_slot_by_name_and_by_id_dispatch_get(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    await admin.dispatch(
        tool="slot_by_name",
        args={"name": "agent"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("GET", "http://t/api/slots/by-name/agent")

    await admin.dispatch(
        tool="slot_by_id",
        args={"slot_id": "3"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("GET", "http://t/api/slots/by-id/3")


@pytest.mark.asyncio
async def test_slot_resolved_and_state_dispatch_get(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    await admin.dispatch(
        tool="slot_resolved",
        args={"name": "agent"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("GET", "http://t/api/slots/agent/resolved")

    await admin.dispatch(
        tool="slot_state",
        args={"name": "agent"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("GET", "http://t/api/slots/agent/state")


def test_comfyui_model_remove_description_names_include_shared() -> None:
    """The REST ``include_shared`` query param is passed as an extra arg; the tool must say so."""
    description = admin.TOOL_DESCRIPTIONS["comfyui_model_remove"]
    assert "include_shared" in description
    assert "affected" in description


@pytest.mark.asyncio
async def test_slot_set_defaults_tool_is_gone(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """ADR-0029: ``slot_set_defaults`` was deleted (the route now only rebinds
    ``default``; a model swap is ``model_swap`` / ``slot_edit``). The name no
    longer dispatches and is in no classification set, alias map or schema."""
    assert "slot_set_defaults" not in admin.AUTONOMOUS_WRITE_TOOLS
    assert "slot_set_defaults" not in admin.TOOL_DESCRIPTIONS
    assert "slot_set_defaults" not in admin.TOOL_PARAM_HINTS
    assert "PATCH:/api/slots/{name}/defaults" not in admin.TOOL_NAME_ALIASES
    assert all("slot_set_defaults" not in names for names in admin.TOOL_NAME_ALIASES.values())

    result = await admin.dispatch(
        tool="slot_set_defaults",
        args={"name": "agent", "default": "m1"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.unknown_tool"
    assert queue.list_pending() == []
    assert not mock_transport["calls"]


@pytest.mark.asyncio
async def test_slot_rename_is_gated(queue: ApprovalQueue, mock_transport: dict[str, Any]) -> None:
    result = await admin.dispatch(
        tool="slot_rename",
        args={"name": "agent", "new_name": "steward"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    assert mock_transport["calls"] == []
    aid = result["approval_id"]
    await queue.approve(aid)
    method, url, payload, _ = mock_transport["calls"][-1]
    assert method == "POST"
    assert url == "http://t/api/slots/agent/rename"
    assert payload == {"new_name": "steward"}


@pytest.mark.asyncio
async def test_model_set_default_is_autonomous_write(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="model_set_default",
        args={"model_id": "qwen3-4b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"ok": "post"}
    assert queue.list_pending() == []
    method, url, payload, _ = mock_transport["calls"][-1]
    assert (method, url) == ("POST", "http://t/api/models/qwen3-4b/default")
    assert payload == {}


@pytest.mark.asyncio
async def test_model_pull_delete_is_autonomous_write(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """Clears a TERMINAL pull job's bookkeeping only — low blast radius,
    stays autonomous like model_pull_cancel (not gated like model_delete)."""
    result = await admin.dispatch(
        tool="model_pull_delete",
        args={"model_id": "qwen3-4b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"ok": "delete"}
    assert queue.list_pending() == []
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("DELETE", "http://t/api/models/pulls/qwen3-4b")


@pytest.mark.asyncio
async def test_system_info_is_autonomous_read(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="system_info",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    # Projected (#3856): live serving backends first, the REST body otherwise intact.
    assert next(iter(result)) == "serving_backends"
    assert result["ok"] == "get"
    calls = [(m, u) for m, u, _, _ in mock_transport["calls"]]
    assert calls == [("GET", "http://t/api/system-info"), ("GET", "http://t/api/backends")]


@pytest.mark.asyncio
async def test_gated_entry_names_the_path_args_even_after_a_long_body_field(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """#3052: the approval card renders ``target_args`` first, whatever the agent's key order."""
    await admin.dispatch(
        tool="slot_rename",
        args={"new_name": "n" * 300, "name": "agent"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert queue.list_pending()[0]["target_args"] == ["name"]


@pytest.mark.asyncio
async def test_bench_queue_delete_is_gated(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="bench_queue_delete",
        args={"item_id": "abcd1234"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    assert mock_transport["calls"] == []
    aid = result["approval_id"]
    await queue.approve(aid)
    method, url, _, _ = mock_transport["calls"][-1]
    assert (method, url) == ("DELETE", "http://t/api/benchmarks/queue/abcd1234")


def test_excluded_tools_never_collide_with_the_live_catalog() -> None:
    """EXCLUDED_TOOLS documents deliberate non-exposure (tier b, §4.3) —
    a label landing in both tables would mean a tool is simultaneously
    'shipped' and 'excluded', which _validate_catalog must reject."""
    catalog = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    assert set(admin.EXCLUDED_TOOLS).isdisjoint(catalog)
    assert all(reason.strip() for reason in admin.EXCLUDED_TOOLS.values())


def test_validate_catalog_catches_excluded_tools_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(admin.EXCLUDED_TOOLS, "slot_list", "bogus collision")
    with pytest.raises(RuntimeError, match="slot_list"):
        admin._validate_catalog()


# ── #1468: the MCP tool error envelope is one shape on every path ─────────────
#
# REST-forwarded failures used to return the hal0 REST envelope VERBATIM inside
# the `error` key — i.e. {"error": {"error": {"code": ...}}} — while every
# in-process path (unknown_tool, missing_arg, the memory dispatcher) returns a
# flat {"error": {"code": ...}}. A client branching on result["error"]["code"]
# saw None for every REST-forwarded 4xx/5xx.


@pytest.fixture
def error_transport(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch httpx so the REST call returns a configurable failure body."""

    captured: dict[str, Any] = {"status": 400, "payload": {}, "text": ""}

    class _MockResponse:
        def __init__(self) -> None:
            self.status_code = captured["status"]
            self.text = captured["text"]

        def json(self) -> Any:
            payload = captured["payload"]
            if payload is None:
                raise json_module.JSONDecodeError("no json", "", 0)
            return payload

    class _MockClient:
        def __init__(self, *, base_url: str, timeout: float, **_: Any) -> None:
            pass

        async def __aenter__(self) -> _MockClient:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def get(self, url: str, params: Any = None, headers: Any = None) -> _MockResponse:
            return _MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
    return captured


async def _dispatch_error(queue: ApprovalQueue) -> dict[str, Any]:
    return await admin.dispatch(
        tool="slot_status",
        args={"name": "brain"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )


@pytest.mark.asyncio
async def test_rest_failure_lifts_hal0_envelope_to_flat_error_code(
    queue: ApprovalQueue, error_transport: dict[str, Any]
) -> None:
    """A hal0 REST envelope is unwrapped so ``error.code`` is reachable at the
    same depth every other MCP error path uses (#1468)."""
    error_transport["status"] = 404
    error_transport["payload"] = {
        "error": {"code": "slot.not_found", "message": "no such slot", "details": {"name": "brain"}}
    }
    result = await _dispatch_error(queue)

    assert result["status"] == "error"
    assert result["http_status"] == 404
    # The whole point: flat, not result["error"]["error"]["code"].
    assert result["error"]["code"] == "slot.not_found"
    assert result["error"]["message"] == "no such slot"
    assert result["error"]["details"] == {"name": "brain"}
    assert "error" not in result["error"]


@pytest.mark.asyncio
async def test_rest_failure_error_shape_matches_in_process_errors(
    queue: ApprovalQueue, error_transport: dict[str, Any]
) -> None:
    """The REST path and the in-process path agree on where ``code`` lives —
    that agreement IS the contract this item is about."""
    error_transport["status"] = 500
    error_transport["payload"] = {"error": {"code": "slot.boom", "message": "x", "details": {}}}
    rest = await _dispatch_error(queue)

    in_process = await admin.dispatch(
        tool="definitely_not_a_tool",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )

    assert in_process["error"]["code"] == "mcp.unknown_tool"
    assert isinstance(rest["error"].get("code"), str)
    # Same depth, same key — a client needs exactly one accessor.
    assert set(["code"]).issubset(rest["error"].keys())
    assert set(["code"]).issubset(in_process["error"].keys())


@pytest.mark.asyncio
async def test_rest_failure_without_hal0_envelope_still_gets_a_code(
    queue: ApprovalQueue, error_transport: dict[str, Any]
) -> None:
    """A non-hal0 body (a bare FastAPI ``{"detail": …}``, a proxy's HTML) must
    still produce a branchable code rather than a shapeless passthrough."""
    error_transport["status"] = 502
    error_transport["payload"] = {"detail": "Bad Gateway"}
    result = await _dispatch_error(queue)

    assert result["status"] == "error"
    assert result["http_status"] == 502
    assert isinstance(result["error"]["code"], str)
    assert result["error"]["code"]  # non-empty
    # The original body must not be lost — it's the only diagnostic there is.
    assert "Bad Gateway" in str(result["error"])


@pytest.mark.asyncio
async def test_rest_failure_with_unparseable_body_still_gets_a_code(
    queue: ApprovalQueue, error_transport: dict[str, Any]
) -> None:
    """A body that isn't JSON at all (nginx 502 HTML) keeps the same shape."""
    error_transport["status"] = 502
    error_transport["payload"] = None  # forces JSONDecodeError
    error_transport["text"] = "<html>502 Bad Gateway</html>"
    result = await _dispatch_error(queue)

    assert result["status"] == "error"
    assert result["http_status"] == 502
    assert isinstance(result["error"]["code"], str)
    assert "502 Bad Gateway" in str(result["error"])


# ── #1796: tool-argument errors must surface as isError:true ────────────────
#
# ``dispatch()``'s ``{"status": "error", ...}`` return is a normal value, not
# an exception — nothing told FastMCP the call failed, so every registered
# tool answered isError:false even for a hard argument-validation failure.
# ``model_show`` with no ``model_id`` hits ``_split_args``'s KeyError path
# (``mcp.missing_arg``) deterministically, no REST mocking required.


@pytest.mark.asyncio
async def test_registered_tool_raises_toolerror_on_missing_arg(queue: ApprovalQueue) -> None:
    from mcp.server.fastmcp.exceptions import ToolError

    server = admin.build_server(approval_queue=queue, base_url="http://t")
    with pytest.raises(ToolError):
        await server.call_tool("model_show", {"args": {}})


# ── #2025: the failure sentinel must not swallow error-STATE resources ───────
#
# The #1796 raise keyed on ``result.get("status") == "error"`` alone. A slot
# whose lifecycle state is ERROR serialises with top-level ``status: "error"``
# too (``serialize_slot`` mirrors ``state`` into ``status``), so a fully
# successful ``slot_status`` / ``slot_by_name`` / ``slot_by_id`` read of a
# crashed slot came back isError:true with the correct payload stringified
# into the error message and structuredContent dropped — while REST returned
# 200 for the identical resource. The sentinel must require the MCP layer's
# full failure envelope (``error`` dict with a string ``code``), which no
# slot payload can own.

_ERROR_STATE_SLOT: dict[str, Any] = {
    "name": "gpu-rocm",
    "state": "error",
    "status": "error",  # lifecycle mirror — NOT a failure envelope
    "port": 8083,
    "model_id": "qwen3:0.6b",
    "backend": "llamacpp",
    "metadata": {"backend": "llamacpp"},
    "last_used_at": None,
    "kind": "local",
    "id": 7,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["slot_status", "slot_by_name", "slot_by_id"])
async def test_error_state_slot_read_is_a_success_not_a_tool_failure(
    queue: ApprovalQueue, error_transport: dict[str, Any], tool: str
) -> None:
    """A 200 read of a slot in lifecycle state ``error`` must NOT raise
    ToolError — the full slot record flows through as a normal result."""
    error_transport["status"] = 200
    error_transport["payload"] = dict(_ERROR_STATE_SLOT)

    args = {"slot_id": 7} if tool == "slot_by_id" else {"name": "gpu-rocm"}
    server = admin.build_server(approval_queue=queue, base_url="http://t")
    result = await server.call_tool(tool, {"args": args})

    # convert_result=True hands back ``(content, structured)`` for
    # dict-returning tools — the structured payload must be the complete
    # slot record, not a stringified error message.
    _content, structured = result
    assert isinstance(structured, dict)
    assert structured["status"] == "error"  # the slot's own lifecycle field
    assert structured["name"] == "gpu-rocm"
    assert structured["state"] == "error"
    assert structured["model_id"] == "qwen3:0.6b"


@pytest.mark.asyncio
async def test_unknown_slot_read_still_raises_toolerror(
    queue: ApprovalQueue, error_transport: dict[str, Any]
) -> None:
    """A genuine lookup failure (REST 404, typed hal0 envelope) keeps the
    #1796 behaviour: ToolError → isError:true, code preserved."""
    from mcp.server.fastmcp.exceptions import ToolError

    error_transport["status"] = 404
    error_transport["payload"] = {
        "error": {"code": "slot.not_found", "message": "no such slot", "details": {"name": "nope"}}
    }

    server = admin.build_server(approval_queue=queue, base_url="http://t")
    with pytest.raises(ToolError) as excinfo:
        await server.call_tool("slot_status", {"args": {"name": "nope"}})
    assert "slot.not_found" in str(excinfo.value)


def test_is_failure_envelope_discriminates_envelope_from_domain_data() -> None:
    """Unit-pin the discriminator: only the MCP layer's own envelope shape
    (``status=="error"`` + ``error`` dict with string ``code``) is a failure."""
    # Every internal failure producer's shape → failure.
    assert admin._is_failure_envelope(
        {"status": "error", "error": {"code": "mcp.missing_arg", "detail": "name"}}
    )
    assert admin._is_failure_envelope(
        {"status": "error", "http_status": 502, "error": {"code": "mcp.rest_error"}}
    )
    # Domain data that merely shares the ``status`` string → not a failure.
    assert not admin._is_failure_envelope(dict(_ERROR_STATE_SLOT))
    assert not admin._is_failure_envelope({"status": "error"})
    assert not admin._is_failure_envelope({"status": "error", "error": "crashed at boot"})
    assert not admin._is_failure_envelope({"status": "ok", "error": {"code": "x"}})
    assert not admin._is_failure_envelope("error")
    assert not admin._is_failure_envelope(None)


@pytest.mark.asyncio
async def test_slot_lifecycle_tools_forward_with_the_lifecycle_budget(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """model_swap blocks on the slot state machine — 30s is not enough (#1832).

    ``_call_rest``'s generic 30s forward timeout is far under the server's own
    health-poll budget, so an agent driving a slot swap is told the call failed
    while it succeeds server-side — the same defect the CLI carried. The floor
    is read from the server modules, never from the budget module under test.
    """
    from hal0.providers.container import _HEALTH_TIMEOUT_S
    from hal0.slots.manager import SlotManager

    terminate = float(SlotManager._terminate_timeout_s)
    # swap is unload-then-load: one terminate, plus the health poll and the two
    # sequential pre-load evictions ``preload_evict.admit`` may run.
    floor = terminate + float(_HEALTH_TIMEOUT_S) + 2 * terminate

    await admin.dispatch(
        tool="model_swap",
        args={"name": "primary", "model_id": "qwen3:0.6b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert mock_transport["timeout"] >= floor, (
        f"model_swap forwarded at {mock_transport['timeout']}s, under the "
        f"{floor}s server worst case"
    )

    # npu_backend_load's handler awaits SlotManager.load on the dynamic NPU
    # slot in-request, so it blocks the same way and needs the same budget.
    # It is gated, so the REST hop only happens once approved.
    mock_transport["timeout"] = None
    pending = await admin.dispatch(
        tool="npu_backend_load",
        args={"model_id": "qwen3-4b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    await queue.approve(pending["approval_id"])
    assert mock_transport["timeout"] is not None, "npu_backend_load never reached REST"
    assert mock_transport["timeout"] >= floor

    # slot_delete unloads a running slot before removing it, so it blocks too.
    mock_transport["timeout"] = None
    pending = await admin.dispatch(
        tool="slot_delete",
        args={"name": "scratch"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    await queue.approve(pending["approval_id"])
    assert mock_transport["timeout"] is not None, "slot_delete never reached REST"
    # It can queue behind an in-flight load on that slot and then terminate,
    # so the generic 30s forward timeout — exactly the terminate bound, with
    # nothing left for the lock wait — is not enough.
    assert mock_transport["timeout"] >= float(_HEALTH_TIMEOUT_S) + terminate

    # capability_set drives the same state machine one level up: the route
    # awaits CapabilityOrchestrator.apply, which awaits SlotManager.load /
    # unload / swap inline. Budget the worst branch — swap — exactly as the
    # slot verbs do; the 30s generic forward is #1832 for agents.
    mock_transport["timeout"] = None
    pending = await admin.dispatch(
        tool="capability_set",
        args={"slot": "embed", "child": "embed", "model": "bge-small"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    await queue.approve(pending["approval_id"])
    assert mock_transport["timeout"] is not None, "capability_set never reached REST"
    assert mock_transport["timeout"] >= floor, (
        f"capability_set forwarded at {mock_transport['timeout']}s, under the "
        f"{floor}s server worst case"
    )

    # stack_apply fans the same state machine out over a whole stack:
    # StackApplyEngine.converge loads/swaps/restarts per entry and then unloads
    # every residual running slot, all inside the one request. It must clear at
    # least a multi-slot worst case, not the single-slot one.
    mock_transport["timeout"] = None
    pending = await admin.dispatch(
        tool="stack_apply",
        args={"slug": "daily-driver"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    await queue.approve(pending["approval_id"])
    assert mock_transport["timeout"] is not None, "stack_apply never reached REST"
    assert mock_transport["timeout"] >= 2 * floor, (
        f"stack_apply forwarded at {mock_transport['timeout']}s — it converges a "
        f"whole stack sequentially, so it cannot ride a single slot's {floor}s"
    )

    # A non-blocking read keeps the short generic default — the override is
    # scoped to the lifecycle tools, not a blanket widening.
    await admin.dispatch(
        tool="slot_list",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert mock_transport["timeout"] < floor


def test_server_stamps_hal0_version_not_sdk_version(queue: ApprovalQueue) -> None:
    """serverInfo.version must be hal0's own version, not the ``mcp`` SDK
    package version FastMCP falls back to when nothing sets it explicitly."""
    import hal0

    server = admin.build_server(approval_queue=queue, base_url="http://t")
    assert server._mcp_server.version == hal0.__version__


@pytest.mark.asyncio
async def test_lifecycle_budget_bounds_the_read_not_the_connect(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """A multi-minute lifecycle budget must not also be the TCP connect bound.

    ``httpx.AsyncClient(timeout=<float>)`` applies that value to every phase, so
    widening the forward budget from 30s to the slot lifecycle budget (#1832)
    also widened *connect*. Against a half-open hal0-api that turns a fast
    failure into a multi-minute hang — for ``stack_apply``, a 96-minute one.
    The CLI already splits these in ``hal0.cli._shared._client_timeout``; the
    MCP bridge has to do the same.
    """
    await admin.dispatch(
        tool="model_swap",
        args={"name": "primary", "model_id": "qwen3:0.6b"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )

    assert mock_transport["connect_timeout"] == admin._CONNECT_TIMEOUT_S, (
        f"connect bound is {mock_transport['connect_timeout']}s, expected the "
        f"short {admin._CONNECT_TIMEOUT_S}s bound"
    )
    assert mock_transport["connect_timeout"] < mock_transport["timeout"], (
        "connect must stay well under the read budget, otherwise the lifecycle "
        "budget is being spent waiting for a socket that will never open"
    )


def test_max_slot_lifecycle_timeout_covers_every_bridge_tool() -> None:
    """The advertised worst case must really be the worst of the table."""
    assert admin.max_slot_lifecycle_timeout_s() == max(admin._SLOT_LIFECYCLE_TIMEOUT_S.values())
    assert admin.max_slot_lifecycle_timeout_s() == admin._SLOT_LIFECYCLE_TIMEOUT_S["stack_apply"]


# ── Path-argument integrity (#3051) ─────────────────────────────────────────
#
# The approval card names the raw argument. The URL that runs after approval
# must act on exactly that resource, so (a) a value that cannot travel as ONE
# URL path segment is refused before any card exists, and (b) every other value
# reaches the server as the literal characters the card showed.

#: Not representable as a single path segment, or not spelled the same on the
#: approval card as in the URL: empty, dot-only (httpx collapses them), a '/', a
#: control character (C0, DEL, C1), an invisible format character (zero-width,
#: bidi, BOM), a lone surrogate (not encodable), and anything that is not a
#: string (the card shows JSON, the URL would show ``str()``: ``None``, ``True``,
#: ``1.0`` vs ``1``, a repr, and an int a JS client cannot hold exactly).
_UNSENDABLE_PATH_VALUES: list[Any] = [
    "..",
    ".",
    "",
    "a/b",
    "a\nb",
    "a\x00b",
    "a\x7fb",
    "a\x85b",
    "pri\u200bmary",
    "a\u202eb",
    "a\u2066b",
    "\ufeffa",
    "\ud800",
    None,
    True,
    False,
    1.0,
    ["a"],
    {"a": 1},
    2**53,
    -(2**53),
]

#: Valid but awkward: each one changes meaning if pasted into a URL raw.
_AWKWARD_PATH_VALUES = ["a:b", "x y", "a%6Bb", "a?b", "a#b", "é", "100%", "a+b", "{x}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", _UNSENDABLE_PATH_VALUES, ids=[ascii(v) for v in _UNSENDABLE_PATH_VALUES]
)
@pytest.mark.parametrize("tool", ["slot_delete", "slot_status"], ids=["gated", "ungated"])
async def test_unsendable_path_arg_is_refused_before_approval_and_before_rest(
    tool: str, value: str, queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool=tool,
        args={"name": value},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "mcp.invalid_arg"
    assert queue.list_all() == [], "the operator must never see a card for a refused argument"
    assert mock_transport["calls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [42, 0, -7, 2**53 - 1], ids=ascii)
async def test_integer_path_arg_below_2_53_is_sent_as_its_decimal_spelling(
    value: int, queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """JSON and ``str()`` spell these identically, so card and URL agree."""
    result = await admin.dispatch(
        tool="slot_status",
        args={"name": value},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result == {"ok": "get"}
    assert mock_transport["calls"][-1][:2] == ("GET", f"http://t/api/slots/{value}")


@pytest.mark.asyncio
async def test_every_path_arg_of_a_multi_arg_tool_is_checked(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    assert admin._PATH_ARGS["capability_set"] == ("slot", "child")
    result = await admin.dispatch(
        tool="capability_set",
        args={"slot": "primary", "child": ".."},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.invalid_arg"
    assert queue.list_all() == []
    assert mock_transport["calls"] == []


@pytest.mark.asyncio
async def test_slash_refusal_keeps_the_model_pull_hint(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "org/repo"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.invalid_arg"
    assert "hf_repo" in result["error"]["detail"]
    assert queue.list_all() == []


@pytest.mark.asyncio
async def test_missing_path_arg_on_a_gated_tool_is_refused_before_approval(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="slot_delete",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.missing_arg"
    assert queue.list_all() == []
    assert mock_transport["calls"] == []


# #3806: the seven gated tools whose only required args are BODY fields. The
# advertised inputSchema marks them required, so an empty call must be refused
# inline like a missing path arg, not queued for an approval that can only 422.
_BODY_REQUIRED_GATED = {
    "comfyui_pin": {"pinned": True},
    "comfyui_switchover": {"mode": "gpu"},
    "npu_backend_load": {"model_id": "m"},
    "npu_backend_unload": {"slot_name": "s"},
    "profile_create": {"name": "p"},
    "slot_create": {"name": "s", "model": "m"},
    "upstream_create": {"name": "u"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_BODY_REQUIRED_GATED))
async def test_missing_required_body_arg_on_a_gated_tool_is_refused_before_approval(
    tool: str, queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    required = admin.tool_param_schema(tool)["required"]
    assert required, f"{tool} must advertise required args"
    result = await admin.dispatch(
        tool=tool,
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == "mcp.missing_arg"
    assert repr(required[0]) in result["error"]["detail"]
    assert queue.list_all() == []
    assert mock_transport["calls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_BODY_REQUIRED_GATED))
async def test_gated_tool_with_its_required_body_args_still_queues(
    tool: str, queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool=tool,
        args=dict(_BODY_REQUIRED_GATED[tool]),
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    assert len(queue.list_all()) == 1


@pytest.mark.asyncio
async def test_one_of_several_required_body_args_missing_is_refused(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="slot_create",
        args={"name": "s"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.missing_arg"
    assert "'model'" in result["error"]["detail"]
    assert queue.list_all() == []


@pytest.mark.asyncio
async def test_path_arg_tool_missing_only_its_required_body_arg_is_refused(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """slot_rename has the path arg but not the body ``new_name``: same refusal."""
    result = await admin.dispatch(
        tool="slot_rename",
        args={"name": "s"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["error"]["code"] == "mcp.missing_arg"
    assert "'new_name'" in result["error"]["detail"]
    assert queue.list_all() == []


@pytest.mark.asyncio
async def test_every_gated_tool_with_empty_args_queues_only_if_it_requires_nothing(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """The release kit's mechanical sweep: {} never queues a tool that advertises required args."""
    for tool in sorted(admin.GATED_TOOLS):
        result = await admin.dispatch(
            tool=tool,
            args={},
            client_id="pi",
            bearer="t",
            base_url="http://t",
            approval_queue=queue,
        )
        if admin.tool_param_schema(tool)["required"]:
            assert result["status"] == "error", tool
            assert result["error"]["code"] == "mcp.missing_arg", tool
        else:
            assert result["status"] == "pending_approval", tool
    assert mock_transport["calls"] == []


@pytest.mark.asyncio
async def test_approved_call_reaches_the_server_with_the_literal_argument(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """A '?' or '%' in an accepted argument must not end or rewrite the path."""
    for value, segment in (
        ("junk?x", "junk%3Fx"),
        ("%6Dy-model", "%256Dy-model"),
        ("a:b", "a%3Ab"),
    ):
        pending = await admin.dispatch(
            tool="model_delete",
            args={"model_id": value},
            client_id="pi",
            bearer="t",
            base_url="http://t",
            approval_queue=queue,
        )
        assert pending["status"] == "pending_approval"
        await queue.approve(pending["approval_id"])
        method, url, *_ = mock_transport["calls"][-1]
        assert (method, url) == ("DELETE", f"http://t/api/models/{segment}")


@pytest.mark.asyncio
async def test_execute_time_rechecks_args_that_changed_after_approval_was_queued(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """The approve-time executor must not trust args it did not just validate."""
    pending = await admin.dispatch(
        tool="slot_delete",
        args={"name": "primary"},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    entry = queue.get(pending["approval_id"])
    assert entry is not None
    entry.args["name"] = ".."

    resolved = await queue.approve(pending["approval_id"])

    assert resolved["result"]["error"]["code"] == "mcp.invalid_arg"
    assert mock_transport["calls"] == []


def _templated_routes() -> list[tuple[str, str, str, tuple[str, ...]]]:
    """(tool, method, template, path-arg names) for every route with path args."""
    rows = [
        (tool, *admin._REST_MAP[tool], names) for tool, names in sorted(admin._PATH_ARGS.items())
    ]
    assert len(rows) > 20, "route map not installed; the per-route checks would pass vacuously"
    return rows


def test_every_route_template_keeps_its_shape_through_real_httpx() -> None:
    """No segment collapse, no truncation at '?'/'#', every value recoverable."""
    for tool, _method, template, names in _templated_routes():
        pattern = re.compile(
            "^" + "([^/?#]+)".join(re.escape(part) for part in re.split(r"\{\w+\}", template)) + "$"
        )
        for value in _AWKWARD_PATH_VALUES:
            sent = {name: f"{value}~{i}" for i, name in enumerate(names)}
            parsed = httpx.URL(admin._format_url("http://hal0.test", template, sent))
            where = f"{tool} {template} value={value!r}"
            assert parsed.query == b"" and parsed.fragment == "", where
            match = pattern.match(parsed.raw_path.decode("ascii"))
            assert match is not None, f"{where}: raw path {parsed.raw_path!r} left the template"
            assert [unquote(g) for g in match.groups()] == [sent[n] for n in names], where


@pytest.mark.asyncio
async def test_every_route_template_round_trips_through_starlette_routing() -> None:
    """The server must hand the handler exactly the value the card showed.

    Starlette's ``TestClient`` unquotes ``url.path`` a second time (it is
    already decoded by httpx), which would turn ``%6D`` into ``m`` here and
    not on a real server, so this drives the app through ``httpx.ASGITransport``
    — a single decode, the same as uvicorn.
    """
    app = FastAPI()

    async def _echo(request: Request) -> JSONResponse:
        return JSONResponse(
            {"route": request.scope["route"].path, "params": dict(request.path_params)}
        )

    rows = _templated_routes()
    for method, template in sorted({(m, t) for _tool, m, t, _names in rows}):
        app.add_api_route(template, _echo, methods=[method])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://hal0.test"
    ) as client:
        for tool, method, template, names in rows:
            for value in _AWKWARD_PATH_VALUES:
                sent = {name: f"{value}~{i}" for i, name in enumerate(names)}
                response = await client.request(
                    method, admin._format_url("http://hal0.test", template, sent)
                )
                where = f"{tool} {template} value={value!r}"
                assert response.status_code == 200, where
                assert response.json() == {"route": template, "params": sent}, where


def test_memory_add_advertises_text_and_the_per_call_private_flag() -> None:
    """hal0-admin only advertises ``args``; without a hint a model never learns that
    ``private`` exists, and one sent at the top level is dropped."""
    schema = admin.tool_param_schema("memory_add")
    assert schema["properties"]["text"]["type"] == "string"
    assert schema["properties"]["private"]["type"] == "boolean"
    assert "text" in schema["required"]
    assert "more private" in schema["properties"]["private"]["description"]


@pytest.mark.asyncio
async def test_memory_add_private_nested_under_args_reaches_the_dispatcher(
    queue: ApprovalQueue,
) -> None:
    dispatcher = AsyncMock(return_value={"status": "ok", "id": "x"})
    await admin.dispatch(
        tool="memory_add",
        args={"text": "secret", "private": True},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
    )
    dispatcher.assert_awaited_once_with("memory_add", {"text": "secret", "private": True})


def test_mcp_profile_update_accepts_reasoning_fields() -> None:
    for tool in ("profile_create", "profile_update"):
        props = admin.tool_param_schema(tool)["properties"]
        assert "high" in props["reasoning_effort"]["enum"]
        assert props["reasoning_budget"]["minimum"] == -1
    assert "reasoning_budget" in admin.TOOL_DESCRIPTIONS["profile_update"]


def test_mcp_profile_create_budget_hint_is_integer_only() -> None:
    """ProfileBody.reasoning_budget is a non-null int: null would 422 on create."""
    create = admin.tool_param_schema("profile_create")["properties"]["reasoning_budget"]
    update = admin.tool_param_schema("profile_update")["properties"]["reasoning_budget"]
    assert create["type"] == "integer"
    assert update["type"] == ["integer", "null"]


@pytest.mark.asyncio
async def test_slot_load_forwards_unload_npu_holder(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """#3666: the opt-in waits for approval, then reaches POST /load as a body field."""
    result = await admin.dispatch(
        tool="slot_load",
        args={"name": "px", "unload_npu_holder": True},
        client_id="pi",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    assert mock_transport["calls"] == []
    await queue.approve(result["approval_id"])
    method, url, body, _headers = mock_transport["calls"][-1]
    assert (method, url) == ("POST", "http://t/api/slots/px/load")
    assert body == {"unload_npu_holder": True}


def test_slot_load_gates_only_with_unload_npu_holder_true() -> None:
    """#3666: the opt-in unloads a pinned FLM anchor, so an agent needs approval for it.

    Same ``is True`` test the load route applies to its body: anything that
    would unload gates, anything the route ignores stays autonomous.
    """
    assert admin.is_gated("slot_load", {"name": "px", "unload_npu_holder": True}) is True
    assert admin.is_gated("slot_load", {"name": "px"}) is False
    assert admin.is_gated("slot_load", {"name": "px", "unload_npu_holder": False}) is False
    assert admin.is_gated("slot_load", {"name": "px", "unload_npu_holder": None}) is False


@pytest.mark.asyncio
async def test_slot_unload_force_gates_then_reaches_route_as_body_force(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    """#4634: force unloads a pinned slot, so it waits for approval, then rides in the body."""
    assert admin.is_gated("slot_unload", {"name": "px", "force": True}) is True
    assert admin.is_gated("slot_unload", {"name": "px"}) is False
    assert admin.is_gated("slot_unload", {"name": "px", "force": False}) is False
    assert "force" in admin.tool_param_schema("slot_unload")["properties"]
    result = await admin.dispatch(
        tool="slot_unload",
        args={"name": "px", "force": True},
        client_id="pi",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["status"] == "pending_approval"
    await queue.approve(result["approval_id"])
    method, url, body, _headers = mock_transport["calls"][-1]
    assert (method, url) == ("POST", "http://t/api/slots/px/unload")
    assert body == {"force": True}


@pytest.mark.asyncio
async def test_slot_load_without_the_opt_in_runs_autonomously(
    queue: ApprovalQueue, mock_transport: dict[str, Any]
) -> None:
    result = await admin.dispatch(
        tool="slot_load",
        args={"name": "px"},
        client_id="pi",
        bearer=None,
        base_url="http://t",
        approval_queue=queue,
    )
    assert result.get("status") != "pending_approval"
    method, url, _body, _headers = mock_transport["calls"][-1]
    assert (method, url) == ("POST", "http://t/api/slots/px/load")


def test_slot_load_and_restart_document_unload_npu_holder() -> None:
    for tool in ("slot_load", "slot_restart"):
        schema = admin.tool_param_schema(tool)
        prop = schema["properties"]["unload_npu_holder"]
        assert prop["type"] == "boolean"
        assert "NPU" in prop["description"]
    assert "unload_npu_holder" in admin.TOOL_DESCRIPTIONS["slot_load"]


# ── per-model upstream tools ──────────────────────────────────────────────────

_MODEL_TOOLS = ("upstream_models", "upstream_refresh", "upstream_model_update", "provider_probe")


@pytest.mark.asyncio
async def test_model_tools_are_registered(queue: ApprovalQueue) -> None:
    server = admin.build_server(approval_queue=queue, base_url="http://t")
    registered = {t.name for t in await server.list_tools()}
    assert set(_MODEL_TOOLS) <= registered


def test_model_tool_classification() -> None:
    # refresh rewrites upstreams.toml on an unconverted row, so it is gated.
    assert {"upstream_model_update", "provider_probe", "upstream_refresh"} <= admin.GATED_TOOLS
    assert "upstream_models" in admin.AUTONOMOUS_READ_TOOLS
    assert "upstream_refresh" not in admin.AUTONOMOUS_READ_TOOLS
    for tool in _MODEL_TOOLS:
        assert tool not in admin.AUTONOMOUS_WRITE_TOOLS


def test_model_tools_route_to_the_real_routes() -> None:
    assert admin._REST_MAP["upstream_models"] == ("GET", "/api/upstreams/{name}/models")
    assert admin._REST_MAP["upstream_refresh"] == ("POST", "/api/upstreams/{name}/refresh")
    assert admin._REST_MAP["upstream_model_update"][0] == "PATCH"
    assert admin._REST_MAP["provider_probe"] == ("POST", "/api/providers/probe")


def test_provider_probe_schema_takes_no_key() -> None:
    props = admin.tool_param_schema("provider_probe")["properties"]
    assert {"catalog_id", "url", "auth_style", "auth_header"} <= set(props)
    assert not {p for p in props if "key" in p.lower() or "secret" in p.lower()}


def test_upstream_create_lists_every_preset_and_takes_models() -> None:
    from hal0.upstreams.presets import load_presets

    ids = set(load_presets())
    assert len(ids) >= 11
    description = admin.TOOL_DESCRIPTIONS["upstream_create"]
    catalog_hint = admin.TOOL_PARAM_HINTS["upstream_create"]["properties"]["catalog_id"]
    for preset_id in ids:
        assert preset_id in description
        assert preset_id in catalog_hint["description"]
    assert admin.TOOL_PARAM_HINTS["upstream_create"]["properties"]["models"]["type"] == "array"


def test_upstream_model_update_schema_requires_its_path_args_and_lists_values() -> None:
    schema = admin.tool_param_schema("upstream_model_update")
    assert schema["required"] == ["name", "model_id"]
    props = schema["properties"]
    from hal0.config.schema import VALID_PRICE_UNITS
    from hal0.upstreams.catalog import MODEL_TYPES

    for t in MODEL_TYPES:
        assert t in props["type"]["description"]
    for unit in VALID_PRICE_UNITS:
        assert unit in props["price_unit"]["description"]


@pytest.mark.asyncio
async def test_upstream_model_update_forwards_a_slashed_model_id(
    mock_transport: dict[str, Any],
) -> None:
    result = await admin._execute_tool(
        tool="upstream_model_update",
        args={"name": "openrouter", "model_id": "qwen/qwen3-coder:free", "enabled": True},
        bearer="t",
        base_url="http://t",
        memory_dispatcher=None,
    )
    assert result == {"ok": "patch"}
    method, url, body, _headers = mock_transport["calls"][-1]
    assert method == "PATCH"
    assert unquote(url) == "http://t/api/upstreams/openrouter/models/qwen/qwen3-coder:free"
    assert url.count("/models/") == 1
    assert body == {"enabled": True}


@pytest.mark.asyncio
async def test_upstream_models_refuses_a_slash_in_the_upstream_name(
    mock_transport: dict[str, Any],
) -> None:
    result = await admin._execute_tool(
        tool="upstream_models",
        args={"name": "a/b"},
        bearer="t",
        base_url="http://t",
        memory_dispatcher=None,
    )
    assert result["status"] == "error"
    assert mock_transport["calls"] == []


def test_system_info_description_says_backends_are_catalogue_defaults() -> None:
    """#3811: the steward must not read a runner's default lane as the live backend."""
    desc = admin.TOOL_DESCRIPTIONS["system_info"]
    assert "catalogue default" in desc
    assert "backend_list" in desc
    assert "serving_backends" in desc
    assert "default_lane" in desc


_REST_SYSTEM_INFO = {
    "hardware": {"kfd_present": False},
    "features": {},
    "backends": {
        "standard": {
            "state": "installed",
            "backend": "rocm",
            "supported_backends": ["rocm", "vulkan"],
        },
        "cpu": {"state": "installable", "backend": "cpu"},
    },
    "podman_context": "rootful",
}


def _fake_rest(monkeypatch: pytest.MonkeyPatch, backend_rows: Any) -> None:
    import copy

    async def fake(*, url: str, **_: Any) -> Any:
        if url.endswith("/api/system-info"):
            return copy.deepcopy(_REST_SYSTEM_INFO)
        assert url.endswith("/api/backends")
        return backend_rows

    monkeypatch.setattr(admin, "_call_rest", fake)


@pytest.mark.asyncio
async def test_system_info_projection_renames_lane_and_adds_serving(
    queue: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3856: no `backend` on catalogue rows; live serving backends come first."""
    _fake_rest(
        monkeypatch,
        [
            {"id": "vulkan", "label": "Vulkan", "loaded": [{"modelId": "qwen3-4b"}]},
            {"id": "rocm", "label": "ROCm", "loaded": []},
        ],
    )
    result = await admin.dispatch(
        tool="system_info",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert next(iter(result)) == "serving_backends"
    assert result["serving_backends"] == [
        {"id": "vulkan", "label": "Vulkan", "models": ["qwen3-4b"]}
    ]
    for row in result["backends"].values():
        assert "backend" not in row
    assert result["backends"]["standard"]["default_lane"] == "rocm"
    assert result["backends"]["standard"]["supported_backends"] == ["rocm", "vulkan"]
    assert result["hardware"] == {"kfd_present": False}


@pytest.mark.asyncio
async def test_system_info_projection_empty_list_when_nothing_serving(
    queue: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_rest(monkeypatch, [{"id": "vulkan", "loaded": []}])
    result = await admin.dispatch(
        tool="system_info",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["serving_backends"] == []
    assert "serving_backends_error" not in result


@pytest.mark.asyncio
async def test_system_info_projection_flags_unavailable_live_status(
    queue: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_rest(monkeypatch, {"status": "error", "error": {"code": "x"}})
    result = await admin.dispatch(
        tool="system_info",
        args={},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert result["serving_backends"] == []
    assert "backend_list" in result["serving_backends_error"]
