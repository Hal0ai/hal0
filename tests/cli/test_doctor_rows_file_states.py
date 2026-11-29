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
GOOD = "model:\n  default: m\n  base_url: http://127.0.0.1:8080/v1\nmcp_servers: {}\n"
STATES = ["absent", "not readable", "link", "over cap", "refused content", "not valid YAML"]
#: Not valid YAML; the second line is what must never reach a doctor detail.
BROKEN = "model:\n  secret_line: [1, 2\n"
REFUSED_REASON = {
    "link": "a symlink",
    "over cap": f"larger than {af.CONFIG_CAP} bytes",
    "refused content": f"more than {af.YAML_NODE_BUDGET} nodes",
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
    elif state == "not readable":
        f.write_text(GOOD, encoding="utf-8")
    return home, f, f.parent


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
}


def _run(check: Callable[[Path, Path], Check], state: str, tmp_path: Path, rel: str) -> Check:
    home, f, locked = _place(state, tmp_path, rel)
    if state == "absent":
        return check(home, f)
    if state == "not readable":
        locked.chmod(0)
    try:
        return check(home, f)
    finally:
        locked.chmod(0o755)


def _assert_state(row: Check, state: str) -> None:
    if state == "absent":
        assert row.status == "pass", row.detail
        return
    assert row.status in ("warn", "fail"), (state, row.status, row.detail)
    if state == "not readable":
        assert any(h in row.detail for h in SUDO_HINTS), row.detail
    elif state == "not valid YAML":
        assert row.status == "warn", row.detail
        assert "secret_line" not in row.detail and "[1, 2" not in row.detail, row.detail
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
