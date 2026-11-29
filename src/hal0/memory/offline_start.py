"""What the memory engine's next start would do: offline, online, or refused (#4003, ADR-0067).

The decision itself is the start gate's, ``installer/wrappers/hal0-hs-start-gate``,
which systemd runs as ``ExecStartPre=`` of ``hindsight-api`` before every start.
This module only reports it, for ``sudo hal0 memory offline-check``,
``hal0 memory status`` and the doctor's ``memory_offline_start`` row. It runs
the installed gate in ``--report`` mode (``<hal0's python> -I <gate>
--report``; the gate is standard library only), in the engine's working directory,
with the environment systemd would give the engine: the unit's merged
``Environment=`` and then each ``EnvironmentFile=`` except the gate's own
runtime file, which the next start removes before it decides. So the answer
comes from the very rules the start uses, with no second copy of them here.

It writes nothing and never touches the unit. Credentials are dropped from
the environment before the gate sees it; the gate reads none of them.

When the engine is running and the snapshot ``refs/main`` names is
incomplete right now, the report carries :data:`LOUD`: the engine either
started online and its fetch failed, or a file went after it started, and
what it embeds now may not match the stored vectors.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from hal0.memory import extraction_env

#: The gate's file name in the root wrapper directory.
GATE_NAME = "hal0-hs-start-gate"
#: The fixed drop-in that runs the gate (the real path; tests point the
#: module global at a temporary one).
GATE_DROPIN_PATH_DEFAULT = Path(
    "/etc/systemd/system/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"
)
GATE_DROPIN_PATH = GATE_DROPIN_PATH_DEFAULT
#: The gate's runtime file, the drop-in's ``EnvironmentFile=-``.
RUNTIME_ENV_FILE_DEFAULT = Path("/run/hal0-hindsight/offline.env")
RUNTIME_ENV_FILE = RUNTIME_ENV_FILE_DEFAULT

OFFLINE_CHECK_COMMAND = "sudo hal0 memory offline-check"
#: An incomplete embedder: a start with the model's sentence-transformers files
#: missing builds the model on the library's defaults, which can embed
#: differently from what is stored.
LOUD = (
    "vectors written now may not match the stored ones; restart the engine when the network is back"
)
#: An incomplete reranker: only the ranking is at risk. The engine loads the
#: model once, at its start (engine/cross_encoder.py ``initialize``), so a
#: running engine keeps what it loaded; a start that went on without the
#: model's files either fails (weights, tokenizer) or loads on defaults.
LOUD_RERANKER = (
    "the reranker's model files are not all in the cache, so if the engine loaded it without "
    "them, search results may be ordered differently; restart the engine when the network is back"
)

#: The oldest systemd the fixed drop-in is delivered to: RestartSteps= and
#: RestartMaxDelaySec= arrived in 254, and without them a refusing gate would
#: be retried every 3 s for ever. installer/install.sh's
#: offline_gate_systemd_ok holds the same rule.
MIN_SYSTEMD = 254
#: The command that installs the gate and its drop-in now, through the same
#: function as ``hal0 update`` (updater.refresh_privileged_wrappers).
TURN_ON_COMMAND = "sudo hal0 doctor wrappers --fix"

_SYSTEMD_VERSION_RE = re.compile(r"systemd ([0-9]{1,6})(?: .*)?")

#: Above the gate's own 10 s deadline.
_REPORT_TIMEOUT_S = 20.0
_SYSTEMCTL_TIMEOUT_S = 5.0
#: Variable-name parts that mark a credential; never handed to the gate.
_SECRET_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")
#: The variables huggingface_hub reads a token from. The gate must know whether
#: one is set (a gated model answers differently when the engine has a token)
#: and never what it is: a set one reaches the gate as :data:`_TOKEN_PRESENT`.
_TOKEN_VARIABLES = ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")
_TOKEN_PRESENT = "set"
#: Settings whose names carry TOKEN but that are not credentials.
_NOT_SECRET = ("HF_TOKEN_PATH", "HF_HUB_DISABLE_IMPLICIT_TOKEN")

_NOT_INSTALLED = (
    "the start gate is not installed on this box, so the engine starts online, as before; "
    f"run `{TURN_ON_COMMAND}` to turn offline start on now (the next `hal0 update` or an "
    "installer re-run also does)"
)
#: The gate file is there and its drop-in is not: nothing runs the gate.
_DROPIN_MISSING = (
    "the start gate is installed but its drop-in is missing, so nothing runs it and the engine "
    f"starts online, as before this feature; run `{TURN_ON_COMMAND}` to put the drop-in back"
)
#: The drop-in is there and the gate file is not: only root can have caused
#: that. The drop-in's shell guard skips the gate, so nothing is checked.
_GATE_MISSING = (
    "gate not installed: the drop-in is in place but the gate file is missing, so the engine "
    "starts online with no check at all, as before this feature; "
    f"run `{TURN_ON_COMMAND}` to put the gate back"
)


#: The uid that must own the runtime directory (tests replace it).
RUNTIME_OWNER_UID = 0
_RUNTIME_REFUSED = "so every start of the engine is refused until it is made right"


def _runtime_problem() -> str | None:
    """What is wrong with the runtime directory or its one file, in a sentence; ``None`` when nothing.

    systemd-tmpfiles makes ``/run/hal0-hindsight`` (root's, mode 0755) and the
    empty ``offline.env`` in it. Read with lstat only: a directory that is
    missing, a link, not root's or writable by others, and a file that is
    missing, a link or not a regular file. Every start of the engine is refused
    while one is so, the start gate's and the drop-in's own guard alike.
    """
    fix = f"run `{TURN_ON_COMMAND}`"
    directory, file = RUNTIME_ENV_FILE.parent, RUNTIME_ENV_FILE
    try:
        dst = os.lstat(directory)
    except FileNotFoundError:
        return f"the runtime directory {directory} is missing, {_RUNTIME_REFUSED}; {fix}"
    except OSError as exc:
        return f"the runtime directory {directory} could not be checked ({exc.strerror}); {fix}"
    if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != RUNTIME_OWNER_UID or dst.st_mode & 0o022:
        return (
            f"the runtime directory {directory} is not a directory owned by root with no write "
            f"for others, {_RUNTIME_REFUSED}; {fix}"
        )
    try:
        fst = os.lstat(file)
    except FileNotFoundError:
        return f"the runtime file {file} is missing, {_RUNTIME_REFUSED}; {fix}"
    except OSError as exc:
        return f"the runtime file {file} could not be checked ({exc.strerror}); {fix}"
    if not stat.S_ISREG(fst.st_mode):
        return f"the runtime file {file} is not a regular file, {_RUNTIME_REFUSED}; {fix}"
    return None


def parse_systemd_version(text: str | None) -> int | None:
    """The integer of ``systemctl --version``'s first line (``systemd <N> ...``); ``None`` else."""
    first = (text or "").split("\n", 1)[0]
    match = _SYSTEMD_VERSION_RE.fullmatch(first)
    return int(match.group(1)) if match else None


def systemd_version() -> int | None:
    """This box's systemd version, or ``None`` when ``systemctl`` is missing or says otherwise.

    The test suite replaces this name; :func:`_read_systemd_version` is the reader.
    """
    return _read_systemd_version()


def _read_systemd_version() -> int | None:
    try:
        done = subprocess.run(
            ["systemctl", "--version"],
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_systemd_version(done.stdout) if done.returncode == 0 else None


def needs_newer_systemd(version: int | None) -> str:
    """The line for a box whose systemd is too old (or unreadable) for the drop-in."""
    if version is not None:
        running = f"this box runs systemd {version}"
    else:
        running = "this box's systemd version could not be read"
    return (
        f"offline start needs systemd {MIN_SYSTEMD} or newer ({running}), so the engine "
        "starts online, as before"
    )


def gate_path() -> Path:
    """Where the installer and ``hal0 update`` put the gate (``/usr/lib/hal0/bin``)."""
    from hal0.system import seam_check

    return Path(seam_check.SEAM_BIN_DIR) / GATE_NAME


# ── what the host says (test seams) ─────────────────────────────────────────


def _unit_env() -> dict[str, str]:
    """The unit's merged ``Environment=`` as systemd parsed it, read fresh."""
    extraction_env._invalidate_unit_env_cache()
    return dict(extraction_env.hindsight_unit_env())


def _unit_facts() -> dict[str, Any]:
    """``ActiveState``, ``WorkingDirectory`` and the ``EnvironmentFiles`` of the unit."""
    facts: dict[str, Any] = {"ActiveState": None, "WorkingDirectory": None, "EnvironmentFiles": []}
    try:
        done = subprocess.run(
            [
                "systemctl",
                "show",
                extraction_env.SERVICE,
                "-p",
                "ActiveState",
                "-p",
                "WorkingDirectory",
                "-p",
                "EnvironmentFiles",
            ],
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return facts
    if done.returncode != 0:
        return facts
    for line in (done.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "EnvironmentFiles":
            # "/etc/hal0/hindsight-llm.env (ignore_errors=yes)"
            path = value.rsplit(" (", 1)[0].strip()
            if path:
                facts["EnvironmentFiles"].append(path)
        elif key in ("ActiveState", "WorkingDirectory"):
            facts[key] = value.strip() or None
    return facts


def _run_gate(gate: Path, env: dict[str, str], cwd: str) -> dict[str, Any]:
    """The gate's ``--report`` decision; ``{"outcome": "error", ...}`` when it gave none."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", str(gate), "--report"],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_REPORT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"outcome": "error", "reason": f"the gate could not be run ({type(exc).__name__})"}
    try:
        decision = json.loads((done.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        decision = None
    if done.returncode != 0 or not isinstance(decision, dict):
        tail = " ".join((done.stderr or "").split())[-300:]
        return {
            "outcome": "error",
            "reason": f"the gate exited {done.returncode}" + (f": {tail}" if tail else ""),
        }
    return decision


# ── the report ──────────────────────────────────────────────────────────────


def _engine_env(facts: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """The environment systemd would give the engine, credentials left out, and any caveats."""
    env = _unit_env()
    caveats: list[str] = []
    for name in facts.get("EnvironmentFiles") or []:
        path = Path(name)
        if path == RUNTIME_ENV_FILE:
            continue  # the gate's own file: the next start removes it before it decides
        if not path.exists():
            continue
        if not os.access(path, os.R_OK):
            caveats.append(
                f"{path} cannot be read from this account, so a model it might set is not "
                f"counted; run `{OFFLINE_CHECK_COMMAND}`"
            )
            continue
        # EnvironmentFile= beats Environment=, as systemd applies them.
        env.update(extraction_env._read_env_file(path))
    clean = {
        k: v
        for k, v in env.items()
        if k in _NOT_SECRET or not any(p in k.upper() for p in _SECRET_PARTS)
    }
    for name in _TOKEN_VARIABLES:
        if (env.get(name) or "").strip():
            clean[name] = _TOKEN_PRESENT
    return clean, caveats


def report() -> dict[str, Any]:
    """What the next start does and why. Reads only; never raises for a box it cannot read.

    ``state`` is ``offline``, ``online``, ``refuse``, ``cannot_tell`` (online,
    as before; ``item`` names what), ``not_installed`` (no gate or no drop-in:
    online, as before) or ``error``. ``loud`` is :data:`LOUD` when the engine
    is running and a model's snapshot is incomplete now. ``line`` is
    :func:`describe`'s sentence.
    """
    result: dict[str, Any] = {
        "state": "not_installed",
        "reason": "",
        "item": None,
        "models": [],
        "engine_active": None,
        "loud": None,
        "caveats": [],
        "runtime_problem": None,
    }
    gate = gate_path()
    if GATE_DROPIN_PATH.is_file():
        # Only a box whose drop-in uses the directory has a reason to look at it.
        result["runtime_problem"] = _runtime_problem()
    if not gate.is_file() and GATE_DROPIN_PATH.is_file():
        result["state"] = "gate_missing"
        result["reason"] = _GATE_MISSING
        result["line"] = describe(result)
        return result
    if not gate.is_file() or not GATE_DROPIN_PATH.is_file():
        version = systemd_version()
        if version is None or version < MIN_SYSTEMD:
            result["reason"] = needs_newer_systemd(version)
        elif gate.is_file():
            result["reason"] = _DROPIN_MISSING
        result["line"] = describe(result)
        return result
    facts = _unit_facts()
    result["engine_active"] = facts.get("ActiveState") == "active"
    env, caveats = _engine_env(facts)
    result["caveats"] = caveats
    cwd = facts.get("WorkingDirectory") or "/"
    if not Path(cwd).is_dir():
        decision: dict[str, Any] = {
            "outcome": "error",
            "reason": f"the engine's working directory {cwd} is missing",
        }
    else:
        # hal0 does not trust the gate's text: it carries names from the cache.
        decision = _sanitised(_run_gate(gate, env, cwd))  # type: ignore[assignment]
    result["state"] = str(decision.get("outcome") or "error")
    result["reason"] = str(decision.get("reason") or "")
    result["item"] = decision.get("item")
    models = decision.get("models")
    result["models"] = models if isinstance(models, list) else []
    if result["engine_active"]:
        roles = {
            m.get("role") for m in result["models"] if isinstance(m, dict) and m.get("missing")
        }
        lines = []
        if "embedder" in roles:
            lines.append(LOUD)
        if "reranker" in roles:
            lines.append(LOUD_RERANKER)
        result["loud"] = " ".join(lines) or None
    result["line"] = describe(result)
    return result


def escape_controls(text: object) -> str:
    """``text`` with every C0 control, DEL and C1 control escaped as ``\\xNN``.

    The same rule as the gate's own ``clean``; applied again here because
    what the gate returns names files from a cache another account writes,
    and it is printed on root's terminal.
    """
    return "".join(
        f"\\x{ord(ch):02x}" if ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F else ch for ch in str(text)
    )


def _sanitised(value: object) -> object:
    if isinstance(value, str):
        return escape_controls(value)
    if isinstance(value, dict):
        return {escape_controls(k): _sanitised(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitised(v) for v in value]
    return value


def describe(result: dict[str, Any]) -> str:
    """One sentence for a person: what the next start does, and why. Never a control character."""
    return escape_controls(_describe(result))


def _describe(result: dict[str, Any]) -> str:
    state = result.get("state")
    reason = str(result.get("reason") or "")
    if state == "not_installed":
        line = reason or _NOT_INSTALLED
    elif state == "gate_missing":
        line = reason or _GATE_MISSING
    elif state == "offline":
        line = f"next start: offline ({reason})"
    elif state == "online":
        line = f"next start: online ({reason})"
    elif state == "refuse":
        line = f"next start: refused ({reason})"
    elif state == "cannot_tell":
        line = f"next start: online, because the gate cannot tell: {reason}"
    else:
        line = f"could not tell what the next start does: {reason or 'no answer from the gate'}"
    caveats = result.get("caveats") or []
    if caveats:
        line += "; " + "; ".join(str(c) for c in caveats)
    if result.get("runtime_problem"):
        line += "; " + str(result["runtime_problem"])
    return line


__all__ = [
    "GATE_DROPIN_PATH",
    "GATE_NAME",
    "LOUD",
    "LOUD_RERANKER",
    "OFFLINE_CHECK_COMMAND",
    "RUNTIME_ENV_FILE",
    "describe",
    "gate_path",
    "report",
]
