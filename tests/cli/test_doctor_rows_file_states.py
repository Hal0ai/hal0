"""Every doctor row that reads Hermes's config.yaml through agent_files (#4179).

Six states of the file each row reads: absent, not readable (a directory on
the way this account cannot open), a symlink, over the 256 KiB cap, content
the loader refuses (an alias bomb), and YAML that does not parse. Absent
passes; not readable warns with the hint to re-run as another account; the
other four warn, and a parse error is reported without quoting the file. None
of the last five is ever a pass, and no row raises.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from hal0.agents import agent_files as af
from hal0.cli import doctor_all as da
from hal0.cli.doctor_verify import Check

BOMB = "a0: &a0 [x, x, x, x, x, x, x, x, x]\n" + "".join(
    f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]\n" for i in range(1, 10)
)
GOOD = (
    "model:\n  default: m\n  base_url: http://127.0.0.1:8080/v1\nmcp_servers: {}\n"
    "gateway:\n  standalone: true\n"
)
STATES = [
    "absent",
    "not readable",
    "file not readable",
    "link",
    "directory",
    "over cap",
    "refused content",
    "not valid YAML",
    "a list",
    "a scalar",
    "false",
]
WRONG_SHAPE = {"a list": "- a\n- b\n", "a scalar": "just text\n", "false": "false\n"}
#: Not valid YAML; the second line is what must never reach a doctor detail.
BROKEN = "model:\n  secret_line: [1, 2\n"
REFUSED_REASON = {
    "link": "a symlink",
    "over cap": f"larger than {af.CONFIG_CAP} bytes",
    "refused content": f"more than {af.YAML_NODE_BUDGET} nodes",
    "directory": "not a regular file",
    **dict.fromkeys(WRONG_SHAPE, af.NOT_A_MAPPING),
}
SUDO_HINTS = ("sudo hal0 doctor all", "as hal0 or root")


def _place(state: str, tmp_path: Path, rel: str) -> tuple[Path, Path, Path]:
    """``(home, file, locked)``: ``locked`` is the directory made unreadable."""
    home = tmp_path / "home"
    f = home / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    if state == "link":
        real = tmp_path / "real.yaml"
        real.write_text(GOOD, encoding="utf-8")
        f.symlink_to(real)
    elif state == "over cap":
        f.write_text("a: " + "x" * (af.CONFIG_CAP + 10) + "\n", encoding="utf-8")
    elif state == "refused content":
        f.write_text(BOMB, encoding="utf-8")
    elif state == "not valid YAML":
        f.write_text(BROKEN, encoding="utf-8")
    elif state in ("not readable", "file not readable"):
        f.write_text(GOOD, encoding="utf-8")
    elif state == "directory":
        f.mkdir()
    elif state in WRONG_SHAPE:
        f.write_text(WRONG_SHAPE[state], encoding="utf-8")
    return home, f, (f if state == "file not readable" else f.parent)


ROOT_ROWS: dict[str, Callable[[Path, Path], Check]] = {
    "hermes_mcp_auth": lambda home, f: da.check_hermes_mcp_config_auth(
        auth={"auth_required": True}, config_path=f
    ),
    "hermes_anchor_window": lambda home, f: da.check_hermes_anchor_window(
        config_path=f, fetch=lambda *a: (None, []), venv_python=home / "py"
    ),
    "hermes_model_choice": lambda home, f: da.check_hermes_model_choice(
        config_path=f, route_ready=lambda *a: True
    ),
    "hermes_command_approvals": lambda home, f: da.check_hermes_command_approvals(
        config_path=f,
        status_fn=lambda: {"effective": "manual", "source": "seed", "rendered": None},
    ),
    "hermes_default_memory": lambda home, f: da.check_hermes_default_memory(home=home),
    "hermes_config_files": lambda home, f: da.check_hermes_config_files(hermes_home=home),
    "hermes-api": lambda home, f: da.check_hermes_api_upstreams(
        home=home,
        probe=lambda u: 200,
        http_get=lambda u, h: (200, {"data": []}),
        upstreams_payload=[],
        gateway_expected=lambda: True,
    ),
}

PROFILE_ROWS: dict[str, Callable[[Path, Path], Check]] = {
    "hermes_profiles_mcp": lambda home, f: da.check_hermes_profiles_mcp(
        auth={"auth_required": True}, home=home
    ),
    "hermes_brain_memory": lambda home, f: da.check_hermes_brain_memory(home=home),
    "hermes_config_files": lambda home, f: da.check_hermes_config_files(hermes_home=home),
    "hermes-gateway-unit": lambda home, f: _gateway_row(home),
}


def _gateway_row(home: Path) -> Check:
    """The gateway row with the default unit present and a root config, so it
    reaches the profiles; a standalone profile's own unit is present too."""
    if not (home / "config.yaml").exists():
        (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    for unit in ("hermes-gateway.service", "hermes-gateway-coder.service"):
        (home / unit).write_text("[Unit]\n", encoding="utf-8")
    return da.check_hermes_gateway_unit(
        home=home, unit_path=home / "hermes-gateway.service", proc=home / "proc"
    )


def _run(check: Callable[[Path, Path], Check], state: str, tmp_path: Path, rel: str) -> Check:
    home, f, locked = _place(state, tmp_path, rel)
    if state == "absent":
        return check(home, f)
    if state in ("not readable", "file not readable"):
        locked.chmod(0)
    try:
        return check(home, f)
    finally:
        locked.chmod(0o755 if locked.is_dir() or state == "not readable" else 0o644)


def _assert_state(row: Check, state: str) -> None:
    if state == "absent":
        assert row.status == "pass", row.detail
        return
    assert row.status in ("warn", "fail"), (state, row.status, row.detail)
    if state in ("not readable", "file not readable"):
        assert any(h in row.detail for h in SUDO_HINTS), row.detail
    elif state == "not valid YAML":
        assert row.status == "warn", row.detail
        assert "secret_line" not in row.detail and "[1, 2" not in row.detail, row.detail
    elif state in WRONG_SHAPE:
        assert row.status == "warn" and af.NOT_A_MAPPING in row.detail, row.detail
    else:
        assert REFUSED_REASON[state] in row.detail or "refused" in row.detail, row.detail


@pytest.fixture(autouse=True)
def _needs_permissions() -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads any directory; the not-readable state needs another account")


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", list(ROOT_ROWS))
def test_root_config_rows(key: str, state: str, tmp_path: Path) -> None:
    _assert_state(_run(ROOT_ROWS[key], state, tmp_path, "config.yaml"), state)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", list(PROFILE_ROWS))
def test_profile_config_rows(key: str, state: str, tmp_path: Path) -> None:
    rel = (
        "profiles/hal0-brain/config.yaml"
        if key == "hermes_brain_memory"
        else ("profiles/coder/config.yaml")
    )
    row = _run(PROFILE_ROWS[key], state, tmp_path, rel)
    if key == "hermes_profiles_mcp" and state == "absent":
        assert row.status != "fail"  # an empty profile is reported, not an error
        return
    _assert_state(row, state)


def test_hermes_api_warns_on_a_config_that_is_not_valid_yaml(tmp_path: Path) -> None:
    home, f, _ = _place("absent", tmp_path, "config.yaml")
    f.write_text("a: [1, 2\n", encoding="utf-8")
    row = ROOT_ROWS["hermes-api"](home, f)
    assert row.status == "warn" and "is not valid YAML (ParserError at line" in row.detail


@pytest.mark.parametrize(
    "row",
    [
        lambda f: da.check_hermes_model_choice(config_path=f, route_ready=lambda *a: True),
        lambda f: da.check_hermes_mcp_config_auth(auth={"auth_required": True}, config_path=f),
        lambda f: da.check_hermes_anchor_window(
            config_path=f, fetch=lambda *a: (None, []), venv_python=f.parent / "py"
        ),
        lambda f: da.check_hermes_default_memory(home=f.parent),
    ],
    ids=["model_choice", "mcp_auth", "anchor_window", "default_memory"],
)
def test_a_yaml_error_in_a_detail_gives_type_and_position_never_file_text(
    row: Callable[[Path], Check], tmp_path: Path
) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("model:\n  api_key: sk-hidden-value: [1, 2\n", encoding="utf-8")
    detail = row(f).detail
    assert "Error at line " in detail
    assert "sk-hidden-value" not in detail and "api_key" not in detail and "^" not in detail


@pytest.mark.parametrize(
    "key",
    ["hermes_profiles_mcp", "hermes_brain_memory", "hermes_config_files", "hermes-gateway-unit"],
)
def test_a_linked_profile_directory_is_named_not_followed(key: str, tmp_path: Path) -> None:
    name = "hal0-brain" if key == "hermes_brain_memory" else "coder"
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "config.yaml").write_text(GOOD, encoding="utf-8")
    (home / "profiles" / name).symlink_to(target, target_is_directory=True)
    row = PROFILE_ROWS[key](home, home / "profiles" / name / "config.yaml")
    assert row.status in ("warn", "fail"), row.detail
    assert "link" in row.detail and "sudo hal0 doctor all" not in row.detail, row.detail


def test_a_linked_home_is_refused_without_a_sudo_hint(tmp_path: Path) -> None:
    real = tmp_path / "real-home"
    real.mkdir()
    (real / "config.yaml").write_text(GOOD, encoding="utf-8")
    home = tmp_path / "home"
    home.symlink_to(real, target_is_directory=True)
    row = da.check_hermes_config_files(hermes_home=home)
    assert row.status == "warn"
    assert "is refused (a link)" in row.detail and "sudo hal0 doctor all" not in row.detail


def test_a_linked_home_is_refused_by_the_gateway_unit_row(tmp_path: Path) -> None:
    """A standalone profile behind a linked home is not reported as fine."""
    real = tmp_path / "real-home"
    (real / "profiles" / "coder").mkdir(parents=True)
    (real / "config.yaml").write_text("model: x\n", encoding="utf-8")
    (real / "profiles" / "coder" / "config.yaml").write_text(
        "gateway:\n  standalone: true\n", encoding="utf-8"
    )
    units = tmp_path / "units"
    units.mkdir()
    (units / "hermes-gateway.service").write_text("[Unit]\n", encoding="utf-8")
    home = tmp_path / "home"
    home.symlink_to(real, target_is_directory=True)
    row = da.check_hermes_gateway_unit(
        home=home, unit_path=units / "hermes-gateway.service", proc=tmp_path / "proc"
    )
    assert row.status == "warn", row.detail
    assert f"{home} is refused (a link)" in row.detail
    assert "no unmanaged gateway" not in row.detail
    assert "sudo hal0 doctor all" not in row.detail


def test_a_linked_home_is_named_by_the_brain_memory_row(tmp_path: Path) -> None:
    real = tmp_path / "real-home"
    (real / "profiles" / "hal0-brain").mkdir(parents=True)
    (real / "profiles" / "hal0-brain" / "config.yaml").write_text(GOOD, encoding="utf-8")
    home = tmp_path / "home"
    home.symlink_to(real, target_is_directory=True)
    row = da.check_hermes_brain_memory(home=home)
    assert row.status == "warn", row.detail
    assert f"{home} is refused (a link)" in row.detail
    assert "profiles/hal0-brain is refused" not in row.detail
