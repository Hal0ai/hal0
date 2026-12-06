"""#4003 (ADR-0067) — ``installer/wrappers/hal0-hs-start-gate``, the memory engine's start gate.

The gate runs as ``ExecStartPre=`` before every start of ``hindsight-api``
and decides, from its own environment and the model cache, whether the
engine starts offline, starts online, or is refused. It is standard-library
only (the engine's interpreter has no hal0), so it is loaded here from its
file and called with an environment, a model cache and a runtime directory
under ``tmp_path``. Nothing here reaches ``/run``, ``/etc``, systemctl or the
network: the endpoints are fakes on 127.0.0.1 with an ephemeral port, or an
injected probe.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

import pytest

from hal0.security import nofollow

REPO = Path(__file__).resolve().parents[2]
GATE_PATH = REPO / "installer" / "wrappers" / "hal0-hs-start-gate"
EMBED = "hindsight-ai/hs-embed-1"
RERANK = "hindsight-ai/hs-rerank-1"
REV = "a" * 40
NEW_REV = "b" * 40


def _load() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("hal0_hs_start_gate", str(GATE_PATH))
    spec = importlib.util.spec_from_loader("hal0_hs_start_gate", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


gate = _load()

EMBED_FILES = [
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "modules.json",
    "1_Pooling/config.json",
    "config_sentence_transformers.json",
    "sentence_bert_config.json",
]
RERANK_FILES = ["config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json"]
MODULES = [
    {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
    {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
]


class Cache:
    """A Hugging Face hub cache laid out the way huggingface_hub writes it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.hf_home = root / "hf-cache"
        # What systemd-tmpfiles makes at boot: a directory root owns (here: this
        # test's own uid, passed as the owner the gate expects) and in it the
        # one empty file, mode 0600, that the engine's account may write.
        self.run_dir = root / "run-hal0-hindsight"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / gate.ENV_FILE_NAME).touch(mode=0o600)
        self.workdir = root / "engine"
        self.workdir.mkdir(parents=True, exist_ok=True)

    def model_dir(self, repo: str) -> Path:
        return self.hf_home / "hub" / f"models--{repo.replace('/', '--')}"

    def snap(self, repo: str, rev: str = REV) -> Path:
        return self.model_dir(repo) / "snapshots" / rev

    def add(
        self,
        repo: str,
        names: list[str],
        *,
        rev: str = REV,
        point_ref: bool = True,
        contents: dict[str, str] | None = None,
    ) -> Path:
        model = self.model_dir(repo)
        (model / "blobs").mkdir(parents=True, exist_ok=True)
        (model / "refs").mkdir(parents=True, exist_ok=True)
        snap = model / "snapshots" / rev
        snap.mkdir(parents=True, exist_ok=True)
        for name in names:
            body = (contents or {}).get(name)
            if body is None:
                body = json.dumps(MODULES) if name == "modules.json" else "x"
                if name.endswith("tokenizer_config.json"):
                    body = "{}"
            blob = hashlib.sha256(f"{repo}/{rev}/{name}/{body}".encode()).hexdigest()
            (model / "blobs" / blob).write_text(body, encoding="utf-8")
            link = snap / name
            link.parent.mkdir(parents=True, exist_ok=True)
            depth = len(Path(name).parts)
            link.symlink_to(Path(*[".."] * (depth + 1)) / "blobs" / blob)
        if point_ref:
            (model / "refs" / "main").write_text(rev, encoding="utf-8")
        return snap

    def mark_absent(self, repo: str, name: str, *, rev: str = REV) -> Path:
        """What huggingface_hub writes when the hub answered 404 for ``name`` at ``rev``."""
        marker = self.model_dir(repo) / ".no_exist" / rev / name
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return marker

    def drop(self, repo: str, name: str) -> None:
        """Remove a snapshot entry (the link only; the blob stays, as after a partial cleanup)."""
        (self.snap(repo) / name).unlink()

    def share(self, repo: str, name: str | None = None) -> Path:
        """Move blobs into the shared store huggingface_hub 2.x keeps at the cache root.

        ``<hub>/blobs/<xx>/<hash>`` is the regular file; the repo's
        ``blobs/<etag>`` becomes a link to it. Returns the repo's blob entry
        for ``name`` (every blob of the repo when ``name`` is None; the last one moved).
        """
        model = self.model_dir(repo)
        store = self.hf_home / "hub" / "blobs"
        entries = (
            [os.readlink(self.snap(repo) / name).rsplit("/", 1)[1]]
            if name
            else [p.name for p in (model / "blobs").iterdir()]
        )
        for etag in entries:
            entry = model / "blobs" / etag
            shared = hashlib.sha256(etag.encode()).hexdigest()
            target = store / shared[:2] / shared
            target.parent.mkdir(parents=True, exist_ok=True)
            entry.replace(target)
            entry.symlink_to(Path("..", "..", "blobs", shared[:2], shared))
        return entry

    def env(self, **extra: str | None) -> dict[str, str]:
        env = {
            "HF_HOME": str(self.hf_home),
            "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "local",
            "HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL": EMBED,
            "HINDSIGHT_API_RERANKER_PROVIDER": "local",
            "HINDSIGHT_API_RERANKER_LOCAL_MODEL": RERANK,
        }
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def decide(self, probe: Callable[..., bool] | None = None, **extra: str | None) -> dict:
        return gate.decide(
            self.env(**extra),
            cwd=str(self.workdir),
            dotenv_top=str(self.root),
            probe=probe or _never_called,
        )

    def run(self, probe: Callable[..., bool] | None = None, **extra: str | None) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = gate.main(
                self.runtime_args(),
                environ=self.env(**extra),
                cwd=str(self.workdir),
                dotenv_top=str(self.root),
                probe=probe or _never_called,
            )
        return code, err.getvalue()

    def runtime_args(self) -> list[str]:
        return ["--runtime-dir", str(self.run_dir), "--runtime-owner-uid", str(os.geteuid())]

    @property
    def env_file(self) -> Path:
        return self.run_dir / gate.ENV_FILE_NAME

    def empty_file_left(self) -> bool:
        return self.env_file.read_bytes() == b""


def _one_line(err: str, what: str) -> bool:
    """``err`` is exactly one journal line from the gate, saying ``what``."""
    return err.count("\n") == 1 and err.startswith(f"hal0-hs-start-gate: {what}: ")


def _started(result: tuple[int, str], mode: str) -> bool:
    """The gate allowed the start and said so in one line: ``mode`` is offline or online."""
    return result[0] == 0 and _one_line(result[1], f"starting {mode}")


def _never_called(*_a: object, **_k: object) -> bool:
    raise AssertionError("the gate probed the network when it had no reason to")


def _answers(*_a: object, **_k: object) -> bool:
    return True


def _silent(*_a: object, **_k: object) -> bool:
    return False


@pytest.fixture()
def cache(tmp_path: Path) -> Cache:
    c = Cache(tmp_path)
    c.add(EMBED, EMBED_FILES)
    c.add(RERANK, RERANK_FILES)
    return c


# ── the three outcomes ──────────────────────────────────────────────────────


def test_a_complete_cache_starts_offline(cache: Cache) -> None:
    assert _started(cache.run(), "offline")
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT
    assert gate.OFFLINE_ENV_TEXT == "HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n"


def test_an_incomplete_cache_with_a_host_that_answers_starts_online(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    assert _started(cache.run(probe=_answers), "online")
    assert cache.env_file.read_bytes() == b""


def test_an_incomplete_cache_with_no_answer_is_refused_with_one_line(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=_silent)
    assert code == 1
    assert err.count("\n") == 1, "exactly one line"
    assert f"embedder {EMBED}" in err and "modules.json" in err
    assert "the engine will start when the network or the file returns" in err
    assert cache.empty_file_left()


def test_a_stale_offline_file_is_gone_after_a_refused_start(cache: Cache) -> None:
    cache.env_file.write_text("HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n", encoding="utf-8")
    (cache.snap(RERANK) / "tokenizer.json").unlink()
    code, err = cache.run(probe=_silent)
    assert code == 1 and f"reranker {RERANK}" in err and "tokenizer.json" in err
    assert cache.empty_file_left()


def test_refs_main_moved_to_a_partial_snapshot_is_judged_on_the_new_one(cache: Cache) -> None:
    """The old revision is complete, but the hub resolves ``refs/main`` offline."""
    cache.add(EMBED, ["config.json"], rev=NEW_REV)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse"
    embedder = next(m for m in decision["models"] if m["role"] == "embedder")
    assert embedder["revision"] == NEW_REV and embedder["missing"]
    assert cache.decide(probe=_answers)["outcome"] == "online"


# ── what "complete" means for the embedder and the reranker ────────────────


@pytest.mark.parametrize(
    "name",
    [
        "config.json",
        "model.safetensors",
        "tokenizer.json",
        "modules.json",
        "1_Pooling/config.json",
        "sentence_bert_config.json",
        "config_sentence_transformers.json",
    ],
)
def test_each_missing_embedder_file_makes_it_incomplete(cache: Cache, name: str) -> None:
    (cache.snap(EMBED) / name).unlink()
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse"
    assert name.split("/")[0] in decision["reason"]


def test_a_missing_module_directory_makes_it_incomplete(cache: Cache) -> None:
    (cache.snap(EMBED) / "1_Pooling" / "config.json").unlink()
    (cache.snap(EMBED) / "1_Pooling").rmdir()
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "1_Pooling" in decision["reason"]


@pytest.mark.parametrize(
    ("present", "named"),
    [
        ([], "sentence_bert_config.json"),
        (["sentence_bert_config.json"], "config_sentence_transformers.json"),
        (["sentence_bert_config.json", "config_sentence_transformers.json"], "modules.json"),
    ],
)
def test_a_plain_transformers_snapshot_is_not_a_complete_embedder(
    tmp_path: Path, present: list[str], named: str
) -> None:
    c = Cache(tmp_path)
    c.add(
        EMBED,
        ["config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", *present],
    )
    c.add(RERANK, RERANK_FILES)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and named in decision["reason"]


def test_a_missing_embedder_config_with_a_host_that_answers_starts_online(cache: Cache) -> None:
    (cache.snap(EMBED) / "sentence_bert_config.json").unlink()
    assert cache.decide(probe=_answers)["outcome"] == "online"


# ── files the model does not ship: huggingface_hub's "absent upstream" markers ──
#
# huggingface_hub writes an empty file at ``<repo cache>/.no_exist/<commit>/<file>``
# when the hub answers 404 for a file at that commit (file_download.py,
# ``_get_metadata_or_catch_error``: ``no_exist_file_path.touch()``). The gate
# accepts it for the optional sentence-transformers files and nothing else.

OPTIONAL_NAMES = ["config_sentence_transformers.json", "sentence_bert_config.json"]


@pytest.mark.parametrize("name", OPTIONAL_NAMES)
def test_a_marker_stands_in_for_an_optional_file_the_model_does_not_ship(
    cache: Cache, name: str
) -> None:
    cache.drop(EMBED, name)
    cache.mark_absent(EMBED, name)
    assert _started(cache.run(), "offline")  # complete: the probe is never called
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT


@pytest.mark.parametrize("name", OPTIONAL_NAMES)
def test_neither_the_file_nor_a_marker_is_incomplete(cache: Cache, name: str) -> None:
    cache.drop(EMBED, name)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and name in decision["reason"]


@pytest.mark.parametrize("name", ["config.json", "model.safetensors", "tokenizer.json"])
def test_a_marker_never_makes_config_weights_or_tokenizer_complete(cache: Cache, name: str) -> None:
    cache.drop(EMBED, name)
    cache.mark_absent(EMBED, name)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and name in decision["reason"]


def test_a_marker_never_makes_a_module_file_complete(cache: Cache) -> None:
    cache.drop(EMBED, "1_Pooling/config.json")
    cache.mark_absent(EMBED, "1_Pooling/config.json")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "1_Pooling" in decision["reason"]


def test_a_missing_module_directory_is_not_excused_by_a_marker(cache: Cache) -> None:
    cache.drop(EMBED, "1_Pooling/config.json")
    (cache.snap(EMBED) / "1_Pooling").rmdir()
    cache.mark_absent(EMBED, "1_Pooling")
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_marker_for_modules_json_does_not_hide_a_modules_json_that_is_there(
    cache: Cache,
) -> None:
    """The file wins: it lists ``1_Pooling``, which is checked as ever."""
    cache.mark_absent(EMBED, "modules.json")
    cache.drop(EMBED, "1_Pooling/config.json")
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def _model_without_modules_json(tmp_path: Path, *, marker: bool) -> Cache:
    """A plain transformers model: no ``modules.json`` upstream, so the hub said 404 for it."""
    c = Cache(tmp_path)
    c.add(
        EMBED,
        [
            "config.json",
            "model.safetensors",
            "tokenizer.json",
            "tokenizer_config.json",
            "sentence_bert_config.json",
        ],
    )
    c.add(RERANK, RERANK_FILES)
    c.mark_absent(EMBED, "config_sentence_transformers.json")
    if marker:
        c.mark_absent(EMBED, "modules.json")
    return c


def test_a_model_with_no_modules_at_all_is_complete_once_modules_json_is_marked(
    tmp_path: Path,
) -> None:
    c = _model_without_modules_json(tmp_path, marker=True)
    assert _started(c.run(), "offline")
    assert c.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT


def test_modules_json_that_is_just_gone_is_incomplete(tmp_path: Path) -> None:
    c = _model_without_modules_json(tmp_path, marker=False)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "modules.json" in decision["reason"]


def test_with_no_modules_the_transformer_files_are_still_needed(tmp_path: Path) -> None:
    c = _model_without_modules_json(tmp_path, marker=True)
    c.drop(EMBED, "model.safetensors")
    assert c.decide(probe=_silent)["outcome"] == "refuse"


def test_a_marker_for_another_revision_counts_for_nothing(cache: Cache) -> None:
    cache.drop(EMBED, "sentence_bert_config.json")
    cache.mark_absent(EMBED, "sentence_bert_config.json", rev=NEW_REV)
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def _plant(cache: Cache, kind: str, name: str = "sentence_bert_config.json") -> None:
    cache.drop(EMBED, name)
    path = cache.model_dir(EMBED) / ".no_exist" / REV / name
    if kind == "dir_link":
        # a real marker, but behind a link in the middle of the path
        real = cache.root / "real-no-exist"
        (real / REV).mkdir(parents=True)
        (real / REV / name).touch()
        (cache.model_dir(EMBED) / ".no_exist").symlink_to(real)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "empty":
        path.touch()
    elif kind == "non_empty":
        path.write_text("x", encoding="utf-8")
    elif kind == "symlink":
        target = cache.root / "elsewhere"
        target.touch()
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        raise AssertionError(kind)


def test_only_an_empty_regular_file_is_a_marker(cache: Cache) -> None:
    _plant(cache, "empty")
    assert cache.decide()["outcome"] == "offline"


@pytest.mark.parametrize("kind", ["non_empty", "symlink", "directory", "fifo", "dir_link"])
def test_a_link_fifo_directory_or_non_empty_file_is_no_marker(cache: Cache, kind: str) -> None:
    _plant(cache, kind)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "sentence_bert_config.json" in decision["reason"]


def test_a_marker_that_is_a_fifo_is_never_opened(cache: Cache) -> None:
    """The type is read with lstat; opening a FIFO with no writer would block."""
    _plant(cache, "fifo")
    started = time.monotonic()
    cache.decide(probe=_silent)
    assert time.monotonic() - started < 2.0


def _old_layout(tmp_path: Path, *, drop: str | None = None) -> Cache:
    """The Transformer under ``0_Transformer`` (older sentence-transformers saves)."""
    modules = [
        {"idx": 0, "name": "0", "path": "0_Transformer", "type": "x.models.Transformer"},
        {"idx": 1, "name": "1", "path": "1_Pooling", "type": "x.models.Pooling"},
    ]
    names = [
        "0_Transformer/config.json",
        "0_Transformer/model.safetensors",
        "0_Transformer/tokenizer.json",
        "0_Transformer/tokenizer_config.json",
        "0_Transformer/sentence_bert_config.json",
        "1_Pooling/config.json",
        "modules.json",
        "config_sentence_transformers.json",
    ]
    c = Cache(tmp_path)
    c.add(EMBED, names, contents={"modules.json": json.dumps(modules)})
    c.add(RERANK, RERANK_FILES)
    if drop:
        c.drop(EMBED, drop)
    return c


def test_a_zero_transformer_layout_is_complete(tmp_path: Path) -> None:
    c = _old_layout(tmp_path)
    assert _started(c.run(), "offline")


@pytest.mark.parametrize(
    "name",
    [
        "0_Transformer/config.json",
        "0_Transformer/model.safetensors",
        "0_Transformer/tokenizer.json",
        "0_Transformer/tokenizer_config.json",
        "0_Transformer/sentence_bert_config.json",
    ],
)
def test_each_file_of_a_zero_transformer_layout_is_needed(tmp_path: Path, name: str) -> None:
    c = _old_layout(tmp_path, drop=name)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and name.split("/")[-1] in decision["reason"]


def test_a_zero_transformer_layout_can_have_no_sentence_bert_config(tmp_path: Path) -> None:
    c = _old_layout(tmp_path, drop="0_Transformer/sentence_bert_config.json")
    c.mark_absent(EMBED, "0_Transformer/sentence_bert_config.json")
    assert _started(c.run(), "offline")


def test_the_root_transformer_still_needs_its_files_at_the_root(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(EMBED, EMBED_FILES)
    c.add(RERANK, RERANK_FILES)
    c.drop(EMBED, "model.safetensors")
    assert c.decide(probe=_silent)["outcome"] == "refuse"


# tokenizer_config.json carries model_max_length (transformers
# tokenization_utils_base.py 1057 at 5.22.1: without it the tokenizer's maximum
# length is VERY_LARGE_INTEGER, and 2415-2424 then stops truncating to it), so
# a tokenizer.json alone is not a complete tokenizer. special_tokens_map.json
# is read only when the config has no added_tokens_decoder (1892); the post
# processor and added tokens live in tokenizer.json, and a missing pad token
# raises (2429), so it is not required.


@pytest.mark.parametrize("repo", [EMBED, RERANK])
def test_a_tokenizer_json_alone_is_not_a_complete_tokenizer(cache: Cache, repo: str) -> None:
    cache.drop(repo, "tokenizer_config.json")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "tokenizer_config.json" in decision["reason"]


@pytest.mark.parametrize("repo", [EMBED, RERANK])
def test_a_marker_stands_in_for_a_tokenizer_config_the_model_does_not_ship(
    cache: Cache, repo: str
) -> None:
    cache.drop(repo, "tokenizer_config.json")
    cache.mark_absent(repo, "tokenizer_config.json")
    assert _started(cache.run(), "offline")


def test_special_tokens_map_json_is_not_required(cache: Cache) -> None:
    assert not (cache.snap(EMBED) / "special_tokens_map.json").exists()
    assert cache.decide()["outcome"] == "offline"


def test_the_reranker_does_not_need_modules_json(cache: Cache) -> None:
    assert cache.decide()["outcome"] == "offline"


def test_a_normalize_module_needs_no_directory(tmp_path: Path) -> None:
    """``BAAI/bge-small-en-v1.5`` lists ``2_Normalize`` and ships no such directory."""
    modules = [*MODULES, {"idx": 2, "name": "2", "path": "2_Normalize", "type": "x.Normalize"}]
    c = Cache(tmp_path)
    c.add(EMBED, EMBED_FILES, contents={"modules.json": json.dumps(modules)})
    c.add(RERANK, RERANK_FILES)
    assert c.decide()["outcome"] == "offline"


def test_pytorch_weights_count_as_weights(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(EMBED, [n if n != "model.safetensors" else "pytorch_model.bin" for n in EMBED_FILES])
    c.add(RERANK, RERANK_FILES)
    assert c.decide()["outcome"] == "offline"


def test_a_tokenizer_config_with_its_vocabulary_counts_as_a_tokenizer(tmp_path: Path) -> None:
    names = [n for n in EMBED_FILES if n != "tokenizer.json"]
    names += ["vocab.txt"]
    c = Cache(tmp_path)
    c.add(EMBED, names, contents={"tokenizer_config.json": json.dumps({"do_lower_case": True})})
    c.add(RERANK, RERANK_FILES)
    assert c.decide()["outcome"] == "offline"


def test_a_tokenizer_config_without_its_vocabulary_is_incomplete(tmp_path: Path) -> None:
    names = [n for n in EMBED_FILES if n != "tokenizer.json"]
    c = Cache(tmp_path)
    c.add(
        EMBED,
        names,
        contents={"tokenizer_config.json": json.dumps({"vocab_file": "vocab.txt"})},
    )
    c.add(RERANK, RERANK_FILES)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "tokenizer" in decision["reason"]


def test_a_reranker_on_a_remote_provider_is_not_checked(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(EMBED, EMBED_FILES)
    assert c.decide(HINDSIGHT_API_RERANKER_PROVIDER="rrf")["outcome"] == "offline"
    assert c.decide(HINDSIGHT_API_RERANKER_PROVIDER="litellm")["outcome"] == "offline"


# ── links and files the hub would not have written ─────────────────────────


def test_a_linked_module_directory_makes_it_incomplete(cache: Cache, tmp_path: Path) -> None:
    pooling = cache.snap(EMBED) / "1_Pooling"
    real = tmp_path / "elsewhere-pooling"
    pooling.rename(real)
    pooling.symlink_to(real)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "1_Pooling" in decision["reason"]


def test_a_linked_snapshot_directory_makes_it_incomplete(cache: Cache, tmp_path: Path) -> None:
    snap = cache.snap(EMBED)
    real = tmp_path / "elsewhere-snap"
    snap.rename(real)
    snap.symlink_to(real)
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_linked_model_directory_makes_it_incomplete(cache: Cache, tmp_path: Path) -> None:
    model = cache.model_dir(EMBED)
    real = tmp_path / "elsewhere-model"
    model.rename(real)
    model.symlink_to(real)
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


@pytest.mark.parametrize(
    "target",
    ["../../../elsewhere/x", "/etc/passwd", "../../blobs/../../x", "../blobs/" + "b" * 64],
    ids=["up-and-out", "absolute", "dotdot-blob", "wrong-depth"],
)
def test_a_link_out_of_the_snapshot_makes_it_incomplete(
    cache: Cache, tmp_path: Path, target: str
) -> None:
    link = cache.snap(EMBED) / "modules.json"
    link.unlink()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x").write_text("x", encoding="utf-8")
    link.symlink_to(target)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "modules.json" in decision["reason"]


def test_a_regular_file_in_place_of_the_link_makes_it_incomplete(cache: Cache) -> None:
    link = cache.snap(EMBED) / "config.json"
    link.unlink()
    link.write_text("{}", encoding="utf-8")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "config.json" in decision["reason"]


def test_a_blob_that_is_a_link_makes_it_incomplete(cache: Cache, tmp_path: Path) -> None:
    snap = cache.snap(EMBED)
    blob = cache.model_dir(EMBED) / "blobs" / os.readlink(snap / "config.json").rsplit("/", 1)[1]
    blob.unlink()
    (tmp_path / "real").write_text("x", encoding="utf-8")
    blob.symlink_to(tmp_path / "real")
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_blobs_linked_into_the_shared_store_pass(cache: Cache) -> None:
    for repo in (EMBED, RERANK):
        cache.share(repo)
    assert _started(cache.run(), "offline")
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT


def test_a_shared_store_blob_with_json_content_is_read(cache: Cache) -> None:
    """modules.json is read through the store: its content still decides what is checked."""
    cache.share(EMBED, "modules.json")
    snap = cache.snap(EMBED)
    cache.drop(EMBED, "1_Pooling/config.json")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "1_Pooling" in decision["reason"]
    assert (snap / "modules.json").exists()


def test_a_chain_out_of_the_hub_directory_is_refused(cache: Cache, tmp_path: Path) -> None:
    entry = cache.share(EMBED, "model.safetensors")
    outside = tmp_path / "outside"
    outside.write_text("x", encoding="utf-8")
    entry.unlink()
    entry.symlink_to(Path("..", "..", "..", "..", "outside"))
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "model.safetensors" in decision["reason"]


def test_an_absolute_link_is_refused_even_inside_the_cache(cache: Cache) -> None:
    entry = cache.share(EMBED, "model.safetensors")
    real = entry.resolve()
    assert real.is_file()
    entry.unlink()
    entry.symlink_to(real)
    assert entry.resolve().is_file()
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_dangling_shared_blob_link_is_refused(cache: Cache) -> None:
    entry = cache.share(EMBED, "model.safetensors")
    entry.resolve().unlink()
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_loop_of_blob_links_is_refused(cache: Cache) -> None:
    entry = cache.share(EMBED, "model.safetensors")
    store_file = entry.resolve()
    store_file.unlink()
    store_file.symlink_to(
        Path("..", "..", "models--" + EMBED.replace("/", "--"), "blobs", entry.name)
    )
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_store_directory_that_is_a_link_is_refused(cache: Cache, tmp_path: Path) -> None:
    entry = cache.share(EMBED, "model.safetensors")
    store_dir = entry.resolve().parent
    moved = tmp_path / "moved-store-dir"
    store_dir.rename(moved)
    store_dir.symlink_to(moved)
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_a_missing_blob_makes_it_incomplete(cache: Cache) -> None:
    snap = cache.snap(EMBED)
    blob = os.readlink(snap / "model.safetensors").rsplit("/", 1)[1]
    (cache.model_dir(EMBED) / "blobs" / blob).unlink()
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "model.safetensors" in decision["reason"]


def test_an_entry_whose_name_ends_in_a_newline_does_not_stand_in_for_the_file(
    cache: Cache,
) -> None:
    """A planted ``modules.json\\n`` must not pass for ``modules.json``."""
    snap = cache.snap(EMBED)
    target = os.readlink(snap / "modules.json")
    (snap / "modules.json").unlink()
    (snap / "modules.json\n").symlink_to(target)
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "modules.json" in decision["reason"]


def test_a_final_symlink_at_refs_main_makes_it_incomplete(cache: Cache, tmp_path: Path) -> None:
    ref = cache.model_dir(EMBED) / "refs" / "main"
    ref.unlink()
    (tmp_path / "planted-ref").write_text(REV, encoding="utf-8")
    ref.symlink_to(tmp_path / "planted-ref")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "refs/main" in decision["reason"]


def test_an_oversize_refs_main_makes_it_incomplete(cache: Cache) -> None:
    (cache.model_dir(EMBED) / "refs" / "main").write_text(REV + " " * gate.REF_CAP, "utf-8")
    decision = cache.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "refs/main" in decision["reason"]


@pytest.mark.parametrize("content", [REV + "\n", REV.upper(), "main", ""])
def test_refs_main_must_be_exactly_a_revision(cache: Cache, content: str) -> None:
    (cache.model_dir(EMBED) / "refs" / "main").write_text(content, encoding="utf-8")
    assert cache.decide(probe=_silent)["outcome"] == "refuse"


def test_an_oversize_modules_json_makes_it_incomplete(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(EMBED, EMBED_FILES, contents={"modules.json": " " * (gate.CONTENT_CAP + 1)})
    c.add(RERANK, RERANK_FILES)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and "modules.json" in decision["reason"]


def test_a_model_never_fetched_is_incomplete(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(RERANK, RERANK_FILES)
    decision = c.decide(probe=_silent)
    assert decision["outcome"] == "refuse" and EMBED in decision["reason"]


# ── what the gate cannot judge: online, as before ──────────────────────────

CANNOT_TELL_CASES: dict[str, dict[str, str | None]] = {
    "model_unset": {"HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL": None},
    "reranker_members": {"HINDSIGHT_API_RERANKER_1_PROVIDER": "local"},
    "in_process_llm": {"HINDSIGHT_API_RETAIN_LLM_PROVIDER": "llamacpp"},
    "non_local_provider": {"HINDSIGHT_API_EMBEDDINGS_PROVIDER": "openai"},
    "cache_moved": {"HF_HUB_CACHE": "/srv/elsewhere/hub"},
    "model_not_repo": {"HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL": "hindsight-ai/hs-embed-1\n"},
}


@pytest.mark.parametrize("item", sorted(CANNOT_TELL_CASES))
def test_each_cannot_tell_item_starts_online_without_a_probe(cache: Cache, item: str) -> None:
    decision = cache.decide(**CANNOT_TELL_CASES[item])
    assert decision["outcome"] == "cannot_tell"
    assert decision["item"] == item
    assert decision["reason"].startswith(gate.CANNOT_TELL[item])
    assert _started(cache.run(**CANNOT_TELL_CASES[item]), "online")
    assert cache.env_file.read_bytes() == b""


def test_a_dotenv_in_the_working_directory_or_above_is_cannot_tell(cache: Cache) -> None:
    (cache.root / ".env").write_text("HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL=x/y\n", "utf-8")
    decision = cache.decide()
    assert decision["outcome"] == "cannot_tell" and decision["item"] == "dotenv"


@pytest.mark.parametrize(
    "extra",
    [
        {"HINDSIGHT_API_RERANKER_PROVIDER": None},
        {"HINDSIGHT_API_RERANKER_LOCAL_MODEL": None},
        {"HINDSIGHT_API_EMBEDDINGS_PROVIDER": ""},
    ],
)
def test_every_unset_model_variable_is_cannot_tell(cache: Cache, extra: dict) -> None:
    assert cache.decide(**extra)["item"] == "model_unset"


@pytest.mark.parametrize(
    "extra",
    [
        {"HF_HOME": None},
        {"HF_HOME": "relative/cache"},
        {"TRANSFORMERS_CACHE": "/srv/tc"},
        {"SENTENCE_TRANSFORMERS_HOME": "/srv/st"},
        {"HUGGINGFACE_HUB_CACHE": ""},
    ],
)
def test_every_moved_cache_is_cannot_tell(cache: Cache, extra: dict) -> None:
    assert cache.decide(**extra)["item"] == "cache_moved"


def test_a_cache_variable_naming_hf_homes_own_hub_is_followed(cache: Cache) -> None:
    hub = str(cache.hf_home / "hub")
    decision = cache.decide(HF_HUB_CACHE=hub, SENTENCE_TRANSFORMERS_HOME=hub + "/")
    assert decision["outcome"] == "offline"


def test_an_unknown_reranker_provider_is_cannot_tell(cache: Cache) -> None:
    assert cache.decide(HINDSIGHT_API_RERANKER_PROVIDER="flashrank")["item"] == "non_local_provider"


def test_a_model_named_by_a_directory_beside_the_engine_is_cannot_tell(cache: Cache) -> None:
    (cache.workdir / "hindsight-ai" / "hs-embed-1").mkdir(parents=True)
    assert cache.decide()["item"] == "model_not_repo"


def test_the_cannot_tell_list_is_pinned() -> None:
    assert tuple(gate.CANNOT_TELL) == (
        "dotenv",
        "reranker_members",
        "in_process_llm",
        "cache_moved",
        "model_unset",
        "non_local_provider",
        "model_not_repo",
    )


# ── an offline variable the unit sets itself ───────────────────────────────


def test_a_unit_that_forces_offline_on_an_incomplete_cache_is_refused(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=_answers, HF_HUB_OFFLINE="1")
    assert code == 1 and "HF_HUB_OFFLINE" in err


def test_a_unit_set_offline_variable_is_never_taken_for_the_previous_file(cache: Cache) -> None:
    """The runtime directory is not preserved, so an offline variable in the gate's
    environment is the unit's own, even when a previous offline file is there."""
    cache.env_file.write_text("HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n", encoding="utf-8")
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=_answers, HF_HUB_OFFLINE="1")
    assert code == 1 and "HF_HUB_OFFLINE" in err and err.count("\n") == 1
    assert cache.empty_file_left()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gate.main(
            ["--report", "--runtime-dir", str(cache.run_dir)],
            environ=cache.env(HF_HUB_OFFLINE="1"),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_answers,
        )
    assert json.loads(out.getvalue())["outcome"] == "refuse"


def test_a_unit_set_offline_variable_on_a_complete_snapshot_starts_offline(cache: Cache) -> None:
    assert _started(cache.run(HF_HUB_OFFLINE="1"), "offline")
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT


# ── text from the cache never reaches a terminal raw ───────────────────────


_NASTY = "vo\x1b]0;owned\x07cab\n\x9bx.txt"


def _nasty_tokenizer(tmp_path: Path) -> Cache:
    c = Cache(tmp_path)
    names = [n for n in EMBED_FILES if n != "tokenizer.json"]
    c.add(EMBED, names, contents={"tokenizer_config.json": json.dumps({"vocab_file": _NASTY})})
    c.add(RERANK, RERANK_FILES)
    return c


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def test_control_characters_from_the_cache_are_escaped_on_stderr(tmp_path: Path) -> None:
    code, err = _nasty_tokenizer(tmp_path).run(probe=_silent)
    assert code == 1
    line = err[:-1]
    assert err.endswith("\n") and not _has_control(line)
    assert "\\x1b" in line and "\\x0a" in line and "\\x9b" in line


def test_control_characters_from_the_cache_are_escaped_in_the_report(tmp_path: Path) -> None:
    c = _nasty_tokenizer(tmp_path)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gate.main(
            ["--report", "--runtime-dir", str(c.run_dir)],
            environ=c.env(),
            cwd=str(c.workdir),
            dotenv_top=str(c.root),
            probe=_silent,
        )
    decision = json.loads(out.getvalue())
    assert decision["outcome"] == "refuse"
    texts = [decision["reason"], *(m["missing"] or "" for m in decision["models"])]
    assert all(not _has_control(t) for t in texts)
    assert "\\x1b" in decision["reason"]


def test_the_sanitiser_escapes_c0_del_c1_and_leaves_the_rest() -> None:
    assert gate.clean("a\x00b\x1bc\x7fd\x85e\x9ff é") == "a\\x00b\\x1bc\\x7fd\\x85e\\x9ff é"


# ── FIFOs are never opened in a way that blocks ────────────────────────────


@pytest.mark.parametrize("where", ["refs-main", "snapshot-entry", "blob", "module-config"])
def test_a_planted_fifo_refuses_within_the_deadline(cache: Cache, where: str) -> None:
    snap = cache.snap(EMBED)
    if where == "refs-main":
        target = cache.model_dir(EMBED) / "refs" / "main"
    elif where == "snapshot-entry":
        target = snap / "modules.json"
    elif where == "module-config":
        target = snap / "1_Pooling" / "config.json"
    else:
        blob = os.readlink(snap / "modules.json").rsplit("/", 1)[1]
        target = cache.model_dir(EMBED) / "blobs" / blob
    target.unlink()
    os.mkfifo(target)
    started = time.monotonic()
    code, err = cache.run(probe=_silent)
    assert code == 1 and err.count("\n") == 1
    assert time.monotonic() - started < gate.DEADLINE_S
    assert cache.empty_file_left()


def test_a_fifo_at_the_runtime_file_name_is_refused_and_never_opened(cache: Cache) -> None:
    cache.env_file.unlink()
    os.mkfifo(cache.env_file)
    started = time.monotonic()
    code, err = cache.run()
    assert code == 1 and err.count("\n") == 1 and "not a regular file" in err
    assert time.monotonic() - started < gate.DEADLINE_S
    assert stat.S_ISFIFO(os.lstat(cache.env_file).st_mode)


def test_the_reader_checks_the_type_before_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.mkfifo(tmp_path / "pipe")
    opened: list[str] = []
    real_open = os.open

    def spy(path: Any, *a: Any, **k: Any) -> int:
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr(gate.os, "open", spy)
    with pytest.raises(OSError):
        gate.read_bytes(str(tmp_path / "pipe"))
    assert "pipe" not in opened


# ── the probe: one attempt, bounded ────────────────────────────────────────


class _Counting(http.server.BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []
    status = 200
    headers_out: ClassVar[dict[str, str]] = {}

    def do_HEAD(self) -> None:
        type(self).hits.append(self.path)
        self.send_response(type(self).status)
        for key, value in type(self).headers_out.items():
            self.send_header(key, value)
        if 300 <= type(self).status < 400:
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_HEAD

    def log_message(self, *_a: object) -> None:
        return


@contextlib.contextmanager
def _endpoint(
    status: int = 200, headers: dict[str, str] | None = None
) -> Iterator[tuple[str, list[str]]]:
    handler = type(
        "H", (_Counting,), {"hits": [], "status": status, "headers_out": dict(headers or {})}
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler.hits
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def _silent_endpoint() -> Iterator[str]:
    """A port that accepts connections and never answers."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        sock.close()


def _closed_port() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def test_the_probe_is_one_attempt_to_the_embedders_config_at_main_on_hf_endpoint(
    cache: Cache,
) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    with _endpoint() as (url, hits):
        decision = gate.decide(
            cache.env(HF_ENDPOINT=url), cwd=str(cache.workdir), dotenv_top=str(cache.root)
        )
    assert decision["outcome"] == "online"
    assert hits == [f"/{EMBED}/resolve/main/config.json"]


class _AtMainOnly(http.server.BaseHTTPRequestHandler):
    """A hub that rewrote history: the old commit is gone, ``main`` answers."""

    hits: ClassVar[list[str]] = []

    def do_HEAD(self) -> None:
        type(self).hits.append(self.path)
        if "/resolve/main/" in self.path:
            self.send_response(307)
            self.send_header("X-Repo-Commit", "e" * 40)
            self.send_header("Location", "/elsewhere")
        else:
            self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_a: object) -> None:
        return


def test_a_partial_snapshot_of_a_rewritten_history_is_probed_at_main(cache: Cache) -> None:
    """After an upstream rewrite the hub has no such commit: asking for it is a 404, for ever."""
    (cache.snap(EMBED) / "modules.json").unlink()
    handler = type("H", (_AtMainOnly,), {"hits": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        decision = gate.decide(
            cache.env(HF_ENDPOINT=url), cwd=str(cache.workdir), dotenv_top=str(cache.root)
        )
    finally:
        server.shutdown()
        server.server_close()
    assert decision["outcome"] == "online"
    assert handler.hits == [f"/{EMBED}/resolve/main/config.json"]


def _recording() -> tuple[list[tuple[str, bool]], Callable[..., bool]]:
    seen: list[tuple[str, bool]] = []

    def probe(url: str, _environ: dict, *, require_commit_header: bool = False) -> bool:
        seen.append((url, require_commit_header))
        return False

    return seen, probe


@pytest.mark.parametrize("endpoint", [None, "https://huggingface.co", "https://huggingface.co/"])
def test_the_default_endpoint_demands_the_commit_header(cache: Cache, endpoint: str | None) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    seen, probe = _recording()
    assert cache.decide(probe=probe, HF_ENDPOINT=endpoint)["outcome"] == "refuse"
    assert seen == [(f"https://huggingface.co/{EMBED}/resolve/main/config.json", True)]


def test_a_custom_endpoint_does_not_demand_the_header(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    seen, probe = _recording()
    cache.decide(probe=probe, HF_ENDPOINT="https://mirror.example/")
    assert seen == [(f"https://mirror.example/{EMBED}/resolve/main/config.json", False)]


def test_an_embedder_never_fetched_is_probed_at_main(tmp_path: Path) -> None:
    c = Cache(tmp_path)
    c.add(RERANK, RERANK_FILES)
    seen, probe = _recording()
    c.decide(probe=probe)
    assert seen == [(f"https://huggingface.co/{EMBED}/resolve/main/config.json", True)]


_COMMIT = {"X-Repo-Commit": "d" * 40}


def test_the_hub_answering_307_with_a_commit_header_answers() -> None:
    with _endpoint(307, _COMMIT) as (url, hits):
        assert gate.probe_endpoint(url + "/x", {}, require_commit_header=True) is True
    assert len(hits) == 1, "the redirect is not followed"


def test_a_200_without_the_commit_header_from_the_hub_does_not_answer() -> None:
    """A captive portal or a proxy's own page."""
    with _endpoint(200) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


def test_a_407_from_the_hub_does_not_answer() -> None:
    with _endpoint(407, _COMMIT) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


@pytest.mark.parametrize("value", ["d" * 39, "d" * 41, "D" * 40, "g" * 40, "d" * 40 + ",d"])
def test_a_malformed_commit_header_does_not_answer(value: str) -> None:
    with _endpoint(200, {"X-Repo-Commit": value}) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


# ── gated and private repositories (the hub's own answer) ──────────────────
#
# An unauthenticated HEAD of a gated repo's file answers 401 with
# ``X-Error-Code: GatedRepo`` (seen with curl, 2026-11-29); a repo that does
# not exist answers 401 with no such header. The gate counts the first as the
# hub being there only when the engine would send a token.

_GATED = {"X-Error-Code": "GatedRepo"}
SECRET = "hf_planted_secret_value_0123456789"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("variable", ["HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"])
def test_a_gated_answer_counts_when_the_engine_has_a_token(status: int, variable: str) -> None:
    with _endpoint(status, _GATED) as (url, hits):
        assert gate.probe_endpoint(url, {variable: SECRET}, require_commit_header=True) is True
    assert len(hits) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_a_gated_answer_without_a_token_says_the_repository_needs_one(status: int) -> None:
    with _endpoint(status, _GATED) as (url, _hits):
        answer = gate.probe_endpoint(url, {}, require_commit_header=True)
    assert answer == gate.NEEDS_TOKEN
    assert answer is not True


@pytest.mark.parametrize("headers", [{}, {"X-Error-Code": ""}, {"X-Error-Code": "  "}])
@pytest.mark.parametrize("status", [401, 403])
def test_a_401_or_403_without_the_error_code_does_not_answer(
    status: int, headers: dict[str, str]
) -> None:
    with _endpoint(status, headers) as (url, _hits):
        assert gate.probe_endpoint(url, {"HF_TOKEN": SECRET}, require_commit_header=True) is False


# A model whose Transformer lives under 0_Transformer has no config.json at
# the root, so ``resolve/main/config.json`` is a 404 on the hub; the 404 carries
# the commit the hub knows, which is the hub answering.


def test_a_404_that_carries_a_valid_commit_header_is_the_hub_answering() -> None:
    with _endpoint(404, _COMMIT) as (url, hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is True
    assert len(hits) == 1


@pytest.mark.parametrize("value", ["d" * 39, "D" * 40, "g" * 40, "d" * 40 + ",d"])
def test_a_404_with_a_malformed_commit_header_does_not_answer(value: str) -> None:
    with _endpoint(404, {"X-Repo-Commit": value}) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


def test_a_404_without_the_commit_header_does_not_answer() -> None:
    with _endpoint(404) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


def test_a_404_from_a_custom_endpoint_is_still_no_answer() -> None:
    with _endpoint(404, _COMMIT) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=False) is False


def test_a_5xx_with_the_commit_header_does_not_answer() -> None:
    with _endpoint(503, _COMMIT) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=True) is False


def test_a_custom_endpoint_does_not_count_a_gated_answer() -> None:
    with _endpoint(401, _GATED) as (url, _hits):
        assert gate.probe_endpoint(url, {"HF_TOKEN": SECRET}, require_commit_header=False) is False


@pytest.mark.parametrize(
    ("environ", "visible"),
    [
        ({}, False),
        ({"HF_TOKEN": SECRET}, True),
        ({"HUGGING_FACE_HUB_TOKEN": SECRET}, True),
        ({"HF_TOKEN": ""}, False),
        ({"HF_TOKEN": "  "}, False),
        ({"HF_TOKEN": SECRET, "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1"}, False),
        ({"HF_TOKEN": SECRET, "HF_HUB_DISABLE_IMPLICIT_TOKEN": "0"}, True),
    ],
)
def test_the_token_the_engine_would_send_is_seen_from_its_environment(
    tmp_path: Path, environ: dict[str, str], visible: bool
) -> None:
    assert gate.token_visible({"HF_HOME": str(tmp_path), **environ}) is visible


def _token_file(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / "token"
    if kind == "regular":
        path.write_text(SECRET, encoding="utf-8")
    elif kind == "empty":
        path.touch()
    elif kind == "symlink":
        real = tmp_path / "real-token"
        real.write_text(SECRET, encoding="utf-8")
        path.symlink_to(real)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    return path


@pytest.mark.parametrize(
    ("kind", "visible"),
    [
        ("regular", True),
        ("empty", False),
        ("symlink", False),
        ("directory", False),
        ("fifo", False),
        ("missing", False),
    ],
)
def test_a_token_file_under_hf_home_counts_only_as_a_regular_non_empty_file(
    tmp_path: Path, kind: str, visible: bool
) -> None:
    _token_file(tmp_path, kind)
    started = time.monotonic()
    assert gate.token_visible({"HF_HOME": str(tmp_path)}) is visible
    assert time.monotonic() - started < 2.0, "a FIFO is never opened"


def test_hf_token_path_moves_where_the_token_file_is_looked_for(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "token").write_text(SECRET, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text(SECRET, encoding="utf-8")
    assert gate.token_visible({"HF_HOME": str(home), "HF_TOKEN_PATH": str(elsewhere)}) is True
    # the file under HF_HOME is not looked at once HF_TOKEN_PATH names another
    assert (
        gate.token_visible({"HF_HOME": str(home), "HF_TOKEN_PATH": str(tmp_path / "no")}) is False
    )


def test_a_gated_repo_with_no_token_refuses_and_says_it_needs_one(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=lambda *_a, **_k: gate.NEEDS_TOKEN)
    assert code == 1 and err.count("\n") == 1
    assert "needs a token" in err and EMBED in err
    assert cache.empty_file_left()


def test_a_token_file_that_cannot_be_looked_at_is_named_in_the_refusal(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account that cannot lstat the file must not be told "no token"."""
    token_path = str(cache.hf_home / "token")
    real = os.lstat

    def lstat(path: object, *a: object, **k: object) -> os.stat_result:
        if str(path) == token_path:
            raise PermissionError(13, "Permission denied", token_path)
        return real(path, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(gate.os, "lstat", lstat)
    assert gate.token_lookup(cache.env()) == (False, "permission denied")
    (cache.snap(EMBED) / "modules.json").unlink()
    decision = cache.decide(probe=lambda *_a, **_k: gate.NEEDS_TOKEN)
    assert decision["outcome"] == "refuse"
    assert "could not check for a token file: permission denied" in decision["reason"]


def test_a_token_file_that_is_simply_absent_is_not_a_permission_note(cache: Cache) -> None:
    assert gate.token_lookup(cache.env()) == (False, None)
    (cache.snap(EMBED) / "modules.json").unlink()
    decision = cache.decide(probe=lambda *_a, **_k: gate.NEEDS_TOKEN)
    assert "could not check" not in decision["reason"] and "needs a token" in decision["reason"]


def _gated_probe(real_url: str) -> Callable[..., object]:
    def probe(_url: str, environ: dict, **kwargs: object) -> object:
        return gate.probe_endpoint(real_url, environ, **kwargs)  # type: ignore[arg-type]

    return probe


def test_a_gated_repo_with_a_token_starts_online_and_the_token_is_printed_nowhere(
    cache: Cache, capsys: pytest.CaptureFixture[str]
) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    with _endpoint(401, _GATED) as (url, _hits):
        code, err = cache.run(probe=_gated_probe(url), HF_TOKEN=SECRET)
        assert code == 0
        decision = cache.decide(probe=_gated_probe(url), HF_TOKEN=SECRET)
        gate.main(
            ["--report"],
            environ=cache.env(HF_TOKEN=SECRET),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_gated_probe(url),
        )
    out = capsys.readouterr().out
    assert decision["outcome"] == "online"
    assert cache.env_file.read_bytes() == b""
    for text in (err, out, json.dumps(decision)):
        assert SECRET not in text


def test_a_gated_repo_without_a_token_prints_no_secret_and_names_the_need(
    cache: Cache, capsys: pytest.CaptureFixture[str]
) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    with _endpoint(401, _GATED) as (url, _hits):
        code, err = cache.run(probe=_gated_probe(url), HF_TOKEN_PATH=str(cache.root / "nope"))
        gate.main(
            ["--report"],
            environ=cache.env(HF_TOKEN_PATH=str(cache.root / "nope")),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_gated_probe(url),
        )
    out = capsys.readouterr().out
    assert code == 1 and "needs a token" in err
    assert "needs a token" in json.loads(out.strip().splitlines()[-1])["reason"]


def test_a_custom_endpoint_answering_200_answers() -> None:
    with _endpoint(200) as (url, _hits):
        assert gate.probe_endpoint(url, {}, require_commit_header=False) is True


@pytest.mark.parametrize(
    ("status", "answers"), [(301, True), (204, True), (404, False), (503, False)]
)
def test_a_custom_endpoint_answers_with_2xx_or_3xx_only(status: int, answers: bool) -> None:
    with _endpoint(status) as (url, hits):
        assert gate.probe_endpoint(url, {}) is answers
    assert len(hits) == 1


def test_a_closed_port_does_not_answer() -> None:
    assert gate.probe_endpoint(_closed_port(), {}) is False


def test_the_probe_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PROBE_TIMEOUT_S", 0.5)
    with _silent_endpoint() as url:
        started = time.monotonic()
        assert gate.probe_endpoint(url, {}) is False
        assert time.monotonic() - started < 2.0


def test_the_probe_bound_holds_even_when_the_attempt_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolver that never answers is not covered by a socket timeout."""
    monkeypatch.setattr(gate, "PROBE_TIMEOUT_S", 0.3)

    class Hangs:
        def open(self, *_a: object, **_k: object) -> None:
            time.sleep(5)

    started = time.monotonic()
    assert gate.probe_endpoint("http://hub.invalid", {}, opener=Hangs()) is False
    assert time.monotonic() - started < 1.5


def test_the_probe_goes_through_the_proxy_the_unit_names() -> None:
    with _endpoint() as (proxy, hits):
        assert gate.probe_endpoint("http://hub.invalid", {"http_proxy": proxy}) is True
    assert len(hits) == 1 and urllib.parse.urlsplit(hits[0]).hostname == "hub.invalid"


def test_no_proxy_is_honoured() -> None:
    with _endpoint() as (url, hits), _endpoint() as (proxy, proxy_hits):
        assert gate.probe_endpoint(url, {"HTTP_PROXY": proxy, "NO_PROXY": "127.0.0.1"}) is True
    assert len(hits) == 1 and proxy_hits == []


def test_the_default_endpoint_is_the_hub() -> None:
    assert gate.DEFAULT_ENDPOINT == "https://huggingface.co"
    assert gate.PROBE_TIMEOUT_S == 3.0


# ── what reaches root's terminal and the journal ───────────────────────────

_FORMAT_CHARS = [
    *(chr(c) for c in range(0x202A, 0x202F)),
    *(chr(c) for c in range(0x2066, 0x206A)),
    chr(0x200E),
    chr(0x200F),
    chr(0x2028),
    chr(0x2029),
    chr(0x200B),
    chr(0x00AD),
    chr(0xFEFF),
    chr(0xE0041),
]


@pytest.mark.parametrize("char", _FORMAT_CHARS)
def test_unicode_format_characters_are_escaped_not_printed(char: str) -> None:
    out = gate.clean(f"a{char}b")
    assert char not in out
    assert out.startswith(("a\\u", "a\\U")) and out.endswith("b")
    assert out.isascii()


def test_ordinary_non_ascii_text_is_left_alone() -> None:
    assert gate.clean("é模型") == "é模型"


def _stderr_of(decision: dict) -> str:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert gate._emit(decision, report=False) == 1
    return err.getvalue()


def test_a_bidi_override_in_a_reason_is_escaped_on_the_stderr_path() -> None:
    override = chr(0x202E)
    text = _stderr_of({"outcome": "refuse", "reason": f"file {override}gnp.txt is missing"})
    assert override not in text and "\\u202e" in text and text.count("\n") == 1


def test_a_long_reason_is_capped_with_a_marker() -> None:
    text = _stderr_of({"outcome": "refuse", "reason": "x" * 5000})
    assert len(text) < gate.REASON_CAP + 200 and text.count("\n") == 1
    assert gate.CUT_MARKER in text


def test_a_short_reason_is_not_cut() -> None:
    text = _stderr_of({"outcome": "refuse", "reason": "short"})
    assert gate.CUT_MARKER not in text and "short" in text


def test_the_report_json_is_ascii_only() -> None:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        reason = f"a{chr(0x202E)}b {chr(0xE9)} \x1b"
        gate._emit({"outcome": "refuse", "reason": reason}, report=True)
    assert out.getvalue().isascii()
    assert json.loads(out.getvalue())["outcome"] == "refuse"


# ── errors, the deadline, and the one file it writes ───────────────────────


def test_an_internal_error_refuses_with_one_line(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> dict:
        raise RuntimeError("bad\nthing")

    monkeypatch.setattr(gate, "decide", boom)
    cache.env_file.write_text("HF_HUB_OFFLINE=1\n", encoding="utf-8")
    code, err = cache.run()
    assert code == 1 and err.count("\n") == 1 and "RuntimeError" in err
    assert cache.empty_file_left()


def test_the_gate_has_its_own_deadline(cache: Cache, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "DEADLINE_S", 1)

    def hang(*_a: object, **_k: object) -> dict:
        time.sleep(5)
        return {}

    monkeypatch.setattr(gate, "decide", hang)
    started = time.monotonic()
    code, err = cache.run()
    assert code == 1 and "did not finish within 1 s" in err and err.count("\n") == 1
    assert time.monotonic() - started < 3


def test_the_deadline_is_ten_seconds_well_under_the_units_start_timeout() -> None:
    unit = (REPO / "installer" / "systemd" / "hindsight-api.service").read_text("utf-8")
    timeout = int(next(ln for ln in unit.splitlines() if ln.startswith("TimeoutStartSec="))[16:])
    assert gate.DEADLINE_S == 10 and timeout >= gate.DEADLINE_S * 10


def test_the_gate_writes_only_the_content_of_the_one_existing_file(cache: Cache) -> None:
    before = os.lstat(cache.env_file)
    assert _started(cache.run(), "offline")
    after = os.lstat(cache.env_file)
    assert (after.st_ino, stat.S_IMODE(after.st_mode)) == (before.st_ino, 0o600)
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT
    assert sorted(p.name for p in cache.run_dir.iterdir()) == [gate.ENV_FILE_NAME]


def test_the_content_is_replaced_not_appended_on_every_start(cache: Cache) -> None:
    cache.env_file.write_text("X=" + "y" * 500 + "\n", encoding="utf-8")
    assert _started(cache.run(), "offline")
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT
    (cache.snap(EMBED) / "modules.json").unlink()
    assert _started(cache.run(probe=_answers), "online")
    assert cache.env_file.read_bytes() == b""


def _refused_with_one_line(cache: Cache, needle: str) -> None:
    code, err = cache.run()
    assert code == 1 and err.count("\n") == 1, err
    assert needle in err and "doctor wrappers --fix" in err, err


def test_a_missing_runtime_file_refuses_the_start(cache: Cache) -> None:
    cache.env_file.unlink()
    _refused_with_one_line(cache, "is missing")
    assert not cache.env_file.exists(), "the gate does not create it"


def test_a_link_at_the_runtime_file_name_is_refused_and_not_followed(
    cache: Cache, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    cache.env_file.unlink()
    cache.env_file.symlink_to(victim)
    _refused_with_one_line(cache, "link")
    assert victim.read_text(encoding="utf-8") == "keep"


def test_a_directory_at_the_runtime_file_name_is_refused(cache: Cache) -> None:
    cache.env_file.unlink()
    cache.env_file.mkdir()
    _refused_with_one_line(cache, "not a regular file")


def test_a_runtime_file_with_a_second_link_is_refused(cache: Cache, tmp_path: Path) -> None:
    other = tmp_path / "second-name"
    os.link(cache.env_file, other)
    _refused_with_one_line(cache, "link count")
    assert other.read_bytes() == b""


def test_a_runtime_file_owned_by_another_account_is_refused(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.geteuid()
    monkeypatch.setattr(gate.os, "geteuid", lambda: real + 1)
    code, err = gate_main_with_owner(cache, real)  # the directory is "root's"; the file is not ours
    assert code == 1 and err.count("\n") == 1 and "owned by" in err, err
    assert cache.env_file.read_bytes() == b""


def test_a_runtime_directory_another_account_owns_is_refused(cache: Cache) -> None:
    """The gate expects the directory to be root's: here it is told root is someone else."""
    code, err = gate_main_with_owner(cache, os.geteuid() + 1)
    assert code == 1 and err.count("\n") == 1 and "doctor wrappers --fix" in err
    assert "directory" in err


def test_a_runtime_directory_others_can_write_is_refused(cache: Cache) -> None:
    cache.run_dir.chmod(0o777)
    try:
        _refused_with_one_line(cache, "directory")
    finally:
        cache.run_dir.chmod(0o755)


def gate_main_with_owner(cache: Cache, uid: int) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = gate.main(
            ["--runtime-dir", str(cache.run_dir), "--runtime-owner-uid", str(uid)],
            environ=cache.env(),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_never_called,
        )
    return code, err.getvalue()


def test_nothing_else_is_written(cache: Cache) -> None:
    def snapshot() -> dict[str, tuple[int, float]]:
        return {
            str(p): (p.lstat().st_mode, p.lstat().st_mtime)
            for p in cache.root.rglob("*")
            if cache.run_dir not in (p, p.parent)
        }

    before = snapshot()
    assert cache.run()[0] == 0
    (cache.snap(EMBED) / "modules.json").unlink()
    before = snapshot()
    assert cache.run(probe=_answers)[0] == 0
    assert cache.run(probe=_silent)[0] == 1
    assert snapshot() == before


def test_report_mode_writes_nothing_and_prints_the_decision(cache: Cache) -> None:
    cache.env_file.write_text("old", encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = gate.main(
            ["--report", "--runtime-dir", str(cache.run_dir)],
            environ=cache.env(),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_never_called,
        )
    assert code == 0
    assert json.loads(out.getvalue())["outcome"] == "offline"
    assert cache.env_file.read_text(encoding="utf-8") == "old"


def test_the_gate_runs_for_real_with_the_isolated_interpreter(cache: Cache) -> None:
    assert not any((d / ".env").exists() for d in (cache.workdir, *cache.workdir.parents))
    env = {**cache.env(), "PATH": "/usr/bin:/bin"}
    done = subprocess.run(
        [sys.executable, "-I", str(GATE_PATH), *cache.runtime_args()],
        env=env,
        cwd=cache.workdir,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0
    assert _one_line(done.stderr, "starting offline")
    assert cache.env_file.read_text(encoding="utf-8") == gate.OFFLINE_ENV_TEXT

    (cache.snap(EMBED) / "modules.json").unlink()
    env["HF_ENDPOINT"] = _closed_port()
    done = subprocess.run(
        [sys.executable, "-I", str(GATE_PATH), *cache.runtime_args()],
        env=env,
        cwd=cache.workdir,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 1 and "modules.json" in done.stderr
    assert cache.empty_file_left()


def test_the_gate_is_executable_in_git() -> None:
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-s", "installer/wrappers/hal0-hs-start-gate"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.startswith("100755 ")


def test_the_gate_imports_nothing_but_the_standard_library() -> None:
    tree = ast.parse(GATE_PATH.read_text(encoding="utf-8"))
    names = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


def test_the_gate_applies_every_pattern_with_fullmatch() -> None:
    source = GATE_PATH.read_text(encoding="utf-8")
    assert ".match(" not in source and ".search(" not in source


# ── lockstep with hal0 ─────────────────────────────────────────────────────


def test_the_model_variables_are_the_ones_hal0_renders() -> None:
    from hal0.config.schema import MemoryModelsConfig
    from hal0.memory import embedder_record, extraction_env

    assert gate.EMBEDDINGS_PROVIDER_ENV == embedder_record.EMBEDDINGS_PROVIDER_ENV
    assert gate.EMBEDDINGS_MODEL_ENV == embedder_record.EMBEDDINGS_MODEL_ENV
    lines = extraction_env.render_reranker_env(MemoryModelsConfig())
    assert f"Environment={gate.RERANKER_PROVIDER_ENV}=local" in lines
    assert f"Environment={gate.RERANKER_MODEL_ENV}=hindsight-ai/hs-rerank-1" in lines
    assert gate.MODEL_VARIABLES == (
        gate.EMBEDDINGS_PROVIDER_ENV,
        gate.EMBEDDINGS_MODEL_ENV,
        gate.RERANKER_PROVIDER_ENV,
        gate.RERANKER_MODEL_ENV,
    )


def test_every_reranker_provider_hal0_can_render_is_known_to_the_gate() -> None:
    from hal0.config.schema import RERANKER_PROVIDERS

    assert set(RERANKER_PROVIDERS) == {gate.LOCAL_PROVIDER} | set(gate.NO_HUB_RERANKERS)


def test_the_gate_reads_the_cache_the_base_unit_names() -> None:
    unit = (REPO / "installer" / "systemd" / "hindsight-api.service").read_text("utf-8")
    assert "Environment=HF_HOME=/var/lib/hal0/memory/hindsight/hf-cache\n" in unit
    assert "HF_HOME" in gate.CACHE_VARIABLES


# ── its reader and hal0's no-follow reader agree ───────────────────────────


@pytest.mark.parametrize(
    "case", ["regular", "final-symlink", "oversize", "exact-cap", "directory", "fifo", "absent"]
)
def test_the_gates_reader_and_nofollow_agree(tmp_path: Path, case: str) -> None:
    target = tmp_path / "thing"
    if case == "regular":
        target.write_text("ok", encoding="utf-8")
    elif case == "final-symlink":
        (tmp_path / "real").write_text("ok", encoding="utf-8")
        target.symlink_to(tmp_path / "real")
    elif case == "oversize":
        target.write_bytes(b"x" * 101)
    elif case == "exact-cap":
        target.write_bytes(b"x" * 100)
    elif case == "directory":
        target.mkdir()
    elif case == "fifo":
        os.mkfifo(target)

    def outcome(read: Callable[[], Any]) -> str:
        try:
            data = read()
        except OSError:
            return "refused"
        return "absent" if data is None else "read"

    ours = outcome(lambda: gate.read_bytes(str(target), max_bytes=100))
    theirs = outcome(lambda: nofollow.read_bytes(target, max_bytes=100))
    assert ours == theirs
    assert ours == {"regular": "read", "exact-cap": "read", "absent": "absent"}.get(case, "refused")


# ── the journal line of an allowed start ────────────────────────────────────


def test_an_offline_start_says_why_in_one_line(cache: Cache) -> None:
    code, err = cache.run()
    assert code == 0 and _one_line(err, "starting offline")
    assert "every file is in the snapshot refs/main names" in err and EMBED in err


def test_an_online_start_names_the_missing_file_and_the_host_that_answered(cache: Cache) -> None:
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=_answers)
    assert code == 0 and _one_line(err, "starting online")
    assert "modules.json" in err and gate.DEFAULT_ENDPOINT in err and "answers" in err


def test_a_start_that_cannot_be_judged_says_so_in_its_line(cache: Cache) -> None:
    code, err = cache.run(**CANNOT_TELL_CASES["model_unset"])
    assert code == 0 and _one_line(err, "starting online")


def test_the_line_of_an_allowed_start_never_carries_a_token(cache: Cache) -> None:
    secret = "hf_" + "s3cr3tT0ken" * 3
    (cache.snap(EMBED) / "modules.json").unlink()
    code, err = cache.run(probe=_answers, HF_TOKEN=secret, HUGGING_FACE_HUB_TOKEN=secret)
    assert code == 0 and secret not in err
    code, err = cache.run(HF_TOKEN=secret)
    assert secret not in err


def test_a_report_prints_no_journal_line(cache: Cache) -> None:
    err = io.StringIO()
    out = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        gate.main(
            ["--report"],
            environ=cache.env(),
            cwd=str(cache.workdir),
            dotenv_top=str(cache.root),
            probe=_never_called,
        )
    assert err.getvalue() == "" and json.loads(out.getvalue())["outcome"] == "offline"
