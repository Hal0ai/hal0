"""Every ``hermes`` CLI call provisioning makes runs as the agent's account (ADR-0065 s3).

:mod:`hal0.agents.hermes_cli_runner` is the one runner: direct when this
process is that account (today's boxes), refused for root, and through the
``hal0-agentenv run-hermes-config`` seam otherwise, with the value on stdin.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hal0.agents import hermes_cli_runner as runner
from hal0.agents import hermes_layout
from hal0.agents import hermes_provision as hp

#: The real choice, captured before tests/agents/conftest.py pins it to direct.
REAL_RUN_MODE = runner.run_mode

WRAPPER = Path(__file__).resolve().parents[2] / "installer" / "wrappers" / "hal0-agentenv"

SECRET = "Bearer sk-not-in-argv-0123456789"


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def as_account(monkeypatch: pytest.MonkeyPatch):
    """Set the euid and the agent account's uid (``None``: no such account)."""
    monkeypatch.setattr(runner, "run_mode", REAL_RUN_MODE)

    def _set(euid: int, agent_uid: int | None) -> None:
        monkeypatch.setattr(runner.os, "geteuid", lambda: euid)
        monkeypatch.setattr(runner, "_agent_uid", lambda: agent_uid)

    return _set


# ── run_mode ────────────────────────────────────────────────────────────────


def test_root_is_refused(as_account) -> None:
    as_account(0, 999)
    assert runner.run_mode() == "refuse"


def test_root_is_refused_even_without_the_account(as_account) -> None:
    as_account(0, None)
    assert runner.run_mode() == "refuse"


def test_the_agent_account_runs_directly(as_account) -> None:
    as_account(999, 999)
    assert runner.run_mode() == "direct"


def test_a_box_without_the_account_runs_directly(as_account) -> None:
    # Dev checkout / CI: no hal0 user, Hermes runs as the caller as before.
    as_account(1000, None)
    assert runner.run_mode() == "direct"


def test_any_other_account_goes_through_the_seam(as_account) -> None:
    # hal0-api as hal0 once the agent has an account of its own.
    as_account(998, 999)
    assert runner.run_mode() == "seam"


def test_the_account_has_one_definition() -> None:
    from hal0.cli import agent_commands

    assert runner.HERMES_AGENT_ACCOUNT == hermes_layout.HERMES_AGENT_ACCOUNT
    assert agent_commands._AGENT_RUNTIME_USER == hermes_layout.HERMES_AGENT_ACCOUNT
    m = re.search(r"^_HERMES_AGENT_ACCOUNT=(\S+)$", WRAPPER.read_text(), re.MULTILINE)
    assert m is not None and m.group(1) == hermes_layout.HERMES_AGENT_ACCOUNT


# ── direct: today's call, unchanged ─────────────────────────────────────────

_BIN = hermes_layout.HERMES_BIN_PATH
_HOME = hermes_layout.HERMES_HOME_PATH


def test_direct_set_is_todays_argv_and_env(as_account) -> None:
    as_account(999, 999)
    rec = _Recorder()
    env = {"HOME": "/var/lib/hal0", "HERMES_HOME": str(_HOME)}
    runner.config_set(
        "model.default", "hal0/agent", hermes_bin=_BIN, hermes_home=_HOME, env=env, run=rec
    )
    argv, kw = rec.calls[0]
    assert argv == [str(_BIN), "config", "set", "model.default", "hal0/agent"]
    # stdin is closed: the tool must never wait on the caller's input (#4539).
    assert kw == {
        "check": True,
        "stdin": subprocess.DEVNULL,
        "env": env,
        "capture_output": True,
        "text": True,
    }


def test_direct_migrate_is_todays_argv_and_env(as_account) -> None:
    as_account(999, 999)
    rec = _Recorder()
    env = {"HERMES_HOME": str(_HOME)}
    runner.config_migrate(hermes_bin=_BIN, hermes_home=_HOME, env=env, run=rec)
    argv, kw = rec.calls[0]
    assert argv == [str(_BIN), "config", "migrate"]
    # stdin is closed: a question from the tool must not hang provisioning.
    assert kw == {
        "check": True,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
    }


# ── seam ────────────────────────────────────────────────────────────────────


def test_seam_set_sends_the_value_on_stdin_never_argv(as_account) -> None:
    as_account(998, 999)
    rec = _Recorder()
    key = "mcp_servers.hal0-admin.headers.Authorization"
    runner.config_set(key, SECRET, hermes_bin=_BIN, hermes_home=_HOME, env={}, run=rec)
    argv, kw = rec.calls[0]
    assert argv == ["sudo", "-n", runner.AGENTENV, "run-hermes-config", "hermes", "set", key]
    assert not any(SECRET in a or "sk-not-in-argv" in a for a in argv)
    assert kw["input"] == SECRET
    assert kw["check"] is True
    assert "env" not in kw  # sudo resets it; the seam builds its own


def test_seam_migrate_has_no_stdin(as_account) -> None:
    as_account(998, 999)
    rec = _Recorder()
    runner.config_migrate(hermes_bin=_BIN, hermes_home=_HOME, env={}, run=rec)
    argv, kw = rec.calls[0]
    assert argv == ["sudo", "-n", runner.AGENTENV, "run-hermes-config", "hermes", "migrate"]
    assert kw["stdin"] is subprocess.DEVNULL


@pytest.mark.parametrize(
    ("hermes_bin", "hermes_home"),
    [(Path("/opt/other/bin/hermes"), _HOME), (_BIN, Path("/var/lib/hal0/.hermes/profiles/x"))],
)
def test_seam_serves_only_the_system_tree(as_account, hermes_bin: Path, hermes_home: Path) -> None:
    as_account(998, 999)
    rec = _Recorder()
    with pytest.raises(runner.HermesRunRefused):
        runner.config_set(
            "model.default", "x", hermes_bin=hermes_bin, hermes_home=hermes_home, env={}, run=rec
        )
    with pytest.raises(runner.HermesRunRefused):
        runner.config_migrate(hermes_bin=hermes_bin, hermes_home=hermes_home, env={}, run=rec)
    assert rec.calls == []


@pytest.mark.parametrize(
    "key", ["OPENROUTER_API_KEY", "foo.bar", "model", "-x.y", "model..x", "model.$(id)"]
)
def test_seam_refuses_a_key_hal0_does_not_set(as_account, key: str) -> None:
    as_account(998, 999)
    rec = _Recorder()
    with pytest.raises(runner.HermesRunRefused):
        runner.config_set(key, "v", hermes_bin=_BIN, hermes_home=_HOME, env={}, run=rec)
    assert rec.calls == []


@pytest.mark.parametrize("value", ["a\0b", "x" * (runner.VALUE_MAX + 1)])
def test_seam_refuses_a_value_it_cannot_carry(as_account, value: str) -> None:
    as_account(998, 999)
    rec = _Recorder()
    with pytest.raises(runner.HermesRunRefused):
        runner.config_set(
            "model.default", value, hermes_bin=_BIN, hermes_home=_HOME, env={}, run=rec
        )
    assert rec.calls == []


# ── refuse, through the provisioner's two callers ───────────────────────────


def test_root_never_runs_config_set(as_account) -> None:
    as_account(0, 999)
    rec = _Recorder()
    applied, errors = hp._apply_config_set(
        [("model.default", "x"), ("display.streaming", True)],
        hermes_bin=_BIN,
        hermes_home=Path("/nonexistent-hermes-home"),
        run=rec,
    )
    assert rec.calls == []
    assert applied == 0
    assert len(errors) == 2 and all("as root" in e for e in errors)


def test_root_never_runs_config_migrate(as_account) -> None:
    as_account(0, 999)
    rec = _Recorder()
    assert hp._ensure_hermes_config(_BIN, Path("/nonexistent-hermes-home"), rec) is False
    assert rec.calls == []


def test_provisioner_set_goes_through_the_seam_with_the_bearer_on_stdin(as_account) -> None:
    as_account(998, 999)
    rec = _Recorder()
    applied, errors = hp._apply_config_set(
        [("mcp_servers.hal0-admin.headers.Authorization", SECRET), ("display.streaming", True)],
        hermes_bin=_BIN,
        hermes_home=_HOME,
        run=rec,
    )
    assert (applied, errors) == (2, [])
    assert [c[0][-1] for c in rec.calls] == [
        "mcp_servers.hal0-admin.headers.Authorization",
        "display.streaming",
    ]
    assert [c[1]["input"] for c in rec.calls] == [SECRET, "true"]
    assert not any(SECRET in a for argv, _ in rec.calls for a in argv)


# ── the key allow-list ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key",
    [
        "hooks_auto_accept",
        "approvals.mode",
        "model.default",
        "providers.custom.extra_headers.X-hal0-Max-Tokens",
        "model_aliases.utility.base_url",
        "mcp_servers.hal0-memory.headers.X-hal0-Agent",
        "auxiliary.vision.provider",
        "sessions.auto_prune",
        "stt.openai.model",
        "tts.provider",
    ],
)
def test_keys_hal0_sets_are_allowed(key: str) -> None:
    assert runner.valid_config_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "model",
        "foo.bar",
        "OPENROUTER_API_KEY",
        "Model.default",
        "model.",
        ".model",
        "model..default",
        "model.-x",
        "model.de fault",
        "model.a;b",
        "model.a/b",
        "model.$x",
        "model.a.b.c.d.e.f.g.h",
        "model." + "a" * 200,
    ],
)
def test_other_keys_are_refused(key: str) -> None:
    assert not runner.valid_config_key(key)


def test_wrapper_and_runner_allow_the_same_sections() -> None:
    body = WRAPPER.read_text(encoding="utf-8")
    fn = body[body.index("_hermes_config_key_ok() {") :]
    fn = fn[: fn.index("\n}\n")]
    m = re.search(r"case \"\$\{key%%\.\*\}\" in\s+([a-z_|]+)\)", fn)
    assert m is not None
    assert set(m.group(1).split("|")) == set(runner.CONFIG_KEY_ROOTS)
    for bare in runner.CONFIG_KEY_BARE:
        assert f'[[ "$key" == {bare} ]]' in fn


def test_every_key_the_overlay_emits_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0.service_identity as si

    monkeypatch.setattr(si, "service_key", lambda **_kw: "tok")
    for live in (True, False):
        for terminal in (True, False):
            pairs = hp._build_config_overlay(
                primary={
                    "model_id": "m",
                    "backend_url": "http://127.0.0.1:8080/v1",
                    "context_length": 8192,
                },
                chat_slots=[
                    {"alias": "utility", "model_id": "u", "backend_url": "http://127.0.0.1:8080/v1"}
                ],
                delegation={
                    "model": "d",
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:8080/v1",
                },
                auxiliary_tasks={
                    "vision": {"provider": "custom", "model": "v", "base_url": "http://x/v1"}
                },
                mcp_servers=[
                    {
                        "name": "hal0-admin",
                        "url": "http://127.0.0.1:8080/mcp/admin/mcp",
                        "type": "http",
                    },
                    {"name": "hal0-memory", "url": "http://127.0.0.1:8080/mcp/memory/mcp"},
                ],
                agent_id="hermes",
                live_resolve_enabled=live,
                terminal_enabled=terminal,
            )
            bad = [k for k, _ in pairs if not runner.valid_config_key(k)]
            assert bad == [], bad
    for key in (
        hp.SESSIONS_AUTO_PRUNE_CONFIG_KEY,
        "stt.provider",
        "stt.openai.model",
        "tts.provider",
        "tts.openai.model",
    ):
        assert runner.valid_config_key(key), key
    from hal0.agents import hermes_command_approvals

    assert runner.valid_config_key(hermes_command_approvals.HERMES_CONFIG_KEY)


def test_mcp_join_keys_are_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[list[tuple[str, Any]]] = []

    def _apply(pairs: list[tuple[str, Any]], **_kw: Any) -> tuple[int, list[str]]:
        seen.append(list(pairs))
        return len(pairs), []

    monkeypatch.setattr(hp, "_apply_config_set", _apply)
    monkeypatch.setattr(hp, "_prune_mcp_servers_yaml", lambda *_a, **_kw: ([], None))
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "hermes").write_text("")
    hp.apply_mcp_server_entries(
        {
            "github-mcp": {
                "url": "http://127.0.0.1:9000/mcp",
                "headers": {"Authorization": "Bearer x"},
            }
        },
        hermes_home=tmp_path / "home",
        venv=venv,
    )
    keys = [k for k, _ in seen[0]]
    assert keys and all(runner.valid_config_key(k) for k in keys), keys


# ── the wrapper verb, run for real up to the privilege drop ─────────────────


def _wrapper(
    *args: str, stdin: str = "", path_prefix: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = None
    if path_prefix is not None:
        env = {**os.environ, "PATH": f"{path_prefix}:{os.environ.get('PATH', '')}"}
    return subprocess.run(
        ["bash", str(WRAPPER), *args],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=30,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("run-hermes-config", "pi", "migrate"),
        ("run-hermes-config", "../hermes", "migrate"),
        ("run-hermes-config", "hermes", "exec"),
        ("run-hermes-config", "hermes", "unset", "model.default"),
        ("run-hermes-config", "hermes", ""),
        ("run-hermes-config", "hermes", "migrate", "model.default"),
        ("run-hermes-config", "hermes", "set"),
        ("run-hermes-config", "hermes", "set", "model.default", "value-in-argv"),
        ("run-hermes-config", "hermes", "set", "OPENROUTER_API_KEY"),
        ("run-hermes-config", "hermes", "set", "foo.bar"),
        ("run-hermes-config", "hermes", "set", "model"),
        ("run-hermes-config", "hermes", "set", "model.$(id)"),
        ("run-hermes-config", "hermes", "set", "--force"),
        ("run-hermes-config", "hermes", "set", "model..default"),
    ],
)
def test_wrapper_rejects_bad_calls(args: tuple[str, ...]) -> None:
    proc = _wrapper(*args)
    assert proc.returncode == 2, (args, proc.stderr)
    assert proc.stderr.startswith("hal0-agentenv: ")


@pytest.mark.parametrize(
    "args",
    [
        ("run-hermes-config", "hermes", "migrate"),
        ("run-hermes-config", "hermes", "set", "model.default"),
        ("run-hermes-config", "hermes", "set", "hooks_auto_accept"),
        ("run-hermes-config", "hermes", "set", "mcp_servers.hal0-admin.headers.Authorization"),
    ],
)
@pytest.mark.skipif(os.geteuid() == 0, reason="as root a valid call would really drop and run")
def test_wrapper_accepts_good_calls_then_needs_root(args: tuple[str, ...], tmp_path: Path) -> None:
    # Not root, so a call that passes validation stops at the root check
    # (exit 4), before any privilege drop. Failing stand-ins sit first on PATH
    # all the same, so nothing real can run if that check ever moved.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("setsid", "setpriv", "env", "getent", "cut", "id", "python", "hermes"):
        stub = stubs / name
        stub.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
        stub.chmod(0o755)
    proc = _wrapper(*args, path_prefix=stubs)
    assert proc.returncode == 4, (args, proc.stderr)
    assert "must run as root" in proc.stderr


def test_wrapper_drop_is_setsid_setpriv_env_i_fixed_binary() -> None:
    body = WRAPPER.read_text(encoding="utf-8")
    arm = body[body.index("  run-hermes-config)") :]
    arm = arm[: arm.index("    ;;")]
    code = " ".join(ln.strip() for ln in arm.splitlines() if not ln.strip().startswith("#"))
    code = code.replace("\\ ", "")
    assert 'exec "$SETSID" --wait "$SETPRIV"' in code
    assert '"$ENV" -i' in code
    # Root resolves every program against fixed system directories, not PATH.
    assert "for d in /usr/bin /bin /usr/sbin /sbin" in body
    for flag in (
        '--reuid="$_HERMES_AGENT_ACCOUNT"',
        '--regid="$_HERMES_AGENT_ACCOUNT"',
        "--init-groups",
        "--no-new-privs",
    ):
        assert flag in code, flag
    assert '"$_HERMES_VENV/bin/python" -I -c "$_RUN_HERMES"' in code
    assert re.search(r"^_HERMES_VENV=/var/lib/hal0/venvs/hermes$", body, re.MULTILINE)
    assert re.search(r"^_HERMES_HOME=/var/lib/hal0/\.hermes$", body, re.MULTILINE)
    assert str(hermes_layout.HERMES_VENV_PATH) == "/var/lib/hal0/venvs/hermes"
    assert str(hermes_layout.HERMES_HOME_PATH) == "/var/lib/hal0/.hermes"
    # Nothing the caller sends names a path, and the root side runs no Hermes code.
    assert "python3" not in code


def _run_hermes_program(fake_hermes: Path) -> str:
    body = WRAPPER.read_text(encoding="utf-8")
    start = body.index("\n", body.index("read -r -d '' _RUN_HERMES <<'PY'")) + 1
    prog = body[start : body.index("\nPY\n", start)]
    assert 'HERMES = "/var/lib/hal0/venvs/hermes/bin/hermes"' in prog
    return prog.replace('"/var/lib/hal0/venvs/hermes/bin/hermes"', repr(str(fake_hermes)))


@pytest.fixture
def fake_hermes(tmp_path: Path) -> SimpleNamespace:
    out = tmp_path / "seen.json"
    script = tmp_path / "hermes"
    script.write_text(
        "import json, os, sys\n"
        f"out = {str(out)!r}\n"
        "with open('/proc/self/cmdline', 'rb') as f:\n"
        "    cmdline = f.read().decode('utf-8', 'replace')\n"
        "json.dump({'argv': sys.argv, 'cmdline': cmdline, 'stdin': sys.stdin.read()}, open(out, 'w'))\n"
        "sys.exit(7 if sys.argv[1:3] == ['config', 'migrate'] else 0)\n"
    )
    return SimpleNamespace(script=script, out=out)


def test_dropped_program_passes_the_value_in_process_not_in_argv(fake_hermes) -> None:
    import json
    import sys

    prog = _run_hermes_program(fake_hermes.script)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", prog, "set", "model.default"],
        input=SECRET,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    seen = json.loads(fake_hermes.out.read_text())
    assert seen["argv"][1:] == ["config", "set", "model.default", SECRET]
    assert SECRET not in seen["cmdline"]
    assert seen["stdin"] == ""  # Hermes gets /dev/null once the value is read


def test_dropped_program_returns_hermes_exit_status(fake_hermes) -> None:
    import json
    import sys

    prog = _run_hermes_program(fake_hermes.script)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", prog, "migrate"], text=True, capture_output=True, check=False
    )
    assert proc.returncode == 7
    assert json.loads(fake_hermes.out.read_text())["argv"][1:] == ["config", "migrate"]


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        (["set", "model.default"], "a\0b"),
        (["set", "model.default"], "x" * (runner.VALUE_MAX + 1)),
        (["set"], "v"),
        (["migrate", "extra"], ""),
        (["unset", "model.default"], ""),
    ],
)
def test_dropped_program_refuses_what_it_cannot_carry(
    fake_hermes, argv: list[str], stdin: str
) -> None:
    import sys

    prog = _run_hermes_program(fake_hermes.script)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", prog, *argv],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 3, proc.stderr
    assert not fake_hermes.out.exists()
