"""``hal0 memory export-shared`` (#4489): the shared bank in one archive, nothing else changed."""

from __future__ import annotations

import fcntl
import io
import json
import os
import re
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hal0 import __version__
from hal0.memory import bank_layout, write_gate
from hal0.memory import engine_maintenance as em
from hal0.memory import fold_in as fi
from hal0.memory import shared_export as se
from hal0.memory.hindsight_client import HindsightRestClient

SECRET = "the-wifi-password-is-hunter2"
SHARED = "hal0:shared"


def _archive(
    bank: str,
    docs: dict[str, dict[str, Any]],
    obs: list[dict[str, Any]],
    directives: list[dict[str, Any]] | None = None,
    invalidated: list[dict[str, Any]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "archive_type": "bank",
                    "source_bank_id": bank,
                    "document_count": len(docs),
                    "fact_count": sum(len(d["facts"]) for d in docs.values()),
                    "observation_count": len(obs),
                }
            ),
        )
        for doc_id, doc in docs.items():
            zf.writestr(f"documents/{doc_id.replace(':', '_')}.json", json.dumps(doc))
        zf.writestr("observations.json", json.dumps(obs))
        zf.writestr("directives.json", json.dumps(directives or []))
        zf.writestr("data/invalidated_memory_units.json", json.dumps(invalidated or []))
    return buf.getvalue()


def _doc(doc_id: str, *tags: str, facts: int = 1) -> dict[str, Any]:
    return {
        "id": doc_id,
        "original_text": SECRET,
        "tags": [],
        "chunks": [],
        "facts": [{"text": SECRET, "tags": list(tags)} for _ in range(facts)],
    }


class Engine:
    """hindsight-api, as far as an export can tell."""

    def __init__(self) -> None:
        self.up = True
        self.docs: dict[str, dict[str, Any]] = {"n1": _doc("n1"), "n2": _doc("n2", facts=2)}
        self.obs: list[dict[str, Any]] = [{"text": SECRET, "tags": []}]
        self.directives: list[dict[str, Any]] = [{"content": SECRET, "tags": []}]
        self.invalidated: list[dict[str, Any]] = [{"text": SECRET, "tags": []}]
        self.download_status = 200
        self.requests: list[tuple[str, str]] = []
        self.files: dict[str, bytes] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.requests.append((method, path))
        if not self.up:
            raise httpx.ConnectError("down")
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if path == "/version":
            return httpx.Response(
                200,
                json={
                    "api_version": "1.2.0",
                    "features": {"document_export_api": True, "document_import_api": True},
                },
            )
        if path.startswith("/v1/default/files/download/"):
            if self.download_status != 200:
                return httpx.Response(self.download_status, text="boom")
            return httpx.Response(200, content=self.files[path.rsplit("/", 1)[-1]])
        m = re.fullmatch(r"/v1/default/banks/([^/]+)(/.*)?", path)
        assert m, path
        bank, rest = m.group(1), m.group(2) or ""
        if rest == "/transfer/export" and method == "POST":
            key = f"exp{len(self.files)}"
            self.files[key] = _archive(
                bank.replace("%3A", ":"), self.docs, self.obs, self.directives, self.invalidated
            )
            return httpx.Response(202, json={"operation_id": key})
        if rest.startswith("/operations/"):
            key = rest.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "result_metadata": {"download_url": f"/v1/default/files/download/{key}"},
                },
            )
        raise AssertionError(f"unexpected {method} {path}")


class Box:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HAL0_HOME", str(tmp_path))
        self.engine = Engine()
        self.cfg = SimpleNamespace(bank=SHARED, private_bank="hal0:private")
        bank_layout.save_layout_record(
            bank_layout.BankLayout(
                layout=bank_layout.LAYOUT_TWO_BANK, source=bank_layout.SOURCE_STORE_EXISTS
            )
        )

    def export(self) -> se.SharedExport:
        client = HindsightRestClient(
            base_url="http://127.0.0.1:9177",
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(self.engine.handler),
                base_url="http://127.0.0.1:9177",
            ),
            api_key="hal0-local-noauth",
        )
        return se.SharedExport(client, memory_config=lambda: self.cfg)

    def legacy(self) -> None:
        bank_layout.save_layout_record(
            bank_layout.BankLayout(
                layout=bank_layout.LAYOUT_LEGACY,
                legacy_platform_bank="shared",
                legacy_unified=True,
                source=bank_layout.SOURCE_STORE_EXISTS,
            )
        )

    def dest(self) -> Path:
        return se.carry_over_dir()


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    return Box(tmp_path, monkeypatch)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_writes_the_archive_and_a_record_with_private_modes(box: Box) -> None:
    result = await box.export().run()

    archive, record = box.dest() / se.ARCHIVE_NAME, box.dest() / se.RECORD_NAME
    assert result["status"] == "exported"
    assert result["path"] == str(archive)
    assert sorted(p.name for p in box.dest().iterdir()) == [se.RECORD_NAME, se.ARCHIVE_NAME]
    assert _mode(archive) == 0o600
    assert _mode(record) == 0o600
    assert _mode(box.dest()) == 0o700
    assert fi.shared_archive_problems(archive.read_bytes()) == []
    data = json.loads(record.read_text())
    assert data == {
        "schema": se.RECORD_SCHEMA,
        "hal0_version": __version__,
        "engine_version": "1.2.0",
        "bank": SHARED,
        "exported_at": data["exported_at"],
        "archive": se.ARCHIVE_NAME,
        "counts": {
            "facts": 3,
            "observations": 1,
            "mental_models": 0,
            "directives": 0,
            "documents": 2,
        },
    }
    assert data["exported_at"].endswith("+00:00")


async def test_the_bank_is_the_configured_shared_bank(box: Box) -> None:
    box.cfg.bank = "custom:shared"
    result = await box.export().run()
    assert result["bank"] == "custom:shared"
    assert any("custom%3Ashared" in p or "custom:shared" in p for _m, p in box.engine.requests)


async def test_the_old_layout_is_refused_and_names_the_fold_in(box: Box) -> None:
    box.legacy()
    with pytest.raises(se.SharedExportRefused, match="hal0 memory migrate fold-in"):
        await box.export().run()
    assert not box.dest().exists()
    assert not any("export" in p for _m, p in box.engine.requests)


async def test_a_private_item_means_no_archive_and_counts_only(box: Box) -> None:
    box.engine.docs["private:hermes:s1"] = _doc("private:hermes:s1", "visibility:private")
    box.engine.obs.append({"text": SECRET, "tags": ["visibility:private"]})
    with pytest.raises(se.SharedExportRefused) as info:
        await box.export().run()
    message = info.value.message
    assert "private" in message
    assert "documents" in message and "observations" in message
    assert SECRET not in message and "hermes" not in message
    assert info.value.details["private_items"]["observations"] == 1
    assert list(box.dest().iterdir()) == []


async def test_a_private_directive_means_no_archive(box: Box) -> None:
    box.engine.directives.append({"content": SECRET, "tags": ["visibility:private"]})
    with pytest.raises(se.SharedExportRefused) as info:
        await box.export().run()
    assert info.value.details["private_items"] == {"directives": 1}
    assert SECRET not in info.value.message
    assert list(box.dest().iterdir()) == []


async def test_a_private_invalidated_fact_means_no_archive(box: Box) -> None:
    box.engine.invalidated.append({"text": SECRET, "tags": ["visibility:private"]})
    with pytest.raises(se.SharedExportRefused) as info:
        await box.export().run()
    assert info.value.details["private_items"] == {"invalidated memory units": 1}
    assert SECRET not in info.value.message
    assert list(box.dest().iterdir()) == []


async def test_a_config_that_cannot_be_read_is_refused(box: Box) -> None:
    from hal0.config.loader import ConfigParseError

    def broken() -> Any:
        raise ConfigParseError("hal0.toml is not valid TOML")

    run = box.export()
    run._memory_config = broken
    with pytest.raises(se.SharedExportRefused, match="configuration could not be read"):
        await run.run()


async def test_a_private_item_leaves_an_earlier_archive_alone(box: Box) -> None:
    await box.export().run()
    before = (box.dest() / se.ARCHIVE_NAME).read_bytes()
    box.engine.docs["private:x"] = _doc("private:x")
    with pytest.raises(se.SharedExportRefused):
        await box.export().run()
    assert (box.dest() / se.ARCHIVE_NAME).read_bytes() == before
    assert (box.dest() / se.RECORD_NAME).exists()


async def test_the_engine_being_down_is_refused(box: Box) -> None:
    box.engine.up = False
    with pytest.raises(se.SharedExportRefused, match="not answering"):
        await box.export().run()
    assert not box.dest().exists()


async def test_a_second_run_replaces_the_first(box: Box) -> None:
    await box.export().run()
    box.engine.docs["n3"] = _doc("n3", facts=4)
    result = await box.export().run()
    assert result["counts"]["documents"] == 3
    assert result["counts"]["facts"] == 7
    assert json.loads((box.dest() / se.RECORD_NAME).read_text())["counts"]["facts"] == 7
    assert sorted(p.name for p in box.dest().iterdir()) == [se.RECORD_NAME, se.ARCHIVE_NAME]


async def test_a_failed_download_leaves_no_temp_file_and_no_gate(box: Box) -> None:
    box.engine.download_status = 500
    with pytest.raises(se.SharedExportError):
        await box.export().run()
    assert list(box.dest().iterdir()) == []
    assert write_gate.read_gate() is None


async def test_an_interrupt_mid_export_cleans_up(box: Box) -> None:
    run = box.export()

    async def interrupted(*_a: Any, **_k: Any) -> dict[str, int]:
        raise KeyboardInterrupt

    run._export_bank = interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await run.run()
    assert list(box.dest().iterdir()) == []
    # The run lock is the kernel's: a new run is not told another one holds it.
    assert (await box.export().run())["status"] == "exported"


async def test_an_unwritable_destination_is_refused(box: Box) -> None:
    box.dest().parent.mkdir(parents=True, exist_ok=True)
    box.dest().write_text("a file where the folder should be")
    with pytest.raises(se.SharedExportRefused, match="cannot write"):
        await box.export().run()


async def test_another_export_holding_the_lock_is_refused(box: Box) -> None:
    path = em.lock_path(se.NAMES)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(se.SharedExportRefused, match="another"):
            await box.export().run()
    finally:
        os.close(fd)


async def test_a_running_fold_in_is_refused(box: Box) -> None:
    path = em.lock_path(fi.NAMES)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(se.SharedExportRefused, match="hal0 memory migrate fold-in"):
            await box.export().run()
    finally:
        os.close(fd)


async def test_a_fold_in_cannot_start_while_the_export_runs(box: Box) -> None:
    """The export holds the other runs' locks for as long as it writes the archive."""
    run = box.export()
    seen: dict[str, bool] = {}

    async def midway(*_a: Any, **_k: Any) -> dict[str, int]:
        seen["fold_in"] = em.lock_held(fi.NAMES)
        raise KeyboardInterrupt

    run._export_bank = midway  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await run.run()
    assert seen == {"fold_in": True}
    assert em.lock_held(fi.NAMES) is False


async def test_a_disk_error_is_reported_as_a_failure(box: Box) -> None:
    run = box.export()

    async def full(*_a: Any, **_k: Any) -> dict[str, int]:
        raise OSError(28, "No space left on device")

    run._export_bank = full  # type: ignore[method-assign]
    with pytest.raises(se.SharedExportError, match="could not write to disk"):
        await run.run()
    assert list(box.dest().iterdir()) == []


async def test_a_pause_left_by_another_run_is_refused(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(write_gate, "read_gate", lambda *_a: {"reason": "fold_in", "since": "x"})
    with pytest.raises(se.SharedExportRefused, match="paused"):
        await box.export().run()


async def test_no_memory_text_reaches_the_record_or_the_log(
    box: Box, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level("DEBUG")
    await box.export().run()
    seen = (box.dest() / se.RECORD_NAME).read_text() + caplog.text
    seen += "".join(capsys.readouterr())
    assert SECRET not in seen


def test_problem_counts_group_by_kind_and_keep_no_ids() -> None:
    counts = se.problem_counts(
        [
            "document private:a:1 has a private id",
            "fact 0 of document n1 is tagged visibility:private",
            "observation 2 is tagged visibility:private",
            "mental model m1 is tagged visibility:private",
            "document private:a:2 has a private id",
        ]
    )
    assert counts == {"documents": 2, "facts": 1, "observations": 1, "mental models": 1}
