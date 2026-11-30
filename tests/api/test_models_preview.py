"""Tests for POST /api/models/scan/preview — detection-only walk."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app


@pytest.fixture
def preview_client(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, Path]]:
    """App + a tmp directory to drop fixture files into for preview.

    Mirrors test_models_scan's bootstrap but does NOT add the tmp dir to
    ``[models].roots`` — preview walks the request body's paths rather than
    the configured roots. The directory is the model store, because preview
    examines only paths under a model root (#4262).
    """
    extra_root = Path(tmp_hal0_home) / "preview-models"
    extra_root.mkdir(parents=True)
    monkeypatch.setenv("HAL0_MODEL_STORE", str(extra_root))
    etc = Path(tmp_hal0_home) / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text(
        "[models]\nroots = []\nauto_scan_on_start = false\n",
        encoding="utf-8",
    )
    app: FastAPI = create_app()
    with TestClient(app) as c:
        yield c, extra_root


def test_preview_returns_detection_rows_without_registering(
    preview_client: tuple[TestClient, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview must NOT mutate the registry — that's the whole point."""
    client, root = preview_client
    # GET /api/models also merges in whatever the host's real FLM toolbox
    # reports (hal0.providers.flm.flm_served_models probes the live `flm`
    # binary, uncached per-process on first call). On a box with FLM
    # actually installed that injects real rows unrelated to this
    # registry-mutation check — neutralise it so the assertion below is
    # hermetic regardless of host FLM state.
    monkeypatch.setattr("hal0.providers.flm.flm_served_models", lambda: [])
    # Plain .gguf — header read will fail (no magic) so detect() falls
    # back to filename heuristic. confidence stays "low" but the row is
    # still emitted with the GGUF backend seed.
    (root / "qwen3-4b-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    (root / "moonshine-en.bin").write_bytes(b"\x00" * 64)

    r = client.post(
        "/api/models/scan/preview",
        json={"paths": [str(root)], "recursive": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] >= 1
    paths = {row["path"] for row in body["preview"]}
    # The .gguf is picked up because .gguf is in the default
    # file_extensions list; .bin is not.
    assert any(p.endswith("qwen3-4b-q4_k_m.gguf") for p in paths)

    # Confirm zero side effects on the registry.
    listing = client.get("/api/models").json()
    assert listing["models"] == []


def test_preview_drops_comfyui_files(
    preview_client: tuple[TestClient, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory preview never lists ComfyUI's model tree."""
    client, root = preview_client
    data = root / "comfyui"
    monkeypatch.setenv("HAL0_COMFYUI_DATA_ROOT", str(data))
    image = data / "models" / "checkpoints" / "sdxl-turbo.safetensors"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"\x00" * 64)
    (root / "qwen3-4b-q4_k_m.gguf").write_bytes(b"\x00" * 64)

    r = client.post("/api/models/scan/preview", json={"paths": [str(root)], "recursive": True})

    assert r.status_code == 200, r.text
    names = {Path(row["path"]).name for row in r.json()["preview"]}
    assert names == {"qwen3-4b-q4_k_m.gguf"}


def test_preview_walks_recursive_when_flag_set(
    preview_client: tuple[TestClient, Path],
) -> None:
    """Nested .gguf files only appear when recursive=True."""
    client, root = preview_client
    nested = root / "sub" / "dir"
    nested.mkdir(parents=True)
    (nested / "embed-bge-small.gguf").write_bytes(b"\x00" * 64)

    flat = client.post(
        "/api/models/scan/preview",
        json={"paths": [str(root)], "recursive": False},
    ).json()
    assert flat["count"] == 0

    deep = client.post(
        "/api/models/scan/preview",
        json={"paths": [str(root)], "recursive": True},
    ).json()
    assert deep["count"] == 1
    assert deep["preview"][0]["path"].endswith("embed-bge-small.gguf")


def test_preview_defaults_to_recursive(
    preview_client: tuple[TestClient, Path],
) -> None:
    """Omitting the recursive flag must walk subdirectories.

    The operator-facing flows (dashboard scan modal, CLI) almost always
    point at a model store root whose .gguf files live under per-repo
    subdirs; a shallow default produces zero rows and looks broken.
    """
    client, root = preview_client
    nested = root / "huggingface" / "Qwen3.5-4B"
    nested.mkdir(parents=True)
    (nested / "Qwen3.5-4B-Q4_K_M.gguf").write_bytes(b"\x00" * 64)

    r = client.post(
        "/api/models/scan/preview",
        json={"paths": [str(root)]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    assert body["preview"][0]["path"].endswith("Qwen3.5-4B-Q4_K_M.gguf")


def test_preview_single_file_path(
    preview_client: tuple[TestClient, Path],
) -> None:
    """A path that points at a file detects it directly."""
    client, root = preview_client
    target = root / "kokoro.gguf"
    target.write_bytes(b"\x00" * 64)
    r = client.post(
        "/api/models/scan/preview",
        json={"paths": [str(target)]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    row = body["preview"][0]
    assert row["path"].endswith("kokoro.gguf")
    # Filename heuristic recognises "kokoro" → tts backend.
    assert "kokoro" in row["suggested_backends"]


def test_preview_rejects_empty_paths(
    preview_client: tuple[TestClient, Path],
) -> None:
    client, _ = preview_client
    r = client.post("/api/models/scan/preview", json={"paths": []})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "validation.invalid"


def test_preview_emits_no_events(
    preview_client: tuple[TestClient, Path],
) -> None:
    """Detection-only — no model.* events should fire."""
    client, root = preview_client
    (root / "qwen3-4b-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    # Cursor: highest pre-call event id, so we only count new ones.
    pre = client.get("/api/events?limit=1000").json()
    pre_max = max((ev["id"] for ev in pre.get("events", [])), default=0)

    client.post(
        "/api/models/scan/preview",
        json={"paths": [str(root)]},
    )

    post = client.get(f"/api/events?since={pre_max}&type=model.*&limit=100").json()
    assert post.get("events", []) == []


# ── speculative-decoding drafters in the preview (ADR-0031 §4 Scan) ─────────


def _write_target(path: Path) -> Path:
    from tests.registry.gguf_fixtures import write_gguf

    return write_gguf(
        path, "qwen3", uints={"qwen3.embedding_length": 4096, "qwen3.block_count": 36}
    )


def _write_drafter(path: Path, *, width: int = 4096) -> Path:
    from tests.registry.gguf_fixtures import write_gguf

    return write_gguf(
        path,
        "dflash",
        uints={"dflash.embedding_length": width, "dflash.block_size": 8},
        int_arrays={"dflash.target_layers": [2, 19, 35]},
    )


def test_preview_lone_drafter_is_skipped_not_a_row(
    preview_client: tuple[TestClient, Path],
) -> None:
    client, root = preview_client
    drafter = _write_drafter(root / "lone-dflash.gguf")
    body = client.post("/api/models/scan/preview", json={"paths": [str(root)]}).json()
    assert [(r["role"], r["reason"], r["pairs_with"]) for r in body["preview"]] == [
        ("draft", "drafter_without_target", None)
    ]
    assert body["skipped"] == [{"path": str(drafter.resolve()), "reason": "drafter_without_target"}]
    assert body["paired_drafts"] == []


def test_preview_pairs_drafter_to_new_model_row(
    preview_client: tuple[TestClient, Path],
) -> None:
    client, root = preview_client
    target = _write_target(root / "tgt.gguf")
    drafter = _write_drafter(root / "tgt-dflash.gguf")
    body = client.post("/api/models/scan/preview", json={"paths": [str(root)]}).json()
    rows = {r["path"]: r for r in body["preview"]}
    assert rows[str(target)]["draft"] == str(drafter.resolve())
    assert "role" not in rows[str(target)]
    assert rows[str(drafter.resolve())]["role"] == "draft"
    assert rows[str(drafter.resolve())]["pairs_with"] == str(target)
    assert rows[str(drafter.resolve())]["reason"] is None
    assert body["skipped"] == []


def test_preview_reports_pairing_to_registered_model(
    preview_client: tuple[TestClient, Path],
) -> None:
    client, root = preview_client
    target = _write_target(root / "tgt.gguf")
    assert client.post("/api/models", json={"id": "tgt", "path": str(target)}).status_code == 201
    drafter = _write_drafter(root / "tgt-dflash.gguf")
    body = client.post("/api/models/scan/preview", json={"paths": [str(root)]}).json()
    assert body["paired_drafts"] == [{"model_id": "tgt", "draft": str(drafter.resolve())}]
    assert body["skipped"] == []
    draft_rows = [r for r in body["preview"] if r.get("role") == "draft"]
    assert [r["pairs_with"] for r in draft_rows] == [str(target)]
    # Preview never writes.
    assert client.get("/api/models/tgt").json()["draft"] is None


def test_preview_mismatched_drafter_is_skipped(
    preview_client: tuple[TestClient, Path],
) -> None:
    client, root = preview_client
    _write_target(root / "tgt.gguf")
    drafter = _write_drafter(root / "tgt-dflash.gguf", width=2048)
    body = client.post("/api/models/scan/preview", json={"paths": [str(root)]}).json()
    assert body["skipped"] == [{"path": str(drafter.resolve()), "reason": "drafter_mismatch"}]


def _preview(client: TestClient, path: str, recursive: bool = True) -> dict:
    r = client.post("/api/models/scan/preview", json={"paths": [path], "recursive": recursive})
    assert r.status_code == 200, r.text
    return r.json()


def test_preview_lists_a_file_under_a_model_root(preview_client: tuple[TestClient, Path]) -> None:
    client, root = preview_client
    (root / "in-root-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    body = _preview(client, str(root))
    assert [Path(r["path"]).name for r in body["preview"]] == ["in-root-q4_k_m.gguf"]


def test_preview_refuses_a_path_outside_every_root_before_reading_it(
    preview_client: tuple[TestClient, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4262: named in ``skipped``; no existence check, listing or header read."""
    client, _root = preview_client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x-q4_k_m.gguf").write_bytes(b"GGUF" + b"\x00" * 60)

    touched: list[str] = []
    real_stat = os.stat

    def spy_stat(p, *a, **k):  # type: ignore[no-untyped-def]
        if str(p).startswith(str(outside)):
            touched.append(str(p))
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "stat", spy_stat)
    # Patched where it is used: detect and discover import the name directly.
    from hal0.registry import detect, discover

    for module in (detect, discover):
        if hasattr(module, "read_gguf_header"):
            monkeypatch.setattr(module, "read_gguf_header", lambda p: touched.append(str(p)))
    body = _preview(client, str(outside))
    assert body["preview"] == []
    assert {"path": str(outside), "reason": "outside_model_roots"} in body["skipped"]
    assert touched == []


def test_preview_refuses_a_link_in_a_root_that_leads_outside(
    preview_client: tuple[TestClient, Path], tmp_path: Path
) -> None:
    client, root = preview_client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "leak-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    (root / "leak-q4_k_m.gguf").symlink_to(outside / "leak-q4_k_m.gguf")
    (root / "kept-q4_k_m.gguf").write_bytes(b"\x00" * 64)

    body = _preview(client, str(root))
    assert [Path(r["path"]).name for r in body["preview"]] == ["kept-q4_k_m.gguf"]
    assert {"path": str(root / "leak-q4_k_m.gguf"), "reason": "outside_model_roots"} in body[
        "skipped"
    ]
    # Named directly, the link is refused the same way.
    direct = _preview(client, str(root / "leak-q4_k_m.gguf"))
    assert direct["preview"] == []
    assert {"path": str(root / "leak-q4_k_m.gguf"), "reason": "outside_model_roots"} in direct[
        "skipped"
    ]


class _FsSpy:
    """Records the filesystem calls that read or follow a path, so a test can
    say that a target outside the roots was never touched, also through a link."""

    FOLLOWING = ("stat", "open", "os.open", "access", "scandir", "listdir")

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import builtins

        self.calls: list[tuple[str, str]] = []
        for name in ("stat", "lstat", "scandir", "listdir", "open", "access", "readlink"):
            real = getattr(os, name)
            label = "os.open" if name == "open" else name
            monkeypatch.setattr(os, name, self._wrap(label, real))
        import io

        monkeypatch.setattr(builtins, "open", self._wrap("open", builtins.open))
        # ``Path.open`` goes through ``io.open``.
        monkeypatch.setattr(io, "open", self._wrap("open", io.open))

    def _wrap(self, label, real):  # type: ignore[no-untyped-def]
        def spy(path, *args, **kwargs):  # type: ignore[no-untyped-def]
            if isinstance(path, (str, os.PathLike)):
                follow = kwargs.get("follow_symlinks", True)
                self.calls.append((label if follow else "lstat", os.fspath(path)))
            return real(path, *args, **kwargs)

        return spy

    def touched(self, outside: Path) -> list[tuple[str, str]]:
        """Calls that read ``outside`` or follow a link to it. Resolving a link
        (``lstat`` and ``readlink`` along its target) is not a read of it."""
        out = str(outside)
        return [
            (label, path)
            for label, path in self.calls
            if label in self.FOLLOWING
            and (path.startswith(out) or os.path.realpath(path).startswith(out))
        ]


def test_preview_walk_checks_a_link_before_anything_reads_its_target(
    preview_client: tuple[TestClient, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4262: the containment check runs before the skip rules, so a link that
    leads out of the roots is refused without its target being looked at."""
    client, root = preview_client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "leak-q4_k_m.gguf").write_bytes(b"\x00" * 64)
    (root / "leak-q4_k_m.gguf").symlink_to(outside / "leak-q4_k_m.gguf")
    spy = _FsSpy(monkeypatch)
    body = _preview(client, str(root))
    assert {"path": str(root / "leak-q4_k_m.gguf"), "reason": "outside_model_roots"} in body[
        "skipped"
    ]
    assert spy.touched(outside) == []


def test_preview_refuses_a_path_whose_name_ends_in_whitespace(
    preview_client: tuple[TestClient, Path],
) -> None:
    """The commit refuses such a path; the preview says the same (#4262)."""
    client, root = preview_client
    fp = root / "trailing-q4_k_m.gguf "
    fp.write_bytes(b"\x00" * 64)
    body = _preview(client, str(fp))
    assert body["preview"] == []
    assert {"path": str(fp), "reason": "path_has_surrounding_whitespace"} in body["skipped"]
    # In a walk the trailing space is part of the extension, so the file is
    # not a candidate at all.
    walked = _preview(client, str(root))
    assert [r for r in walked["preview"] if r["path"] == str(fp)] == []


def test_halogen_companion_links_out_of_the_roots_are_not_followed(
    preview_client: tuple[TestClient, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A companion named beside a checkpoint is examined only through its real
    path under a model root: a link to an outside file is left out, as a
    missing companion is, and its target is not looked at (#4262)."""
    from hal0.registry.detect import HALOGEN_NGRAM_TABLE, HALOGEN_VISION_SIDECAR, HGN_MAGIC

    client, root = preview_client
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"\x00" * 1234)
    ckpt = root / "qwen38-flash-next-ht43.hgn"
    ckpt.write_bytes(HGN_MAGIC + b"\x00" * 60)
    (root / HALOGEN_NGRAM_TABLE).write_bytes(HGN_MAGIC + b"\x00" * 10)
    (root / HALOGEN_VISION_SIDECAR).symlink_to(outside / "secret.bin")
    spy = _FsSpy(monkeypatch)
    body = _preview(client, str(ckpt))
    (row,) = body["preview"]
    companions = row["raw_hints"]["companions"]
    assert HALOGEN_NGRAM_TABLE in companions
    assert HALOGEN_VISION_SIDECAR not in companions
    assert spy.touched(outside) == []
