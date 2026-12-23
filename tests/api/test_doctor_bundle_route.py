"""POST /api/doctor/bundle: the support bundle as one download."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from hal0.api.routes import doctor
from hal0.security.exposure import AuthClass, classify

URL = "/api/doctor/bundle"

#: Stands in for ``hal0 doctor bundle``: writes what it was given.
_FAKE = """
import json, os, sys
out = sys.argv[sys.argv.index("--out") + 1]
os.mkdir(out)
json.dump({"argv": sys.argv[1:], "env": dict(os.environ)}, open(out + "/manifest.json", "w"))
os.symlink("/etc/hostname", out + "/link")
sys.exit(%d)
"""


@pytest.fixture
def scratch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _fake(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    async def spawn(*argv: str, **kw: Any) -> Any:
        return await asyncio.create_subprocess_exec(sys.executable, "-c", code, *argv[1:], **kw)

    monkeypatch.setattr(doctor, "_spawn", spawn)


def _manifest(content: bytes) -> tuple[list[str], dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        names = z.namelist()
        return names, json.loads(z.read(next(n for n in names if n.endswith("manifest.json"))))


def test_admin_only() -> None:
    assert classify("POST", URL) is AuthClass.ADMIN


@pytest.mark.parametrize("exit_code", [0, 1])
def test_download_without_logs_by_default(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, scratch: Path, exit_code: int
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-for-the-child")
    _fake(monkeypatch, _FAKE % exit_code)
    resp = client.post(URL, json={})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    names, got = _manifest(resp.content)
    folder = resp.headers["content-disposition"].split('"')[1].removesuffix(".zip")
    assert names == [f"{folder}/manifest.json"]  # no link is followed into the file
    assert got["argv"][-2:] == ["--include-logs", "no"]
    assert "OPENAI_API_KEY" not in got["env"]
    assert list(scratch.iterdir()) == []


def test_logs_when_asked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, scratch: Path
) -> None:
    _fake(monkeypatch, _FAKE % 0)
    _, got = _manifest(client.post(URL, json={"logs": True}).content)
    assert got["argv"][-2:] == ["--include-logs", "yes"]


def test_a_failed_command_is_an_error_and_leaves_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, scratch: Path
) -> None:
    _fake(monkeypatch, "raise SystemExit(2)")
    resp = client.post(URL, json={})
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "doctor.bundle_failed"
    assert list(scratch.iterdir()) == []


def test_a_command_that_hangs_is_killed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, scratch: Path
) -> None:
    killed: list[int] = []
    real = os.killpg

    def killpg(pid: int, sig: int) -> None:
        assert sig == signal.SIGKILL
        killed.append(pid)
        real(pid, sig)

    monkeypatch.setattr(doctor.os, "killpg", killpg)
    monkeypatch.setattr(doctor, "_BUNDLE_TIMEOUT_S", 0.3)
    _fake(monkeypatch, "import time; time.sleep(30)")
    resp = client.post(URL, json={})
    assert resp.status_code == 500
    assert "too long" in resp.json()["error"]["message"]
    assert len(killed) == 1
    assert list(scratch.iterdir()) == []


async def test_a_second_build_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_bundle_lock", asyncio.Lock())
    async with doctor._bundle_lock:
        with pytest.raises(doctor.BundleBusy):
            await doctor.post_doctor_bundle(None, doctor.BundleRequest())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("server", "loopback_answers", "url", "keyed"),
    [
        (("10.0.0.5", 8080), True, "http://127.0.0.1:8080", False),
        (("::1", 8080), False, "http://[::1]:8080", False),
        (("10.0.0.5", 9000), False, "http://10.0.0.5:9000", True),
    ],
)
async def test_the_command_asks_an_address_the_api_listens_on(
    monkeypatch: pytest.MonkeyPatch,
    server: tuple[str, int],
    loopback_answers: bool,
    url: str,
    keyed: bool,
) -> None:
    async def answers(host: str, port: int) -> bool:
        return loopback_answers

    monkeypatch.setattr(doctor, "_answers", answers)
    monkeypatch.setattr(doctor, "service_key", lambda prefer: "box-key")
    request = Request({"type": "http", "server": server})
    env = await doctor._bundle_env(request)
    assert env["HAL0_API_URL"] == url
    assert ("HAL0_ADMIN_KEY" in env) is keyed
