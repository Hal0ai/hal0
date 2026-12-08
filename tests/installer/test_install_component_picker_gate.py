"""installer/install.sh's interactive component checklist call site.

The block is inline in install.sh, so it is sliced out by its banner and run
under real bash with ``ui_component_picker`` stubbed. The stub records that it
was called and the rows it was given, and answers from ``PICKER_ANSWER``
(``id=on|off|unavailable`` pairs; unlisted rows keep their default). One test
at the end runs the real widget from installer/lib/ui.sh through the same call
site, with keystrokes read from a file via ``UI_TTY_IN``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

_INSTALL_SH = Path(__file__).resolve().parents[2] / "installer" / "install.sh"
_START = "# ── Components: interactive checklist ──"
_END = "# ── Hermes terminal tool: explicit opt-in, DEFAULTS OFF"


def _interactive_slice() -> str:
    """The real ``_interactive`` from install.sh, with only the tty probe swapped for $TTY."""
    text = _INSTALL_SH.read_text(encoding="utf-8")
    head = text.index("_interactive() {")
    fn = text[head : text.index("\n}\n", head) + 3]
    probe = "[[ -t 0 ]] && [[ -r /dev/tty ]]"
    assert probe in fn
    return fn.replace(probe, '[[ "${TTY:-0}" == "1" ]]') + "\n"


_STUBS = r"""
info() { printf 'INFO: %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*"; }
ui_component_picker() {
    local -n _rows="$1" _res="$2"
    : >"$PICKER_CALLED"
    local row id def
    for row in "${_rows[@]}"; do
        printf 'ROW\t%s\n' "$row" >>"$PICKER_CALLED"
        IFS=$'\t' read -r id _ _ def _ <<<"$row"
        _res["$id"]="$def"
    done
    local kv
    for kv in ${PICKER_ANSWER:-}; do _res["${kv%%=*}"]="${kv#*=}"; done
}
"""


@dataclass
class Result:
    picker_called: bool
    env: dict[str, str]
    rows: dict[str, str] = field(default_factory=dict)  # id -> reason
    defaults: dict[str, str] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    proc: subprocess.CompletedProcess[str] | None = None


@pytest.fixture(scope="module")
def block() -> str:
    text = _INSTALL_SH.read_text(encoding="utf-8")
    head = text.index(_START)
    return text[head : text.index(_END, head)]


@pytest.fixture
def run_block(tmp_path: Path, block: str):
    def run(
        env: dict[str, str] | None = None,
        *,
        tty: bool = False,
        answer: str = "",
        npm: bool = True,
        podman: bool = True,
        plan: str = "img\tdesc\t1",
    ) -> Result:
        bindir = tmp_path / "bin"
        venv_bin = tmp_path / "venv" / "bin"
        if bindir.exists():
            shutil.rmtree(bindir)
        bindir.mkdir()
        # Only the tools the fragment needs; the host's podman/npm never leak in.
        for tool in ("env", "grep", "sed"):
            (bindir / tool).symlink_to(shutil.which(tool) or f"/usr/bin/{tool}")
        venv_bin.mkdir(parents=True, exist_ok=True)
        if npm:
            (bindir / "npm").write_text("#!/bin/sh\nexit 0\n")
        if podman:
            (bindir / "podman").write_text("#!/bin/sh\nexit 0\n")
        for f in ("npm", "podman"):
            if (bindir / f).exists():
                (bindir / f).chmod(0o755)
        py = venv_bin / "python"
        py.write_text(f"#!/bin/sh\nprintf '%b' '{plan}'\n")
        py.chmod(0o755)
        called = tmp_path / "called"
        called.unlink(missing_ok=True)
        script = tmp_path / "block.sh"
        script.write_text(
            "set -euo pipefail\n"
            + _interactive_slice()
            + _STUBS
            + f'VENV_DIR="{tmp_path / "venv"}"\n'
            + 'DEV_MODE="${DEV_MODE:-0}"; NO_START="${NO_START:-0}"\n'
            + 'IS_UPGRADE="${IS_UPGRADE:-0}"; COMPONENT_FLAG_GIVEN="${COMPONENT_FLAG_GIVEN:-0}"\n'
            + 'HINDSIGHT_UNAVAILABLE_REASON="${HINDSIGHT_UNAVAILABLE_REASON:-}"\n'
            + block
            + '\nenv | grep ^HAL0_ | sed "s/^/ENV /" || true\n'
            + 'for k in "${!COMPONENT_STATES[@]}"; do printf "STATE\\t%s\\t%s\\n" "$k" "${COMPONENT_STATES[$k]}"; done\n',
            encoding="utf-8",
        )
        proc = subprocess.run(
            [shutil.which("bash") or "/bin/bash", str(script)],
            capture_output=True,
            text=True,
            env={
                "PATH": str(bindir),
                "PICKER_CALLED": str(called),
                "PICKER_ANSWER": answer,
                "TTY": "1" if tty else "0",
                **(env or {}),
            },
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        res = Result(picker_called=called.exists(), env={}, proc=proc)
        for line in proc.stdout.splitlines():
            if m := re.match(r"ENV (HAL0_\w+)=(.*)", line):
                res.env[m[1]] = m[2]
            elif line.startswith("STATE\t"):
                _, k, v = line.split("\t", 2)
                res.states[k] = v
        if res.picker_called:
            for line in called.read_text().splitlines():
                if line.startswith("ROW\t"):
                    parts = line.split("\t")
                    res.rows[parts[1]] = parts[5] if len(parts) > 5 else ""
                    res.defaults[parts[1]] = parts[4]
        return res

    return run


def test_non_interactive_never_calls_picker(run_block) -> None:
    # tty=True: only HAL0_NONINTERACTIVE=1 may be what keeps the picker away.
    assert run_block(tty=True).picker_called is True
    r = run_block(env={"HAL0_NONINTERACTIVE": "1"}, tty=True)
    assert r.picker_called is False and r.env == {"HAL0_NONINTERACTIVE": "1"}


def test_any_component_flag_suppresses_picker(run_block) -> None:
    assert run_block(env={"COMPONENT_FLAG_GIVEN": "1"}, tty=True).picker_called is False


@pytest.mark.parametrize("env", [{"DEV_MODE": "1"}, {"NO_START": "1"}, {"IS_UPGRADE": "1"}])
def test_dev_nostart_upgrade_skip_picker(run_block, env) -> None:
    assert run_block(env=env, tty=True).picker_called is False


def test_picker_off_rows_export_knobs(run_block) -> None:
    r = run_block(
        tty=True,
        answer="openwebui=off hermes=off hindsight=on brain=off comfyui=off",
    )
    assert r.env["HAL0_SKIP_OPENWEBUI"] == "1" and r.env["HAL0_SKIP_HERMES"] == "1"
    assert r.env["HAL0_IMAGE_MODELS"] == "none" and r.env["HAL0_SKIP_BRAIN_MODEL"] == "1"
    assert "HAL0_SKIP_HINDSIGHT" not in r.env


def test_unavailable_rows_are_passed_with_reason(run_block) -> None:
    r = run_block(
        tty=True,
        env={"HINDSIGHT_UNAVAILABLE_REASON": "no usable Python 3.11-3.14"},
        npm=False,
        podman=False,
        plan="none\\tno GPU",
    )
    assert r.rows["hindsight"] == "no usable Python 3.11-3.14"
    assert r.rows["openwebui"] == "needs podman"
    assert r.rows["comfyui"] == "no GPU"
    assert r.rows["hermes"] == "" and r.rows["brain"] == ""


def test_empty_image_plan_is_unavailable(run_block) -> None:
    r = run_block(tty=True, plan="")
    assert r.rows["comfyui"] == "image models cannot be planned on this box"


def test_component_states_recorded(run_block) -> None:
    r = run_block(tty=True, answer="hermes=off")
    assert r.states["hermes"] == "skipped" and r.states["openwebui"] == "selected"


def test_unavailable_answer_recorded_with_reason(run_block) -> None:
    r = run_block(tty=True, answer="openwebui=unavailable", podman=False)
    assert r.states["openwebui"] == "unavailable:needs podman"
    assert r.env["HAL0_SKIP_OPENWEBUI"] == "1"


def test_headless_states_come_from_environment(run_block) -> None:
    r = run_block(env={"HAL0_SKIP_BRAIN_MODEL": "1"})
    assert r.picker_called is False
    assert r.states["brain"] == "skipped"
    assert r.states["comfyui"] == "selected"
    r2 = run_block(env={"HAL0_SKIP_HERMES": "1"})
    assert r2.states["hermes"] == "skipped"


def test_skip_setup_marks_brain_and_comfyui_unavailable(run_block) -> None:
    r = run_block(tty=True, env={"HAL0_SKIP_SETUP": "1"})
    assert r.rows["brain"] == "HAL0_SKIP_SETUP=1"
    assert r.rows["comfyui"] == "HAL0_SKIP_SETUP=1"
    assert r.rows["hermes"] == "" and r.rows["openwebui"] == ""
    assert r.states["brain"] == "unavailable:HAL0_SKIP_SETUP=1"
    assert r.states["comfyui"] == "unavailable:HAL0_SKIP_SETUP=1"
    assert r.states["hermes"] == "selected"


def test_skip_setup_unavailable_answer_exports_skips(run_block) -> None:
    r = run_block(
        tty=True, env={"HAL0_SKIP_SETUP": "1"}, answer="brain=unavailable comfyui=unavailable"
    )
    assert r.env["HAL0_SKIP_BRAIN_MODEL"] == "1" and r.env["HAL0_IMAGE_MODELS"] == "none"
    assert r.states["brain"] == "unavailable:HAL0_SKIP_SETUP=1"


def test_skip_setup_headless_states_unavailable(run_block) -> None:
    r = run_block(env={"HAL0_SKIP_SETUP": "1"})
    assert r.picker_called is False
    assert r.states["brain"] == "unavailable:HAL0_SKIP_SETUP=1"
    assert r.states["comfyui"] == "unavailable:HAL0_SKIP_SETUP=1"


@pytest.mark.parametrize(
    ("env", "row"),
    [
        ({"HAL0_SKIP_OPENWEBUI": "1"}, "openwebui"),
        ({"HAL0_IMAGE_MODELS": "none"}, "comfyui"),
        ({"HAL0_IMAGE_MODELS": "0"}, "comfyui"),
        ({"HAL0_SKIP_HERMES": "1"}, "hermes"),
        ({"HAL0_SKIP_HINDSIGHT": "1"}, "hindsight"),
        ({"HAL0_SKIP_BRAIN_MODEL": "1"}, "brain"),
    ],
)
def test_env_skip_knobs_make_row_default_off(run_block, env, row) -> None:
    r = run_block(tty=True, env=env)
    assert r.defaults[row] == "off"
    assert all(v == "on" for k, v in r.defaults.items() if k != row)


def test_default_row_defaults(run_block) -> None:
    r = run_block(tty=True)
    assert r.defaults == {
        "openwebui": "on",
        "comfyui": "on",
        "hermes": "on",
        "hindsight": "on",
        "brain": "on",
    }


_TEXT = _INSTALL_SH.read_text(encoding="utf-8")


def _capture_lines() -> str:
    m = re.search(r"^IS_UPGRADE=0\n\[\[.*IS_UPGRADE=1\n", _TEXT, re.M)
    assert m, "IS_UPGRADE capture not found"
    return m.group(0)


def _is_upgrade(current_link: str) -> str:
    out = subprocess.run(
        [
            shutil.which("bash") or "/bin/bash",
            "-c",
            f'set -euo pipefail\nCURRENT_LINK="$1"\n{_capture_lines()}echo "$IS_UPGRADE"',
            "x",
            current_link,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def test_is_upgrade_capture(tmp_path: Path) -> None:
    assert _is_upgrade(str(tmp_path)) == "1"
    assert _is_upgrade(str(tmp_path / "missing")) == "0"
    assert _is_upgrade("") == "0"
    dangling = tmp_path / "current"
    dangling.symlink_to(tmp_path / "gone")
    assert _is_upgrade(str(dangling)) == "1"


def test_is_upgrade_captured_before_filesystem_layout() -> None:
    assert _TEXT.index("IS_UPGRADE=0\n") < _TEXT.index('ui_step "Filesystem layout"')
    assert _TEXT.index("IS_UPGRADE=0\n") < _TEXT.index('ui_step "System user"')


# ── The picker answer wins over env knobs; the chosen set is logged ─────────


@pytest.mark.parametrize(
    ("env", "row", "gone"),
    [
        ({"HAL0_SKIP_OPENWEBUI": "1"}, "openwebui", ["HAL0_SKIP_OPENWEBUI"]),
        ({"HAL0_IMAGE_MODELS": "none"}, "comfyui", ["HAL0_IMAGE_MODELS"]),
        ({"HAL0_IMAGE_MODELS": "0"}, "comfyui", ["HAL0_IMAGE_MODELS"]),
        ({"HAL0_SKIP_HERMES": "1"}, "hermes", ["HAL0_SKIP_HERMES"]),
        ({"HAL0_SKIP_HINDSIGHT": "1"}, "hindsight", ["HAL0_SKIP_HINDSIGHT"]),
        ({"HAL0_SKIP_BRAIN_MODEL": "1"}, "brain", ["HAL0_SKIP_BRAIN_MODEL"]),
    ],
)
def test_row_toggled_on_clears_its_env_knob(run_block, env, row, gone) -> None:
    r = run_block(tty=True, env=env, answer=f"{row}=on")
    for knob in gone:
        assert knob not in r.env, r.env
    assert r.states[row] == "selected"


def test_comfyui_on_keeps_a_real_image_models_choice(run_block) -> None:
    r = run_block(tty=True, env={"HAL0_IMAGE_MODELS": "recommended"}, answer="comfyui=on")
    assert r.env["HAL0_IMAGE_MODELS"] == "recommended"


def test_chosen_set_is_logged(run_block) -> None:
    r = run_block(tty=True, answer="hermes=off")
    assert r.proc is not None
    assert (
        "INFO: Components: openwebui on, comfyui on, hermes off, hindsight on, brain on"
        in r.proc.stdout
    )


def test_real_widget_through_call_site_hermes_off(tmp_path: Path, block: str) -> None:
    """p, Hermes off (row 3), Hindsight off (row 4), Enter: the real widget, real call site."""
    ui_sh = _INSTALL_SH.parent / "lib" / "ui.sh"
    bindir = tmp_path / "rbin"
    bindir.mkdir()
    for tool in ("env", "grep", "sed"):
        (bindir / tool).symlink_to(shutil.which(tool) or f"/usr/bin/{tool}")
    for tool in ("npm", "podman"):
        (bindir / tool).write_text("#!/bin/sh\nexit 0\n")
        (bindir / tool).chmod(0o755)
    venv_bin = tmp_path / "rvenv" / "bin"
    venv_bin.mkdir(parents=True)
    py = venv_bin / "python"
    py.write_text("#!/bin/sh\nprintf 'img\\tdesc\\t1'\n")
    py.chmod(0o755)
    keys = tmp_path / "keys"
    keys.write_bytes(b"p\n3\n4\n\n")
    out = tmp_path / "tty-out"
    script = tmp_path / "real.sh"
    script.write_text(
        "set -euo pipefail\n"
        f'source "{ui_sh}"\n'
        "UI_PLAIN=1; HAL0_PLAIN=1\n"
        'info() { printf "INFO: %s\\n" "$*"; }\n'
        'warn() { printf "WARN: %s\\n" "$*"; }\n'
        + _interactive_slice()
        + f'VENV_DIR="{tmp_path / "rvenv"}"\n'
        + "DEV_MODE=0; NO_START=0; IS_UPGRADE=0; COMPONENT_FLAG_GIVEN=0\n"
        + 'HINDSIGHT_UNAVAILABLE_REASON=""\n'
        + block
        + '\nenv | grep ^HAL0_ | sed "s/^/ENV /" || true\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [shutil.which("bash") or "/bin/bash", str(script)],
        capture_output=True,
        text=True,
        env={
            "PATH": str(bindir),
            "TTY": "1",
            "UI_TTY_IN": str(keys),
            "UI_TTY_OUT": str(out),
            "TERM": "dumb",
        },
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    knobs = dict(re.findall(r"^ENV (HAL0_\w+)=(.*)$", proc.stdout, re.M))
    assert knobs.get("HAL0_SKIP_HERMES") == "1"
    assert knobs.get("HAL0_SKIP_HINDSIGHT") == "1"
    assert "HAL0_SKIP_OPENWEBUI" not in knobs and "HAL0_SKIP_BRAIN_MODEL" not in knobs
    assert "hermes off, hindsight off" in proc.stdout


# ── Skip lines name their later-install command ─────────────────────────────


def _skip_line(start: str, stop: str, env: dict[str, str]) -> str:
    text = _INSTALL_SH.read_text(encoding="utf-8")
    prefix, _, start = start.rpartition("\n")
    head = text.index(start)
    frag = prefix + "\n" + text[head : text.index(stop, head)] + "\nelse\n    echo ELSE\nfi\n"
    proc = subprocess.run(
        [
            shutil.which("bash") or "/bin/bash",
            "-c",
            'set -euo pipefail\ninfo() { printf "INFO: %s\\n" "$*"; }\nDEV_MODE=0; NO_START=0\n'
            + frag,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_brain_skip_line_names_later_install() -> None:
    out = _skip_line(
        'if [[ "${DEV_MODE}" -eq 1 ]]; then\n    info "dev mode — skipping the brain model pull',
        "\nelse\n",
        {"HAL0_SKIP_BRAIN_MODEL": "1"},
    )
    assert "Skipping the brain model pull" in out
    assert "Pull one later with 'hal0 model pull <id>' or from the dashboard." in out


def test_comfyui_skip_line_names_later_install() -> None:
    out = _skip_line(
        "if false; then :\n"
        + 'elif [[ "${HAL0_SKIP_SETUP:-0}" == "1" || "${HAL0_IMAGE_MODELS:-}" == "none"',
        '\nelif [[ "${NO_START}" -eq 1 ]]',
        {"HAL0_IMAGE_MODELS": "none"},
    )
    assert "Skipping the starter image models" in out
    assert "Install one later with 'hal0 comfyui models install <id>' or from the dashboard." in out
