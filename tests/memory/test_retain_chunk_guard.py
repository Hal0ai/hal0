"""#3215: warn when ``extraction_max_tokens`` does not clear a bank's retain chunk size."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tomli_w
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes import memory as memory_routes
from hal0.config.schema import MemoryGraphConfig
from hal0.memory.extraction_env import ExtractionLimits
from hal0.memory.retain_chunk_guard import audit_bank_chunks, largest_retain_chunk

PLUGIN_BANK = "coding-agent::hal0-mono"


def _cfg(chunk: int = 3000, **strategies: int) -> dict[str, Any]:
    """A GET /banks/{id}/config body: resolved config plus bank overrides."""
    strat = {n: {"retain_chunk_size": c} for n, c in strategies.items()}
    return {
        "bank_id": "x",
        "config": {"retain_chunk_size": chunk, "retain_strategies": strat or None},
        "overrides": {"retain_strategies": strat} if strat else {},
    }


def test_default_cap_clears_the_plugin_chunk() -> None:
    assert MemoryGraphConfig().extraction_max_tokens == 16384
    assert ExtractionLimits().max_tokens == 16384
    assert MemoryGraphConfig().extraction_max_tokens > 12000


def test_largest_chunk_reads_config_strategies_and_overrides() -> None:
    assert largest_retain_chunk(_cfg(3000)) == 3000
    assert largest_retain_chunk(_cfg(3000, gitlog=12000, survey=8000)) == 12000
    only_override = {
        "config": {},
        "overrides": {"retain_strategies": {"a": {"retain_chunk_size": 9000}}},
    }
    assert largest_retain_chunk(only_override) == 9000
    assert largest_retain_chunk({"config": {"retain_chunk_size": True}}) is None
    assert largest_retain_chunk("nope") is None


@pytest.mark.asyncio
async def test_audit_flags_only_banks_the_cap_does_not_clear() -> None:
    bodies = {
        "shared": _cfg(3000),
        PLUGIN_BANK: _cfg(3000, gitlog=12000),
        "edge": _cfg(4096),
    }
    paths: list[str] = []

    async def request_json(method: str, path: str) -> Any:
        paths.append(path)
        return bodies[path.split("/banks/")[1].rsplit("/config", 1)[0].replace("%3A", ":")]

    audit = await audit_bank_chunks(request_json, list(bodies), 4096)

    # strictly above: a cap equal to the chunk size is refused by the engine
    assert [(c.bank_id, c.chunk_size) for c in audit.conflicts] == [
        (PLUGIN_BANK, 12000),
        ("edge", 4096),
    ]
    assert audit.verdict == "warn" and audit.checked == 3
    assert "coding-agent%3A%3Ahal0-mono" in " ".join(paths)  # bank id is URL-quoted
    assert "12000" in (audit.message() or "")
    assert (await audit_bank_chunks(request_json, list(bodies), 16384)).verdict == "ok"


@pytest.mark.asyncio
async def test_unreadable_banks_are_skipped_not_passed() -> None:
    async def boom(method: str, path: str) -> Any:
        raise RuntimeError("engine down")

    audit = await audit_bank_chunks(boom, ["shared"], 4096)

    assert audit.verdict == "unknown" and audit.skipped == 1 and audit.message() is None


# ── routes ────────────────────────────────────────────────────────────────


class _Provider:
    def __init__(self, bodies: dict[str, Any] | None) -> None:
        self.bodies = bodies
        client = MagicMock()
        client.request_json = self._request_json
        self.hindsight_client = client if bodies is not None else None

    def graph_status(self) -> dict[str, Any]:
        return {"enabled": False, "extraction_slot": "utility"}

    def set_graph_enabled(self, enabled: bool, extraction_slot: str | None = None) -> None:
        pass

    async def _request_json(self, method: str, path: str) -> Any:
        assert self.bodies is not None
        if path.startswith("/v1/default/banks?"):
            return {"banks": [{"bank_id": b} for b in self.bodies], "total": len(self.bodies)}
        return self.bodies[path.split("/banks/")[1].rsplit("/config", 1)[0].replace("%3A", ":")]


def _client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: _Provider, toml: dict[str, Any]
) -> Iterator[TestClient]:
    home = tmp_path / "home"
    (home / "etc" / "hal0").mkdir(parents=True)
    (home / "var-lib").mkdir(parents=True)
    (home / "etc" / "hal0" / "hal0.toml").write_text(
        tomli_w.dumps({"meta": {"schema_version": 1}, **toml})
    )
    monkeypatch.setenv("HAL0_HOME", str(home))
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory", tags=["memory"])
    app.state.memory_provider = provider
    app.state.slot_manager = MagicMock(iter_configs=AsyncMock(return_value=[]))
    with (
        TestClient(app) as c,
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {"written": True, "restarted": True, "error": None}
        yield c


BANKS = {"shared": _cfg(3000), PLUGIN_BANK: _cfg(3000, gitlog=12000)}
OLD_TOML = {"memory": {"graph": {"extraction_max_tokens": 4096}}}


@pytest.fixture
def pinned_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    yield from _client(tmp_path, monkeypatch, _Provider(BANKS), OLD_TOML)


def test_explicit_old_setting_is_kept_and_the_check_warns(pinned_box: TestClient) -> None:
    body = pinned_box.get("/api/memory/graph/chunk-check").json()["chunk_check"]

    assert body["verdict"] == "warn" and body["max_tokens"] == 4096
    assert body["conflicts"] == [{"bank_id": PLUGIN_BANK, "chunk_size": 12000}]


def test_put_graph_warns_about_an_uncleared_bank(pinned_box: TestClient) -> None:
    r = pinned_box.put("/api/memory/graph", json={"llm_timeout_s": 600})

    assert r.status_code == 200, r.text
    [warning] = r.json()["warnings"]
    assert PLUGIN_BANK in warning and "12000" in warning


def test_put_graph_with_a_clearing_cap_does_not_warn(pinned_box: TestClient) -> None:
    r = pinned_box.put("/api/memory/graph", json={"extraction_max_tokens": 16384})

    assert r.status_code == 200, r.text
    assert "warnings" not in r.json()


# ── #3595: a new cap that does not clear a bank is refused, not saved ───────


def _stored_cap(tmp_path: Path) -> Any:
    import tomllib

    toml = tomllib.loads((tmp_path / "home" / "etc" / "hal0" / "hal0.toml").read_text())
    return toml.get("memory", {}).get("graph", {}).get("extraction_max_tokens")


@pytest.fixture
def healthy_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A box on the default cap (16384), with the plugin's 12000 strategy."""
    yield from _client(tmp_path, monkeypatch, _Provider(BANKS), {})


@pytest.mark.parametrize("cap", [8192, 12000])
def test_put_graph_refuses_a_cap_at_or_below_a_bank_chunk(
    healthy_box: TestClient, tmp_path: Path, cap: int
) -> None:
    """The reported case: 8192 was accepted and every conversation retain
    failed. Equal to the chunk size is refused too, as the engine does."""
    r = healthy_box.put("/api/memory/graph", json={"extraction_max_tokens": cap})

    assert r.status_code == 422, r.text
    error = r.json()["error"]
    assert error["code"] == "config.memory_graph_max_tokens_below_chunk"
    assert PLUGIN_BANK in error["message"] and "12001" in error["message"]
    assert error["details"]["minimum"] == 12001
    assert error["details"]["conflicts"] == [{"bank_id": PLUGIN_BANK, "chunk_size": 12000}]
    # Nothing was saved, and the engine was not restarted.
    assert _stored_cap(tmp_path) is None
    assert healthy_box.get("/api/memory/graph/chunk-check").json()["chunk_check"]["verdict"] == "ok"


def test_a_chunk_size_no_allowed_cap_clears_names_no_value_to_choose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bank whose chunk size is at or above the key's own maximum: the
    message proposes no value the schema would then refuse."""
    bodies = {"shared": _cfg(3000), PLUGIN_BANK: _cfg(3000, gitlog=40000)}
    (client,) = list(_client(tmp_path, monkeypatch, _Provider(bodies), {}))[:1]
    r = client.put("/api/memory/graph", json={"extraction_max_tokens": 20000})
    assert r.status_code == 422, r.text
    error = r.json()["error"]
    assert "40001" not in error["message"] and "or more" not in error["message"]
    assert "lower those banks' retain chunk size first" in error["message"]
    assert error["details"]["minimum"] is None
    assert error["details"]["conflicts"] == [{"bank_id": PLUGIN_BANK, "chunk_size": 40000}]
    assert _stored_cap(tmp_path) is None
    # The boundary: a chunk size of 32767 still has a value that clears it.
    bodies[PLUGIN_BANK] = _cfg(3000, gitlog=32767)
    r = client.put("/api/memory/graph", json={"extraction_max_tokens": 20000})
    assert r.status_code == 422 and r.json()["error"]["details"]["minimum"] == 32768
    assert "32768 or more" in r.json()["error"]["message"]


def test_put_graph_refuses_the_cap_and_everything_sent_with_it(
    healthy_box: TestClient, tmp_path: Path
) -> None:
    r = healthy_box.put(
        "/api/memory/graph", json={"extraction_max_tokens": 8192, "llm_timeout_s": 900}
    )
    assert r.status_code == 422
    assert "900" not in (tmp_path / "home" / "etc" / "hal0" / "hal0.toml").read_text()


def test_put_graph_accepts_the_smallest_cap_that_clears(
    healthy_box: TestClient, tmp_path: Path
) -> None:
    r = healthy_box.put("/api/memory/graph", json={"extraction_max_tokens": 12001})
    assert r.status_code == 200, r.text
    assert "warnings" not in r.json()
    assert _stored_cap(tmp_path) == 12001


def test_a_box_already_in_conflict_can_still_save_other_settings(
    pinned_box: TestClient, tmp_path: Path
) -> None:
    """The stored 4096 already conflicts. Sending it back unchanged with
    another setting is not a new mistake: it saves, with the warning."""
    r = pinned_box.put(
        "/api/memory/graph", json={"extraction_max_tokens": 4096, "llm_timeout_s": 600}
    )
    assert r.status_code == 200, r.text
    assert PLUGIN_BANK in r.json()["warnings"][0]


def test_a_box_in_conflict_is_refused_a_new_cap_that_still_conflicts(
    pinned_box: TestClient, tmp_path: Path
) -> None:
    r = pinned_box.put("/api/memory/graph", json={"extraction_max_tokens": 8192})
    assert r.status_code == 422
    assert _stored_cap(tmp_path) == 4096


def test_an_unreachable_engine_cannot_refute_a_new_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (client,) = list(_client(tmp_path, monkeypatch, _Provider(None), {}))[:1]
    r = client.put("/api/memory/graph", json={"extraction_max_tokens": 8192})
    assert r.status_code == 200, r.text
    assert _stored_cap(tmp_path) == 8192


def test_absent_key_resolves_to_the_new_default_and_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (client,) = list(_client(tmp_path, monkeypatch, _Provider(BANKS), {}))[:1]
    body = client.get("/api/memory/graph/chunk-check").json()["chunk_check"]

    assert body["max_tokens"] == 16384 and body["verdict"] == "ok"


def test_unreachable_engine_skips_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (client,) = list(_client(tmp_path, monkeypatch, _Provider(None), OLD_TOML))[:1]

    assert client.get("/api/memory/graph/chunk-check").json() == {"chunk_check": None}
    r = client.put("/api/memory/graph", json={"llm_timeout_s": 600})
    assert r.status_code == 200 and "warnings" not in r.json()


# ── GET /graph/status carries the audit of the failing banks (#3326) ─────────


class _StatsProvider(_Provider):
    """A provider whose banks also answer ``/stats``, so ``failed_by_bank`` fills."""

    def __init__(self, bodies: dict[str, Any], failed: dict[str, int]) -> None:
        super().__init__(bodies)
        self.failed = failed
        self.config_reads: list[str] = []

    async def _request_json(self, method: str, path: str) -> Any:
        if path.endswith("/stats"):
            bank = path.split("/banks/")[1].rsplit("/stats", 1)[0].replace("%3A", ":")
            return {"failed_operations": self.failed.get(bank, 0)}
        if path.endswith("/config"):
            self.config_reads.append(path)
        return await super()._request_json(method, path)


def test_status_explains_failing_banks_with_the_chunk_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _StatsProvider(BANKS, {PLUGIN_BANK: 7300})
    (client,) = list(_client(tmp_path, monkeypatch, provider, OLD_TOML))[:1]

    body = client.get("/api/memory/graph/status").json()

    assert body["failed_by_bank"] == {PLUGIN_BANK: 7300}
    assert body["chunk_check"]["verdict"] == "warn"
    assert body["chunk_check"]["conflicts"] == [{"bank_id": PLUGIN_BANK, "chunk_size": 12000}]
    # Only the failing bank is read, and a second poll reuses the audit.
    assert len(provider.config_reads) == 1
    client.get("/api/memory/graph/status")
    assert len(provider.config_reads) == 1


def test_status_chunk_check_is_null_when_nothing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _StatsProvider(BANKS, {})
    (client,) = list(_client(tmp_path, monkeypatch, provider, OLD_TOML))[:1]

    body = client.get("/api/memory/graph/status").json()

    assert body["chunk_check"] is None
    assert provider.config_reads == []


def test_status_chunk_check_is_ok_when_the_cap_clears_the_failing_bank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _StatsProvider(BANKS, {PLUGIN_BANK: 5})
    (client,) = list(_client(tmp_path, monkeypatch, provider, {}))[:1]

    body = client.get("/api/memory/graph/status").json()

    assert body["failed_by_bank"] == {PLUGIN_BANK: 5}
    assert body["chunk_check"]["verdict"] == "ok"
