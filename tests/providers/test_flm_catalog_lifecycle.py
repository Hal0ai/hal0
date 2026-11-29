"""The FLM catalog is re-read after the lifecycle events that can change it (#3442).

Each test fills the catalog cache from a fake probe, drives the event through
the production path (an FLM slot load, a runner-image pull), and checks that
the next read asks the probe again. None of them calls
``reset_flm_catalog_cache`` itself, so a green run means the event path does.

Nothing here reaches podman, systemd or a model store: the probe, the unit
writer and the image puller are fakes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hal0.providers import flm
from hal0.providers.container import ContainerProvider
from hal0.providers.flm import FLMProvider


def _entry(tag: str) -> dict[str, Any]:
    return {"model": tag, "installed": True, "size": 1, "footprint": 1.0, "details": {}}


@pytest.fixture
def probe() -> Iterator[Callable[[], list[str]]]:
    """A probe that answers a new catalog each call; yields the tags seen so far."""
    calls: list[str] = []

    def _probe() -> list[dict[str, Any]]:
        tag = f"model-{len(calls)}:1b"
        calls.append(tag)
        return [_entry(tag)]

    flm.reset_flm_catalog_cache()
    with patch.object(flm, "_probe_flm_catalog", _probe):
        yield lambda: list(calls)
    flm.reset_flm_catalog_cache()


def _served_tags() -> list[str]:
    return [m["tag"] for m in flm.flm_served_models()]


def _npu_slot() -> dict[str, Any]:
    return {
        "name": "npu",
        "port": 8088,
        "device": "npu",
        "runtime": "container",
        "profile": "flm",
        "model": {"default": "gemma3:4b"},
    }


def test_cache_holds_between_reads(probe: Callable[[], list[str]]) -> None:
    """Baseline: without an event, a second read is served from the cache."""
    assert _served_tags() == ["model-0:1b"]
    assert _served_tags() == ["model-0:1b"]
    assert probe() == ["model-0:1b"]


def test_an_flm_slot_load_rereads_the_catalog(probe: Callable[[], list[str]]) -> None:
    assert _served_tags() == ["model-0:1b"]
    provider = ContainerProvider()
    with (
        patch.object(provider, "check_load"),
        patch.object(provider, "_render_quadlet_text", return_value="unit"),
        patch.object(provider, "_write_and_start_unit") as start,
    ):
        provider.load_sync(_npu_slot(), {"_model_key": "gemma3:4b"})
    start.assert_called_once()
    assert _served_tags() == ["model-1:1b"]
    assert probe() == ["model-0:1b", "model-1:1b"]


def test_a_read_during_the_start_is_not_kept(probe: Callable[[], list[str]]) -> None:
    """A read between ``prepare_load`` and the unit start can still reach the old
    container; the reset after the start discards that answer."""
    assert _served_tags() == ["model-0:1b"]
    provider = ContainerProvider()
    seen_mid_load: list[list[str]] = []
    with (
        patch.object(provider, "check_load"),
        patch.object(provider, "_render_quadlet_text", return_value="unit"),
        patch.object(
            provider,
            "_write_and_start_unit",
            side_effect=lambda *a: seen_mid_load.append(_served_tags()),
        ),
    ):
        provider.load_sync(_npu_slot(), {"_model_key": "gemma3:4b"})
    assert seen_mid_load == [["model-1:1b"]]
    assert _served_tags() == ["model-2:1b"]
    assert probe() == ["model-0:1b", "model-1:1b", "model-2:1b"]


def test_a_raising_unit_started_hook_does_not_fail_the_load(
    probe: Callable[[], list[str]],
) -> None:
    """The unit is already up when the hook runs; its failure must not report a
    successful load as failed."""
    provider = ContainerProvider()
    with (
        patch.object(provider, "check_load"),
        patch.object(provider, "_render_quadlet_text", return_value="unit"),
        patch.object(provider, "_write_and_start_unit") as start,
        patch.object(FLMProvider, "unit_started", side_effect=RuntimeError("boom")) as hook,
    ):
        provider.load_sync(_npu_slot(), {"_model_key": "gemma3:4b"})
    start.assert_called_once()
    hook.assert_called_once()


def test_status_and_drift_reads_keep_the_cache(probe: Callable[[], list[str]]) -> None:
    """``container_spec`` runs on every status and drift poll; it must not drop
    the cache, or the hour-long cache would be re-probed on each poll."""
    assert _served_tags() == ["model-0:1b"]
    FLMProvider().container_spec(_npu_slot(), {"_model_key": "gemma3:4b"})
    ContainerProvider().expected_argv(_npu_slot(), {"_model_key": "gemma3:4b"})
    assert _served_tags() == ["model-0:1b"]
    assert probe() == ["model-0:1b"]


class _FakePuller:
    def __init__(self, final_state: str) -> None:
        self._final_state = final_state

    async def pull_image_stream(self, image: str) -> Any:
        yield {"state": "pulling", "layer": 0, "total_layers": 1}
        yield {"state": self._final_state, "layer": 1, "total_layers": 1, "error": "boom"}


@pytest.fixture
def runner_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from hal0.registry.runner_image import RunnerImage
    from hal0.registry.runner_image_store import RunnerImageStore

    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0home"))
    store = RunnerImageStore(db_path=tmp_path / "hal0.db")
    store.upsert(
        RunnerImage(
            id="hal0ai/hal0-runner-flm", image="ghcr.io/hal0ai/hal0-runner-flm", tag="latest"
        )
    )
    return store


async def test_a_runner_image_pull_rereads_the_catalog(
    probe: Callable[[], list[str]], runner_store: Any
) -> None:
    from hal0.registry.runner_pull import make_job, run_runner_pull

    assert _served_tags() == ["model-0:1b"]
    job = make_job("hal0ai/hal0-runner-flm", "ghcr.io/hal0ai/hal0-runner-flm:latest")
    await run_runner_pull(job, store=runner_store, provider=_FakePuller("completed"))
    assert job.state == "completed"
    assert _served_tags() == ["model-1:1b"]


async def test_a_failed_runner_image_pull_keeps_the_catalog(
    probe: Callable[[], list[str]], runner_store: Any
) -> None:
    from hal0.registry.runner_pull import make_job, run_runner_pull

    assert _served_tags() == ["model-0:1b"]
    job = make_job("hal0ai/hal0-runner-flm", "ghcr.io/hal0ai/hal0-runner-flm:latest")
    await run_runner_pull(job, store=runner_store, provider=_FakePuller("failed"))
    assert job.state == "failed"
    assert _served_tags() == ["model-0:1b"]
