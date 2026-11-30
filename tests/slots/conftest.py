"""Pytest fixtures and marker registration for the slots subtree.

Phase E (#687): SlotManager dispatches every state change through
ContainerProvider (podman systemd units). The fixtures here mock that
boundary with an in-memory provider double.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hal0.slots.manager import SlotManager
from tests.fixtures.slot_probe import probe_slot_name


def pytest_configure(config: pytest.Config) -> None:
    """Register the integration marker so --strict-markers stays clean.

    The integration suite needs real podman + systemd on the host and is
    intended for CI / release-gate runs only.
    """
    config.addinivalue_line(
        "markers",
        "integration: end-to-end slot lifecycle tests requiring real podman/systemd on the host",
    )


# ── shared fixtures ─────────────────────────────────────────────────────────


class FakeContainerProvider:
    """In-memory ContainerProvider double for SlotManager dispatch tests.

    Mirrors the surface SlotManager touches: ``load_sync`` /
    ``unload_sync`` (executor-run sync calls), ``is_active`` (systemctl
    probe), and the async ``wait_ready`` / ``health`` readiness probes.

    State is mutable so tests can drive drift scenarios:
      * ``active`` — set of slot names whose unit is "running". Clear or
        ``discard()`` an entry to simulate the unit stopping out-of-band.
      * ``load_calls`` / ``unload_calls`` — recorded dispatches.
      * ``fail_load`` — when set, ``load_sync`` raises it (spawn failure).
      * ``fail_unload`` — when set, ``unload_sync`` raises it and the unit
        stays in ``active``: the real "``systemctl stop`` did not return"
        shape (#1224), where ``SlotManager.terminate`` abandons the wait and
        raises ``SlotTerminateTimeout`` over a still-running container.
      * ``unit_failure_by_slot`` — systemd's verdict per slot (#1791). A
        non-empty string is the manager's PROOF that systemd gave up on the
        unit (crash loop / ``start-limit-hit`` / unit gone); the default empty
        string is the "unit is fine or the probe was inconclusive" answer that
        every pre-#1791 test implicitly relied on.
      * ``sanity_output`` — what the fake slot server's model emits for the
        output-sanity probe (#1922). The default is the correct answer, i.e.
        "this fake box works"; set it to garbage / ``""`` / ``None`` to drive
        the gate's failure paths through ``load()``.
    """

    def __init__(self) -> None:
        self.active: set[str] = set()
        self.load_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.unload_calls: list[dict[str, Any]] = []
        self.fail_load: Exception | None = None
        self.fail_unload: Exception | None = None
        self.running_argv_by_slot: dict[str, list[str] | None] = {}
        self.expected_argv_by_slot: dict[str, list[str] | None] = {}
        # #2660 — why ``expected_argv`` returned None for a slot (the
        # ``container_spec`` exception text). Empty means "renders fine".
        self.render_error_by_slot: dict[str, str] = {}
        # #2024 — the live container's image per slot, read by the drift
        # comparator's image-mismatch check. None (the default) means
        # "unknown", same as a real provider whose inspect failed/found
        # nothing — never cries wolf on missing data.
        self.running_image_by_slot: dict[str, str | None] = {}
        # /health probe result. Default True: an active unit is also ready.
        # Set False to simulate a still-loading / wedged model server (unit
        # active but the inference server isn't answering /health yet).
        self.healthy: bool = True
        # #1791 — systemd's terminal verdict per slot, and the reset-failed
        # calls the manager/provider made. Empty by default so every existing
        # test keeps the old "nothing is wrong with the unit" behaviour.
        self.unit_failure_by_slot: dict[str, str] = {}
        self.reset_failed_calls: list[str] = []
        # #2130 — slots whose unit reads "deliberately stopped" to systemd
        # (clean SIGTERM stop / reset-failed). Empty by default: the probe
        # answers True only on POSITIVE evidence, so existing tests keep the
        # "no evidence, nothing converges" behaviour.
        self.stopped_cleanly: set[str] = set()
        # #2738 — slots whose unit was torn down to completion (quadlet gone).
        self.removed_cleanly: set[str] = set()
        # #1922 — the fake slot server's completion output. "Paris" is the
        # right answer to the gate's prompt, so the default double models a
        # box whose model actually works, exactly as ``healthy = True`` models
        # a unit that actually serves. ``None`` = no content field at all.
        self.sanity_output: str | None = "Paris"
        self.sanity_probes: list[int] = []
        # #3985 — when True the output-sanity probe's answer "did not arrive in
        # time" (``probe_timeout``): the inconclusive result that parks a load
        # in plain WARMING for the next load to restart.
        self.sanity_timeout: bool = False
        # #4086 — how many times each slot's unit has started. The unit's
        # start identity (``InvocationID`` + main start time) is derived from
        # it; ``restart_by_systemd`` bumps it as a Restart=always restart would.
        self.starts: dict[str, int] = {}
        # Set True to make the identity unreadable (a ``systemctl show`` that
        # failed): the manager must then never match it.
        self.identity_unreadable: bool = False

    def restart_by_systemd(self, name: str) -> None:
        """A new start of the slot's unit that hal0 did not ask for."""
        self.starts[name] = self.starts.get(name, 0) + 1
        self.active.add(name)

    def unit_status(self, slot: Any) -> dict[str, str]:
        name = probe_slot_name(slot)
        if self.identity_unreadable or name not in self.active:
            return {"InvocationID": "", "ExecMainStartTimestampMonotonic": "0"}
        n = self.starts.get(name, 0)
        return {
            "InvocationID": f"inv-{name}-{n}",
            "ExecMainStartTimestampMonotonic": str(1000 * (n + 1)),
        }

    # — SlotManager._spawn_locked / terminate (sync, executor-run) —

    def load_sync(self, cfg: dict[str, Any], model_info: dict[str, Any]) -> None:
        if self.fail_load is not None:
            raise self.fail_load
        self.load_calls.append((dict(cfg), dict(model_info)))
        name = str(cfg.get("name"))
        self.starts[name] = self.starts.get(name, 0) + 1
        self.active.add(name)

    def unload_sync(self, cfg: dict[str, Any]) -> None:
        self.unload_calls.append(dict(cfg))
        if self.fail_unload is not None:
            # The stop never completed, so the unit is still running — leave
            # it in ``active``, which is the whole point of this shape.
            raise self.fail_unload
        self.active.discard(str(cfg.get("name")))

    # — probes —

    def is_active(self, slot: Any) -> bool:
        return probe_slot_name(slot) in self.active

    async def wait_ready(self, port: int, timeout_s: float | None = None) -> None:
        return None

    def unit_failure_reason(self, slot: Any) -> str:
        """Mirror ``ContainerProvider.unit_failure_reason`` (#1791)."""
        return self.unit_failure_by_slot.get(probe_slot_name(slot), "")

    def reset_failed(self, slot: Any) -> None:
        """Mirror ``ContainerProvider.reset_failed`` (#1424/#1791)."""
        self.reset_failed_calls.append(probe_slot_name(slot))

    def unit_stopped_cleanly(self, slot: Any) -> bool:
        """Mirror ``ContainerProvider.unit_stopped_cleanly`` (#2130)."""
        return probe_slot_name(slot) in self.stopped_cleanly

    def unit_removed_cleanly(self, slot: Any) -> bool:
        """Mirror ``ContainerProvider.unit_removed_cleanly`` (#2738)."""
        return probe_slot_name(slot) in self.removed_cleanly

    async def health(self, port: int, slot_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        # Mirrors ContainerProvider.health's (port, slot_cfg) signature —
        # the manager passes the slot config so FLM slots get the Tier-1
        # real-inference probe in production.
        return {"ok": self.healthy}

    async def output_sanity_probe(self, port: int, **_kw: Any) -> Any:
        """Stand in for ``hal0.slots.output_sanity.probe`` (#1922).

        The real gate POSTs ``/completion`` to the slot's port; with no server
        behind the fake provider that would be a connection error, i.e. every
        load in this suite would fail the gate. The double answers with
        ``sanity_output`` through the REAL classifier, so the pass/fail
        decision under test is production code — only the transport is faked.
        """
        from hal0.slots.output_sanity import SanityVerdict, classify

        self.sanity_probes.append(port)
        if self.sanity_timeout:
            return SanityVerdict(
                ok=False, status="probe_timeout", detail="no completion within 20s"
            )
        return classify(self.sanity_output)

    # — slot_view container_enrichment extras —

    def running_image(self, slot: Any) -> str | None:
        return self.running_image_by_slot.get(probe_slot_name(slot))

    def running_argv(self, slot: Any) -> list[str] | None:
        return self.running_argv_by_slot.get(probe_slot_name(slot))

    def expected_argv(
        self, slot_cfg: dict[str, Any], model_info: dict[str, Any]
    ) -> list[str] | None:
        return self.expected_argv_by_slot.get(str(slot_cfg.get("name")))

    def render_error(self, slot_cfg: dict[str, Any], model_info: dict[str, Any]) -> str | None:
        return self.render_error_by_slot.get(str(slot_cfg.get("name")))

    def image_present(self, image: str) -> bool:
        return False


@pytest.fixture
def container_stub(monkeypatch: pytest.MonkeyPatch) -> FakeContainerProvider:
    """Replace the process-wide ContainerProvider with the in-memory fake.

    SlotManager imports ``container_provider`` lazily from
    ``hal0.providers.container`` inside each method, so patching the
    module attribute covers every dispatch site.

    Also redirects the output-sanity gate's HTTP probe (#1922) at the same
    double: a faked container has no model server to complete against, so
    without this every ``load()`` in this suite would fail the gate on a
    connection error. Tests drive the gate via ``container_stub.sanity_output``.
    """
    fake = FakeContainerProvider()
    monkeypatch.setattr(
        "hal0.providers.container.container_provider",
        lambda: fake,
    )
    monkeypatch.setattr(
        "hal0.slots.output_sanity.probe",
        fake.output_sanity_probe,
    )
    return fake


@pytest.fixture
def slot_root(tmp_hal0_home: str) -> Path:
    """Yield the slots-config root and ensure a sample slot exists on disk."""
    root = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    (root / "chat.toml").write_text(
        "\n".join(
            [
                'name = "chat"',
                "port = 8081",
                'backend = "vulkan"',
                'provider = "llama-server"',
                "[model]",
                'default = "qwen3-4b-q4_k_m"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return root


# Keep ``SlotManager`` importable from this conftest so tests that
# reach into the module-level namespace (e.g. monkeypatching) don't
# have to re-import. Tests use it via the fixture above; the public
# symbol is exported for ergonomics.
__all__ = ["FakeContainerProvider", "SlotManager", "container_stub", "slot_root"]
