"""#4003 (ADR-0067) — the "Offline start" row, the doctor's memory row, and ``offline-check``.

All three only report what the memory engine's next start would do
(:func:`hal0.memory.offline_start.report`, stubbed here; it is tested in
``tests/memory/test_offline_start.py``). Nothing in hal0 restarts the engine
or writes anything for this.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from hal0.cli import doctor_all as da
from hal0.cli import memory_commands as mc
from hal0.memory import offline_start

runner = CliRunner()

_status_app = typer.Typer()
_status_app.command("status")(mc.status_cmd)
_status_app.command("offline-check")(mc.offline_check_cmd)

_HEALTHY = {
    "memory_enabled": True,
    "memory_degraded": False,
    "memory_write_degraded": False,
    "memory_write_health": {"degraded": False, "reason": "ok", "operations": {}},
}


def _result(state: str, **extra: Any) -> dict[str, Any]:
    base = {
        "state": state,
        "reason": {
            "offline": "every file is in the snapshot refs/main names",
            "online": "embedder x/y: modules.json is missing, and https://huggingface.co answers",
            "refuse": "embedder x/y: modules.json is missing, and https://huggingface.co did not "
            "answer; the engine will start when the network or the file returns",
            "cannot_tell": "reranker fallback members (HINDSIGHT_API_RERANKER_<n>_*): "
            "HINDSIGHT_API_RERANKER_1_PROVIDER",
            "not_installed": "",
            "gate_missing": "",
            "error": "the gate exited 3",
        }[state],
        "item": "reranker_members" if state == "cannot_tell" else None,
        "models": [],
        "engine_active": False,
        "loud": None,
        "caveats": [],
        "runtime_problem": None,
    }
    base.update(extra)
    base["line"] = offline_start.describe(base)
    return base


def _flat(output: str) -> str:
    """The panel's text with its box drawing and line wraps taken out."""
    return " ".join(output.replace("│", " ").split())


def _stub_status(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], url: str) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(mc, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(mc, "_api_base", lambda: url)

    def fake_get(path: str) -> Any:
        if path == "/api/status":
            return _HEALTHY
        raise mc.CliApiError("no such route")

    monkeypatch.setattr(mc, "api_get", fake_get)

    def fake_report() -> dict[str, Any]:
        calls.append(1)
        return result

    monkeypatch.setattr(offline_start, "report", fake_report)
    return calls


@pytest.mark.parametrize(
    ("state", "expect"),
    [
        ("offline", "next start: offline"),
        ("online", "next start: online"),
        ("refuse", "next start: refused"),
        ("cannot_tell", "online, because the gate cannot tell"),
        ("not_installed", "starts online"),
        ("gate_missing", "gate not installed"),
        ("error", "could not tell what the next start does"),
    ],
)
def test_the_status_row_says_what_the_next_start_does(
    monkeypatch: pytest.MonkeyPatch, state: str, expect: str
) -> None:
    _stub_status(monkeypatch, _result(state), "http://127.0.0.1:8080")
    out = runner.invoke(_status_app, ["status"])
    assert out.exit_code == 0, out.output
    text = _flat(out.output)
    assert "Offline start" in text
    assert " ".join(expect.split()) in text


def test_the_status_row_for_a_missing_gate_names_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_status(monkeypatch, _result("gate_missing"), "http://127.0.0.1:8080")
    text = _flat(runner.invoke(_status_app, ["status"]).output)
    assert "gate not installed" in text and "online with no check at all" in text
    assert "sudo hal0 doctor wrappers --fix" in text


_PROBLEM = (
    "the runtime directory /run/hal0-hindsight is missing, so every start of the engine is "
    "refused until it is made; run `sudo hal0 doctor wrappers --fix`"
)


def test_the_status_row_names_a_missing_runtime_directory_and_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_status(monkeypatch, _result("offline", runtime_problem=_PROBLEM), "http://127.0.0.1:8080")
    text = _flat(runner.invoke(_status_app, ["status"]).output)
    assert "/run/hal0-hindsight is missing" in text
    assert "sudo hal0 doctor wrappers --fix" in text


def test_the_status_row_is_quiet_about_a_healthy_runtime_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_status(monkeypatch, _result("offline"), "http://127.0.0.1:8080")
    assert "doctor wrappers" not in _flat(runner.invoke(_status_app, ["status"]).output)


def test_the_status_row_for_a_runtime_problem_is_yellow(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(monkeypatch, _result("offline", runtime_problem=_PROBLEM), "http://127.0.0.1:8080")
    out = runner.invoke(_status_app, ["status"])
    assert out.exit_code == 0, out.output
    assert mc._offline_row_color(_result("offline", runtime_problem=_PROBLEM)) == "yellow"
    assert mc._offline_row_color(_result("offline")) == "dim"


def test_the_status_row_names_the_cannot_tell_item(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(monkeypatch, _result("cannot_tell"), "http://127.0.0.1:8080")
    text = _flat(runner.invoke(_status_app, ["status"]).output)
    assert "reranker fallback members" in text


def test_the_status_shows_the_loud_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(
        monkeypatch,
        _result("online", engine_active=True, loud=offline_start.LOUD),
        "http://127.0.0.1:8080",
    )
    text = _flat(runner.invoke(_status_app, ["status"]).output)
    assert "vectors written now may not match the stored ones" in text
    assert "restart the engine when the network is back" in text


def test_a_remote_api_gets_no_offline_row(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_status(monkeypatch, _result("offline"), "http://10.9.8.7:8080")
    out = runner.invoke(_status_app, ["status"])
    assert "Offline start" not in out.output
    assert calls == []


def test_the_status_json_carries_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(monkeypatch, _result("refuse"), "http://127.0.0.1:8080")
    out = runner.invoke(_status_app, ["status", "--json"])
    assert json.loads(out.output)["offline_start"]["state"] == "refuse"


def test_a_failing_report_leaves_the_status_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(monkeypatch, _result("offline"), "http://127.0.0.1:8080")

    def boom() -> dict[str, Any]:
        raise RuntimeError("x")

    monkeypatch.setattr(offline_start, "report", boom)
    out = runner.invoke(_status_app, ["status"])
    assert out.exit_code == 0, out.output
    assert "durable" in out.output


# ── offline-check ──────────────────────────────────────────────────────────


def test_offline_check_prints_the_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(offline_start, "report", lambda: _result("refuse"))
    out = runner.invoke(_status_app, ["offline-check"])
    assert out.exit_code == 0, out.output
    assert "next start: refused" in " ".join(out.output.split())


def test_offline_check_prints_the_loud_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        offline_start,
        "report",
        lambda: _result("online", engine_active=True, loud=offline_start.LOUD),
    )
    out = runner.invoke(_status_app, ["offline-check"])
    assert offline_start.LOUD in " ".join(out.output.split())


def test_offline_check_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(offline_start, "report", lambda: _result("cannot_tell"))
    out = runner.invoke(_status_app, ["offline-check", "--json"])
    assert json.loads(out.output)["item"] == "reranker_members"


def test_offline_check_exits_1_when_it_cannot_tell_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(offline_start, "report", lambda: _result("error"))
    assert runner.invoke(_status_app, ["offline-check"]).exit_code == 1


def test_offline_check_writes_and_restarts_nothing() -> None:
    import inspect

    source = inspect.getsource(offline_start)
    for word in ("restart", "write_text", "write_bytes", "os.replace", "unlink(", "daemon-reload"):
        assert word not in source.replace("restart the engine", ""), word


# ── doctor ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("state", "extra", "status"),
    [
        ("offline", {}, "pass"),
        ("online", {}, "pass"),
        ("cannot_tell", {}, "pass"),
        ("not_installed", {}, "pass"),
        ("gate_missing", {}, "warn"),
        ("refuse", {}, "warn"),
        ("error", {}, "warn"),
        ("online", {"engine_active": True, "loud": offline_start.LOUD}, "warn"),
    ],
)
def test_the_doctor_row(state: str, extra: dict, status: str) -> None:
    row = da.check_memory_offline_start(result=_result(state, **extra))
    assert row.key == "memory_offline_start"
    assert row.status == status
    if extra.get("loud"):
        assert offline_start.LOUD in row.detail
    if state == "cannot_tell":
        assert "reranker fallback members" in row.detail
    if state == "gate_missing":
        assert "gate not installed" in row.detail
        assert "sudo hal0 doctor wrappers --fix" in row.detail


@pytest.mark.parametrize("state", ["offline", "online", "cannot_tell", "gate_missing"])
def test_the_doctor_row_warns_and_names_a_runtime_problem(state: str) -> None:
    row = da.check_memory_offline_start(result=_result(state, runtime_problem=_PROBLEM))
    assert row.status == "warn"
    assert "/run/hal0-hindsight is missing" in row.detail
    assert "sudo hal0 doctor wrappers --fix" in row.detail


def test_the_doctor_row_without_a_runtime_problem_is_as_before() -> None:
    assert da.check_memory_offline_start(result=_result("offline")).status == "pass"


def test_the_doctor_row_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> dict[str, Any]:
        raise RuntimeError("x")

    monkeypatch.setattr(offline_start, "report", boom)
    assert da.check_memory_offline_start().status == "warn"
