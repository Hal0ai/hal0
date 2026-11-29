"""The store-change MCP tools wait for a move, and say when it is still running (#3987).

A store change answers once the files have moved and the setting has switched,
which takes minutes when the new store is on another filesystem. The generic
30 s forward used to report the call (or its approval) as failed while the
change carried on.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from hal0.mcp import admin
from hal0.mcp.approval_queue import ApprovalQueue


@pytest.fixture
def slow_api(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """hal0-api accepts every request and answers none before the client's read budget."""
    seen: dict[str, Any] = {"calls": []}

    class _Client:
        def __init__(self, *, base_url: str, timeout: httpx.Timeout, **_: Any) -> None:
            seen["read_timeout"] = timeout.read

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def _no_answer(self, method: str, url: str) -> Any:
            seen["calls"].append((method, url))
            raise httpx.ReadTimeout("no answer yet", request=httpx.Request(method, url))

        async def post(self, url: str, json: Any = None, headers: Any = None) -> Any:
            return await self._no_answer("POST", url)

        async def get(self, url: str, params: Any = None, headers: Any = None) -> Any:
            return await self._no_answer("GET", url)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["model_store_set", "model_store_migrate"])
async def test_an_approved_store_change_that_outlasts_the_wait_is_reported_running(
    slow_api: dict[str, Any], tool: str
) -> None:
    queue = ApprovalQueue()
    pending = await admin.dispatch(
        tool=tool,
        args={"path": "/srv/new-store", "migrate": True},
        client_id="pi",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
    )
    assert pending["status"] == "pending_approval"

    entry = await queue.approve(pending["approval_id"])

    assert slow_api["calls"] and slow_api["calls"][0][0] == "POST"
    assert slow_api["read_timeout"] == admin._STORE_CHANGE_TIMEOUT_S
    assert admin._STORE_CHANGE_TIMEOUT_S > 30.0
    assert entry["state"] == "executed", entry
    assert entry["result"]["status"] == "running"
    assert "model_store" in entry["result"]["detail"]
    assert "last_change" in entry["result"]["detail"]


@pytest.mark.asyncio
async def test_other_tools_still_fail_on_a_read_timeout(slow_api: dict[str, Any]) -> None:
    with pytest.raises(httpx.ReadTimeout):
        await admin.dispatch(
            tool="model_store",
            args={},
            client_id="pi",
            bearer="t",
            base_url="http://t",
            approval_queue=ApprovalQueue(),
        )
    assert slow_api["read_timeout"] == 30.0


def test_the_store_change_wait_fits_inside_what_an_outer_client_allows() -> None:
    """An outer client covers the longest lifecycle budget; the store wait must fit in it."""
    assert admin.max_slot_lifecycle_timeout_s() >= admin._STORE_CHANGE_TIMEOUT_S
