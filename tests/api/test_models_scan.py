"""Tests for POST /api/models/scan — discovery + auto-register."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app


@pytest.fixture
def isolated_client_with_root(
    tmp_hal0_home: str,
    tmp_path: pytest.TempPathFactory,
) -> Iterator[tuple[TestClient, Path]]:
    """App + a tmp root containing one .gguf, with the root pre-configured.

    The lifespan auto-scan picks up the file before the test runs; the
    scan POST under test must then report ``added: []`` because the entry
    is already in the registry, OR detect new files if we drop them in
    between.
    """
    extra_root = Path(tmp_hal0_home) / "extra-models"
    extra_root.mkdir(parents=True)

    # Bootstrap the [models] config so the auto-scan walks our temp dir
    # and not /var/lib/hal0/models (which is empty / unwritable here).
    etc = Path(tmp_hal0_home) / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text(
        f'[models]\nroots = ["{extra_root}"]\nauto_scan_on_start = false\n',
        encoding="utf-8",
    )

    app: FastAPI = create_app()
    with TestClient(app) as c:
        yield c, extra_root


def test_scan_registers_new_gguf(
    isolated_client_with_root: tuple[TestClient, Path],
) -> None:
    client, root = isolated_client_with_root
    target = root / "Qwen3-4B-Q4_K_M.gguf"
    target.write_bytes(b"x" * 512)

    r = client.post("/api/models/scan")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "added" in body
    assert "skipped" in body
    assert "scanned_roots" in body
    # qwen3-4b is the curated id matched by the hf_file basename.
    assert "qwen3-4b" in body["added"]

    listing = client.get("/api/models").json()
    ids = {m["id"] for m in listing.get("models", [])}
    assert "qwen3-4b" in ids


def test_scan_idempotent(
    isolated_client_with_root: tuple[TestClient, Path],
) -> None:
    client, root = isolated_client_with_root
    (root / "Qwen3-4B-Q4_K_M.gguf").write_bytes(b"x" * 128)

    first = client.post("/api/models/scan").json()
    assert "qwen3-4b" in first["added"]
    second = client.post("/api/models/scan").json()
    assert second["added"] == []


def _in_store(name: str) -> Path:
    """A file path under the model store: rows register only under a model root (#4261)."""
    from hal0.config.paths import hal0_toml, model_store_root

    # No start-up scan: the row commit under test must be what registers the file.
    toml = hal0_toml()
    if not toml.exists():
        toml.parent.mkdir(parents=True, exist_ok=True)
        toml.write_text("[models]\nauto_scan_on_start = false\n", encoding="utf-8")
    store = Path(model_store_root())
    store.mkdir(parents=True, exist_ok=True)
    return store / name


def test_commit_rows_stamps_provider_alongside_backends(tmp_hal0_home: str) -> None:
    """Task 3: committing a preview row (POST /api/models/scan {"rows": [...]})
    stamps ``provider`` on the new registry row alongside the operator-edited
    (or detection-derived) ``backends`` tag — not left ``None``."""
    fp = _in_store("kokoro-voice.gguf")
    fp.write_bytes(b"\x00" * 8)

    app: FastAPI = create_app()
    with TestClient(app) as client:
        r = client.post(
            "/api/models/scan",
            json={"rows": [{"path": str(fp), "id": "kokoro-voice", "backends": ["kokoro"]}]},
        )
        assert r.status_code == 200, r.text
        assert "kokoro-voice" in r.json()["added"]

        row = client.get("/api/models/kokoro-voice").json()
        assert row["provider"] == "kokoro"
        assert row["backends"] == ["kokoro"]


def test_scan_commit_rejects_out_of_vocab_provider(tmp_hal0_home: str) -> None:
    """An operator-supplied ``provider`` on a scan-commit row must be screened
    against RUNTIME_FAMILIES same as the POST /api/models create path — an
    out-of-vocab token like "whispercpp" (a retired engine tag, never valid on
    a registry row) must be skipped, not persisted unscreened."""
    fp = _in_store("mystery-voice.gguf")
    fp.write_bytes(b"\x00" * 8)

    app: FastAPI = create_app()
    with TestClient(app) as client:
        r = client.post(
            "/api/models/scan",
            json={
                "rows": [
                    {"path": str(fp), "id": "mystery-voice", "provider": "whispercpp"},
                ]
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert "mystery-voice" not in body["added"]
        assert any(s.get("path") == str(fp) for s in body["skipped"]), body["skipped"]

        listing = client.get("/api/models").json()
        ids = {m["id"] for m in listing.get("models", [])}
        assert "mystery-voice" not in ids


def test_scan_commit_persists_valid_explicit_provider(tmp_hal0_home: str) -> None:
    fp = _in_store("explicit-qwen.gguf")
    fp.write_bytes(b"\x00" * 8)

    app: FastAPI = create_app()
    with TestClient(app) as client:
        r = client.post(
            "/api/models/scan",
            json={
                "rows": [
                    {"path": str(fp), "id": "explicit-qwen", "provider": "qwen3tts"},
                ]
            },
        )
        assert r.status_code == 200, r.text
        assert "explicit-qwen" in r.json()["added"]

        row = client.get("/api/models/explicit-qwen").json()
        assert row["provider"] == "qwen3tts"


def _commit(client: TestClient, path: str) -> dict:
    r = client.post("/api/models/scan", json={"rows": [{"path": path}]})
    assert r.status_code == 200, r.text
    return r.json()


def test_commit_rows_registers_a_file_under_a_model_root(tmp_hal0_home: str) -> None:
    fp = _in_store("inside-root.gguf")
    fp.write_bytes(b"\x00" * 8)
    with TestClient(create_app()) as client:
        body = _commit(client, str(fp))
    assert body["added"], body


def test_commit_rows_refuses_and_names_a_file_outside_every_model_root(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """#4261: a row outside the model roots is refused, named, and nothing is registered."""
    outside = tmp_path / "not-a-root"
    outside.mkdir()
    fp = outside / "outside-root.gguf"
    fp.write_bytes(b"\x00" * 8)
    with TestClient(create_app()) as client:
        body = _commit(client, str(fp))
        assert body["added"] == []
        assert {"path": str(fp), "reason": "outside_model_roots"} in body["skipped"]
        ids = {m["id"] for m in client.get("/api/models").json().get("models", [])}
    assert "outside-root" not in ids


def test_commit_rows_refuses_a_link_in_a_root_that_leads_outside(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "leaked.gguf").write_bytes(b"\x00" * 8)
    link = _in_store("leaked.gguf")
    link.symlink_to(outside / "leaked.gguf")
    with TestClient(create_app()) as client:
        body = _commit(client, str(link))
    assert body["added"] == []
    assert {"path": str(link), "reason": "outside_model_roots"} in body["skipped"]


def test_commit_rows_accepts_a_configured_scan_root(isolated_client_with_root) -> None:
    client, root = isolated_client_with_root
    fp = Path(root) / "scan-root-row.gguf"
    fp.write_bytes(b"\x00" * 8)
    body = _commit(client, str(fp))
    assert body["added"], body


def test_commit_rows_records_the_link_target_for_a_link_inside_a_root(tmp_hal0_home: str) -> None:
    """The row's ``path`` is the path the containment check decided on (#4261)."""
    target = _in_store("sub/real-target.gguf")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x00" * 8)
    link = _in_store("alias-target.gguf")
    link.symlink_to(target)
    with TestClient(create_app()) as client:
        body = _commit(client, str(link))
        assert len(body["added"]) == 1, body
        row = client.get(f"/api/models/{body['added'][0]}").json()
    assert row["path"] == str(target.resolve())


def test_commit_rows_refuses_a_path_whose_name_ends_in_whitespace(tmp_hal0_home: str) -> None:
    """The registry strips whitespace from a path, so the stored path would not be
    the one checked; such a row is refused and nothing is registered (#4261)."""
    fp = _in_store("trailing-space.gguf ")
    fp.write_bytes(b"\x00" * 8)
    with TestClient(create_app()) as client:
        body = _commit(client, str(fp))
    assert body["added"] == []
    assert {"path": str(fp), "reason": "path_has_surrounding_whitespace"} in body["skipped"]
