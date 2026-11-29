"""#4003 (ADR-0067) — :mod:`hal0.memory.offline_start`, the read-only report of the start gate.

``sudo hal0 memory offline-check``, ``hal0 memory status`` and the doctor's
memory row say what the memory engine's next start would do and why. They
run the installed gate itself in ``--report`` mode (``<python> -I <gate>
--report``) with the engine's environment, so the answer comes from the same
rules the start uses. Here the gate is the repo's own file copied into the
(conftest-redirected) wrapper directory, the cache and the unit facts live
under ``tmp_path``, and the endpoint is a closed or fake port on 127.0.0.1.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import shutil
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hal0.memory import offline_start

REPO = Path(__file__).resolve().parents[2]
GATE_SRC = REPO / "installer" / "wrappers" / "hal0-hs-start-gate"
EMBED = "hindsight-ai/hs-embed-1"
RERANK = "hindsight-ai/hs-rerank-1"
REV = "c" * 40
MODULES = json.dumps(
    [
        {"path": "", "type": "sentence_transformers.models.Transformer"},
        {"path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
    ]
)
EMBED_FILES = [
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "modules.json",
    "1_Pooling/config.json",
    "sentence_bert_config.json",
    "config_sentence_transformers.json",
]


def _snap(hf_home: Path, repo: str) -> Path:
    return hf_home / "hub" / f"models--{repo.replace('/', '--')}" / "snapshots" / REV


RERANK_FILES = ["config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json"]


def _add(hf_home: Path, repo: str, names: list[str]) -> Path:
    model = hf_home / "hub" / f"models--{repo.replace('/', '--')}"
    (model / "blobs").mkdir(parents=True, exist_ok=True)
    (model / "refs").mkdir(parents=True, exist_ok=True)
    snap = model / "snapshots" / REV
    for name in names:
        body = MODULES if name == "modules.json" else "x"
        blob = hashlib.sha256(f"{repo}/{name}".encode()).hexdigest()
        (model / "blobs" / blob).write_text(body, encoding="utf-8")
        link = snap / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(Path(*[".."] * (len(Path(name).parts) + 1)) / "blobs" / blob)
    (model / "refs" / "main").write_text(REV, encoding="utf-8")
    return snap


def _closed_port() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


@contextlib.contextmanager
def _answering() -> Iterator[str]:
    class H(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class Box:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from hal0.system import seam_check

        self.root = root
        self.hf_home = root / "hf-cache"
        self.workdir = root / "engine"
        self.workdir.mkdir()
        self.llm_env = root / "hindsight-llm.env"
        # What systemd-tmpfiles makes: a directory "root" owns (this test's own
        # uid stands in) and the one empty file in it.
        self.runtime_env = root / "run" / "offline.env"
        self.runtime_env.parent.mkdir(mode=0o755)
        self.runtime_env.touch(mode=0o600)
        self.dropin = root / "units" / "zzzz-hal0-offline-gate.conf"
        self.dropin.parent.mkdir(parents=True)
        self.dropin.write_text("[Service]\n", encoding="utf-8")
        bin_dir = Path(seam_check.SEAM_BIN_DIR)
        bin_dir.mkdir(parents=True, exist_ok=True)
        self.gate = bin_dir / "hal0-hs-start-gate"
        shutil.copyfile(GATE_SRC, self.gate)
        self.active = "inactive"
        self.unit_env: dict[str, str] = {
            "HOME": str(self.workdir),
            "HF_HOME": str(self.hf_home),
            "HINDSIGHT_API_LLM_API_KEY": "hal0-local-noauth",
            "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "local",
            "HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL": EMBED,
            "HINDSIGHT_API_RERANKER_PROVIDER": "local",
            "HINDSIGHT_API_RERANKER_LOCAL_MODEL": RERANK,
            "HF_ENDPOINT": _closed_port(),
        }
        monkeypatch.setattr(offline_start, "GATE_DROPIN_PATH", self.dropin)
        monkeypatch.setattr(offline_start, "RUNTIME_ENV_FILE", self.runtime_env)
        monkeypatch.setattr(offline_start, "RUNTIME_OWNER_UID", os.getuid())
        monkeypatch.setattr(offline_start, "_unit_env", lambda: dict(self.unit_env))
        monkeypatch.setattr(offline_start, "_unit_facts", self.facts)
        # The gate walks up from the engine's directory for a .env, to /.
        assert not any((d / ".env").exists() for d in (self.workdir, *self.workdir.parents))

    def facts(self) -> dict[str, Any]:
        return {
            "ActiveState": self.active,
            "WorkingDirectory": str(self.workdir),
            "EnvironmentFiles": [str(self.llm_env), str(self.runtime_env)],
        }

    def complete(self) -> None:
        _add(self.hf_home, EMBED, EMBED_FILES)
        _add(self.hf_home, RERANK, RERANK_FILES)


@pytest.fixture()
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    return Box(tmp_path, monkeypatch)


def test_a_complete_cache_reports_offline(box: Box) -> None:
    box.complete()
    result = offline_start.report()
    assert result["state"] == "offline", result
    assert result["loud"] is None
    assert result["line"].startswith("next start: offline")


def test_an_incomplete_cache_with_no_network_reports_a_refused_start(box: Box) -> None:
    box.complete()
    (_snap(box.hf_home, EMBED) / "modules.json").unlink()
    result = offline_start.report()
    assert result["state"] == "refuse"
    assert "modules.json" in result["line"] and EMBED in result["line"]
    assert result["line"].startswith("next start: refused")


def test_an_incomplete_cache_with_an_answering_host_reports_online(box: Box) -> None:
    with _answering() as url:
        box.unit_env["HF_ENDPOINT"] = url
        result = offline_start.report()
    assert result["state"] == "online"
    assert result["line"].startswith("next start: online")


def test_a_cannot_tell_configuration_names_the_item(box: Box) -> None:
    box.unit_env["HINDSIGHT_API_RERANKER_1_PROVIDER"] = "local"
    result = offline_start.report()
    assert result["state"] == "cannot_tell" and result["item"] == "reranker_members"
    assert "online, because the gate cannot tell" in result["line"]
    assert "HINDSIGHT_API_RERANKER_<n>_*" in result["line"]


def test_the_env_file_overrides_the_unit_as_systemd_does(box: Box) -> None:
    box.complete()
    box.llm_env.write_text("HINDSIGHT_API_EMBEDDINGS_LOCAL_MODEL=BAAI/bge-small-en-v1.5\n", "utf-8")
    result = offline_start.report()
    assert result["state"] == "refuse"
    assert "BAAI/bge-small-en-v1.5" in result["line"]


def test_the_gates_own_runtime_file_is_left_out(box: Box) -> None:
    """A stale offline file is the gate's own; the next start removes it first."""
    box.complete()
    (_snap(box.hf_home, RERANK) / "tokenizer.json").unlink()
    box.runtime_env.write_text("HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n", encoding="utf-8")
    with _answering() as url:
        box.unit_env["HF_ENDPOINT"] = url
        result = offline_start.report()
    assert result["state"] == "online", result


def test_secrets_are_not_handed_to_the_gate(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}
    real = offline_start._run_gate

    def spy(gate: Path, env: dict[str, str], cwd: str) -> dict[str, Any]:
        seen.update(env)
        return real(gate, env, cwd)

    monkeypatch.setattr(offline_start, "_run_gate", spy)
    box.llm_env.write_text("HINDSIGHT_API_LLM_API_KEY=sk-real\nHF_TOKEN=hf_x\n", encoding="utf-8")
    offline_start.report()
    assert "HINDSIGHT_API_LLM_API_KEY" not in seen
    # the gate needs to know a token is there, never what it is
    assert seen["HF_TOKEN"] and seen["HF_TOKEN"] != "hf_x"
    assert "hf_x" not in " ".join(seen.values())
    assert seen["HF_HOME"] == str(box.hf_home)


def test_the_token_settings_that_are_not_credentials_reach_the_gate(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str] = {}
    real = offline_start._run_gate

    def spy(gate: Path, env: dict[str, str], cwd: str) -> dict[str, Any]:
        seen.update(env)
        return real(gate, env, cwd)

    monkeypatch.setattr(offline_start, "_run_gate", spy)
    box.unit_env["HF_TOKEN_PATH"] = "/somewhere/token"
    box.unit_env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    box.unit_env["HUGGING_FACE_HUB_TOKEN"] = "hf_y"
    box.unit_env["HF_TOKEN"] = ""  # empty is not a token
    offline_start.report()
    assert seen["HF_TOKEN_PATH"] == "/somewhere/token"
    assert seen["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
    assert seen["HUGGING_FACE_HUB_TOKEN"] and seen["HUGGING_FACE_HUB_TOKEN"] != "hf_y"
    assert not seen.get("HF_TOKEN")


def test_a_planted_token_is_in_no_text_the_report_makes(box: Box) -> None:
    box.unit_env["HF_TOKEN"] = "hf_planted_secret_value"
    box.llm_env.write_text("HUGGING_FACE_HUB_TOKEN=hf_planted_in_file\n", encoding="utf-8")
    result = offline_start.report()
    text = json.dumps(result)
    assert "hf_planted" not in text and "hf_planted" not in result["line"]


def test_an_unreadable_env_file_is_named_as_a_caveat(box: Box) -> None:
    box.complete()
    box.llm_env.write_text("X=1\n", encoding="utf-8")
    box.llm_env.chmod(0)
    try:
        result = offline_start.report()
    finally:
        box.llm_env.chmod(0o600)
    if result["caveats"]:  # root reads it anyway
        assert str(box.llm_env) in result["caveats"][0]
        assert "sudo hal0 memory offline-check" in result["line"]


def test_the_loud_line_when_the_running_engine_has_an_incomplete_embedder(box: Box) -> None:
    box.active = "active"
    _add(box.hf_home, RERANK, RERANK_FILES)  # the reranker is whole
    with _answering() as url:
        box.unit_env["HF_ENDPOINT"] = url
        result = offline_start.report()
    assert result["state"] == "online"
    assert result["loud"] == offline_start.LOUD
    assert offline_start.LOUD == (
        "vectors written now may not match the stored ones; "
        "restart the engine when the network is back"
    )


def test_the_loud_line_for_a_reranker_alone_does_not_talk_about_vectors(box: Box) -> None:
    """Only the ranking is at risk: the embedder's vectors are the ones stored."""
    box.active = "active"
    box.complete()
    (_snap(box.hf_home, RERANK) / "tokenizer.json").unlink()
    with _answering() as url:
        box.unit_env["HF_ENDPOINT"] = url
        result = offline_start.report()
    assert result["loud"] == offline_start.LOUD_RERANKER
    assert "vector" not in result["loud"]
    assert "ordered differently" in result["loud"]
    assert "restart the engine when the network is back" in result["loud"]


def test_the_loud_line_for_both_models_says_both(box: Box) -> None:
    box.active = "active"
    with _answering() as url:  # nothing in the cache: both are incomplete
        box.unit_env["HF_ENDPOINT"] = url
        result = offline_start.report()
    assert offline_start.LOUD in result["loud"]
    assert offline_start.LOUD_RERANKER in result["loud"]


def test_no_loud_line_when_the_engine_is_down_or_the_snapshot_complete(box: Box) -> None:
    assert offline_start.report()["loud"] is None  # down, incomplete
    box.complete()
    box.active = "active"
    assert offline_start.report()["loud"] is None  # up, complete


def test_without_the_gate_the_engine_starts_online_and_the_row_names_the_command(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(offline_start, "systemd_version", lambda: 259)
    box.gate.unlink()
    box.dropin.unlink()  # neither is there: nothing was ever set up
    result = offline_start.report()
    assert result["state"] == "not_installed"
    assert "starts online" in result["line"]
    assert "`sudo hal0 doctor wrappers --fix`" in result["line"]
    assert "the next `hal0 update`" in result["line"] and "installer re-run" in result["line"]


def test_a_drop_in_with_no_gate_says_gate_not_installed_and_that_nothing_is_checked(
    box: Box,
) -> None:
    """The drop-in guards itself: no gate file, no check, the engine starts online."""
    box.gate.unlink()  # the drop-in stays
    result = offline_start.report()
    assert result["state"] == "gate_missing"
    line = result["line"]
    assert "gate not installed" in line
    assert "online with no check at all" in line
    assert "`sudo hal0 doctor wrappers --fix`" in line
    assert result["loud"] is None


def test_a_healthy_runtime_directory_adds_nothing(box: Box) -> None:
    box.complete()
    result = offline_start.report()
    assert result["runtime_problem"] is None
    assert "doctor wrappers" not in result["line"]


def _names_the_problem(result: dict[str, Any], what: str, path: Path) -> None:
    assert result["runtime_problem"], result
    for text in (result["runtime_problem"], result["line"]):
        assert what in text and str(path) in text
        assert "`sudo hal0 doctor wrappers --fix`" in text
    assert "every start" in result["line"] and "refused" in result["line"]


def test_a_missing_runtime_directory_is_named_with_the_fix(box: Box) -> None:
    box.complete()
    box.runtime_env.unlink()
    box.runtime_env.parent.rmdir()
    _names_the_problem(offline_start.report(), "directory", box.runtime_env.parent)


def test_a_missing_runtime_file_is_named_with_the_fix(box: Box) -> None:
    box.complete()
    box.runtime_env.unlink()
    result = offline_start.report()
    _names_the_problem(result, "file", box.runtime_env)
    assert "missing" in result["runtime_problem"]


def test_a_runtime_directory_that_is_not_root_s_is_named_with_the_fix(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.complete()
    monkeypatch.setattr(offline_start, "RUNTIME_OWNER_UID", os.getuid() + 1)
    result = offline_start.report()
    _names_the_problem(result, "directory", box.runtime_env.parent)
    assert "root" in result["runtime_problem"]


def test_a_runtime_directory_others_can_write_is_named(box: Box) -> None:
    box.complete()
    box.runtime_env.parent.chmod(0o777)
    try:
        _names_the_problem(offline_start.report(), "directory", box.runtime_env.parent)
    finally:
        box.runtime_env.parent.chmod(0o755)


def test_a_runtime_file_that_is_a_link_is_named(box: Box, tmp_path: Path) -> None:
    box.complete()
    box.runtime_env.unlink()
    target = tmp_path / "elsewhere"
    target.touch()
    box.runtime_env.symlink_to(target)
    _names_the_problem(offline_start.report(), "file", box.runtime_env)


def test_the_runtime_problem_is_named_when_the_gate_file_is_missing_too(box: Box) -> None:
    """The guard's redirect fails without the directory: the start is refused there as well."""
    box.gate.unlink()
    box.runtime_env.unlink()
    box.runtime_env.parent.rmdir()
    result = offline_start.report()
    assert result["state"] == "gate_missing"
    assert "gate not installed" in result["line"]
    _names_the_problem(result, "directory", box.runtime_env.parent)


def test_nothing_is_said_of_the_runtime_directory_when_no_drop_in_uses_it(box: Box) -> None:
    box.dropin.unlink()
    box.runtime_env.unlink()
    box.runtime_env.parent.rmdir()
    assert offline_start.report()["runtime_problem"] is None


def test_a_gate_with_no_drop_in_says_nothing_runs_it(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(offline_start, "systemd_version", lambda: 259)
    box.dropin.unlink()  # the gate stays
    result = offline_start.report()
    assert result["state"] == "not_installed"
    line = result["line"]
    assert "drop-in is missing" in line and "nothing runs" in line
    assert "starts online" in line and "`sudo hal0 doctor wrappers --fix`" in line
    assert "gate not installed" not in line


def test_the_three_missing_pieces_are_worded_apart(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(offline_start, "systemd_version", lambda: 259)
    box.dropin.unlink()
    only_gate = offline_start.report()["line"]
    box.gate.unlink()
    neither = offline_start.report()["line"]
    box.dropin.write_text("[Service]\n", encoding="utf-8")
    only_dropin = offline_start.report()["line"]
    assert len({only_gate, neither, only_dropin}) == 3
    assert "drop-in is missing" in only_gate and "drop-in is missing" not in neither
    assert "start gate is not installed" in neither
    assert "gate not installed" in only_dropin and "nothing runs" not in only_dropin


def test_a_gate_that_is_a_directory_is_not_a_gate(box: Box) -> None:
    box.gate.unlink()
    box.gate.mkdir()
    assert offline_start.report()["state"] == "gate_missing"


@pytest.mark.parametrize("version", [253, None])
def test_below_systemd_254_the_row_names_the_minimum(
    box: Box, monkeypatch: pytest.MonkeyPatch, version: int | None
) -> None:
    monkeypatch.setattr(offline_start, "systemd_version", lambda: version)
    box.dropin.unlink()
    result = offline_start.report()
    assert result["state"] == "not_installed"
    assert "offline start needs systemd 254 or newer" in result["line"]
    assert "doctor wrappers" not in result["line"]


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("systemd 253 (253.5-1)\n+PAM", 253),
        ("systemd 254 (254)\n", 254),
        ("systemd 259 (259.5-0ubuntu3.4)\n+PAM +AUDIT", 259),
        ("systemd 25x\n", None),
        ("systemd  259\n", None),
        ("libsystemd 259\n", None),
        ("", None),
    ],
)
def test_the_systemd_version_is_parsed_strictly(output: str, version: int | None) -> None:
    assert offline_start.parse_systemd_version(output) == version


def test_the_systemd_version_of_a_box_without_systemctl_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*_a: object, **_k: object) -> object:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(offline_start.subprocess, "run", missing)
    assert offline_start._read_systemd_version() is None


def test_the_systemd_version_comes_from_systemctl_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as sp

    seen: list[list[str]] = []

    def fake(argv: list[str], **_k: object) -> sp.CompletedProcess[str]:
        seen.append(argv)
        return sp.CompletedProcess(argv, 0, "systemd 255 (255.4-1ubuntu8)\n+PAM\n", "")

    monkeypatch.setattr(offline_start.subprocess, "run", fake)
    assert offline_start._read_systemd_version() == 255
    assert seen == [["systemctl", "--version"]]
    assert offline_start.MIN_SYSTEMD == 254


def test_without_the_drop_in_the_gate_does_not_run(box: Box) -> None:
    box.dropin.unlink()
    assert offline_start.report()["state"] == "not_installed"


def test_a_gate_that_fails_is_an_error_not_a_crash(box: Box) -> None:
    box.gate.write_text("raise SystemExit(3)\n", encoding="utf-8")
    result = offline_start.report()
    assert result["state"] == "error"
    assert result["line"].startswith("could not tell what the next start does")


def test_the_report_writes_nothing(box: Box) -> None:
    box.complete()

    def tree() -> dict[str, float]:
        return {str(p): p.lstat().st_mtime for p in box.root.rglob("*")}

    before = tree()
    offline_start.report()
    assert tree() == before


def test_report_mode_runs_the_gate_with_hals_own_interpreter_isolated(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp
    import sys

    seen: list[list[str]] = []
    real = offline_start.subprocess.run

    def spy(argv: list[str], **kw: Any) -> sp.CompletedProcess[str]:
        seen.append(list(argv))
        return real(argv, **kw)

    monkeypatch.setattr(offline_start.subprocess, "run", spy)
    offline_start.report()
    assert seen == [[sys.executable, "-I", str(box.gate), "--report"]]


_ESC = "vo\x1b]0;owned\x07cab\n\x9bx.txt"


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def _lying_gate(box: Box) -> None:
    """A gate that returns raw control characters: hal0 must not trust its text."""
    decision = {
        "outcome": "refuse",
        "item": "x\x1b[2J",
        "reason": f"embedder a/b: {_ESC} is missing",
        "models": [{"role": "embedder", "repo": "a/b\x1b", "revision": None, "missing": _ESC}],
    }
    box.gate.write_text(f"print({json.dumps(json.dumps(decision))})\n", encoding="utf-8")


def test_hal0_escapes_what_the_gate_returns(box: Box) -> None:
    _lying_gate(box)
    result = offline_start.report()
    assert result["state"] == "refuse"
    for text in (result["line"], result["reason"], str(result["item"]), json.dumps(result)):
        assert not _has_control(text), text
    assert "\\x1b" in result["line"]
    assert not _has_control(result["models"][0]["missing"])


def test_offline_check_and_the_doctor_row_print_no_control_characters(box: Box) -> None:
    from typer.testing import CliRunner

    from hal0.cli import doctor_all, memory_commands

    _lying_gate(box)
    out = CliRunner().invoke(memory_commands.app, ["offline-check"])
    assert out.exit_code == 0, out.output
    assert not _has_control(out.output.rstrip("\n").replace("\n", " "))
    row = doctor_all.check_memory_offline_start()
    assert not _has_control(row.detail)


def test_a_control_character_from_the_cache_is_escaped_end_to_end(box: Box) -> None:
    """The real gate over a tokenizer config naming an ESC-and-newline file."""
    tok = json.dumps({"vocab_file": _ESC})
    model = box.hf_home / "hub" / f"models--{EMBED.replace('/', '--')}"
    box.complete()
    snap = _snap(box.hf_home, EMBED)
    (snap / "tokenizer.json").unlink()
    (snap / "tokenizer_config.json").unlink()
    blob = hashlib.sha256(tok.encode()).hexdigest()
    (model / "blobs" / blob).write_text(tok, encoding="utf-8")
    (snap / "tokenizer_config.json").symlink_to(Path("..", "..", "blobs", blob))
    result = offline_start.report()
    assert result["state"] == "refuse", result
    assert "\\x1b" in result["line"] and not _has_control(result["line"])


def test_the_names_match_the_gate_and_the_drop_in() -> None:
    from hal0.updater import updater

    text = (
        REPO / "installer" / "systemd" / "hindsight-api.service.d" / "zzzz-hal0-offline-gate.conf"
    ).read_text(encoding="utf-8")
    assert f"EnvironmentFile=-{offline_start.RUNTIME_ENV_FILE_DEFAULT}\n" in text
    assert offline_start.GATE_NAME == updater.OFFLINE_GATE_NAME
    assert offline_start.GATE_DROPIN_PATH_DEFAULT.name == updater.OFFLINE_GATE_DROPIN_NAME
    assert str(offline_start.GATE_DROPIN_PATH_DEFAULT) == (
        "/etc/systemd/system/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"
    )
