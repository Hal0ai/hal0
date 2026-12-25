"""Tests for the first-run model commands: scan, add, store, run.

These are the CLI face of the storage-mismatch fixes: users who hand-place
weights (or relocate the store) must be able to register + serve a model
without touching the API or restarting hal0-api.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import hal0.cli._shared as shared
from hal0.cli import model_commands

runner = CliRunner()


def _assert_clears_load_budget(kwargs: dict[str, Any]) -> None:
    """A blocking slot-load POST must out-wait the server's own worst case.

    Floor is computed from the server modules (the health poll plus the two
    sequential pre-load evictions ``preload_evict.admit`` may run inside the
    load path), never from the client constant under test.
    """
    from hal0.providers.container import _HEALTH_TIMEOUT_S
    from hal0.slots.manager import SlotManager

    floor = float(_HEALTH_TIMEOUT_S) + 2 * float(SlotManager._terminate_timeout_s)
    assert "timeout" in kwargs, "blocking load POST passed no explicit timeout kwarg"
    assert kwargs["timeout"] >= floor, (
        f"timeout={kwargs['timeout']} is under the server's {floor}s load worst case"
    )


@pytest.fixture(autouse=True)
def _api_reachable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(model_commands, "_api_unreachable", lambda _url: False)


def test_model_scan_lists_added_models(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(path: str, **_kw: Any) -> dict[str, Any]:
        assert path == "/api/models/scan"
        return {"added": ["qwen3-4b-q4_k_m"], "skipped": 2, "scanned_roots": ["/mnt/ai-models"]}

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["scan"])
    assert result.exit_code == 0, result.output
    assert "qwen3-4b-q4_k_m" in result.output
    assert "/mnt/ai-models" in result.output


def test_model_scan_zero_added_hints_at_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shared,
        "api_post",
        lambda path, **_kw: {"added": [], "skipped": 0, "scanned_roots": ["/var/lib/hal0/models"]},
    )
    result = runner.invoke(model_commands.app, ["scan"])
    assert result.exit_code == 0, result.output
    assert "hal0 model store" in result.output


def test_model_add_posts_add_from_path(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["json"] = json
        return {
            "id": "chadrock-35b-ace-saber",
            "path": "/mnt/ai-models/chadrock-35b-ace-saber/model.gguf",
            "capabilities": ["chat"],
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(
        model_commands.app,
        ["add", "/mnt/ai-models/chadrock-35b-ace-saber/model.gguf"],
    )
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/models/add-from-path"
    assert captured["json"]["path"] == "/mnt/ai-models/chadrock-35b-ace-saber/model.gguf"
    assert "chadrock-35b-ace-saber" in result.output
    # Points the user at the next step.
    assert "hal0 model run" in result.output


def test_model_add_warns_on_failed_gguf_header_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1838 part B: a .gguf file with no valid GGUF magic still registers
    (by design), but the CLI must print the warning instead of the same
    confident success line a real header-derived registration gets."""

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "id": "zzskeprand",
            "path": "/mnt/ai-models/zzskeprand.gguf",
            "capabilities": ["chat"],
            "metadata": {
                "detection_confidence": "low",
                "detection_warning": (
                    "no valid GGUF header found (bad or missing magic bytes); "
                    "capabilities/backends are a filename guess"
                ),
            },
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(
        model_commands.app,
        ["add", "/mnt/ai-models/zzskeprand.gguf"],
    )
    assert result.exit_code == 0, result.output
    assert "warning" in result.output.lower()
    assert "no valid GGUF header" in result.output


def test_model_add_shows_medium_confidence_for_filename_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1838: a filename-derived capability guess must be visibly flagged,
    not printed identically to a header-derived 'high' confidence hit."""

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "id": "jina-reranker-v2-base",
            "path": "/mnt/ai-models/jina-reranker-v2-base.gguf",
            "capabilities": ["rerank"],
            "metadata": {"detection_confidence": "medium"},
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(
        model_commands.app,
        ["add", "/mnt/ai-models/jina-reranker-v2-base.gguf"],
    )
    assert result.exit_code == 0, result.output
    assert "medium" in result.output.lower()


def test_model_add_medium_confidence_message_not_filename_specific(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1838 (codex review): a medium result can come from a header signal
    (attention.causal=False contradicting the chat default) rather than a
    filename guess — the printed explanation must not claim it's always
    the filename."""

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "id": "zzscratchrr",
            "path": "/mnt/ai-models/zzscratchrr.gguf",
            "capabilities": ["chat"],
            "metadata": {"detection_confidence": "medium"},
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(
        model_commands.app,
        ["add", "/mnt/ai-models/zzscratchrr.gguf"],
    )
    assert result.exit_code == 0, result.output
    assert "medium" in result.output.lower()
    assert "filename" not in result.output.lower()


def test_model_add_with_license_follows_up_with_put(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI consolidation: `add` folded in `register`'s explicit-metadata
    flags — `--license` isn't accepted by add-from-path, so it's applied
    via a follow-up PUT /api/models/{id}."""
    put_calls: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        shared,
        "api_post",
        lambda path, **_kw: {"id": "demo-model", "path": "/mnt/ai-models/demo.gguf"},
    )
    monkeypatch.setattr(
        model_commands,
        "api_put",
        lambda path, *, json=None, **_kw: (
            put_calls.append((path, json))
            or {"id": "demo-model", "path": "/mnt/ai-models/demo.gguf", "license": json["license"]}
        ),
    )
    result = runner.invoke(
        model_commands.app,
        ["add", "/mnt/ai-models/demo.gguf", "--license", "Apache-2.0"],
    )
    assert result.exit_code == 0, result.output
    assert put_calls == [("/api/models/demo-model", {"license": "Apache-2.0"})]


def test_model_add_without_license_skips_put(monkeypatch: pytest.MonkeyPatch) -> None:
    put_calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        shared,
        "api_post",
        lambda path, **_kw: {"id": "demo-model", "path": "/mnt/ai-models/demo.gguf"},
    )
    monkeypatch.setattr(
        model_commands,
        "api_put",
        lambda path, *, json=None, **_kw: put_calls.append((path, json)),
    )
    result = runner.invoke(model_commands.app, ["add", "/mnt/ai-models/demo.gguf"])
    assert result.exit_code == 0, result.output
    assert put_calls == []


def _visible_command_names(typer_app) -> set[str]:
    """Return the subcommand names Click would actually list in --help
    (i.e. excluding ``hidden=True`` commands) — substring checks against
    rendered --help text are unreliable since command names can appear
    inside *other* commands' help strings (e.g. "add" mentions "Register")."""
    import click
    import typer

    click_cmd = typer.main.get_command(typer_app)
    ctx = click.Context(click_cmd)
    return {
        name for name in click_cmd.list_commands(ctx) if not click_cmd.get_command(ctx, name).hidden
    }


def test_removed_model_aliases_are_gone() -> None:
    """`model register` / `model assign` were removed; `model add` and
    `slot edit --model` are the only spellings."""
    result = runner.invoke(model_commands.app, ["register", "x", "--path", "/p"])
    assert result.exit_code != 0
    result = runner.invoke(model_commands.app, ["assign", "x", "--slot", "s"])
    assert result.exit_code != 0


def test_model_store_show_reports_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        model_commands,
        "api_get",
        lambda path, **_kw: {
            "store": None,
            "effective": "/var/lib/hal0/models",
            "fallback_active": True,
            "suggestions": [{"path": "/mnt/ai-models", "note": "existing files"}],
        },
    )
    result = runner.invoke(model_commands.app, ["store"])
    assert result.exit_code == 0, result.output
    assert "unset" in result.output
    assert "/var/lib/hal0/models" in result.output
    assert "/mnt/ai-models" in result.output


def test_model_store_set_surfaces_scan_results(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        assert path == "/api/settings/models/store"
        assert json == {"path": "/mnt/ai-models", "migrate": False}
        return {
            "status": "ok",
            "migration": None,
            "scan": {"added": ["found-on-disk-model"], "skipped": 0},
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["store", "/mnt/ai-models"])
    assert result.exit_code == 0, result.output
    assert "found-on-disk-model" in result.output


def test_model_run_loads_and_waits_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_get(path: str, **_kw: Any) -> Any:
        calls.append(f"GET {path}")
        if path == "/api/models/qwen3-4b":
            return {"id": "qwen3-4b"}
        if path == "/api/slots":
            return {"slots": [{"name": "chat"}, {"name": "npu"}]}
        if path == "/api/slots/chat":
            return {"name": "chat", "status": "ready", "port": 8081}
        raise AssertionError(path)

    posted: dict[str, Any] = {}

    def fake_post(path: str, *, json: Any = None, **kw: Any) -> Any:
        calls.append(f"POST {path}")
        assert path == "/api/slots/chat/load"
        assert json == {"model_id": "qwen3-4b"}
        posted["kwargs"] = kw
        return {"state": "loading"}

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b"])
    assert result.exit_code == 0, result.output
    assert "POST /api/slots/chat/load" in calls
    # /api/slots/{name}/load blocks until the slot converges — the POST must
    # carry the lifecycle budget, not api_post's generic 10s default (#1832).
    # Without it the command reports failure on a load that succeeded, and
    # never reaches the readiness poll its own --timeout advertises.
    _assert_clears_load_budget(posted["kwargs"])
    assert "Ready" in result.output
    assert "curl" in result.output  # prints a copy-paste smoke test


def test_model_run_unregistered_model_names_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unregistered AND unpullable: exit 1 with the manual fixes spelled out."""

    def fake_get(path: str, **_kw: Any) -> Any:
        raise shared.CliApiError("404 model not found", status=404)

    def fake_post(path: str, **_kw: Any) -> Any:
        assert path == "/api/models/missing-model/pull"
        raise shared.CliApiError("404 no curated entry")

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "missing-model"])
    assert result.exit_code == 1
    out = result.output
    assert "hal0 model pull" in out
    assert "hal0 model add" in out
    assert "hal0 model scan" in out


def test_model_run_pulls_an_unregistered_model_then_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3791: the docstring promises "pull if needed"; it used to exit instead."""
    calls: list[str] = []
    pulled = {"done": False}

    def fake_get(path: str, **_kw: Any) -> Any:
        calls.append(f"GET {path}")
        if path == "/api/models/qwen3-4b":
            if not pulled["done"]:
                raise shared.CliApiError("404 model not found", status=404)
            return {"id": "qwen3-4b"}
        if path == "/api/models/qwen3-4b/pull/status":
            pulled["done"] = True
            return {"state": "completed", "bytes_downloaded": 10, "bytes_total": 10}
        if path == "/api/slots":
            return {"slots": [{"name": "agent", "type": "llm"}]}
        if path == "/api/slots/agent":
            return {"name": "agent", "status": "ready", "port": 8081}
        raise AssertionError(path)

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> Any:
        calls.append(f"POST {path}")
        if path == "/api/models/qwen3-4b/pull":
            return {"hf_repo": "org/repo", "hf_file": "m.gguf"}
        assert path == "/api/slots/agent/load"
        return {"state": "loading"}

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b"])
    assert result.exit_code == 0, result.output
    assert calls.index("POST /api/models/qwen3-4b/pull") < calls.index("POST /api/slots/agent/load")


def _slot_rows() -> list[dict[str, Any]]:
    return [
        {"name": "embed", "type": "embedding"},
        {"name": "flm", "type": "llm", "model_default": "flm-tag"},
        {"name": "tts", "type": "tts"},
        {"name": "agent", "type": "llm", "model_default": "big"},
        {"name": "coder", "type": "llm"},
    ]


def test_default_run_slot_skips_non_llm_and_prefers_unbound() -> None:
    assert model_commands._default_run_slot(_slot_rows()) == "coder"


def test_default_run_slot_falls_back_to_agent_when_all_bound() -> None:
    rows = [
        {"name": "embed", "type": "embedding"},
        {"name": "brain", "type": "llm", "model_default": "a"},
        {"name": "agent", "type": "llm", "model_id": "b"},
    ]
    assert model_commands._default_run_slot(rows) == "agent"


def _post_setup_rows() -> list[dict[str, Any]]:
    """Seeded rows after setup bound agent/brain/coder (the reviewer's repro)."""
    return [
        {"name": "agent", "type": "llm", "profile": "agent", "model_default": "a"},
        {"name": "brain", "type": "llm", "profile": "brain", "model_default": "b"},
        {"name": "coder", "type": "llm", "profile": "coder", "model_default": "c"},
        {"name": "embed", "type": "embedding"},
        {
            "name": "flm",
            "type": "llm",
            "profile": "flm",
            "provider": "flm",
            "declared_backend": "flm",
        },
        {"name": "memory", "type": "llm", "profile": "memory"},
        {"name": "tts", "type": "tts"},
    ]


def test_default_run_slot_never_picks_flm_or_memory_on_a_configured_box() -> None:
    assert model_commands._default_run_slot(_post_setup_rows()) == "agent"


def test_default_run_slot_skips_bound_npu_and_memory_when_all_else_bound() -> None:
    rows = _post_setup_rows()
    for r in rows:
        if r["name"] in ("flm", "memory"):
            r["model_default"] = "x"
    assert model_commands._default_run_slot(rows) == "agent"


def test_default_run_slot_none_when_only_npu_and_memory_llm_slots() -> None:
    rows = [r for r in _post_setup_rows() if r["name"] in ("flm", "memory", "embed")]
    assert model_commands._default_run_slot(rows) is None


def test_default_run_slot_picks_the_flm_slot_for_an_flm_model() -> None:
    rows = _post_setup_rows()
    assert model_commands._default_run_slot(rows, flm=True) == "flm"
    for r in rows:
        if r["name"] == "flm":
            r["model_default"] = "gemma3:1b"
    assert model_commands._default_run_slot(rows, flm=True) == "flm"


def test_default_run_slot_skips_slots_that_cannot_chat_on_flm() -> None:
    rows = [
        {"name": "agent", "type": "llm"},
        {"name": "xdna", "type": "llm", "profile": "xdna", "declared_backend": "npu"},
        {"name": "flm-stt", "type": "transcription", "provider": "flm"},
    ]
    assert model_commands._default_run_slot(rows, flm=True) is None


def _run_flm_model(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    *args: str,
    capabilities: tuple[str, ...] = ("chat",),
) -> tuple[Any, list[str]]:
    """Run ``model run`` for an installed FLM tag; return the result and POSTed paths."""
    posted: list[str] = []

    def fake_get(path: str, **_kw: Any) -> Any:
        if path == "/api/models/gemma3:1b":
            return {
                "id": "gemma3:1b",
                "provider_effective": "flm",
                "capabilities": list(capabilities),
            }
        if path == "/api/slots":
            return {"slots": rows}
        if path.startswith("/api/slots/"):
            return {"name": path.rsplit("/", 1)[1], "status": "ready", "port": 8081}
        raise AssertionError(path)

    def fake_post(path: str, **_kw: Any) -> Any:
        posted.append(path)
        return {"state": "loading"}

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    return runner.invoke(model_commands.app, ["run", "gemma3:1b", *args]), posted


def test_model_run_loads_an_flm_model_on_the_flm_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3846: the default slot has to match the model's engine, not only its type."""
    result, posted = _run_flm_model(monkeypatch, _post_setup_rows())
    assert result.exit_code == 0, result.output
    assert posted == ["/api/slots/flm/load"]


def test_model_run_refuses_an_flm_model_without_an_flm_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [r for r in _post_setup_rows() if r["name"] != "flm"]
    result, posted = _run_flm_model(monkeypatch, rows)
    assert result.exit_code == 1
    assert "no FLM slot" in result.output
    assert posted == []


def test_model_run_refuses_an_flm_model_that_does_not_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, posted = _run_flm_model(monkeypatch, _post_setup_rows(), capabilities=("embed",))
    assert result.exit_code == 1
    assert "does not chat" in result.output
    assert posted == []


def test_model_run_explicit_slot_wins_for_an_flm_model(monkeypatch: pytest.MonkeyPatch) -> None:
    result, posted = _run_flm_model(monkeypatch, _post_setup_rows(), "--slot", "coder")
    assert result.exit_code == 0, result.output
    assert posted == ["/api/slots/coder/load"]


def test_model_run_does_not_pull_on_a_non_404_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(path: str, **_kw: Any) -> Any:
        raise shared.CliApiError("boom", status=500)

    def fail_post(path: str, **_kw: Any) -> Any:
        raise AssertionError(f"unexpected POST {path}")

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fail_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b"])
    assert result.exit_code == 1
    assert "could not look up model" in result.output


def test_default_run_slot_none_without_llm_slot() -> None:
    assert model_commands._default_run_slot([{"name": "tts", "type": "tts"}]) is None


def test_model_run_without_slot_never_picks_a_non_llm_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(path: str, **_kw: Any) -> Any:
        if path == "/api/models/qwen3-4b":
            return {"id": "qwen3-4b"}
        if path == "/api/slots":
            return {
                "slots": [{"name": "embed", "type": "embedding"}, {"name": "tts", "type": "tts"}]
            }
        raise AssertionError(path)

    def fail_post(path: str, **_kw: Any) -> Any:
        raise AssertionError(f"unexpected POST {path}")

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fail_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b"])
    assert result.exit_code == 1
    assert "no general LLM slot" in result.output


def test_model_run_explicit_timeout_caps_the_blocking_load_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--timeout is the operator's whole wait budget, POST included (#1832).

    Giving the blocking load POST the full derived budget unconditionally would
    make `hal0 model run --timeout 5` sit in the request for minutes before the
    readiness poll it advertises ever starts.
    """

    def fake_get(path: str, **_kw: Any) -> Any:
        if path == "/api/models/qwen3-4b":
            return {"id": "qwen3-4b"}
        if path == "/api/slots":
            return {"slots": [{"name": "chat"}]}
        if path == "/api/slots/chat":
            return {"name": "chat", "status": "ready", "port": 8081}
        raise AssertionError(path)

    posted: dict[str, Any] = {}

    def fake_post(path: str, *, json: Any = None, **kw: Any) -> Any:
        posted["kwargs"] = kw
        return {"state": "loading"}

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b", "--timeout", "5"])
    assert result.exit_code == 0, result.output
    assert posted["kwargs"]["timeout"] == 5.0


def test_model_run_deadline_covers_the_load_not_just_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--timeout is one budget across both phases, not one per phase.

    Opening the readiness deadline only after the POST returned meant a load
    that consumed most of --timeout server-side still got a fresh full poll
    window, so an advertised 100s limit could approach 200s.
    """
    import time as _time

    clock = {"now": 0.0}
    monkeypatch.setattr(_time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(_time, "sleep", lambda _s: None)

    def fake_get(path: str, **_kw: Any) -> Any:
        if path == "/api/models/qwen3-4b":
            return {"id": "qwen3-4b"}
        if path == "/api/slots":
            return {"slots": [{"name": "chat"}]}
        if path == "/api/slots/chat":
            clock["now"] += 1.0  # never becomes ready
            return {"name": "chat", "status": "warming"}
        raise AssertionError(path)

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> Any:
        clock["now"] += 95.0  # the load ate most of the operator's budget
        return {"state": "loading"}

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b", "--timeout", "100"])
    assert result.exit_code == 1
    # 95s of load plus at most 5s of polling — not 95 plus a fresh 100.
    assert clock["now"] <= 100.0, f"waited {clock['now']}s against --timeout 100"


def test_model_add_registers_a_halogen_checkpoint_with_its_companions(
    monkeypatch: pytest.MonkeyPatch, tmp_hal0_home: str, tmp_path: Path
) -> None:
    """``hal0 model add`` of a ``.hgn`` checkpoint lands the halogen row: the
    CLI posts to add-from-path, and the service behind it stamps the engine,
    capabilities, size, companions and native context."""
    from hal0.registry.store import ModelRegistry
    from hal0.services import models_service as svc

    d = tmp_path / "halogen-flash-next"
    (d / "tokenizer").mkdir(parents=True)
    ckpt = d / "qwen38-flash-next-ht43.hgn"
    ckpt.write_bytes(b"HGN1" + b"c" * 60)
    (d / "qwen38-flash-next-ngram.hgn").write_bytes(b"HGN1" + b"n" * 20)
    (d / "qwen38-flash-next-vision.hgn").write_bytes(b"HGN1" + b"v" * 10)
    registry = ModelRegistry(registry_dir=tmp_path / "registry")

    def real_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        assert path == "/api/models/add-from-path"
        return asyncio.run(svc.add_from_path(json, registry=registry, event_bus=None))

    monkeypatch.setattr(shared, "api_post", real_post)
    result = runner.invoke(model_commands.app, ["add", str(ckpt), "--id", "flash-next"])

    assert result.exit_code == 0, result.output
    assert "flash-next" in result.output
    assert "chat, vision" in result.output
    m = registry.get("flash-next")
    assert m.backends == ["halogen"]
    assert m.provider == "halogen"
    assert m.capabilities == ["chat", "vision"]
    assert m.size_bytes == ckpt.stat().st_size
    assert "halogen" in m.tags
    assert m.metadata["companions"] == {
        "qwen38-flash-next-ngram.hgn": 24,
        "qwen38-flash-next-vision.hgn": 14,
    }
    assert m.metadata["native_ctx"] == 262144


def test_model_add_refuses_a_halogen_companion_and_prints_the_checkpoint_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.cli._shared import CliApiError
    from hal0.errors import Hal0Error
    from hal0.registry.store import ModelRegistry
    from hal0.services import models_service as svc

    d = tmp_path / "halogen-flash-next"
    d.mkdir()
    (d / "qwen38-flash-next-ht43.hgn").write_bytes(b"HGN1" + b"c" * 60)
    table = d / "qwen38-flash-next-ngram.hgn"
    table.write_bytes(b"HGN1" + b"n" * 20)
    registry = ModelRegistry(registry_dir=tmp_path / "registry")

    def real_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        try:
            return asyncio.run(svc.add_from_path(json, registry=registry, event_bus=None))
        except Hal0Error as exc:  # what the API middleware + api_post do to a typed error
            raise CliApiError(
                f"POST {path} → HTTP {exc.status}: {exc.message}", code=exc.code, status=exc.status
            ) from exc

    monkeypatch.setattr(shared, "api_post", real_post)
    result = runner.invoke(model_commands.app, ["add", str(table)])

    assert result.exit_code != 0, result.output
    assert "halogen companion" in result.output
    assert "qwen38-flash-next-ht43.hgn" in result.output
    assert registry.list() == []


# ── A store change that takes a while (#3987) ─────────────────────────────


def test_model_store_migrate_waits_long_and_says_when_the_change_is_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_post(path: str, *, json: Any = None, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        raise shared.CliApiTimeout("POST /api/settings/models/store did not respond")

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["store", "/mnt/new", "--migrate"])

    assert result.exit_code == 1, result.output
    assert seen["timeout"] == model_commands._STORE_CHANGE_WAIT_S
    assert model_commands._STORE_CHANGE_WAIT_S >= 600
    assert "did not answer" in result.output
    assert "carries on" in result.output
    assert "hal0 model store" in result.output


def test_model_store_migrate_lists_what_stayed_in_the_old_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "status": "partial",
            "migration": {
                "source": "/mnt/old",
                "target": "/mnt/new",
                "moved": ["Moved"],
                "failed": [{"name": "Stayed", "reason": "target_exists"}],
            },
            "scan": None,
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["store", "/mnt/new", "--migrate"])

    assert result.exit_code == 0, result.output
    assert "/mnt/old" in result.output
    assert "Stayed (target_exists)" in result.output


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (
            {"running_change": {"source": "/mnt/old", "target": "/mnt/new"}, "last_change": None},
            ["change running", "/mnt/old", "/mnt/new"],
        ),
        (
            {
                "running_change": None,
                "last_change": {
                    "state": "partial",
                    "source": "/mnt/old",
                    "target": "/mnt/new",
                    "migration": {"failed": [{"name": "Stayed", "reason": "target_exists"}]},
                },
            },
            ["last change", "partial", "Stayed (target_exists)"],
        ),
        (
            {
                "running_change": None,
                "last_change": {
                    "state": "failed",
                    "source": "/mnt/old",
                    "target": "/mnt/new",
                    "error": "migration failed: disk full",
                },
            },
            ["last change", "failed", "disk full"],
        ),
        (
            {
                "running_change": None,
                "last_change": {
                    "state": "completed",
                    "source": "/mnt/old",
                    "target": "/mnt/new",
                    "flm_store": {
                        "state": "moved",
                        "from": "/mnt/old/flm/models",
                        "to": "/mnt/new/flm/models",
                        "link": {"link": "left", "reason": "it holds 1 model folder(s)"},
                        "warning": "run `sudo hal0 doctor perms --fix` before the next FLM pull",
                    },
                },
            },
            [
                "FLM store moved: /mnt/old/flm/models → /mnt/new/flm/models",
                "flm's cache link was not moved",
                "sudo hal0 doctor perms --fix",
            ],
        ),
        (
            {
                "running_change": None,
                "last_change": {
                    "state": "completed",
                    "source": "/mnt/old",
                    "target": "/mnt/new",
                    "flm_store": {
                        "state": "left_alone",
                        "from": "/srv/flm",
                        "reason": "outside_the_store",
                    },
                },
            },
            ["FLM store left at /srv/flm (it is outside the model store)"],
        ),
    ],
    ids=["running", "partial", "failed", "flm-moved", "flm-left"],
)
def test_model_store_show_reports_the_running_or_last_change(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], expected: list[str]
) -> None:
    monkeypatch.setattr(
        model_commands,
        "api_get",
        lambda path, **_kw: {"store": "/mnt/new", "effective": "/mnt/new", **state},
    )
    result = runner.invoke(model_commands.app, ["store"])

    assert result.exit_code == 0, result.output
    for text in expected:
        assert text in result.output


def test_model_scan_lists_models_re_pointed_to_their_moved_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row whose file moved with the store is re-pointed, and the scan says so (#4206)."""
    monkeypatch.setattr(
        shared,
        "api_post",
        lambda path, **_kw: {
            "added": [],
            "relinked": [
                {"id": "used-model-q4-k-m", "from": "/mnt/old/U/u.gguf", "to": "/mnt/new/U/u.gguf"}
            ],
            "relink_refused": [
                {
                    "id": "other",
                    "path": "/mnt/old/O/o.gguf",
                    "candidate": "/mnt/new/O/o.gguf",
                    "reason": "size_differs",
                }
            ],
            "skipped": [],
            "scanned_roots": ["/mnt/new"],
        },
    )
    result = runner.invoke(model_commands.app, ["scan"])

    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "used-model-q4-k-m re-pointed: /mnt/old/U/u.gguf → /mnt/new/U/u.gguf" in out
    assert "other its file is gone; it may be /mnt/new/O/o.gguf (size_differs)" in out
    assert "PUT /api/models/other" in out
    assert "Nothing new" not in result.output


def test_model_scan_says_what_to_do_with_each_row_it_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing at the same place, and a file another model holds: each gets its own step."""
    monkeypatch.setattr(
        shared,
        "api_post",
        lambda path, **_kw: {
            "added": [],
            "relinked": [],
            "relink_refused": [
                {
                    "id": "gone",
                    "path": "/old/G/g.gguf",
                    "candidate": "/new/G/g.gguf",
                    "reason": "not_in_the_store",
                },
                {
                    "id": "moved",
                    "path": "/old/U/u.gguf",
                    "candidate": "/new/U/u.gguf",
                    "reason": "another_row_points_at_it",
                    "held_by": "u-q4",
                },
            ],
            "skipped": [],
            "scanned_roots": ["/new"],
        },
    )
    result = runner.invoke(model_commands.app, ["scan"])

    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "the store has no file at /new/G/g.gguf (not_in_the_store)" in out
    assert "it may be /new/G/g.gguf" not in out
    assert "hal0 model rm gone." in out
    assert "(another_row_points_at_it, held by u-q4)" in out
    assert "PUT /api/models/moved, then run hal0 model rm u-q4 --keep-files" in out


@pytest.mark.parametrize("apply", [False, True])
def test_model_repoint_shows_first_and_applies_on_request(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    seen: dict[str, Any] = {}
    entry = {"id": "m", "from": "/old/U/u.gguf", "to": "/new/U/u.gguf", "via": "operator"}

    def fake_post(path: str, *, json: Any = None, **_kw: Any) -> dict[str, Any]:
        seen.update(path=path, json=json)
        key = "repointed" if json["apply"] else "would_repoint"
        return {
            "applied": json["apply"],
            key: [entry],
            "refused": [
                {
                    "id": "dup",
                    "path": "/old/D/d.gguf",
                    "candidate": "/new/D/d.gguf",
                    "reason": "another_row_points_at_it",
                    "held_by": "d-q4",
                }
            ],
        }

    monkeypatch.setattr(shared, "api_post", fake_post)
    args = ["repoint", "--from", "/old"] + (["--apply"] if apply else [])
    result = runner.invoke(model_commands.app, args)

    assert result.exit_code == 0, result.output
    assert seen == {"path": "/api/models/repoint", "json": {"from": "/old", "apply": apply}}
    out = " ".join(result.output.split())
    verb = "re-pointed" if apply else "would re-point"
    assert f"m {verb}: /old/U/u.gguf → /new/U/u.gguf" in out
    assert "held by d-q4" in out
    assert ("--apply" in out) is (not apply)


def test_model_run_load_error_is_one_line_and_the_hint_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4279: the API's error text cannot add lines of its own; only hal0's
    hint is on a line of its own, and an escape byte in the error is replaced."""

    def fake_get(path: str, **_kw: Any) -> Any:
        if path == "/api/models/qwen3-4b":
            return {"id": "qwen3-4b"}
        if path == "/api/slots":
            return {"slots": [{"name": "chat"}]}
        raise AssertionError(path)

    def fake_post(path: str, **_kw: Any) -> Any:
        raise shared.CliApiError("load failed\nError: forged \x1b[31mred")

    monkeypatch.setattr(model_commands, "api_get", fake_get)
    monkeypatch.setattr(shared, "api_post", fake_post)
    result = runner.invoke(model_commands.app, ["run", "qwen3-4b"])
    assert result.exit_code == 1
    lines = result.output.splitlines()
    assert not any(line.startswith("Error: forged") for line in lines)
    assert "\x1b" not in result.output
    assert "Check compatibility with: hal0 slot show chat" in lines
