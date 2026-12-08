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
from hal0.api.routes import memory_admin, memory_lanes
from hal0.memory.hindsight_client import HindsightRestClient
from hal0.memory.refresh_policy import PolicyReport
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
    f"/v1/default/banks/{BANK}/memories/recall": {
        "results": [
            {
                "id": "f-1",
                "text": "the release is cut from main",
                "type": "world",
                "entities": ["release"],
                "context": "conversation turn",
                "occurred_start": None,
                "occurred_end": None,
                "mentioned_at": "2026-12-08T09:00:00Z",
                "document_id": "d-1",
                "metadata": {"source": "hermes"},
                "chunk_id": "d-1_0",
                "tags": ["agent:hermes", "kind:durable", "visibility:private"],
                "source_fact_ids": None,
            }
        ],
    },
    f"/v1/default/banks/{BANK}/memories/mem-9/history": [
        {
            "previous_text": "the release is cut from main",
            "previous_tags": ["agent:hermes"],
            "previous_occurred_start": None,
            "previous_occurred_end": None,
            "previous_mentioned_at": "2026-12-07T09:00:00Z",
            "changed_at": "2026-12-08T09:30:00Z",
            "new_source_memory_ids": ["f-1"],
            "source_facts": [],
        }
    ],
    f"/v1/default/banks/{BANK}/graph": {
        "nodes": [
            {
                "data": {
                    "id": "f-1",
                    "label": "the release is cut",
                    "text": "the release is cut from main",
                    "date": "2026-12-08T09:00:00Z",
                    "context": "conversation turn",
                    "entities": "release",
                    "color": "x",
                }
            },
            {
                "data": {
                    "id": "f-2",
                    "label": "releases go out",
                    "text": "releases go out on Tuesday",
                    "date": "2026-12-08T10:00:00Z",
                    "context": "conversation turn",
                    "entities": "release",
                    "color": "x",
                }
            },
        ],
        "edges": [
            {
                "data": {
                    "id": "f-1-f-2-entity",
                    "source": "f-1",
                    "target": "f-2",
                    "linkType": "entity",
                    "weight": 1.0,
                    "entityName": "release",
                }
            }
        ],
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
    # MentalModelResponse / DirectiveResponse, from hindsight-api's http.py (the list envelope has
    # items, total, limit, offset). `reflect_response` is only on the one-model read.
    f"/v1/default/banks/{BANK}/mental-models": {
        "items": [
            {
                "id": "mm-1",
                "bank_id": BANK,
                "name": "How the operator likes to work",
                "source_query": "How does the operator like to work and be answered?",
                "content": "Short replies. Icons with a hover tip.",
                "tags": [],
                "max_tokens": 2048,
                "trigger": {"refresh_after_consolidation": True},
                "last_refreshed_at": "2026-12-08T09:00:00Z",
                "last_memory_seen_at": "2026-12-08T09:00:00Z",
                "last_refresh_failed_at": None,
                "last_full_refreshed_at": "2026-12-08T09:00:00Z",
                "created_at": "2026-12-01T09:00:00Z",
                "is_page": False,
                "is_stale": False,
            }
        ],
        "total": 1,
        "limit": 100,
        "offset": 0,
    },
    f"/v1/default/banks/{BANK}/mental-models/mm-1": {
        "id": "mm-1",
        "bank_id": BANK,
        "name": "How the operator likes to work",
        "source_query": "How does the operator like to work and be answered?",
        "content": "Short replies. Icons with a hover tip.",
        "tags": [],
        "max_tokens": 2048,
        "trigger": {"refresh_after_consolidation": True},
        "last_refreshed_at": "2026-12-08T09:00:00Z",
        "last_memory_seen_at": "2026-12-08T09:00:00Z",
        "last_refresh_failed_at": None,
        "last_full_refreshed_at": "2026-12-08T09:00:00Z",
        "created_at": "2026-12-01T09:00:00Z",
        "is_page": False,
        "is_stale": False,
        "reflect_response": {
            "text": "Short replies.",
            "based_on": {"world": [{"id": "f1"}, {"id": "f2"}]},
        },
    },
    f"/v1/default/banks/{BANK}/directives": {
        "items": [
            {
                "id": "dr-1",
                "bank_id": BANK,
                "name": "Never store secrets",
                "content": "Never store keys, passwords or tokens.",
                "priority": 10,
                "is_active": True,
                "tags": [],
                "created_at": "2026-12-01T09:00:00Z",
                "updated_at": "2026-12-01T09:00:00Z",
            }
        ],
        "total": 1,
        "limit": 100,
        "offset": 0,
    },
}

_ROUTES = [
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/mental-models",
        f"/v1/default/banks/{BANK}/mental-models",
    ),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/mental-models/mm-1",
        f"/v1/default/banks/{BANK}/mental-models/mm-1",
    ),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/directives",
        f"/v1/default/banks/{BANK}/directives",
    ),
    ("/api/memory/refresh-policy", ""),
    ("/api/memory/models", ""),
    ("/api/memory/banks", "/v1/default/banks"),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/memories",
        f"/v1/default/banks/{BANK}/memories/list",
    ),
    (f"/api/memory/banks/{quote(BANK, safe='')}/stats", f"/v1/default/banks/{BANK}/stats"),
    (f"/api/memory/banks/{quote(BANK, safe='')}/config", f"/v1/default/banks/{BANK}/config"),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/memories/mem-9/history",
        f"/v1/default/banks/{BANK}/memories/mem-9/history",
    ),
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/graph/subgraph",
        f"/v1/default/banks/{BANK}/graph",
    ),
]

#: Routes the UI reads with a POST, with the body it sends.
_POSTS = [
    (
        f"/api/memory/banks/{quote(BANK, safe='')}/recall",
        {"query": "release", "max_tokens": 2048},
    ),
]


class _Runner:
    """hal0-api's refresh-policy task, with the report it last made (src/hal0/memory/refresh_policy.py)."""

    last_consolidation = None
    last_report = PolicyReport(
        dry_run=False,
        policy={
            "pages": "after_consolidation",
            "schedule": "0 4 * * *",
            "min_interval_s": 3600,
            "consolidation": "on",
            "consolidation_schedule": "0 3 * * *",
        },
        trigger={"refresh_after_consolidation": True},
    )


class _Provider:
    def __init__(self, client: HindsightRestClient) -> None:
        self.hindsight_client = client


@pytest.fixture
def client(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    # GET /api/memory/models reads hal0.toml, the engine store and the decision unit; pin all three so the
    # recorded shape is the same on every box (src/hal0/api/routes/memory_lanes.py get_models).
    from hal0.config.schema import Hal0Config
    from hal0.memory import decision_component
    from hal0.memory.embedder_record import configured_embedder, embedder_status

    cfg = Hal0Config()
    monkeypatch.setattr(memory_lanes, "load_hal0_config", lambda: cfg)
    monkeypatch.setattr(
        memory_lanes,
        "_embedder_status",
        lambda models_cfg: embedder_status(
            configured_embedder(models_cfg),
            path=tmp_path / "embedder.json",
            hs_dir=tmp_path / "hindsight",
            evidence={},
        ),
    )
    monkeypatch.setattr(decision_component, "install_state", lambda: ("not-installed", None))
    monkeypatch.setattr(decision_component, "unit_active", lambda: None)

    async def _no_decision(_cfg: Any) -> dict[str, Any]:
        return {"reachable": False}

    monkeypatch.setattr(memory_lanes, "_decision_health", _no_decision)

    def handler(request: httpx.Request) -> httpx.Response:
        body = _ANSWERS.get(request.url.path)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404, json={})

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9177"
    )
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_admin.router, prefix="/api/memory")
    app.include_router(memory_lanes.router, prefix="/api/memory")
    app.state.refresh_policy_runner = _Runner()
    app.state.memory_provider = _Provider(HindsightRestClient(http_client=http, api_key="x"))
    with TestClient(app) as c:
        yield c


def test_engine_answers_keep_the_recorded_shape(client: TestClient) -> None:
    got = []
    for path, _upstream in _ROUTES:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} answered {resp.status_code}"
        got.append({"method": "GET", "path": path, "shape": shape_of(resp.json())})
    for path, body in _POSTS:
        resp = client.post(path, json=body)
        assert resp.status_code == 200, f"{path} answered {resp.status_code}"
        got.append({"method": "POST", "path": path, "shape": shape_of(resp.json())})
    if os.environ.get("HAL0_UPDATE_SHAPES") == "1":
        SHAPES.write_text(json.dumps({"engine": got}, indent=2) + "\n")
        return
    assert json.loads(SHAPES.read_text())["engine"] == got, (
        "a memory answer differs from ui/src/api/v2/engine-shapes.json; run "
        "`HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_engine_shapes.py` "
        "and fix the mocks in ui/src/mocks/v2 to match"
    )
