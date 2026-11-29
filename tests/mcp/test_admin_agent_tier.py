"""The agent tier's tool split on the admin MCP server (ADR-0065 section 4, #4178).

For a caller of the ``agent`` tier, a tool that changes a slot's configuration
or the model registry waits in the approval inbox. Starting, stopping and
reloading what is already configured runs as before. An admin caller is not
affected, and no persona overlay loosens a gated call for an agent caller.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hal0.mcp import admin
from hal0.mcp.admin import ToolPolicy
from hal0.mcp.approval_queue import ApprovalQueue

CONFIGURED_MODEL = "qwen-configured"
OTHER_MODEL = "qwen-other"


class _RecordingQueue(ApprovalQueue):
    """An approval queue that carries the memory calls made in its own test."""

    def __init__(self) -> None:
        super().__init__()
        self.memory_calls: list[str] = []


@pytest.fixture
def queue() -> _RecordingQueue:
    return _RecordingQueue()


@pytest.fixture
def rest(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch httpx.AsyncClient: record every REST call, answer a slot config read."""
    captured: dict[str, Any] = {"calls": [], "config_status": 200}

    class _Response:
        def __init__(self, status: int, payload: Any) -> None:
            self.status_code = status
            self._payload = payload
            self.text = ""
            self.headers: dict[str, str] = {}

        def json(self) -> Any:
            return self._payload

    class _Client:
        def __init__(self, *, base_url: str, timeout: Any, **_: Any) -> None:
            return None

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        def _answer(self, method: str, url: str, body: Any) -> _Response:
            captured["calls"].append((method, url, body))
            if method == "GET" and url.endswith("/config"):
                status = captured["config_status"]
                if status != 200:
                    return _Response(status, {"error": {"code": "slot.not_found"}})
                return _Response(200, {"name": "primary", "model": {"default": CONFIGURED_MODEL}})
            return _Response(200, {"ok": method.lower()})

        async def get(self, url: str, params: Any = None, headers: Any = None) -> _Response:
            return self._answer("GET", url, params)

        async def post(self, url: str, json: Any = None, headers: Any = None) -> _Response:
            return self._answer("POST", url, json)

        async def put(self, url: str, json: Any = None, headers: Any = None) -> _Response:
            return self._answer("PUT", url, json)

        async def patch(self, url: str, json: Any = None, headers: Any = None) -> _Response:
            return self._answer("PATCH", url, json)

        async def delete(self, url: str, params: Any = None, headers: Any = None) -> _Response:
            return self._answer("DELETE", url, params)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return captured


#: (tool, args) the agent tier gates.
GATED_FOR_AGENT: list[tuple[str, dict[str, Any]]] = [
    ("slot_edit", {"name": "primary", "profile": "dense"}),
    ("model_assign", {"name": "primary", "model": OTHER_MODEL}),
    ("model_edit", {"model_id": OTHER_MODEL, "name": "renamed"}),
    ("model_set_default", {"model_id": OTHER_MODEL}),
    ("model_scan", {"prune": True}),
    ("model_scan", {"rows": [{"path": "/models/a.gguf"}]}),
    ("model_scan_preview", {"paths": ["/models"]}),
    ("model_validate", {"mmproj": "/models/mmproj.gguf"}),
    ("model_validate", {"draft": "/models/draft.gguf"}),
    ("model_validate", {"path": "/models/a.gguf", "name": "a"}),
    ("model_store_probe", {"path": "/models"}),
    ("slot_load", {"name": "primary", "model_id": OTHER_MODEL}),
    ("slot_load", {"name": "primary", "model": OTHER_MODEL}),
    ("model_swap", {"name": "primary", "model_id": OTHER_MODEL}),
    # Gated for an agent by the second Decision on #4178: a directive shapes
    # what every caller of the bank gets back, and the other three stop or
    # remove work someone else may have started.
    ("memory_directive_create", {"bank_id": "shared", "name": "d", "content": "c"}),
    ("memory_directive_update", {"bank_id": "shared", "directive_id": "d1", "content": "c"}),
    ("model_pull_cancel", {"model_id": OTHER_MODEL}),
    ("model_pull_delete", {"model_id": OTHER_MODEL}),
    ("comfyui_job_cancel", {"model_id": OTHER_MODEL}),
]

#: The write tools a caller of the agent tier runs only after approval, by the
#: two Decisions on #4178. Every autonomous write tool is either here or in
#: ``admin.AGENT_FREE_WRITE_TOOLS``; a new tool must be added to one of them.
AGENT_GATED_WRITES: frozenset[str] = frozenset(
    {
        "slot_edit",
        "model_assign",
        "model_edit",
        "model_set_default",
        "memory_directive_create",
        "memory_directive_update",
        "model_pull_cancel",
        "model_pull_delete",
        "comfyui_job_cancel",
    }
)

#: The agent free-list, as the second Decision on #4178 names it.
EXPECTED_FREE: frozenset[str] = frozenset(
    {
        "slot_load",
        "slot_unload",
        "model_swap",
        "settings_reload",
        "hardware_reprobe",
        "model_scan",
        "memory_add",
        "memory_delete",
        "memory_curate",
        "memory_mental_model_create",
        "memory_mental_model_update",
        "memory_mental_model_refresh",
        "memory_operation_cancel",
        "memory_operation_retry",
        "memory_bank_consolidate",
    }
)

#: (tool, args) the agent tier runs without approval.
FREE_FOR_AGENT: list[tuple[str, dict[str, Any]]] = [
    ("slot_load", {"name": "primary"}),
    ("slot_unload", {"name": "primary"}),
    ("model_swap", {"name": "primary", "model_id": CONFIGURED_MODEL}),
    ("settings_reload", {}),
    ("hardware_reprobe", {}),
    ("model_scan", {}),
    ("model_scan", {"prune": False}),
    ("model_scan", {"rows": None}),
    ("model_scan_preview", {}),
    ("model_scan_preview", {"paths": []}),
    ("model_validate", {"name": "a", "capabilities": ["chat"]}),
    ("model_validate", {"mmproj": None, "draft": ""}),
    ("memory_add", {"text": "a fact"}),
    ("memory_delete", {"ids": ["a"]}),
    ("memory_curate", {}),
    ("memory_mental_model_create", {"name": "m", "source_query": "q"}),
    ("memory_mental_model_update", {"model_id": "m1", "name": "m"}),
    ("memory_mental_model_refresh", {"model_id": "m1"}),
    ("memory_operation_cancel", {"operation_id": "op1"}),
    ("memory_operation_retry", {"operation_id": "op1"}),
    ("memory_bank_consolidate", {}),
]


async def _dispatch(
    queue: ApprovalQueue,
    tool: str,
    args: dict[str, Any],
    *,
    caller_tier: str | None,
    policy: ToolPolicy | None = None,
) -> dict[str, Any]:
    return await admin.dispatch(
        tool=tool,
        args=dict(args),
        client_id="agent:hermes" if caller_tier == "agent" else "operator",
        bearer="service-key",
        base_url="http://t",
        approval_queue=queue,
        policy=policy,
        caller_tier=caller_tier,
        memory_dispatcher=_memory_dispatcher(queue),
    )


def _memory_dispatcher(queue: ApprovalQueue) -> Any:
    """Record each memory call on the test's own queue, never in module state."""
    calls = queue.memory_calls if isinstance(queue, _RecordingQueue) else []

    async def _run(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append(tool)
        return {"ok": tool}

    return _run


def _ran(rest: dict[str, Any], queue: ApprovalQueue) -> bool:
    """True iff the tool's own call went out (a slot config read alone does not count)."""
    rest_call = any(not (m == "GET" and url.endswith("/config")) for m, url, _ in rest["calls"])
    return rest_call or (isinstance(queue, _RecordingQueue) and bool(queue.memory_calls))


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), GATED_FOR_AGENT, ids=lambda v: str(v))
async def test_agent_caller_waits_for_approval(
    queue: ApprovalQueue, rest: dict[str, Any], tool: str, args: dict[str, Any]
) -> None:
    result = await _dispatch(queue, tool, args, caller_tier="agent")
    assert result["status"] == "pending_approval", result
    pending = queue.list_pending()
    assert [(e["tool"], e["client_id"]) for e in pending] == [(tool, "agent:hermes")]
    assert not _ran(rest, queue)


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args"), FREE_FOR_AGENT, ids=lambda v: str(v))
async def test_agent_caller_runs_without_approval(
    queue: ApprovalQueue, rest: dict[str, Any], tool: str, args: dict[str, Any]
) -> None:
    result = await _dispatch(queue, tool, args, caller_tier="agent")
    assert result.get("status") != "pending_approval", result
    assert queue.list_pending() == []
    assert _ran(rest, queue)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_tier", [None, "admin"])
@pytest.mark.parametrize(("tool", "args"), GATED_FOR_AGENT + FREE_FOR_AGENT, ids=lambda v: str(v))
async def test_admin_caller_is_unaffected(
    queue: ApprovalQueue,
    rest: dict[str, Any],
    tool: str,
    args: dict[str, Any],
    caller_tier: str | None,
) -> None:
    result = await _dispatch(queue, tool, args, caller_tier=caller_tier)
    assert result.get("status") != "pending_approval", result
    assert queue.list_pending() == []
    # No slot config read for an admin caller: the swap goes straight out.
    assert not any(url.endswith("/config") and m == "GET" for m, url, _ in rest["calls"])


@pytest.mark.asyncio
async def test_swap_gates_when_the_slot_config_cannot_be_read(
    queue: ApprovalQueue, rest: dict[str, Any]
) -> None:
    rest["config_status"] = 404
    result = await _dispatch(
        queue, "model_swap", {"name": "primary", "model_id": CONFIGURED_MODEL}, caller_tier="agent"
    )
    assert result["status"] == "pending_approval"


@pytest.mark.asyncio
async def test_swap_with_no_slot_name_gates(queue: ApprovalQueue, rest: dict[str, Any]) -> None:
    assert not admin.is_gated("model_swap", {"model_id": "x"}, tier="admin")
    assert admin.is_gated("model_swap", {"model_id": "x"}, tier="agent", slot_model=None)


def test_unload_npu_holder_still_gates_for_both() -> None:
    args = {"name": "primary", "unload_npu_holder": True}
    assert admin.is_gated("slot_load", args, tier=None)
    assert admin.is_gated("slot_load", args, tier="agent")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy",
    [
        ToolPolicy(default_policy="auto-approve"),
        ToolPolicy(auto_approve=("*",)),
        ToolPolicy(auto_approve=("slot_edit", "slot_restart")),
    ],
    ids=["default-auto-approve", "auto-approve-all", "auto-approve-named"],
)
@pytest.mark.parametrize("tool", ["slot_edit", "slot_restart"])
async def test_no_overlay_loosens_a_gated_call_for_an_agent_caller(
    queue: ApprovalQueue, rest: dict[str, Any], policy: ToolPolicy, tool: str
) -> None:
    """Agent-tier gating (slot_edit) and server gating (slot_restart) both hold."""
    result = await _dispatch(
        queue, tool, {"name": "primary", "profile": "dense"}, caller_tier="agent", policy=policy
    )
    assert result["status"] == "pending_approval", result
    # The same overlay still loosens slot_restart for an admin caller, as before.
    if tool == "slot_restart":
        admin_result = await _dispatch(
            queue, tool, {"name": "primary"}, caller_tier="admin", policy=policy
        )
        assert admin_result.get("status") != "pending_approval"


@pytest.mark.asyncio
async def test_an_overlay_can_still_tighten_or_hide_for_an_agent_caller(
    queue: ApprovalQueue, rest: dict[str, Any]
) -> None:
    tighten = ToolPolicy(require_approval=("slot_unload",))
    result = await _dispatch(
        queue, "slot_unload", {"name": "primary"}, caller_tier="agent", policy=tighten
    )
    assert result["status"] == "pending_approval"
    hide = ToolPolicy(tools_allowed=("slot_list",))
    result = await _dispatch(
        queue, "slot_unload", {"name": "primary"}, caller_tier="agent", policy=hide
    )
    assert result["error"]["code"] == "mcp.tool_not_allowed"


@pytest.mark.asyncio
async def test_the_mounted_tool_reads_the_caller_tier_hook(
    queue: ApprovalQueue, rest: dict[str, Any]
) -> None:
    """``build_server``'s ``caller_tier_resolver`` reaches dispatch."""
    server = admin.build_server(
        approval_queue=queue,
        base_url="http://t",
        bearer_resolver=lambda: ("service-key", "agent:hermes"),
        caller_tier_resolver=lambda: "agent",
    )
    await server.call_tool("slot_edit", {"args": {"name": "primary", "profile": "dense"}})
    assert [e["tool"] for e in queue.list_pending()] == ["slot_edit"]

    plain = admin.build_server(approval_queue=queue, base_url="http://t")
    await plain.call_tool("slot_unload", {"args": {"name": "primary"}})
    assert [e["tool"] for e in queue.list_pending()] == ["slot_edit"]


def test_the_free_list_is_exactly_the_decided_set() -> None:
    assert admin.AGENT_FREE_WRITE_TOOLS == EXPECTED_FREE


def test_every_registered_tool_is_classified_for_an_agent() -> None:
    """Read-only, free-listed, or gated: a tool added without a decision fails here."""
    catalog = set(admin.TOOL_DESCRIPTIONS)
    reads = admin.AUTONOMOUS_READ_TOOLS
    gated = admin.GATED_TOOLS | AGENT_GATED_WRITES
    free = admin.AGENT_FREE_WRITE_TOOLS
    assert reads.isdisjoint(free | gated)
    assert free.isdisjoint(gated)
    assert catalog == reads | free | gated, sorted(catalog ^ (reads | free | gated))
    writes = admin.AUTONOMOUS_WRITE_TOOLS
    assert writes == free | AGENT_GATED_WRITES


def test_a_bulk_memory_delete_gates_for_an_agent_as_for_everyone() -> None:
    assert admin.is_gated("memory_delete", {"ids": ["a", "b"]}, tier="agent")
    assert not admin.is_gated("memory_delete", {"ids": ["a"]}, tier="agent")


@pytest.mark.parametrize("tool", sorted(AGENT_GATED_WRITES))
def test_every_agent_gated_write_gates_by_default(tool: str) -> None:
    assert admin.is_gated(tool, {}, tier="agent")


def test_an_unlisted_write_tool_gates_for_an_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write tool not on the free-list gates for an agent without any other change."""
    monkeypatch.setattr(admin, "AUTONOMOUS_WRITE_TOOLS", admin.AUTONOMOUS_WRITE_TOOLS | {"new_w"})
    assert admin.is_gated("new_w", {}, tier="agent")
    assert not admin.is_gated("new_w", {}, tier="admin")


@pytest.mark.parametrize("tool", sorted(admin.AUTONOMOUS_READ_TOOLS))
def test_read_tools_without_a_path_never_gate_for_an_agent(tool: str) -> None:
    assert admin.is_gated(tool, {}, tier="agent") == admin.is_gated(tool, {}, tier=None)


#: Name fragments and names that make an argument path-like for the check below.
_PATH_LIKE_FRAGMENTS = ("path", "dir")
_PATH_LIKE_NAMES = frozenset({"mmproj", "drafter", "draft", "file", "source", "dest"})

#: Read tools whose path-like argument names are not filesystem paths, each
#: marked here on purpose. Empty: no registered read tool has one today.
READ_PATH_LIKE_NOT_A_PATH: dict[str, frozenset[str]] = {}


def _path_like(name: str) -> bool:
    lowered = name.lower()
    return any(f in lowered for f in _PATH_LIKE_FRAGMENTS) or lowered in _PATH_LIKE_NAMES


def test_every_path_like_read_argument_is_classified_for_an_agent() -> None:
    """A read tool's path-like argument gates for an agent, or is marked as not a path.

    Read off the registered tool schemas, so a new read tool, or a new argument
    on one, fails here until it is put in ``admin.AGENT_PATH_ARGS`` or in
    :data:`READ_PATH_LIKE_NOT_A_PATH`.
    """
    unclassified: dict[str, list[str]] = {}
    for tool in sorted(admin.AUTONOMOUS_READ_TOOLS):
        properties = admin.tool_param_schema(tool)["properties"]
        marked = admin.AGENT_PATH_ARGS.get(tool, frozenset()) | READ_PATH_LIKE_NOT_A_PATH.get(
            tool, frozenset()
        )
        missing = [name for name in properties if _path_like(name) and name not in marked]
        if missing:
            unclassified[tool] = missing
    assert unclassified == {}


def test_every_probe_argument_is_advertised() -> None:
    """A probe tool's call arguments appear in its schema, so the check above sees them.

    Probe tools run in process (:func:`hal0.mcp.probes.dispatch_probe`) and have no
    REST route to take a schema from; each probe function's parameters are its
    arguments.
    """
    import inspect

    from hal0.mcp import probes

    for tool in sorted(probes.PROBE_TOOLS):
        params = set(inspect.signature(getattr(probes, tool)).parameters)
        advertised = set(admin.tool_param_schema(tool)["properties"])
        assert params <= advertised, (tool, sorted(params - advertised))


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_tier", ["agent", None, "admin"])
@pytest.mark.parametrize("args", [{"path": "/models"}, {}], ids=["with-path", "no-path"])
async def test_model_store_probe(
    queue: ApprovalQueue,
    rest: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caller_tier: str | None,
    args: dict[str, Any],
) -> None:
    """With a path it waits for approval for an agent; an admin runs it either way."""
    from hal0.mcp import probes

    probed: list[str] = []
    monkeypatch.setattr(probes, "model_store_probe", lambda path: probed.append(path) or {})
    result = await _dispatch(queue, "model_store_probe", args, caller_tier=caller_tier)
    if caller_tier == "agent" and args:
        assert result["status"] == "pending_approval", result
        assert probed == []
    else:
        assert result.get("status") != "pending_approval", result
        assert queue.list_pending() == []
        assert probed == ([args["path"]] if args else [])


def test_the_path_args_table_names_read_tools_and_advertised_arguments() -> None:
    for tool, names in admin.AGENT_PATH_ARGS.items():
        assert tool in admin.AUTONOMOUS_READ_TOOLS, tool
        assert names <= set(admin.tool_param_schema(tool)["properties"]), tool
