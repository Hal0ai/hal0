"""The shape of every read the 2.0 UI makes, against the real API on an empty box.

``ui/src/api/v2/real-shapes.json`` records, per route, the key names and value kinds of the answer.
The UI mocks are checked against the same file by ``ui/src/mocks/v2/__tests__/real-shapes.test.ts``,
so a mock cannot answer in a shape the backend does not use.

Update after a deliberate backend change:
    HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_shapes.py
then read the diff of the JSON file and the mocks it affects.

An entry's ``"hardware"`` list names the keys it reads from the machine's sensors. A machine without
that GPU, NPU or sensor answers null or an empty list, or leaves the key out; for those keys that is not drift, and an
update keeps what a fuller machine recorded. Every other key is compared exactly.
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

SHAPES = Path(__file__).resolve().parents[2] / "ui" / "src" / "api" / "v2" / "real-shapes.json"
HOW = "run `HAL0_UPDATE_SHAPES=1 .venv/bin/python -m pytest tests/ui_contracts/test_v2_shapes.py`, review the diff of ui/src/api/v2/real-shapes.json, and fix the mocks in ui/src/mocks/v2 to match"


def shape_of(value: Any) -> Any:
    """Key names and value kinds; a list is recorded by its first element, or as empty."""
    if isinstance(value, dict):
        return {k: shape_of(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape_of(value[0])] if value else []
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "string"


def hardware_shape(recorded: Any, got: Any, sensors: list[str]) -> Any:
    """*got*, with the *sensors* keys this machine cannot read filled in from *recorded*."""
    if isinstance(recorded, dict) and isinstance(got, dict):
        merged = {
            k: hardware_shape(recorded[k], v, sensors) if k in recorded else v
            for k, v in got.items()
        }
        for key in sensors:
            if key in recorded and merged.get(key, "null") in ("null", []):
                merged[key] = recorded[key]
        return dict(sorted(merged.items()))
    return got


@pytest.fixture
def client(tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # The recorded shapes are those of a box without an NPU. The route's NPU
    # meter is module state that answers a number once an earlier test in the
    # same worker has read it, so pin it to "no NPU" here.
    from hal0.api.routes import hardware as hw_mod

    monkeypatch.setattr(hw_mod, "_npu_residency_util", lambda: None)
    app: FastAPI = create_app()
    with TestClient(app) as c:
        yield c


def _recorded() -> dict[str, Any]:
    return json.loads(SHAPES.read_text())


def test_served_routes_answer_the_recorded_shape(client: TestClient) -> None:
    doc = _recorded()
    drift: list[str] = []
    for entry in doc["served"]:
        resp = client.request(entry["method"], entry["path"])
        assert resp.status_code == 200, (
            f"{entry['method']} {entry['path']} answered {resp.status_code}; it is listed as served"
        )
        got = shape_of(resp.json())
        if entry.get("hardware"):
            got = hardware_shape(entry["shape"], got, entry["hardware"])
        if os.environ.get("HAL0_UPDATE_SHAPES") == "1":
            entry["shape"] = got
        elif got != entry["shape"]:
            drift.append(
                f"{entry['method']} {entry['path']}\n  recorded: {json.dumps(entry['shape'])}\n  real:     {json.dumps(got)}"
            )
    if os.environ.get("HAL0_UPDATE_SHAPES") == "1":
        SHAPES.write_text(json.dumps(doc, indent=2) + "\n")
        return
    assert not drift, (
        "the real answer differs from real-shapes.json; " + HOW + "\n" + "\n".join(drift)
    )


def test_hardware_shape_forgives_only_the_named_sensors() -> None:
    recorded = {"ts": "string", "fleet": {"temp": "number"}, "clock": "number"}
    sensors = ["temp", "clock"]
    assert (
        hardware_shape(recorded, {"ts": "string", "fleet": {"temp": "null"}}, sensors) == recorded
    )
    gpus = {"gpus": [{"name": "string"}]}
    assert hardware_shape(gpus, {"gpus": []}, ["gpus"]) == gpus
    assert hardware_shape(gpus, {"gpus": []}, []) != gpus
    for drift in (
        {},
        {"ts": "string", "clock": "number"},
        {"ts": "null", "fleet": {"temp": "number"}, "clock": "number"},
        {"ts": "string", "fleet": {"temp": "string"}, "clock": "number"},
        {"ts": "string", "fleet": {"temp": "number"}, "clock": "number", "fan": "number"},
    ):
        assert hardware_shape(recorded, drift, sensors) != recorded


def test_unserved_routes_still_answer_the_recorded_status(client: TestClient) -> None:
    wrong = []
    for entry in _recorded()["unserved"]:
        got = client.request(entry["method"], entry["path"]).status_code
        if got != entry["status"]:
            wrong.append(
                f"{entry['method']} {entry['path']}: recorded {entry['status']}, answers {got}"
            )
    assert not wrong, (
        "a route the UI waits for changed; when it lands, move it from `unserved` to `served` in "
        "ui/src/api/v2/real-shapes.json and make the mock answer its shape. "
        + HOW
        + "\n"
        + "\n".join(wrong)
    )


def test_engine_routes_say_the_engine_is_missing_on_an_empty_box(client: TestClient) -> None:
    """These routes exist. On a box without the memory engine they refuse with a named code, which the
    UI turns into "the memory engine is not available", so the code is part of the contract."""
    wrong = []
    for entry in _recorded()["needs_engine"]:
        resp = client.request(entry["method"], entry["path"])
        code = resp.json().get("error", {}).get("code") if resp.status_code != 200 else None
        if (resp.status_code, code) != (entry["status"], entry["code"]):
            wrong.append(
                f"{entry['method']} {entry['path']}: recorded {entry['status']} {entry['code']}, "
                f"answers {resp.status_code} {code}"
            )
    assert not wrong, (
        "a memory route answered an empty box differently; the UI maps the recorded code to its "
        "engine-not-available text (ui/src/api/v2/memory.ts). " + HOW + "\n" + "\n".join(wrong)
    )


def test_project_routes_answer_the_recorded_shape_for_a_registered_folder(
    client: TestClient, tmp_path: Path
) -> None:
    """Routes under a project need one to exist: register a small git folder called ``demo``."""
    import subprocess

    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / "readme.md").write_text("hello\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    assert client.post("/api/projects", json={"path": str(folder)}).status_code == 201
    drift = []
    doc = _recorded()
    for entry in doc["with_project"]:
        resp = client.request(entry["method"], entry["path"])
        assert resp.status_code == 200, (
            f"{entry['method']} {entry['path']} answered {resp.status_code}"
        )
        got = shape_of(resp.json())
        if got != entry["shape"]:
            drift.append(
                f"{entry['path']}\n  recorded: {json.dumps(entry['shape'])}\n  real:     {json.dumps(got)}"
            )
    assert not drift, (
        "the real answer differs from real-shapes.json; " + HOW + "\n" + "\n".join(drift)
    )


def test_hugging_face_secret_is_write_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    monkeypatch.delenv("HF_TOKEN", raising=False)
    value = uuid.uuid4().hex
    try:
        write = client.put("/api/secrets/HF_TOKEN", json={"value": value})
        assert write.status_code == 204
        assert not write.content
        listed = client.get("/api/secrets")
        assert listed.status_code == 200
        assert value not in listed.text
        entry = next(row for row in listed.json()["secrets"] if row["name"] == "HF_TOKEN")
        assert entry["set"] is True
        assert entry["masked"] == "••••••••"
    finally:
        removed = client.delete("/api/secrets/HF_TOKEN")
        assert removed.status_code == 204
        assert not removed.content
    assert all(row["name"] != "HF_TOKEN" for row in client.get("/api/secrets").json()["secrets"])
