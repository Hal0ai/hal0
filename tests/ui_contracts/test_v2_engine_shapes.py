"""The shape of the memory answers that come from the memory engine, not from hal0.

``test_v2_shapes.py`` records only what an empty box answers, and on a box with no engine the memory
routes refuse, so the bank list and the memory list were never recorded with a row in them. The
Memory area's mocks then invented their own row fields and nothing noticed. Here the real routes are
driven in front of a stub engine that answers with rows carrying the fields the engine sends, and the
shape the route hands the UI is recorded in ``ui/src/api/v2/engine-shapes.json``. The UI mocks are
checked against it by ``ui/src/mocks/v2/__tests__/engine-shapes.test.ts``.

Update after a deliberate change:
    HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_engine_shapes.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes import memory_admin
from hal0.memory.hindsight_client import HindsightRestClient
from tests.ui_contracts.test_v2_shapes import shape_of

SHAPES = Path(__file__).resolve().parents[2] / "ui" / "src" / "api" / "v2" / "engine-shapes.json"

BANK = "hal0:agent:hermes"

#: Rows as the engine sends them (field names read from a live box, values invented).
_ANSWERS: dict[str, Any] = {
    "/v1/default/banks": {
        "banks": [
            {
                "bank_id": BANK,
                "name": "hermes",
                "disposition": {"skepticism": 3, "literalism": 3, "empathy": 3},
                "mission": "",
                "fact_count": 61,
                "last_write_at": "2026-12-08T09:00:00Z",
            }
        ],
        "total": 1,
    },
    f"/v1/default/banks/{BANK}/memories/list": {
        "items": [
            {
                "id": "f-1",
                "text": "the release is cut from main",
                "context": "conversation turn",
                "date": "2026-12-08T09:00:00Z",
                "fact_type": "world",
                "mentioned_at": "2026-12-08T09:00:00Z",
                "occurred_start": None,
                "occurred_end": None,
                "entities": "release",
                "document_id": "d-1",
                "chunk_id": "d-1_0",
                "tags": ["agent:hermes", "kind:durable", "visibility:private"],
                "metadata": {"source": "hermes"},
                "state": "valid",
                "proof_count": 1,
                "source_memory_ids": [],
                "consolidated_at": "2026-12-08T09:30:00Z",
                "consolidation_failed_at": None,
                "edited_at": None,
                "invalidated_at": None,
                "invalidation_reason": None,
                "updated_at": "2026-12-08T09:00:00Z",
            }
        ],
        "total": 1,
        "limit": 100,
        "offset": 0,
    },
    f"/v1/default/banks/{BANK}/config": {
        "bank_id": BANK,
        "config": {"enable_observations": True, "retain_chunk_size": 3000},
        "overrides": {},
    },
    f"/v1/default/banks/{BANK}/stats": {
        "bank_id": BANK,
        "total_nodes": 61,
        "total_links": 10,
        "total_documents": 27,
        "nodes_by_fact_type": {"world": 40, "observation": 17, "experience": 4},
        "links_by_link_type": {"entity": 5, "semantic": 3, "temporal": 2},
        "operations_by_status": {"completed": 120, "processing": 1},
        "last_memory_write_at": "2026-12-08T09:00:00Z",
        "paused_mental_models": 0,
        "total_observations": 17,
        "pending_operations": 0,
        "failed_operations": 0,
        "pending_consolidation": 1,
        "failed_consolidation": 2,
        "last_consolidated_at": "2026-12-08T03:00:00Z",
    },
}

_ROUTES = [
    ("/api/memory/banks", "/v1/default/banks"),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/memories",
        f"/v1/default/banks/{BANK}/memories/list",
    ),
    (f"/api/memory/banks/{quote(BANK, safe='')}/stats", f"/v1/default/banks/{BANK}/stats"),
    (f"/api/memory/banks/{quote(BANK, safe='')}/config", f"/v1/default/banks/{BANK}/config"),
]


class _Provider:
    def __init__(self, client: HindsightRestClient) -> None:
        self.hindsight_client = client


@pytest.fixture
def client() -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        body = _ANSWERS.get(request.url.path)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404, json={})

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9177"
    )
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_admin.router, prefix="/api/memory")
    app.state.memory_provider = _Provider(HindsightRestClient(http_client=http, api_key="x"))
    with TestClient(app) as c:
        yield c


def test_engine_answers_keep_the_recorded_shape(client: TestClient) -> None:
    got = []
    for path, _upstream in _ROUTES:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} answered {resp.status_code}"
        got.append({"method": "GET", "path": path, "shape": shape_of(resp.json())})
    if os.environ.get("HAL0_UPDATE_SHAPES") == "1":
        SHAPES.write_text(json.dumps({"engine": got}, indent=2) + "\n")
        return
    assert json.loads(SHAPES.read_text())["engine"] == got, (
        "a memory answer differs from ui/src/api/v2/engine-shapes.json; run "
        "`HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_engine_shapes.py` "
        "and fix the mocks in ui/src/mocks/v2 to match"
    )
