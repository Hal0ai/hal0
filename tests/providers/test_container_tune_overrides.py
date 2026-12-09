"""Slot ``[tune]`` overrides reach the launch argv through ``effective_tune`` (ADR-0045)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from hal0.config.schema import ProfileConfig
from hal0.providers.container import (
    ContainerProvider,
    _resolve_slot_argv,
    resolved_argv_detail_for_slot,
    slot_effective_context,
)

_SIDECAR = "/mnt/ai-models/vlm/mmproj-F32.mmproj"


def _profile(**kw: Any) -> ProfileConfig:
    kw.setdefault("flags", "-fa on --parallel 1")
    kw.setdefault("speculation", "off")
    return ProfileConfig(**kw)


def _slot(tune: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "name": "chat",
        "port": 8102,
        "profile": "p",
        "runtime": "container",
        "device": "gpu-rocm",
        "model": {"default": "chat-vlm"},
    }
    if tune is not None:
        cfg["tune"] = tune
    cfg.update(kw)
    return cfg


def _model(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"path": "/mnt/ai-models/m.gguf", "_model_key": "chat-vlm"}
    base.update(kw)
    return base


def _detail(
    cfg: dict[str, Any], profile: ProfileConfig, model: dict[str, Any], image: str | None = None
):
    patches = [
        patch("hal0.providers.container._resolve_profile", return_value=profile),
        patch("hal0.providers.container._best_effort_model_info", return_value=model),
    ]
    if image:
        patches.append(patch("hal0.providers.container._resolve_image_ref", return_value=image))
    for p in patches:
        p.start()
    try:
        return resolved_argv_detail_for_slot(cfg)
    finally:
        for p in patches:
            p.stop()


def _value(detail: dict[str, Any], flag: str) -> tuple[str | None, str | None]:
    for p in detail["provenance"]:
        if p["flag"] == flag:
            return p["value"], p["source"]
    return None, None


def test_slot_vision_off_drops_mmproj() -> None:
    cfg = _slot({"vision": "off"})
    d = _detail(cfg, _profile(vision="auto"), _model(mmproj=_SIDECAR))
    assert "--mmproj" not in d["argv"]
    d = _detail(_slot(), _profile(vision="auto"), _model(mmproj=_SIDECAR))
    assert "--mmproj" in d["argv"]


def test_slot_ctx_override_sets_ctx_size() -> None:
    d = _detail(_slot({"ctx_size": 8192}), _profile(ctx_size=32768), _model())
    assert _value(d, "--ctx-size") == ("8192", "base")


def test_profile_effort_emitted_in_profile_layer() -> None:
    d = _detail(_slot(), _profile(reasoning_effort="low"), _model())
    assert _value(d, "--reasoning-effort") == ("low", "profile")


def test_slot_effort_beats_profile_and_free_flag() -> None:
    prof = _profile(flags="-fa on --reasoning-effort low", reasoning_effort="medium")
    d = _detail(_slot({"reasoning_effort": "high"}), prof, _model())
    assert _value(d, "--reasoning-effort") == ("high", "slot")
    assert d["argv"].count("--reasoning-effort") == 1


def test_budget_minus_one_emits_nothing() -> None:
    d = _detail(_slot(), _profile(), _model())
    assert "--reasoning-budget" not in d["argv"]
    assert "--reasoning-effort" not in d["argv"]
    d = _detail(_slot({"reasoning_budget": 0}), _profile(), _model())
    assert _value(d, "--reasoning-budget") == ("0", "slot")


def test_slot_default_effort_suppresses_profile_effort() -> None:
    d = _detail(_slot({"reasoning_effort": "default"}), _profile(reasoning_effort="low"), _model())
    assert "--reasoning-effort" not in d["argv"]


def test_effort_gated_by_runner_build() -> None:
    img = "registry.example/hal0-runner-standard:b11700-rabc123"
    d = _detail(_slot({"reasoning_effort": "high"}), _profile(), _model(), image=img)
    assert "--reasoning-effort" not in d["argv"]
    reason = d["tune_effective"]["reasoning_effort_unavailable"]
    assert reason.startswith("runner build 11700")
    assert d["tune_effective"]["reasoning_effort"] == "high"


def test_effort_gated_on_digest_pinned_ref() -> None:
    """The shipped refs are ``repo:tag@sha256:<hex>``; the digest must not defeat the gate."""
    img = "registry.example/hal0-runner-standard:b11700-rabc123@sha256:" + "ab" * 32
    d = _detail(_slot({"reasoning_effort": "high"}), _profile(), _model(), image=img)
    assert "--reasoning-effort" not in d["argv"]
    assert d["tune_effective"]["reasoning_effort_unavailable"].startswith("runner build 11700")


def test_effort_available_on_verified_build() -> None:
    img = "registry.example/hal0-runner-standard:b11840-rabc123"
    d = _detail(_slot({"reasoning_effort": "high"}), _profile(), _model(), image=img)
    assert _value(d, "--reasoning-effort") == ("high", "slot")
    assert d["tune_effective"]["reasoning_effort_unavailable"] is None


def test_slot_speculation_off_disables_drafter() -> None:
    model = _model(draft="/mnt/ai-models/d.gguf", draft_kind="simple")
    on = _detail(_slot(), _profile(speculation="auto"), model)
    assert "--spec-draft-model" in on["argv"]
    off = _detail(_slot({"speculation": "off"}), _profile(speculation="auto"), model)
    assert "--spec-draft-model" not in off["argv"]
    assert off["speculation"]["mode"] == "none"


def test_resolved_detail_carries_tune_effective() -> None:
    d = _detail(
        _slot({"vision": "off", "ctx_size": 4096}),
        _profile(reasoning_budget=256),
        _model(),
    )
    te = d["tune_effective"]
    assert set(te) == {
        "ctx_size",
        "enable_thinking",
        "reasoning_effort",
        "reasoning_budget",
        "vision",
        "speculation",
        "parallel",
        "batch_size",
        "ubatch_size",
        "kv_cache_type",
        "flash_attn",
        "sources",
        "reasoning_effort_unavailable",
        "tune_unavailable",
    }
    assert te["vision"] == "off" and te["sources"]["vision"] == "slot"
    assert te["reasoning_budget"] == 256 and te["sources"]["reasoning_budget"] == "profile"


def test_slot_effective_context_source_slot() -> None:
    with patch("hal0.providers.container._resolve_profile", return_value=_profile(ctx_size=32768)):
        assert slot_effective_context(_slot({"ctx_size": 8192})) == (8192, "slot")
        assert slot_effective_context(_slot()) == (32768, "profile")


def test_container_spec_and_preview_agree() -> None:
    cfg = _slot({"ctx_size": 8192, "reasoning_effort": "low"})
    prof = _profile()
    with (
        patch("hal0.providers.container._resolve_profile", return_value=prof),
        patch("hal0.providers.container._best_effort_model_info", return_value=_model()),
        patch(
            "hal0.providers.container.resolve_gpu_device_paths",
            return_value=["/dev/kfd", "/dev/dri/renderD128"],
        ),
        patch("hal0.providers.container.resolve_gpu_group_ids", return_value=[]),
    ):
        spec = ContainerProvider().container_spec(cfg, _model())
        _image, resolved, _plan = _resolve_slot_argv(cfg)  # type: ignore[misc]
    assert "--reasoning-effort" in spec.command
    assert spec.command[spec.command.index("--ctx-size") + 1] == "8192"
    assert resolved.argv[resolved.argv.index("--ctx-size") + 1] == "8192"


# ── hand-edited [tune] cannot inject flags or crash the launch ───────────────


def test_hand_edited_effort_cannot_inject_flags() -> None:
    d = _detail(_slot({"reasoning_effort": "high --hf-file /etc/shadow"}), _profile(), _model())
    assert "--hf-file" not in d["argv"]
    assert "/etc/shadow" not in d["argv"]
    assert "--reasoning-effort" not in d["argv"]
    assert d["tune_effective"]["reasoning_effort"] == "default"
    assert d["tune_effective"]["sources"]["reasoning_effort"] == "profile"


def test_hand_edited_bad_budget_and_ctx_do_not_raise_or_emit() -> None:
    d = _detail(
        _slot({"reasoning_budget": "abc", "ctx_size": -5}), _profile(ctx_size=16384), _model()
    )
    assert d is not None
    assert "--reasoning-budget" not in d["argv"]
    assert _value(d, "--ctx-size") == ("16384", "base")
    assert d["tune_effective"]["ctx_size"] == 16384


def test_reasoning_tokens_are_a_list_not_split_text() -> None:
    from hal0.providers.container import _llama_argv_segments

    segs = dict(
        _llama_argv_segments(
            port=1,
            model_path="m",
            context_size=8192,
            profile_reasoning=["--reasoning-effort", "low --x"],
            slot_reasoning=["--reasoning-budget", "0"],
        )
    )
    assert segs["profile"][-2:] == ["--reasoning-effort", "low --x"]
    assert segs["slot"][-2:] == ["--reasoning-budget", "0"]


# ── a free reasoning flag in the profile is what runs (and what is reported) ──


def test_flag_effort_is_reported_as_what_runs() -> None:
    prof = _profile(flags="-fa on --reasoning-effort low", reasoning_effort="high")
    d = _detail(_slot(), prof, _model())
    assert _value(d, "--reasoning-effort") == ("low", "profile")
    te = d["tune_effective"]
    assert te["reasoning_effort"] == "low" and te["sources"]["reasoning_effort"] == "profile-flags"


def test_flag_budget_beats_typed_budget_in_report_and_argv() -> None:
    prof = _profile(flags="--reasoning-budget -1", reasoning_budget=512)
    d = _detail(_slot(), prof, _model())
    assert _value(d, "--reasoning-budget") == ("-1", "profile")
    assert d["tune_effective"]["reasoning_budget"] == -1
    assert d["tune_effective"]["sources"]["reasoning_budget"] == "profile-flags"


def test_typed_profile_field_not_emitted_when_a_free_flag_is_present() -> None:
    prof = _profile(flags="--reasoning-effort bogus", reasoning_effort="low")
    d = _detail(_slot(), prof, _model())
    assert d["argv"].count("--reasoning-effort") == 1
    assert _value(d, "--reasoning-effort") == ("bogus", "profile")
    assert d["tune_effective"]["reasoning_effort"] == "default"


# ── #3182: [tune] is inert where it does not apply, at launch as on read ──────


def test_an_embedding_slot_launches_without_its_stored_tune() -> None:
    """The read path reports no tune for an embedding slot; the launch now agrees."""
    cfg = _slot({"ctx_size": 1234}, type="embedding")
    d = _detail(cfg, _profile(ctx_size=8192), _model())
    assert _value(d, "--ctx-size") == ("8192", "base")
    assert d["tune_effective"]["sources"]["ctx_size"] == "profile"


def test_the_stored_tune_applies_again_when_the_slot_is_an_llm_slot() -> None:
    """The table is kept, not deleted: back on an llm slot it launches again."""
    d = _detail(_slot({"ctx_size": 1234}, type="llm"), _profile(ctx_size=8192), _model())
    assert _value(d, "--ctx-size") == ("1234", "base")
    assert d["tune_effective"]["sources"]["ctx_size"] == "slot"


# ── quick tuning (#4585) ─────────────────────────────────────────────────────

_QUICK = [
    ("parallel", 4, "--parallel", "4"),
    ("batch_size", 1024, "--batch-size", "1024"),
    ("ubatch_size", 256, "--ubatch-size", "256"),
    ("flash_attn", "off", "--flash-attn", "off"),
    ("kv_cache_type", "q8_0", "--cache-type-k", "q8_0"),
]


@pytest.mark.parametrize(("key", "value", "flag", "shown"), _QUICK)
def test_quick_key_set_on_slot_wins_and_is_credited_to_slot(
    key: str, value: object, flag: str, shown: str
) -> None:
    prof = _profile(flags="-fa on --parallel 1 --batch-size 2048 --ubatch-size 512 -ctk f16")
    d = _detail(_slot({key: value}), prof, _model())
    assert _value(d, flag) == (shown, "slot")
    assert d["argv"].count(flag) == 1
    assert d["tune_effective"][key] == value
    assert d["tune_effective"]["sources"][key] == "slot"


def test_kv_cache_type_sets_keys_and_values() -> None:
    d = _detail(_slot({"kv_cache_type": "q4_0"}), _profile(flags="-ctv f16"), _model())
    assert _value(d, "--cache-type-v") == ("q4_0", "slot")


def test_empty_quick_value_means_the_profiles() -> None:
    prof = _profile(flags="-fa on --parallel 3 --batch-size 2048 -ctk q8_0")
    d = _detail(_slot(), prof, _model())
    assert _value(d, "--parallel") == ("3", "profile")
    te = d["tune_effective"]
    assert (te["parallel"], te["batch_size"], te["kv_cache_type"], te["flash_attn"]) == (
        3,
        2048,
        "q8_0",
        "on",
    )
    assert te["sources"]["parallel"] == "profile"
    assert te["ubatch_size"] is None


@pytest.mark.parametrize(
    ("key", "bad"),
    [("parallel", 0), ("batch_size", True), ("kv_cache_type", "q9"), ("flash_attn", "maybe")],
)
def test_bad_quick_value_falls_back_to_the_profile(key: str, bad: object) -> None:
    d = _detail(_slot({key: bad}), _profile(), _model())
    assert d["tune_effective"]["sources"][key] == "profile"
