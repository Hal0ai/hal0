"""Tests for hal0.bundles.tiers — locked bundle list + plan §8.2 contents.

The picker is shape-driven by these manifests; drift between the plan
table and the on-disk JSON would surface as confused operators (clicking
a tier and getting a different stack). These tests assert the exact
values from plan §8.2 / ADR-0010 so a future edit to one without the
other fails fast.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.bundles import tiers as bundle_tiers
from hal0.comfyui.catalog import CATALOG, get_model

#: Slots hal0 creates that ship no seed file of their own: the transcription
#: slot is built from the selection (``setup_command._SETUP_SLOTS``), and the
#: NPU trio's two companion slots ride the ``flm`` process.
_SLOTS_WITHOUT_A_SEED = ("stt", "flm-stt", "flm-embed")


def setup_function(_):
    bundle_tiers.reset_cache()


def test_bundles_locked_list_order():
    assert bundle_tiers.BUNDLES == (
        "hal0-Lite",
        "hal0-Default",
        "hal0-Pro",
        "hal0-Max",
        "LMX-Omni-52B-Halo",
    )


def test_load_all_bundles_returns_five_manifests():
    manifests = bundle_tiers.load_all_bundles()
    assert [m.bundle.name for m in manifests] == list(bundle_tiers.BUNDLES)


def test_load_bundle_rejects_unknown_name():
    with pytest.raises(ValueError):
        bundle_tiers.load_bundle("hal0-Gigantic")


def test_hal0_lite_matches_plan_table():
    m = bundle_tiers.load_bundle("hal0-Lite").bundle
    assert m.min_ram_gb == 16
    assert m.primary is not None
    assert m.primary.model_name == "qwen3.5-0.8b"
    assert m.primary.size_gb == pytest.approx(1.0)
    assert m.coder is None
    assert m.aux == ()
    assert m.npu_trio_shown is False
    assert m.vendor == "hal0"


def test_hal0_default_matches_plan_table():
    m = bundle_tiers.load_bundle("hal0-Default").bundle
    assert m.min_ram_gb == 32
    assert m.primary is not None and m.primary.model_name == "qwen3.5-9b"
    assert m.primary.size_gb == pytest.approx(6.9)
    assert m.coder is None
    aux_models = {entry.model_name for entry in m.aux}
    assert aux_models == {"nomic-embed-text-v1.5-q8_0", "kokoro-v1"}
    assert m.npu_trio_shown is False


def test_hal0_pro_matches_plan_table():
    m = bundle_tiers.load_bundle("hal0-Pro").bundle
    assert m.min_ram_gb == 64
    assert m.primary is not None and m.primary.model_name == "Qwen3.6-27B-MTP-GGUF"
    assert m.primary.size_gb == pytest.approx(18.8)
    assert m.coder is not None and m.coder.model_name == "Qwen3-Coder-30B-A3B-Instruct-GGUF"
    assert m.coder.size_gb == pytest.approx(18.6)
    assert m.coder.lru is True
    aux_models = {entry.model_name for entry in m.aux}
    # +bge-reranker, +sdxl-lightning (plus carryover embed + kokoro:cpu — the
    # "+" notation in plan §8.2 inherits Default's aux). No whisper.cpp STT
    # model rides any tier (#2691).
    assert "bge-reranker-v2-m3-q4_k_m" in aux_models
    assert "sdxl-lightning" in aux_models
    assert m.npu_trio_shown is True
    assert m.npu_trio_optin is False  # opt-in means user must tick the box


def test_hal0_max_matches_plan_table():
    m = bundle_tiers.load_bundle("hal0-Max").bundle
    assert m.min_ram_gb == 100
    assert m.primary is not None and m.primary.model_name == "Qwen3.6-35B-A3B-MTP-GGUF"
    assert m.primary.size_gb == pytest.approx(23.8)
    assert m.coder is not None and m.coder.model_name == "qwen3-coder-next"
    assert m.coder.size_gb == pytest.approx(48.0)
    assert m.coder.lru is True
    aux_models = {entry.model_name for entry in m.aux}
    assert not any("whisper" in name.lower() for name in aux_models)
    assert "qwen-image-lightning" in aux_models
    assert m.npu_trio_shown is True


def test_lmx_kit_matches_plan_table():
    m = bundle_tiers.load_bundle("LMX-Omni-52B-Halo").bundle
    assert m.min_ram_gb == 100
    assert m.primary is not None and m.primary.model_name == "Qwen3.6-35B-A3B-MTP-GGUF"
    assert m.coder is None  # vendor kit doesn't ship a coder
    aux_models = {entry.model_name for entry in m.aux}
    assert aux_models == {"kokoro-v1", "qwen-image-lightning"}
    assert m.vendor == "amd"
    assert m.npu_trio_shown is False  # kit doesn't expose the toggle


def test_bundle_img_members_are_catalog_ids():
    """An image member is an image-catalog id (``hal0.comfyui.catalog``), not a registry id.

    Both places a bundle names it, the ``aux`` entry and the ``omni.members`` list, carry
    the same id, and the entry's ``size_gb`` is the catalog's ``approx_gb`` (one owner for
    the size of an image model).
    """
    with_img = []
    for manifest in bundle_tiers.load_all_bundles():
        members = {m["model_name"] for m in manifest.omni["members"]}
        for entry in (e for e in manifest.bundle.aux if e.slot == "img"):
            with_img.append(manifest.bundle.name)
            assert entry.model_name in CATALOG, (manifest.bundle.name, entry.model_name)
            assert entry.size_gb == get_model(entry.model_name).approx_gb
            assert entry.model_name in members, (manifest.bundle.name, entry.model_name)
    assert with_img == ["hal0-Pro", "hal0-Max", "LMX-Omni-52B-Halo"]


def test_every_manifest_slot_is_one_an_install_creates(tmp_path, monkeypatch):
    """A manifest may only name a slot hal0 can create (#4349).

    The picker writes each model into the slot its manifest names, so a name
    no install creates leaves the operator with a tile that can never answer
    — the dead end #3431 was filed about. The seed files under
    ``installer/etc-hal0/slots/`` are the vocabulary of slot names an
    install can create: a job's slot is created from its seed when the job
    is switched on (see #4099, the fresh-install seed slimming).
    """
    bundle_tiers.reset_cache()
    monkeypatch.delenv("HAL0_BUNDLES_DIR", raising=False)
    # Read the manifests this repo ships, not an installed copy.
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))

    seed_dir = Path(__file__).resolve().parents[2] / "installer" / "etc-hal0" / "slots"
    creatable = {p.stem for p in seed_dir.glob("*.toml")} | set(_SLOTS_WITHOUT_A_SEED)

    for manifest in bundle_tiers.load_all_bundles():
        entries = [
            e for e in (manifest.bundle.primary, manifest.bundle.coder, *manifest.bundle.aux) if e
        ]
        for entry in entries:
            assert entry.slot in creatable, (manifest.bundle.name, entry.slot)


def test_list_bundle_summaries_matches_load_all_bundles():
    summaries = bundle_tiers.list_bundle_summaries()
    full = bundle_tiers.load_all_bundles()
    assert [s.name for s in summaries] == [m.bundle.name for m in full]


def test_intree_fallback_when_runtime_dir_missing(tmp_path, monkeypatch):
    """The dev install (no /var/lib/hal0/.../omni/) still serves manifests
    out of the in-tree installer/manifests/omni/ directory."""

    bundle_tiers.reset_cache()
    monkeypatch.delenv("HAL0_BUNDLES_DIR", raising=False)
    # Force HAL0_HOME at a fresh empty dir so the runtime path doesn't
    # exist — this is what triggers the fallback.
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    manifests = bundle_tiers.load_all_bundles()
    assert len(manifests) == 5


def test_override_dir_short_circuits_search(tmp_path, monkeypatch):
    bundle_tiers.reset_cache()
    # Write a minimal manifest for one tier in the override dir; we
    # expect the loader to use it without falling back.
    monkeypatch.setenv("HAL0_BUNDLES_DIR", str(tmp_path))
    payload = (
        '{"schema_version": 1, "hal0": {"name": "hal0-Lite", "min_ram_gb": 16, '
        '"primary": null, "coder": null, "aux": [], "npu_trio_shown": false, '
        '"npu_trio_optin": false, "display_label": "L", "display_subtitle": "", '
        '"vendor": "hal0"}, "omni": {"kind": "collection.omni", "name": "hal0-Lite", "members": []}}'
    )
    (tmp_path / "hal0-lite.json").write_text(payload, encoding="utf-8")
    m = bundle_tiers.load_bundle("hal0-Lite")
    assert m.bundle.primary is None  # came from the override, not the in-tree manifest
