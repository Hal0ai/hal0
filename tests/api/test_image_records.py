"""Image records: written beside each image, listed and deleted through /api/images."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api import image_cache
from hal0.api.middleware import error_codes
from hal0.api.routes import images as images_routes
from hal0.identity import Grants, IdentityStore, records

ADMIN = "admin-key-for-image-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 16


def _principal(scope, *, verify_bridge=True):  # type: ignore[no-untyped-def]
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    monkeypatch.setattr(image_cache, "cache_dir", lambda: _dir(tmp_path))
    app = FastAPI()
    error_codes.install(app)
    app.include_router(images_routes.router, prefix="/api/images")
    ids = IdentityStore(tmp_path / "hal0.db")
    ids.create_agent("alpha", "claude-code", Grants())
    ids.create_agent("beta", "claude-code", Grants())
    app.state.identity = ids
    yield TestClient(app)


def _dir(tmp_path: Path) -> Path:
    d = tmp_path / "cache"
    d.mkdir(exist_ok=True)
    return d


def _key(client: TestClient, agent: str) -> dict[str, str]:
    _, key = client.app.state.identity.add_install(agent, "box")  # type: ignore[attr-defined]
    return {"Authorization": f"Bearer {key}"}


def _make(asker: str, prompt: str = "a cat", model: str = "sdxl", kind: str | None = None) -> str:
    return image_cache.write_png(
        PNG,
        record={
            "prompt": prompt,
            "model": model,
            "size": "512x512",
            "seed": 7,
            "steps": 4,
            "agent": asker,
            "asker_kind": kind or ("operator" if asker == "operator" else "agent"),
        },
    )


def test_record_is_written_with_every_field(client: TestClient) -> None:
    stem = _make("alpha")
    rec = image_cache.get_record(stem)
    assert rec is not None
    assert rec["name"] == stem
    assert (rec["prompt"], rec["model"], rec["size"]) == ("a cat", "sdxl", "512x512")
    assert (rec["seed"], rec["steps"], rec["agent"]) == (7, 4, "alpha")
    assert rec["bytes"] == len(PNG)
    assert abs(rec["created"] - time.time()) < 30


def test_missing_asker_is_unknown(client: TestClient) -> None:
    stem = image_cache.write_png(PNG, record={"prompt": "p"})
    assert image_cache.get_record(stem)["agent"] == image_cache.UNKNOWN_ASKER  # type: ignore[index]


def test_list_needs_credentials(client: TestClient) -> None:
    assert client.get("/api/images").status_code == 401


def test_list_order_filters_total_and_page_bound(client: TestClient) -> None:
    first = _make("operator", "one", "m1")
    time.sleep(0.01)
    second = _make("operator", "two", "m2")
    time.sleep(0.01)
    third = _make("operator", "three", "m1")
    body = client.get("/api/images", headers=OP).json()
    assert [i["name"] for i in body["items"]] == [third, second, first]
    assert body["total"] == 3
    assert body["items"][0]["url"] == f"/api/images/cache/{third}.png"
    page = client.get("/api/images?limit=1&offset=1", headers=OP).json()
    assert [i["name"] for i in page["items"]] == [second]
    assert page["total"] == 3
    only = client.get("/api/images?model=m1", headers=OP).json()
    assert [i["name"] for i in only["items"]] == [third, first]
    assert only["total"] == 2
    assert client.get("/api/images?limit=0", headers=OP).status_code == 422
    assert client.get("/api/images?limit=201", headers=OP).status_code == 422


def test_an_agent_sees_only_its_own_and_cannot_widen_it(client: TestClient) -> None:
    mine = _make("alpha")
    theirs = _make("beta")
    operators = _make("operator")
    alpha, beta = _key(client, "alpha"), _key(client, "beta")
    seen = client.get("/api/images", headers=alpha).json()
    assert [i["name"] for i in seen["items"]] == [mine]
    assert seen["total"] == 1
    # The agent filter is ignored for an agent.
    widened = client.get("/api/images?agent=beta", headers=alpha).json()
    assert [i["name"] for i in widened["items"]] == [mine]
    assert [i["name"] for i in client.get("/api/images", headers=beta).json()["items"]] == [theirs]
    everyone = client.get("/api/images", headers=OP).json()
    assert {i["name"] for i in everyone["items"]} == {mine, theirs, operators}
    narrowed = client.get("/api/images?agent=beta", headers=OP).json()
    assert [i["name"] for i in narrowed["items"]] == [theirs]


def test_an_unrecorded_image_is_not_listed(client: TestClient) -> None:
    image_cache.write_png(PNG)
    assert client.get("/api/images", headers=OP).json()["total"] == 0


def test_delete_as_operator_removes_image_and_record(client: TestClient) -> None:
    stem = _make("alpha")
    assert client.delete(f"/api/images/{stem}", headers=OP).status_code == 204
    assert image_cache.read_png(stem) is None
    assert image_cache.get_record(stem) is None
    assert client.get("/api/images", headers=OP).json()["total"] == 0
    assert client.delete(f"/api/images/{stem}", headers=OP).status_code == 404


def test_delete_as_agent_is_403_even_for_its_own(client: TestClient) -> None:
    stem = _make("alpha")
    assert client.delete(f"/api/images/{stem}", headers=_key(client, "alpha")).status_code == 403
    assert image_cache.get_record(stem) is not None
    assert client.delete(f"/api/images/{stem}").status_code == 401


def test_delete_unknown_unrecorded_and_traversal_names_are_404(
    client: TestClient, tmp_path: Path
) -> None:
    bare = image_cache.write_png(PNG)
    assert client.delete(f"/api/images/{bare}", headers=OP).status_code == 404
    assert image_cache.read_png(bare) == PNG  # untouched
    assert client.delete("/api/images/" + "a" * 32, headers=OP).status_code == 404
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    for name in ("..%2Foutside", "..%2F..%2Foutside.png", "%2e%2e", "a.json"):
        assert client.delete(f"/api/images/{name}", headers=OP).status_code == 404, name
    assert outside.exists()


def test_eviction_removes_records(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_cache, "MAX_ENTRIES", 2)
    oldest = _make("alpha", "old")
    time.sleep(0.02)
    keep = [_make("alpha", "b"), _make("alpha", "c")]
    assert image_cache.read_png(oldest) is None
    assert image_cache.get_record(oldest) is None
    assert not (_dir_of(oldest)).exists()
    names = {i["name"] for i in client.get("/api/images", headers=OP).json()["items"]}
    assert names == set(keep)


def _dir_of(stem: str) -> Path:
    return image_cache.cache_dir() / f"{stem}.json"


def test_agents_named_operator_or_unknown_see_only_their_own(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # New agents cannot take these names; a store made before that rule may hold them.
    monkeypatch.setattr(records, "RESERVED_AGENT_NAMES", frozenset())
    ids = client.app.state.identity  # type: ignore[attr-defined]
    ids.create_agent("operator", "claude-code", Grants())
    ids.create_agent("unknown", "claude-code", Grants())
    ops = _make("operator", kind="operator")
    anon = image_cache.write_png(PNG, record={"prompt": "p"})
    old = image_cache.write_png(PNG, record={"prompt": "p", "agent": "unknown"})
    named_op = _make("operator", kind="agent")
    named_unknown = _make("unknown", kind="agent")
    seen_op = client.get("/api/images", headers=_key(client, "operator")).json()
    assert [i["name"] for i in seen_op["items"]] == [named_op]
    seen_unknown = client.get("/api/images", headers=_key(client, "unknown")).json()
    assert [i["name"] for i in seen_unknown["items"]] == [named_unknown]
    everyone = client.get("/api/images", headers=OP).json()
    assert {i["name"] for i in everyone["items"]} == {ops, anon, old, named_op, named_unknown}


def test_a_record_without_asker_kind_is_nobodys_but_the_operators(client: TestClient) -> None:
    stem = _make("alpha")
    path = image_cache.cache_dir() / f"{stem}.json"
    data = json.loads(path.read_text())
    del data["asker_kind"]
    path.write_text(json.dumps(data))
    assert client.get("/api/images", headers=_key(client, "alpha")).json()["total"] == 0
    assert client.get("/api/images", headers=OP).json()["total"] == 1


def test_a_run_token_sees_only_its_parent_agents_images(client: TestClient) -> None:
    from hal0.identity.caller import Caller

    ids = client.app.state.identity  # type: ignore[attr-defined]

    class _Tokens:
        def resolve(self, token: str) -> Caller | None:
            if token == "run-token-alpha":
                return Caller(kind="run", agent=ids.get_agent("alpha"), run_id="r1")
            return None

    client.app.state.run_tokens = _Tokens()  # type: ignore[attr-defined]
    mine, _theirs = _make("alpha"), _make("beta")
    _make("operator")
    seen = client.get("/api/images", headers={"Authorization": "Bearer run-token-alpha"}).json()
    assert [i["name"] for i in seen["items"]] == [mine]
    assert (
        client.delete(
            f"/api/images/{mine}", headers={"Authorization": "Bearer run-token-alpha"}
        ).status_code
        == 403
    )
