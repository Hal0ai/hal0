"""POST /api/install/apply — orchestrated multi-slot install (FirstRun v2 D3)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from hal0.api.routes.installer import (
    _SLOT_META,
    CuratedModelNotFound,
    _resolve_tier,
)
from hal0.install.orchestrate import _build_slot_cfg


@pytest.mark.parametrize(
    "sent, canonical",
    [
        # Canonical names (what the docstring originally documented).
        ("hal0-Pro", "hal0-Pro"),
        ("hal0-pro", "hal0-Pro"),
        # Bare display names — what firstrun.jsx actually POSTs (tierObj.name).
        # Regression: these all 404'd with "unknown tier" before the fix.
        ("Lite", "hal0-Lite"),
        ("Default", "hal0-Default"),
        ("Pro", "hal0-Pro"),
        ("Max", "hal0-Max"),
        ("pro", "hal0-Pro"),
        # Vendor kit keeps its verbatim mixed-case name (no hal0- prefix).
        ("LMX-Omni-52B-Halo", "LMX-Omni-52B-Halo"),
        ("lmx-omni-52b-halo", "LMX-Omni-52B-Halo"),
    ],
)
def test_resolve_tier_accepts_bare_and_canonical(sent, canonical):
    assert _resolve_tier(sent) == canonical


def test_resolve_tier_rejects_unknown():
    with pytest.raises(CuratedModelNotFound, match="unknown tier 'Nope'"):
        _resolve_tier("Nope")


def test_build_slot_cfg_sets_device_profile_model():
    cfg = _build_slot_cfg(
        slot="chat",
        model_id="qwen3.8-27b",
        device="gpu-rocm",
        profile="rocm",
        port=8081,
    )
    assert cfg["name"] == "chat"
    assert cfg["device"] == "gpu-rocm"
    assert cfg["profile"] == "rocm"
    # WS-E (#1108) + #1369: born MODEL-LESS. The caller passes model_id="" for
    # the guided path; the id is stamped only once the pull lands, and since
    # model-presence IS activation, withholding it is the start gate itself.
    assert "enabled" not in cfg
    assert cfg["model"]["default"] == "qwen3.8-27b"
    # ADR-0029: the window is the profile's ctx_size, never a slot key.
    assert "context_size" not in cfg["model"]
    # v2 sets device+profile, NOT the legacy `backend` field.
    assert "backend" not in cfg


def _gpu_hardware():
    """A ROCm-capable box so derive_device yields gpu-rocm (this CI VM has no GPU)."""
    from hal0.config.schema import GPUInfo, HardwareInfo, NPUInfo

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


class _FakeProbe:
    def probe(self):
        return _gpu_hardware()


@pytest.fixture(autouse=True)
def _rocm_lane_present(monkeypatch):
    """The fake box really has the ROCm lane (``/dev/kfd`` plus a render node).

    ``derive_device`` decides ROCm from the device nodes (#2452), not from the
    probe's ``compute_capable`` flag, so a CI VM with no GPU would otherwise
    derive ``cpu``.
    """
    monkeypatch.setattr("hal0.install.profile_derive.rocm_lane_present", lambda *a, **k: True)


def test_apply_seeds_jobs_and_creates_slots(isolated_app_client, tmp_hal0_home, monkeypatch):
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    # Stub the actual download so the test is hermetic — assert orchestration,
    # not network. run_pull is patched to mark the job completed immediately.
    # WS-E (#1108): the background task now runs run_pull_and_activate, which
    # imports run_pull lazily from hal0.registry.pull — patch it there.
    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-default", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # The default tier's primary is a curated chat model → a job + slot exist.
    assert "qwen3.5-9b" in body["model_ids"]
    # The manifest names the `agent` slot (ADR-0023 LLM anchor).
    chat = next(s for s in body["slots"] if s["slot"] == "agent")
    assert chat["profile"] in ("chat", "dense", "moe", "chat-long-context")
    assert chat["created"] is True
    # Slot TOML written OFFLINE (not started).
    toml = Path(tmp_hal0_home) / "etc" / "hal0" / "slots" / "agent.toml"
    cfg = tomllib.loads(toml.read_text())
    assert "profile" in cfg
    # WS-E (#1108) + #1369: the slot was created model-less; the fake pull
    # completed successfully → run_pull_and_activate stamped the model id,
    # which IS the activation. No separate flag is written.
    assert cfg["model"]["default"] == "qwen3.5-9b"
    assert "enabled" not in cfg


def test_apply_pro_tier_fills_the_agent_and_coder_slots(
    isolated_app_client, tmp_hal0_home, monkeypatch, image_store
):
    """hal0-Pro names two LLM slots: the primary and the coder one. Each must
    land on the slot hal0 knows — the ``agent`` anchor for chat, the ``coder``
    slot for the coding model — on the port that slot has everywhere else
    (#4349)."""
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-Pro", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    slots = {s["slot"]: s for s in body["slots"]}
    assert slots["agent"]["model_id"] == "Qwen3.6-27B-MTP-GGUF"
    assert slots["coder"]["model_id"] == "Qwen3-Coder-30B-A3B-Instruct-GGUF"
    assert slots["agent"]["created"] is True
    assert slots["coder"]["created"] is True

    slots_dir = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    agent = tomllib.loads((slots_dir / "agent.toml").read_text())
    coder = tomllib.loads((slots_dir / "coder.toml").read_text())
    assert agent["port"] == 8081
    assert coder["port"] == 8082


def test_apply_reuses_the_seeded_modelless_agent_slot(
    isolated_app_client, tmp_hal0_home, monkeypatch
):
    """#4424: the first-run bundle REUSES the slot the installer seeded.

    A fresh box ships a model-less ``agent`` slot, and the bundle's primary
    selects that same slot. Before the fix the apply refused the existing
    slot, dropped the row with an error and queued NO pull — the operator's
    explicit pick never landed. Now the slot is reused, the pull is queued,
    and the model is bound once the bytes arrive.
    """
    import shutil

    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    seeds = Path(__file__).resolve().parents[2] / "installer" / "etc-hal0" / "slots"
    slots_dir = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seeds / "agent.toml", slots_dir / "agent.toml")

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-default", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()

    agent = next(s for s in body["slots"] if s["slot"] == "agent")
    assert agent["reused"] is True
    assert agent["created"] is False
    assert agent["error"] is None
    # The model was queued for the reused slot...
    assert "qwen3.5-9b" in body["model_ids"]
    # ...and bound once the (fake) pull landed.
    cfg = tomllib.loads((slots_dir / "agent.toml").read_text())
    assert cfg["model"]["default"] == "qwen3.5-9b"


def test_apply_never_overwrites_an_operator_model_on_the_seeded_slot(
    isolated_app_client, tmp_hal0_home, monkeypatch
):
    """#4424: an operator's pick on the seeded slot survives the apply.

    The seeded slot already names a model, so it is NOT reusable: the apply
    reports the refusal, queues no pull, and the file keeps the operator's
    model (#2131 — an operator's pick is never overwritten).
    """
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    slots_dir = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    (slots_dir / "agent.toml").write_text(
        'name = "agent"\ntype = "llm"\ndevice = "gpu-rocm"\nprofile = "agent"\nport = 8081\n'
        '\n[model]\ndefault = "operator-pick"\n',
        encoding="utf-8",
    )

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-default", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()

    agent = next(s for s in body["slots"] if s["slot"] == "agent")
    assert agent["reused"] is False
    assert agent["error"]
    assert "qwen3.5-9b" not in body["model_ids"]
    cfg = tomllib.loads((slots_dir / "agent.toml").read_text())
    assert cfg["model"]["default"] == "operator-pick"


def test_apply_selections_still_creates_a_slot_that_does_not_exist(
    isolated_app_client, tmp_hal0_home, monkeypatch
):
    """The raw ``/apply-selections`` path is unchanged for an absent slot.

    #4424 added the reuse of an existing MODEL-LESS slot. The absent-slot
    path — the one the ``hal0 setup`` TUI's API-up branch uses — must stay
    exactly as it was: the slot is created, model-less, and the model is
    bound once its pull lands.
    """
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply-selections",
        json={
            "storage_dir": tmp_hal0_home,
            "slots": [
                {
                    "capability": "chat",
                    "slot_name": "agent",
                    "port": 8081,
                    "model_id": "qwen3.5-9b",
                }
            ],
            "extensions": {},
            "npu_opt_in": False,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    slot = next(s for s in body["slots"] if s["slot"] == "agent")
    assert slot["created"] is True
    assert slot["reused"] is False
    assert slot["error"] is None
    assert "qwen3.5-9b" in body["model_ids"]

    cfg = tomllib.loads((Path(tmp_hal0_home) / "etc" / "hal0" / "slots" / "agent.toml").read_text())
    assert cfg["model"]["default"] == "qwen3.5-9b"


def test_every_shipped_manifest_slot_has_an_explicit_slot_meta_row():
    """No shipped manifest may fall through the slot table's silent default.

    A slot id the table does not know becomes a slot of that literal name on
    the default port 8090, so the tier would land on a port no other path
    uses. Every slot a shipped manifest names must have its own row (#4349).
    """
    manifest_dir = Path(__file__).resolve().parents[2] / "installer" / "manifests" / "omni"
    for path in sorted(manifest_dir.glob("*.json")):
        hal0_block = json.loads(path.read_text(encoding="utf-8"))["hal0"]
        entries = [hal0_block.get("primary"), hal0_block.get("coder"), *hal0_block.get("aux", [])]
        for entry in entries:
            if entry:
                assert entry["slot"] in _SLOT_META, (path.name, entry["slot"])


def test_apply_tier_with_an_image_model_starts_its_catalog_install(
    isolated_app_client, tmp_hal0_home, monkeypatch, image_store
):
    """hal0-Pro names ``sdxl-lightning`` for ``img``: a catalog id, so its install starts on
    the image jobs (the registry pull stream knows nothing of it) and the response says so."""
    from hal0.comfyui import install as comfyui_install

    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    async def _fake_run_install(job, model, *, hf_token, client=None, on_complete=None):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)
    monkeypatch.setattr(comfyui_install, "run_install", _fake_run_install)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-Pro", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )

    assert r.status_code == 200, r.text
    body = r.json()
    job = app.state.image_install_jobs["sdxl-lightning"]
    assert body["image_installs"] == [{"model_id": "sdxl-lightning", "job_id": job.job_id}]
    assert "sdxl-lightning" not in body["model_ids"]
    assert "Qwen3.6-27B-MTP-GGUF" in body["model_ids"]
    assert "/api/comfyui/jobs" in body["next"]


def test_apply_survives_an_unexpected_image_install_failure(
    isolated_app_client, tmp_hal0_home, monkeypatch, image_store
):
    """A start that raises something other than a ``Hal0Error`` (a NAS-backed store's ``ESTALE``
    inside ``install_state``) skips that image row. ``/apply`` stays 200, the slots and the
    first-run sentinel are already written, and the LLM pulls still run."""
    import errno

    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()
    pulled: list[str] = []

    async def _fake_run_pull(job, **kw):
        pulled.append(job.model_id)
        job.state = "completed"

    async def _boom(app_, model_id):
        raise OSError(errno.ESTALE, "Stale file handle")

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)
    monkeypatch.setattr("hal0.api.routes.installer.start_image_install", _boom)
    sentinel = Path(tmp_hal0_home) / "var-lib" / "hal0" / ".first_run_done"

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-Pro", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["image_installs"] == [
        {"model_id": "sdxl-lightning", "job_id": None, "skipped": "comfyui.install_start_failed"}
    ]
    assert "Qwen3.6-27B-MTP-GGUF" in body["model_ids"]
    assert "Qwen3.6-27B-MTP-GGUF" in pulled  # the queued LLM pull still ran
    assert sentinel.exists()
    assert {s["slot"] for s in body["slots"]} >= {"agent", "img"}


def test_apply_unknown_tier_400(isolated_app_client):
    _app, client = isolated_app_client
    r = client.post("/api/install/apply", json={"tier": "nope", "storage_dir": "/tmp"})
    assert r.status_code in (400, 404)


def test_apply_honors_per_slot_override(isolated_app_client, tmp_hal0_home, monkeypatch):
    """The Advanced-drawer overrides (model_id + profile + device) win over the
    auto-derived defaults and land in the slot TOML."""
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    r = client.post(
        "/api/install/apply",
        json={
            "tier": "hal0-default",
            "storage_dir": tmp_hal0_home,
            "npu_opt_in": False,
            # Override the agent slot: a different
            # curated model + the vulkan profile/device (coherent pair)
            # instead of the auto-derived rocm.
            "overrides": {
                "agent": {"model_id": "qwen3.8-27b", "profile": "vulkan", "device": "gpu-vulkan"}
            },
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    chat = next(s for s in body["slots"] if s["slot"] == "agent")
    assert chat["model_id"] == "qwen3.8-27b"
    assert chat["profile"] == "vulkan"
    assert chat["device"] == "gpu-vulkan"
    assert "qwen3.8-27b" in body["model_ids"]

    cfg = tomllib.loads((Path(tmp_hal0_home) / "etc" / "hal0" / "slots" / "agent.toml").read_text())
    assert cfg["model"]["default"] == "qwen3.8-27b"
    assert cfg["profile"] == "vulkan"
    assert cfg["device"] == "gpu-vulkan"


def test_apply_writes_first_run_sentinel(isolated_app_client, tmp_hal0_home, monkeypatch):
    """WS-I (#1101): the /apply endpoint itself writes the first-run sentinel
    on success — a UI client that never POSTs /complete must still converge
    with the CLI in-process path, which has always written it directly."""
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    sentinel = Path(tmp_hal0_home) / "var-lib" / "hal0" / ".first_run_done"
    assert not sentinel.exists()

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-default", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    assert sentinel.exists()

    # first_run flips false without ever calling POST /complete.
    state = client.get("/api/install/state")
    assert state.json()["first_run"] is False


def test_apply_delegates_to_apply_selections_core(isolated_app_client, tmp_hal0_home, monkeypatch):
    """/apply is a thin tier→selections adapter over the same core that
    /apply-selections uses — one shared provisioning path, no duplicated
    slot-provisioning logic (WS-I, issue #1101)."""
    app, client = isolated_app_client
    app.state.hardware_probe = _FakeProbe()

    import hal0.api.routes.installer as inst

    async def _fake_run_pull(job, **kw):
        job.state = "completed"

    monkeypatch.setattr("hal0.registry.pull.run_pull", _fake_run_pull)

    calls: list[str] = []
    real_core = inst._apply_selections_core

    async def _spy_core(selections, *, request, background):
        calls.append("core")
        return await real_core(selections, request=request, background=background)

    monkeypatch.setattr(inst, "_apply_selections_core", _spy_core)

    r = client.post(
        "/api/install/apply",
        json={"tier": "hal0-default", "storage_dir": tmp_hal0_home, "npu_opt_in": False},
    )
    assert r.status_code == 200, r.text
    assert calls == ["core"]
