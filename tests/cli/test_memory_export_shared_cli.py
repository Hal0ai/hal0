"""``hal0 memory export-shared``: flags, exit codes and output (the work is tested in tests/memory)."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from hal0.cli import memory_export_shared_commands as cmd
from hal0.cli.main import app
from hal0.memory import shared_export as se

runner = CliRunner()

RESULT = {
    "status": "exported",
    "path": "/var/lib/hal0/state/carry-over/shared-memory.zip",
    "record": "/var/lib/hal0/state/carry-over/shared-memory.json",
    "bank": "hal0:shared",
    "counts": {"documents": 2, "facts": 3, "observations": 1, "mental_models": 0, "directives": 0},
}


class FakeExport:
    error: ClassVar[Exception | None] = None

    def __init__(self, _client: Any, **_kwargs: Any) -> None:
        pass

    async def run(self) -> dict[str, Any]:
        if FakeExport.error is not None:
            raise FakeExport.error
        return RESULT


class _Client:
    async def aclose(self) -> None:
        return None


@pytest.fixture(autouse=True)
def fake(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeExport.error = None
    monkeypatch.setattr(cmd, "SharedExport", FakeExport)
    monkeypatch.setattr(cmd.HindsightRestClient, "from_env", classmethod(lambda _c: _Client()))


def test_the_command_is_under_hal0_memory() -> None:
    result = runner.invoke(app, ["memory", "export-shared", "--help"])
    assert result.exit_code == 0
    assert "shared memory bank" in result.output


def test_a_run_names_the_archive_and_counts() -> None:
    result = runner.invoke(app, ["memory", "export-shared"])
    assert result.exit_code == 0, result.output
    assert RESULT["path"] in result.output
    assert "3 facts" in result.output


def test_json_is_one_document() -> None:
    result = runner.invoke(app, ["memory", "export-shared", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["path"] == RESULT["path"]


def test_a_refusal_exits_1_with_the_reason() -> None:
    FakeExport.error = se.SharedExportRefused("run `hal0 memory migrate fold-in` first [x]")
    result = runner.invoke(app, ["memory", "export-shared"])
    assert result.exit_code == 1
    assert "hal0 memory migrate fold-in" in result.output
    assert "[x]" in result.output


def test_a_refusal_in_json_says_refused() -> None:
    FakeExport.error = se.SharedExportRefused("nope")
    result = runner.invoke(app, ["memory", "export-shared", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"status": "refused", "error": "nope", "details": {}}
