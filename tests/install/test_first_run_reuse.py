"""#4424 — the first-run bundle apply REUSES the preseeded model-less slot.

A fresh install seeds a model-less ``agent`` slot (the shipped
``installer/etc-hal0/slots/agent.toml``). A first-run bundle selects that
SAME slot for its primary model. Before the fix, ``apply_setup`` called
``SlotManager.create``, which refuses an existing slot, so the apply
skipped the pull and the activation for that selection — the operator's
explicit pick never landed.

The rules this file pins down:

  * an existing MODEL-LESS slot is reused: its identity and settings stay,
    the requested model is queued for it, and ``[model].default`` is bound
    only after the pull succeeds;
  * a FAILED or CANCELLED pull leaves the reused slot exactly as it was;
  * a slot that already names a model is an OPERATOR's pick (#2131): it is
    never overwritten, and no pull is queued for it;
  * a slot that does not exist is created as before;
  * the bind is atomic — it happens inside the shared slot-config write
    lock, so an operator's edit that lands while the pull is in flight
    wins instead of being stamped over.
"""

from __future__ import annotations

import asyncio
import shutil
import tomllib
from pathlib import Path

import pytest

from hal0.config.schema import GPUInfo, HardwareInfo, NPUInfo
from hal0.install.orchestrate import Selections, SlotSelection
from hal0.slot_config import write_slot_toml
from hal0.slots.manager import SlotManager

# pytest-asyncio is not installed in this venv; anyio (present) provides an
# equivalent marker that works with the anyio pytest plugin.
pytestmark = pytest.mark.anyio

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEEDS_DIR = _REPO_ROOT / "installer" / "etc-hal0" / "slots"


def _strix_hw() -> HardwareInfo:
    """A ROCm-capable box, so ``derive_device`` yields ``gpu-rocm``."""
    return HardwareInfo(
        cpu_model="x",
        cpu_cores=8,
        cpu_threads=16,
        ram_mb=131072,
        unified_memory_mb=131072,
        platform="strix-halo",
        gpus=[
            GPUInfo(
                vendor="amd", name="g", vram_mb=80000, compute_capable=True, vulkan_capable=True
            )
        ],
        npu=NPUInfo(present=False),
    )


@pytest.fixture(autouse=True)
def _rocm_lane_present(monkeypatch):
    """The fake box really has the ROCm lane (``/dev/kfd`` plus a render node).

    ``derive_device`` decides ROCm from the device nodes (#2452), not from the
    probe's ``compute_capable`` flag, so a CI VM with no GPU would otherwise
    derive ``cpu``.
    """
    monkeypatch.setattr("hal0.install.profile_derive.rocm_lane_present", lambda *a, **k: True)


def _seed_agent_slot(home: str) -> Path:
    """Copy the SHIPPED model-less ``agent`` seed into the install root.

    This is what ``installer/install.sh``'s static-seed loop does on every
    box: the slot exists on disk, model-less on purpose (#1369).
    """
    dest_dir = Path(home) / "etc" / "hal0" / "slots"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "agent.toml"
    shutil.copyfile(_SEEDS_DIR / "agent.toml", dest)
    return dest


def _read_slot(home: str, name: str) -> dict:
    return tomllib.loads(
        (Path(home) / "etc" / "hal0" / "slots" / f"{name}.toml").read_text(encoding="utf-8")
    )


def _selections(model_id: str = "qwen3-4b", *, slot_name: str = "agent") -> Selections:
    return Selections(
        storage_dir="",
        slots=[
            SlotSelection(
                capability="chat",
                slot_name=slot_name,
                port=8081,
                model_id=model_id,
            )
        ],
        extensions={},
        npu_opt_in=False,
    )


# ── the reuse itself ──────────────────────────────────────────────────────────


async def test_apply_setup_reuses_the_seeded_modelless_agent_slot(tmp_hal0_home):
    """The shipped model-less ``agent`` seed is REUSED, not refused.

    Before the fix ``create()`` raised on the existing slot, the row was
    dropped with an error and NO pull was queued — the operator's explicit
    pick never landed. Now the slot is reused and the model is queued for
    it.
    """
    from hal0.install import orchestrate

    seed = _seed_agent_slot(tmp_hal0_home)
    before = seed.read_text(encoding="utf-8")

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )

    row = res.slots[0]
    assert row.reused is True
    assert row.created is False
    assert row.error is None
    # The model was QUEUED for the reused slot — the pull is planned.
    assert "qwen3-4b" in res.model_ids
    assert len(res.pulls) == 1
    assert res.pulls[0].slot_names == ["agent"]
    assert res.pulls[0].reused_slot_names == ["agent"]
    # The seed file was not rewritten by the apply: the bind only happens
    # after the pull succeeds, and no pull ran here.
    assert seed.read_text(encoding="utf-8") == before


async def test_apply_setup_creates_a_slot_that_does_not_exist(tmp_hal0_home):
    """The absent-slot path is unchanged: the slot is CREATED, not reused."""
    from hal0.install import orchestrate

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )

    row = res.slots[0]
    assert row.created is True
    assert row.reused is False
    assert row.error is None
    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg["model"]["default"] == ""  # born model-less (#1369)
    assert res.pulls[0].reused_slot_names == []


async def test_apply_setup_refuses_to_reuse_a_slot_that_already_names_a_model(tmp_hal0_home):
    """An OPERATOR's pick is never overwritten (#2131).

    The slot already names a model, so it is not reusable: the row carries
    the error, no pull is queued, and the file keeps the operator's model.
    """
    from hal0.install import orchestrate

    seed = _seed_agent_slot(tmp_hal0_home)
    seed.write_text(
        seed.read_text(encoding="utf-8") + '\n[model]\ndefault = "operator-pick"\n',
        encoding="utf-8",
    )

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )

    row = res.slots[0]
    assert row.reused is False
    assert row.created is False
    assert row.error  # the refusal is reported, not swallowed
    assert res.pulls == []
    assert res.model_ids == []
    assert _read_slot(tmp_hal0_home, "agent")["model"]["default"] == "operator-pick"


# ── the bind after the pull ───────────────────────────────────────────────────


async def _run_pull_ok(monkeypatch) -> None:
    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)


async def test_a_successful_pull_binds_the_reused_slot(tmp_hal0_home, monkeypatch):
    """After a SUCCESSFUL pull the reused slot names the pulled model.

    The bind is the activation (#1369): model-presence IS activation, so the
    slot must carry the id once the bytes are on disk.
    """
    from hal0.install import orchestrate

    _seed_agent_slot(tmp_hal0_home)
    await _run_pull_ok(monkeypatch)

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )
    assert res.pulls, "the reused slot must get a pull"
    await orchestrate.run_pull_and_activate(res.pulls[0], slot_manager=sm)

    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg["model"]["default"] == "qwen3-4b"


async def test_a_failed_pull_leaves_the_reused_slot_unchanged(tmp_hal0_home, monkeypatch):
    """A FAILED pull leaves the reused slot model-less — no activation.

    A half-provisioned box must park the slot, not stamp a model whose
    bytes never arrived (#1369) — and it must not touch the seed either.
    """
    from hal0.install import orchestrate

    seed = _seed_agent_slot(tmp_hal0_home)
    before = seed.read_text(encoding="utf-8")

    async def _failing_run_pull(job, **kw):
        job.state = "failed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _failing_run_pull)

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )
    assert res.pulls
    await orchestrate.run_pull_and_activate(res.pulls[0], slot_manager=sm)

    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg.get("model", {}).get("default", "") == ""
    assert seed.read_text(encoding="utf-8") == before


async def test_a_cancelled_pull_leaves_the_reused_slot_unchanged(tmp_hal0_home, monkeypatch):
    """A CANCELLED pull (the driver raises) leaves the reused slot model-less."""
    from hal0.install import orchestrate

    seed = _seed_agent_slot(tmp_hal0_home)
    before = seed.read_text(encoding="utf-8")

    async def _cancelled_run_pull(job, **kw):
        raise asyncio.CancelledError()

    monkeypatch.setattr("hal0.registry.pull.run_pull", _cancelled_run_pull)

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )
    assert res.pulls
    with pytest.raises(asyncio.CancelledError):
        await orchestrate.run_pull_and_activate(res.pulls[0], slot_manager=sm)

    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg.get("model", {}).get("default", "") == ""
    assert seed.read_text(encoding="utf-8") == before


async def test_an_operator_pick_that_lands_mid_pull_is_not_overwritten(tmp_hal0_home, monkeypatch):
    """The operator's edit WINS over the queued bind.

    The operator assigns a model to the reused slot while its pull is in
    flight. When the pull lands, the bind must NOT stamp over that pick —
    the check and the write are one atomic step inside the shared
    slot-config write lock.
    """
    from hal0.install import orchestrate

    _seed_agent_slot(tmp_hal0_home)

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )
    assert res.pulls

    # The operator picks a model mid-flight, while the pull is still running.
    await sm.update_config("agent", {"model": {"default": "operator-pick"}})

    await _run_pull_ok(monkeypatch)
    await orchestrate.run_pull_and_activate(res.pulls[0], slot_manager=sm)

    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg["model"]["default"] == "operator-pick"


async def test_a_reused_slot_that_is_deleted_before_the_pull_lands_is_not_rebound(
    tmp_hal0_home, monkeypatch
):
    """The slot went away while the pull ran — there is nothing to bind."""
    from hal0.install import orchestrate

    seed = _seed_agent_slot(tmp_hal0_home)

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        _selections(),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )
    assert res.pulls

    seed.unlink()

    await _run_pull_ok(monkeypatch)
    await orchestrate.run_pull_and_activate(res.pulls[0], slot_manager=sm)

    assert not seed.exists()


async def test_the_bind_holds_the_slot_write_lock_across_the_read_and_the_write(
    tmp_hal0_home, monkeypatch
):
    """The check and the write are ONE critical section.

    The bind reads the slot, decides it is model-less, and writes. If the
    read happened OUTSIDE the shared slot-config write lock, an operator's
    write could land between them and be stamped over.

    This test proves the lock is held across BOTH steps: it patches the
    slot-config reader and the TOML writer and asserts the shared lock is
    held at each one. A reader that ran outside the lock would see it free.
    """
    from hal0.config import paths
    from hal0.config.locking import lock_path_for

    _seed_agent_slot(tmp_hal0_home)
    sm = SlotManager()

    lock_path = lock_path_for(paths.slots_config_dir())
    held: list[tuple[str, bool]] = []

    def _lock_is_held() -> bool:
        """True when some thread holds the shared slot-config lock."""
        if not lock_path.exists():
            return False
        import fcntl

        with open(lock_path, "rb") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False

    real_load = sm._load_slot_config
    real_write = write_slot_toml

    async def _spy_load(slot_name):
        held.append(("read", _lock_is_held()))
        return await real_load(slot_name)

    def _spy_write(path, data):
        held.append(("write", _lock_is_held()))
        return real_write(path, data)

    monkeypatch.setattr(sm, "_load_slot_config", _spy_load)
    monkeypatch.setattr("hal0.slots.manager.write_slot_toml", _spy_write)

    assert await sm.bind_model_default_if_modelless("agent", "qwen3-4b") == "qwen3-4b"

    assert ("read", True) in held, f"the read ran outside the lock: {held}"
    assert ("write", True) in held, f"the write ran outside the lock: {held}"


# ── the atomic bind helper ───────────────────────────────────────────────────


async def test_bind_model_default_if_modelless_binds_an_empty_slot(tmp_hal0_home):
    """A model-less slot gets the id."""
    _seed_agent_slot(tmp_hal0_home)
    sm = SlotManager()

    assert await sm.bind_model_default_if_modelless("agent", "qwen3-4b") == "qwen3-4b"
    assert _read_slot(tmp_hal0_home, "agent")["model"]["default"] == "qwen3-4b"


async def test_bind_model_default_if_modelless_keeps_an_operator_pick(tmp_hal0_home):
    """A slot that already names a model keeps it — nothing is written."""
    seed = _seed_agent_slot(tmp_hal0_home)
    seed.write_text(
        seed.read_text(encoding="utf-8") + '\n[model]\ndefault = "operator-pick"\n',
        encoding="utf-8",
    )
    sm = SlotManager()

    assert await sm.bind_model_default_if_modelless("agent", "qwen3-4b") == "operator-pick"
    assert _read_slot(tmp_hal0_home, "agent")["model"]["default"] == "operator-pick"


async def test_bind_model_default_if_modelless_reports_an_absent_slot(tmp_hal0_home):
    """No slot, no bind — and no crash."""
    sm = SlotManager()

    assert await sm.bind_model_default_if_modelless("nope", "qwen3-4b") == ""


async def test_bind_model_default_if_modelless_preserves_the_other_settings(tmp_hal0_home):
    """Only ``[model].default`` moves; the slot's own settings stay.

    The reused slot keeps the operator's device, profile, port and tune —
    the bind is a model write, not a slot rewrite.
    """
    _seed_agent_slot(tmp_hal0_home)
    sm = SlotManager()

    await sm.bind_model_default_if_modelless("agent", "qwen3-4b")

    cfg = _read_slot(tmp_hal0_home, "agent")
    assert cfg["device"] == "gpu-rocm"
    assert cfg["profile"] == "agent"
    assert cfg["port"] == 8081
    assert cfg["n_gpu_layers"] == -1
    assert cfg["threads"] == 0


# ── the CLI --auto path is untouched ──────────────────────────────────────────


async def test_the_auto_scaffold_path_still_creates_an_empty_scaffold(tmp_hal0_home):
    """``hal0 setup --auto`` is pick-free: no model, no pull, no reuse.

    The CLI scaffolds the capability slots with ``model_id=None`` and skips
    the slots already on disk, so the reuse path (#4424) never applies to
    it — the empty scaffold is created exactly as before.
    """
    from hal0.install import orchestrate

    sm = SlotManager()
    res = await orchestrate.apply_setup(
        Selections(
            storage_dir="",
            slots=[SlotSelection(capability="chat", slot_name="agent", port=8081, model_id=None)],
            extensions={},
            npu_opt_in=False,
        ),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )

    row = res.slots[0]
    assert row.created is True
    assert row.reused is False
    assert res.pulls == [] and res.model_ids == []
    assert _read_slot(tmp_hal0_home, "agent")["model"]["default"] == ""


async def test_the_auto_scaffold_path_refuses_an_existing_slot_as_before(tmp_hal0_home):
    """The scaffold path still reports an existing slot as an error.

    ``--auto`` skips the slots already on disk before it builds its
    selections, so this row only appears when the CLI's own skip missed —
    and then it is an error, as before #4424. The reuse path is for the
    EXPLICIT bundle apply, not for the pick-free scaffold.
    """
    from hal0.install import orchestrate

    _seed_agent_slot(tmp_hal0_home)
    sm = SlotManager()
    res = await orchestrate.apply_setup(
        Selections(
            storage_dir="",
            slots=[SlotSelection(capability="chat", slot_name="agent", port=8081, model_id=None)],
            extensions={},
            npu_opt_in=False,
        ),
        hardware=_strix_hw(),
        slot_manager=sm,
        registry={},
        jobs={},
        write_sentinel=False,
    )

    row = res.slots[0]
    assert row.created is False
    assert row.reused is False
    assert row.error
    assert res.pulls == []
