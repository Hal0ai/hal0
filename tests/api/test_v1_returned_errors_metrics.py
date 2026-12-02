"""An error the engine answered is a failed ``request_metric`` row (#4398).

The main non-streaming path used to record every finished response as ok,
whatever status the engine returned. Each case runs a request through the app
with a recording writer and a mock engine, and checks the one row written.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from .test_v1_audio import _install_mock_transport
from .test_v1_resolved_headers_dispatch import _seed_slot


class _RowWriter:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def enqueue(self, table: str, row: dict[str, Any]) -> None:
        assert table == "request_metric"
        self.rows.append(row)


def _capture(client: TestClient) -> _RowWriter:
    from hal0.metrics.seam import RequestSeam

    writer = _RowWriter()
    client.app.state.metrics_seam = RequestSeam(writer, enabled=True)  # type: ignore[arg-type]
    return writer


def _engine(status: int):
    def handler(req: httpx.Request) -> httpx.Response:
        body = {"ok": True} if status < 400 else {"error": {"message": "engine said no"}}
        return httpx.Response(status, json=body)

    return handler


_CHAT = ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]})
_EMBED = ("/v1/embeddings", {"input": "hi"})


@pytest.mark.parametrize("route", [_CHAT, _EMBED], ids=["chat", "embeddings"])
@pytest.mark.parametrize("status", [400, 500])
def test_a_returned_error_writes_one_failed_row(
    client: TestClient, route: tuple[str, dict[str, Any]], status: int
) -> None:
    path, payload = route
    _seed_slot(client, "embed" if path.endswith("embeddings") else "agent")
    _install_mock_transport(client, _engine(status))
    writer = _capture(client)

    r = client.post(path, json={"model": "no-such-model-anywhere", **payload})

    assert r.status_code == status, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["ok"] == 0
    assert writer.rows[0]["error_code"] == f"http_{status}"


@pytest.mark.parametrize("route", [_CHAT, _EMBED], ids=["chat", "embeddings"])
def test_a_returned_success_still_writes_an_ok_row(
    client: TestClient, route: tuple[str, dict[str, Any]]
) -> None:
    path, payload = route
    _seed_slot(client, "embed" if path.endswith("embeddings") else "agent")
    _install_mock_transport(client, _engine(200))
    writer = _capture(client)

    r = client.post(path, json={"model": "no-such-model-anywhere", **payload})

    assert r.status_code == 200, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["ok"] == 1
    assert writer.rows[0]["error_code"] is None
