"""The shape of every body the 2.0 UI sends, against the real route models (#4530).

``ui/src/api/v2/real-bodies.json`` has one row per mutation the UI makes: the method and the route
template as the API documents it, and what the route takes. ``served`` is false when the backend has
no such route. A route with a declared request model records its field names, the required ones and
whether unknown fields are refused. A route that reads its body without a declared model records
``"model": null``: the UI test then only checks that a body is an object.

The UI checks every body it builds against this file (``ui/src/api/v2/__tests__/real-bodies.test.ts``)
and the mocks refuse what the route refuses (``ui/src/mocks/v2/bodies.ts``).

Add a row for a new mutation by giving it ``method`` and ``path``, then:
    HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_bodies.py
and read the diff of the JSON file.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app

BODIES = Path(__file__).resolve().parents[2] / "ui" / "src" / "api" / "v2" / "real-bodies.json"
HOW = (
    "run `HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_bodies.py`, "
    "review the diff of ui/src/api/v2/real-bodies.json, and fix the UI body types and the mocks to match"
)


@pytest.fixture
def openapi(tmp_hal0_home: str) -> Iterator[dict[str, Any]]:
    app: FastAPI = create_app()
    with TestClient(app):
        yield app.openapi()


def _resolve(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if ref is None:
        return schema
    node: Any = spec
    for part in ref.removeprefix("#/").split("/"):
        node = node[part]
    return node


def facts_of(spec: dict[str, Any], method: str, path: str) -> dict[str, Any]:
    """What the route takes: its model's field names, required fields and whether extras are refused."""
    op = spec["paths"].get(path, {}).get(method.lower())
    if op is None:
        return {"served": False}
    body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
    if body is None:
        return {"served": True, "model": None}
    schema = _resolve(spec, body)
    return {
        "served": True,
        "model": schema.get("title", ""),
        "fields": sorted(schema.get("properties", {})),
        "required": sorted(schema.get("required", [])),
        "forbid_extra": schema.get("additionalProperties") is False,
    }


def test_recorded_bodies_match_the_route_models(openapi: dict[str, Any]) -> None:
    doc = json.loads(BODIES.read_text())
    update = os.environ.get("HAL0_UPDATE_SHAPES") == "1"
    drift: list[str] = []
    for row in doc["rows"]:
        got = facts_of(openapi, row["method"], row["path"])
        recorded = {k: v for k, v in row.items() if k not in ("method", "path")}
        if got != recorded:
            drift.append(f"{row['method']} {row['path']}: recorded {recorded}, the route has {got}")
        if update:
            row.update({k: got.get(k) for k in got})
            for stale in set(row) - {"method", "path"} - set(got):
                del row[stale]
    if update:
        BODIES.write_text(json.dumps(doc, indent=2) + "\n")
        return
    assert not drift, (
        "a route model differs from real-bodies.json; " + HOW + "\n" + "\n".join(drift)
    )


def test_rows_are_unique_and_sorted() -> None:
    rows = json.loads(BODIES.read_text())["rows"]
    keys = [(r["path"], r["method"]) for r in rows]
    assert keys == sorted(set(keys)), (
        "real-bodies.json rows must be unique and sorted by path, then method"
    )
