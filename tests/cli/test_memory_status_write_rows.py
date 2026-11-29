"""#1420 — ``hal0 memory status`` must be able to tell a box whose retains are
all failing from a healthy one.

Before this it printed exactly two rows — ``State ON`` / ``Provider durable``
— on both, because both are derived from daemon reachability alone. The retain
rows added here carry the verdict plus the engine's own failed/pending/
processing operation counts.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from hal0.cli import memory_commands as mc

runner = CliRunner()

_test_app = typer.Typer()
_test_app.command("status")(mc.status_cmd)


def _stub(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    monkeypatch.setattr(mc, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(mc, "api_get", lambda _path: payload)


_FAILING = {
    "memory_enabled": True,
    "memory_degraded": False,
    "memory_write_degraded": True,
    "memory_write_health": {
        "degraded": True,
        "reason": "retain_operations_failing",
        "last_error": "3 retain operation(s) failed on bank shared since the last check",
        "operations": {"failed": 173, "pending": 5, "processing": 0},
        "bank": "shared",
    },
}

_WAITING = {
    "memory_enabled": True,
    "memory_degraded": False,
    "memory_write_degraded": False,
    "memory_write_health": {
        "degraded": False,
        "reason": "no_chat_model",
        "last_error": None,
        "operations": {"failed": 2, "pending": 0, "processing": 0},
        "bank": "shared",
        "waiting_on": "chat_model",
    },
}

_HEALTHY = {
    "memory_enabled": True,
    "memory_degraded": False,
    "memory_write_degraded": False,
    "memory_write_health": {
        "degraded": False,
        "reason": "ok",
        "last_error": None,
        "operations": {"failed": 0, "pending": 0, "processing": 0},
        "bank": "shared",
    },
}


def test_failing_retains_are_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, _FAILING)
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "FAILING" in out
    assert "retain_operations_failing" in out
    assert "failed=173" in out
    assert "pending=5" in out


def test_no_chat_model_window_reads_as_waiting_not_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1792: a fresh install before any chat slot serves a model must not
    read as "memory is broken" — it self-heals once a model loads."""
    _stub(monkeypatch, _WAITING)
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "FAILING" not in out
    assert "waiting" in out
    assert "no chat model loaded" in out


def test_healthy_box_reads_differently(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, _HEALTHY)
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "FAILING" not in out
    assert "landing" in out
    assert "failed=0" in out


_TWO_BANKS = {
    "memory_enabled": True,
    "memory_degraded": False,
    "memory_write_degraded": True,
    "memory_write_health": {
        "degraded": True,
        "reason": "retain_operations_stalled",
        "last_error": "retain operation(s) on bank hal0:private in flight for over 600s",
        "operations": {"failed": 0, "pending": 44, "processing": 4, "unretryable": 70},
        "bank": "hal0:shared",
        "banks": {
            "hal0:shared": {
                "degraded": False,
                "reason": "ok",
                "operations": {"failed": 0, "pending": 27, "processing": 1, "unretryable": 70},
            },
            "hal0:private": {
                "degraded": True,
                "reason": "retain_operations_stalled",
                "operations": {"failed": 0, "pending": 17, "processing": 3, "unretryable": 0},
            },
        },
    },
}


def test_two_bank_box_shows_the_total_and_each_bank(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3945: the private bank's queue was missing from the row, and nothing
    said the figures covered one bank."""
    _stub(monkeypatch, _TWO_BANKS)
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    lines = [" ".join(line.split()) for line in result.output.splitlines()]
    total = next(line for line in lines if "Operations" in line)
    assert "pending=44" in total and "processing=4" in total
    shared = next(line for line in lines if "hal0:shared" in line and "pending=" in line)
    private = next(line for line in lines if "hal0:private" in line and "pending=" in line)
    assert "pending=27" in shared
    assert "pending=17" in private and "processing=3" in private
    # The stalled bank is the one marked (the table may wrap the reason).
    flat = " ".join(result.output.split())
    after_private = flat[flat.index("pending=17") :]
    before_private = flat[flat.index("pending=27") : flat.index("pending=17")]
    assert "retain_operations_stalled" in after_private
    assert "retain_operations_stalled" not in before_private


def test_unretryable_records_are_named_apart_from_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3949: 70 failed records with nothing to retry read as failed=70."""
    _stub(monkeypatch, _TWO_BANKS)
    out = " ".join(runner.invoke(_test_app, []).output.split())
    assert "failed=0" in out and "unretryable=70" in out
    _stub(monkeypatch, _HEALTHY)
    assert "unretryable" not in runner.invoke(_test_app, []).output


def test_one_bank_box_prints_no_per_bank_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        **_HEALTHY,
        "memory_write_health": {
            **_HEALTHY["memory_write_health"],
            "banks": {"shared": {"degraded": False, "reason": "ok", "operations": {"failed": 0}}},
        },
    }
    _stub(monkeypatch, payload)
    out = runner.invoke(_test_app, []).output
    assert out.count("pending=") == 1


def test_a_bank_with_no_counts_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        **_HEALTHY,
        "memory_write_health": {
            **_HEALTHY["memory_write_health"],
            "banks": {
                "hal0:shared": {"reason": "ok", "operations": {"failed": 0, "pending": 2}},
                "hal0:private": {"reason": "unknown", "operations": None},
            },
        },
    }
    _stub(monkeypatch, payload)
    lines = [" ".join(line.split()) for line in runner.invoke(_test_app, []).output.splitlines()]
    private = next(line for line in lines if "hal0:private" in line)
    assert "did not report" in private


def test_provider_without_a_retain_pipeline_prints_no_write_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(
        monkeypatch,
        {
            "memory_enabled": True,
            "memory_degraded": True,
            "memory_write_degraded": None,
            "memory_write_health": None,
        },
    )
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "Writes" not in out
    assert "Operations" not in out


def test_json_output_carries_the_write_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, _FAILING)
    result = runner.invoke(_test_app, ["--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["memory_write_degraded"] is True
    assert body["memory_write_health"]["operations"]["failed"] == 173
    # #1301's field is untouched.
    assert body["memory_degraded"] is False


def test_no_write_ever_landed_names_the_counts_and_the_remedy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2404: a static failed backlog with zero facts is not "landing"."""
    payload = {
        "memory_enabled": True,
        "memory_degraded": False,
        "memory_write_degraded": True,
        "memory_write_health": {
            "degraded": True,
            "reason": "no_write_ever_landed",
            "last_error": "No write has landed: 7 failed, 0 facts stored on bank shared",
            "operations": {"failed": 7, "pending": 0, "processing": 0},
            "bank": "shared",
            "fact_count": 0,
        },
    }
    _stub(monkeypatch, payload)
    result = runner.invoke(_test_app, [])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "No write has landed: 7 failed, 0 facts stored." in out
    assert "hal0 memory ops retry --all-failed" in out
    assert "landing" not in out.replace("No write has landed", "")


# ── #2353: the cached extraction throughput estimate, never a probe ──────────


def test_status_shows_the_cached_extraction_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.memory.extraction_env import ExtractionThroughput

    est = ExtractionThroughput(
        slot="utility", timeout_s=300, max_tokens=4096, prompt_tps=12.0, decode_tps=4.0
    ).as_dict()
    paths: list[str] = []

    def fake_get(path: str) -> dict[str, Any]:
        paths.append(path)
        if path == "/api/memory/graph/throughput":
            return {"throughput": est}
        return _HEALTHY

    def _no_probe(*_a: Any, **_k: Any) -> None:  # pragma: no cover — a call here is the bug
        raise AssertionError("hal0 memory status must not probe the slot")

    monkeypatch.setattr(mc, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(mc, "api_get", fake_get)
    monkeypatch.setattr(mc, "api_post", _no_probe)

    result = runner.invoke(_test_app, [], terminal_width=400)
    assert result.exit_code == 0, result.output
    assert "Extraction speed" in result.output
    assert "12.0 prompt tok/s" in result.output
    assert paths == ["/api/status", "/api/memory/graph/throughput"]

    as_json = runner.invoke(_test_app, ["--json"])
    assert json.loads(as_json.output)["extraction_throughput"]["verdict"] == "too_slow"


def test_unretryable_records_name_what_to_do_about_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine cannot retry them and `hal0 memory ops retry` cannot help:
    the row says what the engine advises, and that hal0 has no delete verb."""
    _stub(monkeypatch, _TWO_BANKS)
    out = " ".join(runner.invoke(_test_app, []).output.replace("│", " ").split())
    assert "Unretryable" in out
    assert "Resubmit the source documents" in out
    assert "DELETE /api/memory/banks/<bank>/operations/<id>/delete" in out
    assert "hal0 has no command for the delete" in out
    _stub(monkeypatch, _HEALTHY)
    assert "Unretryable" not in runner.invoke(_test_app, []).output


def test_writes_row_says_unknown_when_a_bank_did_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        **_HEALTHY,
        "memory_write_health": {
            **_HEALTHY["memory_write_health"],
            "reason": "unknown",
            "banks": {
                "hal0:shared": {"reason": "ok", "operations": {"failed": 0}},
                "hal0:private": {"reason": "unknown", "operations": None},
            },
        },
    }
    _stub(monkeypatch, payload)
    out = " ".join(runner.invoke(_test_app, []).output.split())
    assert "unknown" in out and "every bank" in out and "landing" not in out
