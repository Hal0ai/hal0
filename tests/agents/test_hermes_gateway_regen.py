"""Root-side gateway unit regeneration for ``hal0-update hermes-gateway`` (ADR-0034 d6).

The unit is rendered by hal0, never by Hermes: root must not execute the
hal0-owned Hermes release. These tests pin the render against the normalised
upstream v0.22.2 unit, the validation that refuses a unit that could run as
root, and the guard matrix that keeps a gateway's enabled/active state exactly
as it was.
"""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hal0.agents import hermes_gateway_regen as regen
from hal0.agents import hermes_gateway_unit as gu

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "hermes"
UID = 998  # the uid the v0.22.2 fixture was generated with


@pytest.fixture(autouse=True)
def _chown(monkeypatch: Any) -> list[tuple[str, int, int]]:
    """tests/agents/conftest.py fakes euid 0, so record the root:root chown."""
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(regen.os, "chown", lambda p, u, g: calls.append((str(p), u, g)))
    return calls


def _norm(text: str) -> str:
    # Upstream's own comparison (hermes_cli/gateway.py _normalize_service_definition).
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


# ── render ─────────────────────────────────────────────────────────────────────


def test_render_matches_the_normalised_upstream_v0_22_2_unit() -> None:
    """The fixture is `hermes gateway install --system --run-as-user hal0` at
    d923a5eb with the default config, on a release whose checkout has
    node_modules/.bin (upstream prepends it to PATH). Normalised to current/, it
    must equal hal0's render line for line, PATH included. The documented
    differences (watchdog, LD_LIBRARY_PATH, node dirs under ~/.hermes) only
    appear when the hal0 user's Hermes config or home asks for them, and the
    fixture has none. The one standing difference is TimeoutStopSec: upstream
    sizes it from the config's drain timeouts (70 for the defaults), hal0 renders
    a fixed ceiling because root must not read that config (#2895).
    """
    upstream = gu.normalise_text((FIXTURES / "gateway-unit-v0.22.2.service").read_text())
    assert "TimeoutStopSec=70" in upstream.splitlines()
    sized = upstream.replace("TimeoutStopSec=70", f"TimeoutStopSec={regen.TIMEOUT_STOP_SEC}")
    # hal0 adds two things upstream does not write: it starts after hal0-api and waits for it.
    ours = "\n".join(
        line
        for line in regen.render_unit(UID).splitlines()
        if line != f"After={regen.API_UNIT}" and not line.startswith("ExecStartPre=")
    )
    assert _norm(ours) == _norm(sized)
    path_line = next(ln for ln in upstream.splitlines() if ln.startswith('Environment="PATH='))
    assert path_line in regen.render_unit(UID).splitlines()


def test_render_uses_only_fixed_current_paths_and_the_given_uid() -> None:
    text = regen.render_unit(1234)
    assert "After=user@1234.service" in text.splitlines()
    assert "Wants=user@1234.service" in text.splitlines()
    assert "/releases/" not in text
    assert "/var/lib/hal0/venvs/" not in text
    assert '"/var/lib/hal0/hermes/current/venv/bin/python" "-I" "-c"' in text
    assert "sys.path.insert(0, '/var/lib/hal0/hermes/current/src')" in text
    assert 'Environment="HERMES_HOME=/var/lib/hal0/.hermes"' in text
    assert (
        'Environment="PATH=/var/lib/hal0/hermes/current/src/node_modules/.bin:'
        '/var/lib/hal0/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"'
    ) in text.splitlines()
    assert regen.validate_unit(text, 1234) == []


def test_render_starts_after_hal0_api_and_waits_for_it_without_blocking() -> None:
    text = regen.render_unit(UID)
    lines = text.splitlines()
    assert "After=hal0-api.service" in lines
    (pre,) = [ln for ln in lines if ln.startswith("ExecStartPre=")]
    assert pre.startswith('ExecStartPre=-"/var/lib/hal0/hermes/current/venv/bin/python" "-I" "-c"')
    assert "connect_ex" in pre and "HAL0_API_BASE" in pre
    assert lines.index(pre) < lines.index(next(ln for ln in lines if ln.startswith("ExecStart=")))
    assert regen.validate_unit(text, UID) == []
    assert regen.unit_stale_reason(text) is None


def _run_wait(code: str, home: Path, *, timeout: float = 30) -> tuple[int, float]:
    import os
    import sys
    import time

    env = {"PATH": os.environ.get("PATH", ""), "HERMES_HOME": str(home)}
    start = time.monotonic()
    done = subprocess.run([sys.executable, "-I", "-c", code], env=env, timeout=timeout, check=False)
    return done.returncode, time.monotonic() - start


def test_the_wait_reads_the_bundles_base_address_from_the_profile_env(tmp_path: Path) -> None:
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        # A port that is not 8080, quoted the way a dotenv writer may quote it.
        (tmp_path / ".env").write_text(
            f'HAL0_AGENT_NAME=x\nHAL0_API_BASE="http://127.0.0.1:{port}"\n', encoding="utf-8"
        )
        code, took = _run_wait(regen._API_WAIT_CODE, tmp_path)
        assert code == 0 and took < 10  # it saw the open port at once, not after 60 s
    finally:
        srv.close()


def test_the_wait_gives_up_and_lets_the_gateway_start(tmp_path: Path) -> None:
    import socket

    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    port = held.getsockname()[1]
    held.close()  # nothing listens there now
    (tmp_path / ".env").write_text(f"HAL0_API_BASE=http://127.0.0.1:{port}\n", encoding="utf-8")
    short = regen._API_WAIT_CODE.replace(f"range({regen.API_WAIT_S})", "range(2)")
    code, took = _run_wait(short, tmp_path)
    assert code == 0 and took >= 1  # it waited, then returned


def test_the_wait_without_an_env_file_falls_back_to_the_default_address(tmp_path: Path) -> None:
    short = regen._API_WAIT_CODE.replace(f"range({regen.API_WAIT_S})", "range(1)")
    assert _run_wait(short, tmp_path)[0] == 0  # no file, no line: no crash
    assert "'127.0.0.1'" in regen._API_WAIT_CODE and "or 8080" in regen._API_WAIT_CODE


def test_the_wait_code_is_safe_in_a_unit_line() -> None:
    code = regen._API_WAIT_CODE
    assert not any(ch in code for ch in ('"', "\\", "%", "$", "\n"))
    # It reads HAL0_API_BASE and nothing else from the env file.
    assert code.count("HAL0_") == 1


def test_the_render_is_detected_as_current_shape() -> None:
    assert not regen.unit_is_old_shape(regen.render_unit(UID))
    assert regen.unit_is_old_shape((FIXTURES / "gateway-unit-3ef6bbd2.service").read_text())


def test_stale_reason_accepts_only_hal0s_launcher() -> None:
    """#2894: anything but hal0's launcher on current/ is stale, upstream's shim first."""
    v022 = (FIXTURES / "gateway-unit-v0.22.2.service").read_text()
    assert regen.unit_stale_reason(regen.render_unit(UID)) is None
    # The unit every 1.6.x box has differs from the render only in TimeoutStopSec=70 (#2895).
    v022_stop = regen.unit_stale_reason(gu.normalise_text(v022)) or ""
    assert "TimeoutStopSec=70" in v022_stop
    sized = gu.normalise_text(v022).replace(
        "TimeoutStopSec=70", f"TimeoutStopSec={regen.TIMEOUT_STOP_SEC}"
    )
    # Without the hal0-api ordering the agent can load before hal0 answers.
    assert regen.unit_stale_reason(sized) is not None
    assert regen.API_UNIT in (regen.unit_stale_reason(sized) or "")
    ordered = sized.replace(
        "StartLimitIntervalSec=0", f"After={regen.API_UNIT}\nStartLimitIntervalSec=0"
    )
    assert regen.unit_stale_reason(ordered) is None
    old = (FIXTURES / "gateway-unit-3ef6bbd2.service").read_text()
    assert "predates Hermes 0.22" in (regen.unit_stale_reason(old) or "")
    shim = (FIXTURES / "gateway-unit-upstream-shim.service").read_text()
    assert not regen.unit_is_old_shape(shim)
    assert "src/.hermes/bin/hermes" in (regen.unit_stale_reason(shim) or "")
    # A unit still naming releases/<id> is not on hal0's launcher either.
    assert "ExecStart=" in (regen.unit_stale_reason(v022) or "")
    # One stale Exec line is enough.
    one = regen.render_unit(UID).replace(
        "ExecStopPost=-", 'ExecStopPost=-"/var/lib/hal0/hermes/current/src/.hermes/bin/hermes" #', 1
    )
    assert "ExecStopPost=" in (regen.unit_stale_reason(one) or "")
    no_start = "\n".join(
        ln for ln in regen.render_unit(UID).splitlines() if not ln.startswith("ExecStart=")
    )
    assert "no ExecStart=" in (regen.unit_stale_reason(no_start) or "")


# ── stop timeout (#2895) ───────────────────────────────────────────────────────


def _stop_sec(text: str) -> int:
    (line,) = [ln for ln in text.splitlines() if ln.startswith("TimeoutStopSec=")]
    return int(line.split("=", 1)[1])


def _upstream_stop_sec(drain: float, cron: float) -> int:
    """Upstream's ``resolve_systemd_timeout_stop_sec`` (gateway/restart.py:342, d923a5eb and 4d043038).

    What the gateway itself expects of ``TimeoutStopSec``: it warns at start,
    "systemd may SIGKILL the gateway mid-drain", when the unit is shorter.
    """
    cron_budget = cron + 10 if cron > 0 else 0
    return int(max(60, max(drain, cron_budget) + 30))


def test_upstream_formula_reproduces_the_defaults_and_the_reported_box() -> None:
    """Pins the oracle above to the numbers in the issue: 70 for the defaults, 210 for 180 + 30."""
    assert _upstream_stop_sec(0, 30) == 70
    assert _upstream_stop_sec(180, 30) == 210


@pytest.mark.parametrize(
    ("drain", "cron"),
    [(0, 30), (60, 30), (180, 30), (180, 180), (300, 30), (300, 300), (0, 0)],
)
def test_the_rendered_stop_timeout_outlasts_a_raised_drain_timeout(drain: int, cron: int) -> None:
    """#2895: a raised ``agent.restart_drain_timeout`` must not be cut off by systemd."""
    assert _stop_sec(regen.render_unit(UID)) >= _upstream_stop_sec(drain, cron)


def test_the_stop_timeout_is_a_derived_ceiling_not_the_old_fixed_70() -> None:
    assert regen.TIMEOUT_STOP_SEC == (
        regen.DRAIN_CEILING_S + regen.CRON_CLEANUP_RESERVE_S + regen.STOP_HEADROOM_S
    )
    assert regen.TIMEOUT_STOP_SEC > 70
    assert regen.validate_unit(regen.render_unit(UID), UID) == []


@pytest.mark.parametrize(
    ("value", "stale"),
    [
        ("70", True),  # the unit 1.6.x wrote
        ("90s", True),
        ("210", True),  # upstream's own sizing for the reported box: still short of the ceiling
        (str(regen.TIMEOUT_STOP_SEC - 1), True),
        (str(regen.TIMEOUT_STOP_SEC), False),
        (f"{regen.TIMEOUT_STOP_SEC}s", False),
        ("900", False),  # an operator who raised it further keeps it
        ("0", False),  # 0 and infinity mean no timeout
        ("infinity", False),
        ("2min", False),  # a unit this module cannot read as seconds is left alone
    ],
)
def test_a_unit_with_a_shorter_stop_timeout_is_stale(value: str, stale: bool) -> None:
    text = regen.render_unit(UID).replace(
        f"TimeoutStopSec={regen.TIMEOUT_STOP_SEC}", f"TimeoutStopSec={value}"
    )
    reason = regen.unit_stale_reason(text)
    if stale:
        assert reason is not None and f"TimeoutStopSec={value.removesuffix('s')} " in reason
        assert "#2895" in reason
    else:
        assert reason is None


def test_a_hal0_launcher_unit_with_the_old_stop_timeout_is_rewritten_and_restarted(
    tmp_path: Path,
) -> None:
    """The unit 1.6.x boxes carry is hal0's launcher with TimeoutStopSec=70: healed on update."""
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text(regen.render_unit(UID).replace(f"={regen.TIMEOUT_STOP_SEC}", "=70"))
    systemctl = FakeSystemctl(enabled="enabled", active=True)

    result = _regen(tmp_path, systemctl, linger=True)

    assert result.action == "regenerated" and result.unit_rewritten
    assert unit.read_text() == regen.render_unit(UID)
    assert systemctl.mutating == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "restart", "hermes-gateway.service"],
    ]
    # And it is a fixed point: the next run finds nothing to do.
    assert _regen(tmp_path, FakeSystemctl(enabled="enabled", active=True), linger=True).action == (
        "noop"
    )


def test_a_stopped_gateway_with_the_old_stop_timeout_is_rewritten_but_not_started(
    tmp_path: Path,
) -> None:
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text(regen.render_unit(UID).replace(f"={regen.TIMEOUT_STOP_SEC}", "=70"))
    systemctl = FakeSystemctl(enabled="enabled", active=False)
    _regen(tmp_path, systemctl, linger=True)
    assert unit.read_text() == regen.render_unit(UID)
    assert systemctl.mutating == [["systemctl", "daemon-reload"]]


def test_the_restart_that_waits_out_the_stop_is_not_cut_short_by_hal0(tmp_path: Path) -> None:
    """A restart blocks for up to TimeoutStopSec; hal0's own subprocess timeout must not fire first."""
    _old_unit(tmp_path)
    seen: dict[str, float] = {}

    class Recording(FakeSystemctl):
        def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["systemctl", "restart"]:
                seen["timeout"] = kw["timeout"]
            return super().__call__(argv, **kw)

    _regen(tmp_path, Recording(enabled="enabled", active=True), linger=True)
    assert seen["timeout"] > regen.TIMEOUT_STOP_SEC


# ── validation ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (lambda t: t.replace("User=hal0\n", ""), "User="),
        (lambda t: t.replace("User=hal0", "User=root"), "User="),
        (lambda t: t.replace("User=hal0\n", "User=hal0\nUser=root\n"), "User="),
        (lambda t: t.replace("Group=hal0", "Group=root"), "Group="),
        (lambda t: t.replace('ExecStart="', 'ExecStart=+"'), "ExecStart="),
        (lambda t: t.replace('ExecStart="', 'ExecStart=!"'), "ExecStart="),
        (
            lambda t: t.replace("ExecStart=", "ExecStartPre=/bin/sh -c id\nExecStart="),
            "ExecStartPre",
        ),
        (
            lambda t: t.replace(
                "/var/lib/hal0/hermes/current/", "/var/lib/hal0/hermes/releases/x/"
            ),
            "release path",
        ),
        (lambda t: t.replace("/var/lib/hal0/hermes/current/src", "/tmp/evil"), "/tmp/evil"),
        (lambda t: t.replace(f"After=user@{UID}.service\n", ""), "After=user@"),
    ],
)
def test_validation_refuses_a_unit_root_must_not_write(mutate: Any, why: str) -> None:
    problems = regen.validate_unit(mutate(regen.render_unit(UID)), UID)
    assert problems, "tampered unit passed validation"
    assert any(why in p for p in problems), problems


def test_validation_refuses_uid_zero() -> None:
    assert any("uid 0" in p for p in regen.validate_unit(regen.render_unit(0), 0))


def test_a_render_that_fails_validation_is_never_written(tmp_path: Path, monkeypatch: Any) -> None:
    unit = _old_unit(tmp_path)
    before = unit.read_text()
    monkeypatch.setattr(
        regen, "render_unit", lambda uid: "[Service]\nUser=root\nExecStart=/bin/sh\n"
    )
    systemctl = FakeSystemctl(enabled="enabled", active=True)
    with pytest.raises(regen.GatewayRegenError, match="refusing the rendered unit"):
        _regen(tmp_path, systemctl, linger=False)
    assert unit.read_text() == before
    assert systemctl.mutating == []


# ── guard matrix and state preservation ────────────────────────────────────────


class FakeSystemctl:
    """Answers is-enabled/is-active and records every mutating call."""

    def __init__(self, *, enabled: str, active: bool, fail: str | None = None) -> None:
        self.enabled = enabled
        self.active = active
        self.fail = fail
        self.calls: list[list[str]] = []

    @property
    def mutating(self) -> list[list[str]]:
        return [c for c in self.calls if c[1] not in ("is-enabled", "is-active")]

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-enabled"]:
            return subprocess.CompletedProcess(argv, 0, self.enabled + "\n", "")
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 0 if self.active else 3, "", "")
        if self.fail and argv[1] == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", f"{self.fail} boom")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _old_unit(tmp_path: Path) -> Path:
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text(
        gu.normalise_text((FIXTURES / "gateway-unit-3ef6bbd2.service").read_text()),
        encoding="utf-8",
    )
    return unit


def _new_unit(tmp_path: Path) -> Path:
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text(regen.render_unit(UID), encoding="utf-8")
    return unit


def _regen(tmp_path: Path, systemctl: FakeSystemctl, *, linger: bool) -> regen.RegenResult:
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir(exist_ok=True)
    if linger:
        (linger_dir / "hal0").touch()
    return regen.regenerate_gateway_unit(
        unit_path=tmp_path / "hermes-gateway.service",
        linger_dir=str(linger_dir),
        run=systemctl,
        uid_of=lambda name: UID,
        which=lambda name: f"/usr/bin/{name}",
    )


_MATRIX = list(itertools.product(("old", "new"), ("enabled", "disabled"), (True, False)))


@pytest.mark.parametrize(("shape", "enabled", "active"), _MATRIX)
def test_guard_matrix_with_linger_off(
    tmp_path: Path, shape: str, enabled: str, active: bool
) -> None:
    unit = _old_unit(tmp_path) if shape == "old" else _new_unit(tmp_path)
    before = unit.read_text()
    systemctl = FakeSystemctl(enabled=enabled, active=active)

    result = _regen(tmp_path, systemctl, linger=False)

    in_use = enabled == "enabled" or active
    if not in_use:
        # A disabled, stopped gateway (the test boxes) is never touched.
        assert result.action == "noop"
        assert unit.read_text() == before
        assert systemctl.mutating == []
        return
    assert result.action == "regenerated"
    expected: list[list[str]] = []
    if shape == "old":
        assert result.unit_rewritten
        assert _norm(unit.read_text()) == _norm(regen.render_unit(UID))
        expected.append(["systemctl", "daemon-reload"])
    else:
        assert not result.unit_rewritten
        assert unit.read_text() == before
    expected.append(["loginctl", "enable-linger", "hal0"])
    if active:
        expected.append(["systemctl", "restart", "hermes-gateway.service"])
    assert systemctl.mutating == expected
    # State preservation: never enable, disable, start or stop.
    for call in systemctl.mutating:
        assert call[1] not in ("enable", "disable", "start", "stop", "try-restart")


@pytest.mark.parametrize(
    ("enabled", "active"), [("enabled", True), ("enabled", False), ("disabled", True)]
)
def test_old_shape_with_linger_already_on_rewrites_without_loginctl(
    tmp_path: Path, enabled: str, active: bool
) -> None:
    _old_unit(tmp_path)
    systemctl = FakeSystemctl(enabled=enabled, active=active)
    result = _regen(tmp_path, systemctl, linger=True)
    assert result.unit_rewritten and not result.linger_enabled
    assert systemctl.mutating == [["systemctl", "daemon-reload"]] + (
        [["systemctl", "restart", "hermes-gateway.service"]] if active else []
    )


@pytest.mark.parametrize("linger_on", [True, False])
def test_an_upstream_shim_unit_is_rewritten_to_hal0s_launcher(
    tmp_path: Path, linger_on: bool
) -> None:
    """#2894: upstream's release-local shim has user@ ordering, so the old-shape
    test passed it; the heal must still rewrite it, validated, and turn linger on."""
    unit = tmp_path / "hermes-gateway.service"
    unit.write_text((FIXTURES / "gateway-unit-upstream-shim.service").read_text())
    systemctl = FakeSystemctl(enabled="enabled", active=False)
    result = _regen(tmp_path, systemctl, linger=linger_on)
    assert result.action == "regenerated" and result.unit_rewritten
    assert unit.read_text() == regen.render_unit(UID)
    assert regen.unit_stale_reason(unit.read_text()) is None
    assert regen.validate_unit(unit.read_text(), UID) == []
    expected = [["systemctl", "daemon-reload"]]
    if not linger_on:
        expected.append(["loginctl", "enable-linger", "hal0"])
        assert result.linger_enabled
    # Stopped (activation stopped it): rewritten, never started.
    assert systemctl.mutating == expected


def test_a_current_unit_with_linger_on_is_a_noop(tmp_path: Path) -> None:
    unit = _new_unit(tmp_path)
    systemctl = FakeSystemctl(enabled="enabled", active=True)
    result = _regen(tmp_path, systemctl, linger=True)
    assert result.action == "noop"
    assert "current" in result.message
    assert systemctl.mutating == []
    assert unit.read_text() == regen.render_unit(UID)


def test_idempotent_second_run_does_nothing(tmp_path: Path) -> None:
    _old_unit(tmp_path)
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir()

    class LingerOn(FakeSystemctl):
        def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ["loginctl", "enable-linger"]:
                (linger_dir / argv[2]).touch()
            return super().__call__(argv, **kw)

    first = LingerOn(enabled="enabled", active=True)
    assert _regen(tmp_path, first, linger=False).action == "regenerated"
    second = LingerOn(enabled="enabled", active=True)
    result = _regen(tmp_path, second, linger=False)
    assert result.action == "noop"
    assert second.mutating == []


@pytest.mark.parametrize("state", ["masked", "masked-runtime"])
def test_a_masked_unit_is_left_alone(tmp_path: Path, state: str) -> None:
    unit = _old_unit(tmp_path)
    before = unit.read_text()
    systemctl = FakeSystemctl(enabled=state, active=False)
    assert _regen(tmp_path, systemctl, linger=False).action == "noop"
    assert unit.read_text() == before
    assert systemctl.mutating == []


def test_a_symlinked_unit_is_never_written_through(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("[Service]\nUser=hal0\n")
    (tmp_path / "hermes-gateway.service").symlink_to(target)
    systemctl = FakeSystemctl(enabled="enabled", active=True)
    assert _regen(tmp_path, systemctl, linger=False).action == "noop"
    assert target.read_text() == "[Service]\nUser=hal0\n"
    assert systemctl.calls == []


def test_no_unit_is_a_noop(tmp_path: Path) -> None:
    systemctl = FakeSystemctl(enabled="enabled", active=True)
    assert _regen(tmp_path, systemctl, linger=False).action == "noop"
    assert systemctl.calls == []


def test_the_written_unit_is_root_owned_0644(tmp_path: Path, _chown: list[Any]) -> None:
    unit = _old_unit(tmp_path)
    unit.chmod(0o600)
    _regen(tmp_path, FakeSystemctl(enabled="enabled", active=False), linger=True)
    assert unit.stat().st_mode & 0o777 == 0o644
    assert [(u, g) for _, u, g in _chown] == [(0, 0)]
    assert not list(tmp_path.glob(".hermes-gateway.service.hal0-*"))


def test_a_failed_step_names_what_was_already_done(tmp_path: Path) -> None:
    _old_unit(tmp_path)
    systemctl = FakeSystemctl(enabled="enabled", active=True, fail="enable-linger")
    with pytest.raises(regen.GatewayRegenError) as exc:
        _regen(tmp_path, systemctl, linger=False)
    assert "enable-linger" in str(exc.value)
    assert "unit rewritten" in str(exc.value)
    # Never restarted after a failure.
    assert ["systemctl", "restart", "hermes-gateway.service"] not in systemctl.calls


def test_root_side_reads_nothing_from_the_release_tree(tmp_path: Path, monkeypatch: Any) -> None:
    """Root never opens a path under /var/lib/hal0/hermes or ~/.hermes."""
    _old_unit(tmp_path)
    opened: list[str] = []
    real_read = Path.read_text

    def spy(self: Path, *a: Any, **kw: Any) -> str:
        opened.append(str(self))
        return real_read(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", spy)
    _regen(tmp_path, FakeSystemctl(enabled="enabled", active=True), linger=False)
    assert opened == [str(tmp_path / "hermes-gateway.service")]


# ── #2943: upstream's suffixed unit on a fresh v0.22.4 install ─────────────────

HASHED = regen.HASHED_UNIT
CANON = "hermes-gateway.service"


def test_the_suffix_is_upstreams_hash_of_hal0s_home() -> None:
    assert HASHED == "hermes-gateway-1975ce4b.service"


class UnitSystemctl:
    """Per-unit systemctl state: is-enabled/is-active answer per unit; enable,
    disable, start, stop and restart change it. ``fail`` names an argv prefix
    that fails, ``also_fail`` more of them; a failed start or restart leaves
    the unit inactive."""

    def __init__(
        self,
        states: dict[str, tuple[str, bool]],
        fail: list[str] | None = None,
        also_fail: list[list[str]] | None = None,
    ) -> None:
        self.states = dict(states)
        self.fail = fail
        self.also_fail = also_fail or []
        self.calls: list[list[str]] = []

    @property
    def mutating(self) -> list[list[str]]:
        return [c for c in self.calls if c[1] not in ("is-enabled", "is-active")]

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        if any(argv[: len(f)] == f for f in [*([self.fail] if self.fail else []), *self.also_fail]):
            if argv[1] in ("start", "restart"):
                state, _active = self.states.get(argv[-1], ("not-found", False))
                self.states[argv[-1]] = (state, False)
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        unit = argv[-1]
        state, active = self.states.get(unit, ("not-found", False))
        if argv[:2] == ["systemctl", "is-enabled"]:
            return subprocess.CompletedProcess(
                argv, 0 if state == "enabled" else 1, state + "\n", ""
            )
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 0 if active else 3, "", "")
        verb = argv[1]
        if verb == "enable":
            self.states[unit] = ("enabled", active)
        elif verb == "disable":
            self.states[unit] = ("disabled", False if "--now" in argv else active)
        elif verb in ("start", "restart"):
            self.states[unit] = (state, True)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _hashed_unit(
    tmp_path: Path, name: str = HASHED, user: str = "hal0", home: str | None = None
) -> Path:
    # What `hermes gateway install --system --run-as-user hal0` wrote as root on
    # a fresh 1.6.0 nightly (CT163, 2026-10-23): suffixed name, baked release path.
    text = (FIXTURES / "gateway-unit-hashed-v0.22.4.service").read_text(encoding="utf-8")
    text = text.replace("User=hal0", f"User={user}")
    if home is not None:
        text = text.replace(
            'Environment="HERMES_HOME=/var/lib/hal0/.hermes"', f'Environment="HERMES_HOME={home}"'
        )
    unit = tmp_path / name
    unit.write_text(text, encoding="utf-8")
    return unit


def _which(name: str) -> str:
    return f"/usr/bin/{name}"


def _migrate(tmp_path: Path, sc: UnitSystemctl, *, linger: bool = True) -> regen.RegenResult:
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir(exist_ok=True)
    if linger:
        (linger_dir / "hal0").touch()
    return regen.migrate_hashed_units(
        unit_path=tmp_path / CANON,
        linger_dir=str(linger_dir),
        run=sc,
        uid_of=lambda name: UID,
        which=_which,
    )


def test_only_hal0s_suffixed_unit_is_found(tmp_path: Path) -> None:
    mine = _hashed_unit(tmp_path)
    assert regen.hal0_hashed_units(tmp_path) == [mine]
    # a standalone profile's unit, even with an 8-hex name, is not it
    other = tmp_path / "other"
    other.mkdir()
    _hashed_unit(other, "hermes-gateway-cafebabe.service")
    assert regen.hal0_hashed_units(other) == []
    # same name, someone else's user or home: not hal0's
    for n, kw in enumerate(({"user": "bob"}, {"home": "/var/lib/hal0/.hermes/profiles/coder"})):
        d = tmp_path / f"case{n}"
        d.mkdir()
        _hashed_unit(d, **kw)
        assert regen.hal0_hashed_units(d) == []
    masked = tmp_path / "masked"
    masked.mkdir()
    (masked / HASHED).symlink_to("/dev/null")
    assert regen.hal0_hashed_units(masked) == []
    assert regen.hal0_hashed_units(tmp_path / "absent") == []


def test_an_enabled_running_suffixed_unit_moves_over_canonical_first(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    out = _migrate(tmp_path, sc)
    assert out.action == "migrated" and out.was_enabled and out.was_active and out.restarted
    assert not hashed.exists()
    assert (tmp_path / CANON).read_text() == regen.render_unit(UID)
    assert sc.mutating == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "stop", HASHED],
        ["systemctl", "disable", HASHED],
        ["systemctl", "enable", CANON],
        ["systemctl", "start", CANON],
        ["systemctl", "daemon-reload"],
        ["systemctl", "reset-failed", HASHED],
    ]
    assert sc.states[CANON] == ("enabled", True)


def test_an_enabled_but_crash_looping_suffixed_unit_still_ends_running(tmp_path: Path) -> None:
    """Its baked release was pruned, so is-active says no; enabled is the intent."""
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", False)})
    _migrate(tmp_path, sc)
    assert sc.states[CANON] == ("enabled", True)


def test_a_disabled_stopped_suffixed_unit_stays_off(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", False)})
    _migrate(tmp_path, sc)
    assert CANON not in sc.states
    assert not [c for c in sc.mutating if c[1] in ("enable", "start")]


def test_a_disabled_but_running_suffixed_unit_keeps_running_disabled(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", True)})
    _migrate(tmp_path, sc)
    assert ["systemctl", "start", CANON] in sc.mutating
    assert ["systemctl", "enable", CANON] not in sc.mutating


def test_linger_is_turned_on_before_the_start(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    _migrate(tmp_path, sc, linger=False)
    m = sc.mutating
    assert m.index(["loginctl", "enable-linger", "hal0"]) < m.index(["systemctl", "start", CANON])


def test_the_update_heal_with_linger_off_starts_once(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir()

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        out = sc(argv, **kw)
        if argv[:2] == ["loginctl", "enable-linger"]:
            (linger_dir / "hal0").touch()
        return out

    out = regen.regenerate_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(linger_dir),
        run=run,
        uid_of=lambda name: UID,
        which=_which,
    )
    assert out.action == "regenerated"
    starts = [c for c in sc.mutating if c[1] in ("start", "restart") and c[-1] == CANON]
    assert starts == [["systemctl", "start", CANON]]


def test_a_failed_write_leaves_the_suffixed_unit_running(tmp_path: Path, monkeypatch: Any) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})

    def boom(path: Path, text: str) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(regen, "_write_unit", boom)
    with pytest.raises(regen.GatewayRegenError, match="read-only"):
        _migrate(tmp_path, sc)
    assert hashed.exists() and sc.states[HASHED] == ("enabled", True)
    assert not [c for c in sc.mutating if c[1] in ("stop", "disable") and c[-1] == HASHED]


def test_a_failed_disable_removes_nothing_and_a_retry_keeps_the_state(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "disable"])
    with pytest.raises(regen.GatewayRegenError, match="disable"):
        _migrate(tmp_path, sc)
    assert hashed.exists()
    assert not (tmp_path / CANON).exists()  # rolled back, so a retry is a fresh migration
    assert not [c for c in sc.mutating if c[1] in ("enable", "start") and c[-1] == CANON]
    assert sc.states[HASHED] == ("enabled", True)
    sc.fail = None
    _migrate(tmp_path, sc)
    assert not hashed.exists() and sc.states[CANON] == ("enabled", True)


def test_the_update_heal_with_no_loginctl_reports_but_succeeds(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    out = regen.regenerate_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(tmp_path),
        run=sc,
        uid_of=lambda name: UID,
        which=lambda name: None if name == "loginctl" else f"/usr/bin/{name}",
    )
    assert out.action == "regenerated" and sc.states[CANON] == ("enabled", True)
    assert "follow-up" in out.message


def test_a_failed_unlink_still_hands_the_gateway_over(tmp_path: Path, monkeypatch: Any) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    real_unlink = Path.unlink

    def unlink(self: Path, *a: Any, **k: Any) -> None:
        if self == hashed:
            raise OSError("busy")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(regen.GatewayRegenError, match="busy"):
        _migrate(tmp_path, sc)
    assert sc.states[CANON] == ("enabled", True)


def test_a_canonical_unit_the_operator_runs_keeps_its_own_state(tmp_path: Path) -> None:
    """An enabled or running canonical unit is the operator's; the suffixed
    unit's state does not override it."""
    _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", False), CANON: ("enabled", True)})
    _migrate(tmp_path, sc)
    assert sc.states[CANON] == ("enabled", True)
    assert not [c for c in sc.mutating if c[-1] == CANON and c[1] in ("disable", "stop")]


def test_an_interrupted_move_still_carries_the_suffixed_state(tmp_path: Path) -> None:
    """Killed after writing the canonical unit: it exists, disabled and stopped,
    while the suffixed unit is still enabled. A retry must not leave the
    gateway off (#2946 review)."""
    _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("disabled", False)})
    _migrate(tmp_path, sc)
    assert sc.states[CANON] == ("enabled", True)


def test_an_unknown_enablement_probe_aborts_before_any_change(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("unknown", False)})
    with pytest.raises(regen.GatewayRegenError, match="cannot read the enablement"):
        _migrate(tmp_path, sc)
    assert hashed.exists() and not (tmp_path / CANON).exists() and sc.mutating == []


def test_a_stale_running_canonical_unit_is_restarted_after_the_rewrite(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    _old_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", False), CANON: ("enabled", True)})
    _migrate(tmp_path, sc)
    assert ["systemctl", "restart", CANON] in sc.mutating


def test_a_masked_canonical_unit_stays_masked_and_the_suffixed_one_goes(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    canonical = tmp_path / CANON
    canonical.symlink_to("/dev/null")
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("masked", False)})
    out = _migrate(tmp_path, sc)
    assert not hashed.exists() and canonical.is_symlink()
    assert "masked" in out.message
    assert sc.mutating == [
        ["systemctl", "stop", HASHED],
        ["systemctl", "disable", HASHED],
        ["systemctl", "daemon-reload"],
        ["systemctl", "reset-failed", HASHED],
    ]


def test_effective_state_reads_the_suffixed_unit_when_there_is_no_canonical(tmp_path: Path) -> None:
    sc = UnitSystemctl({HASHED: ("disabled", True), CANON: ("enabled", False)})
    assert regen.effective_gateway_state(unit_path=tmp_path / CANON, run=sc) == ("not-found", False)
    _hashed_unit(tmp_path)
    assert regen.effective_gateway_state(unit_path=tmp_path / CANON, run=sc) == ("disabled", True)
    _new_unit(tmp_path)
    assert regen.effective_gateway_state(unit_path=tmp_path / CANON, run=sc) == ("enabled", False)


def test_install_writes_the_canonical_unit_and_never_toggles_it(tmp_path: Path) -> None:
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir()
    sc = UnitSystemctl({})
    out = regen.install_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(linger_dir),
        run=sc,
        uid_of=lambda name: UID,
        which=_which,
    )
    assert out.action == "installed" and out.unit_rewritten and out.linger_enabled
    assert (tmp_path / CANON).read_text() == regen.render_unit(UID)
    assert sc.mutating == [["systemctl", "daemon-reload"], ["loginctl", "enable-linger", "hal0"]]


def test_install_reports_a_linger_failure_without_raising(tmp_path: Path) -> None:
    sc = UnitSystemctl({}, fail=["loginctl", "enable-linger"])
    out = regen.install_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(tmp_path),
        run=sc,
        uid_of=lambda name: UID,
        which=_which,
    )
    assert out.unit_rewritten and not out.linger_enabled
    assert "enable-linger hal0 failed" in out.message
    assert (tmp_path / CANON).exists()


def test_install_leaves_a_mask_alone(tmp_path: Path) -> None:
    canonical = tmp_path / CANON
    canonical.symlink_to("/dev/null")
    sc = UnitSystemctl({CANON: ("masked", False)})
    out = regen.install_gateway_unit(
        unit_path=canonical, linger_dir=str(tmp_path), run=sc, uid_of=lambda n: UID, which=_which
    )
    assert out.action == "noop" and canonical.is_symlink() and sc.mutating == []


def test_install_runs_nothing_from_the_release_tree(tmp_path: Path) -> None:
    """Root never executes Hermes: every subprocess is systemctl or loginctl."""
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    regen.install_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(tmp_path),
        run=sc,
        uid_of=lambda name: UID,
        which=_which,
    )
    assert {c[0] for c in sc.calls} <= {"systemctl", "loginctl"}


def test_main_needs_a_verb_and_root(monkeypatch: Any) -> None:
    assert regen.main([]) == 2
    monkeypatch.setattr(regen.os, "geteuid", lambda: 1000)
    assert regen.main(["install"]) == 1


def test_the_update_probe_sees_a_suffixed_box(tmp_path: Path) -> None:
    """The unprivileged probe gates the heal; a box with only the suffixed unit
    must ask for it rather than read as "no gateway unit"."""
    from hal0.system import linger

    _hashed_unit(tmp_path)
    reason = linger.gateway_unit_regen_reason(
        unit=str(tmp_path / CANON), linger_dir=str(tmp_path), in_use=lambda: False
    )
    assert reason is not None and HASHED in reason


def test_a_failed_reload_after_the_write_rolls_back(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "daemon-reload"])
    with pytest.raises(regen.GatewayRegenError, match="daemon-reload"):
        _migrate(tmp_path, sc)
    assert hashed.exists() and not (tmp_path / CANON).exists()
    assert sc.states[HASHED] == ("enabled", True)


def test_a_failed_disable_after_the_stop_restores_the_suffixed_unit(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "disable"])
    with pytest.raises(regen.GatewayRegenError):
        _migrate(tmp_path, sc)
    assert hashed.exists() and not (tmp_path / CANON).exists()
    assert sc.states[HASHED] == ("enabled", True)  # stopped by this run, started again


def test_the_update_heal_still_fails_on_a_non_linger_follow_up(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    real = regen.regenerate_gateway_unit
    calls = {"n": 0}

    def wrapped(**kw: Any) -> regen.RegenResult:
        calls["n"] += 1
        if calls["n"] == 2:  # the follow-up tail
            raise regen.GatewayRegenError("systemctl restart failed: boom")
        return real(**kw)

    monkeypatch.setattr(regen, "regenerate_gateway_unit", wrapped)
    with pytest.raises(regen.GatewayRegenError, match="restart"):
        regen.regenerate_gateway_unit(
            unit_path=tmp_path / CANON,
            linger_dir=str(tmp_path),
            run=sc,
            uid_of=lambda name: UID,
            which=_which,
        )


def test_a_restart_failure_that_names_linger_in_its_steps_still_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    real = regen.regenerate_gateway_unit
    calls = {"n": 0}

    def wrapped(**kw: Any) -> regen.RegenResult:
        calls["n"] += 1
        if calls["n"] == 2:
            raise regen.GatewayRegenError(
                "systemctl restart hermes-gateway.service failed: boom (already done: linger on for hal0)"
            )
        return real(**kw)

    monkeypatch.setattr(regen, "regenerate_gateway_unit", wrapped)
    with pytest.raises(regen.GatewayRegenError, match="restart"):
        regen.regenerate_gateway_unit(
            unit_path=tmp_path / CANON,
            linger_dir=str(tmp_path),
            run=sc,
            uid_of=lambda name: UID,
            which=_which,
        )


def test_the_rollback_restores_the_unit_even_if_its_reload_raises(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    inner = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "disable"])
    reloads = {"n": 0}

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["systemctl", "daemon-reload"]:
            reloads["n"] += 1
            if reloads["n"] > 1:  # the rollback's reload
                raise OSError("bus gone")
        return inner(argv, **kw)

    with pytest.raises(regen.GatewayRegenError):
        regen.migrate_hashed_units(
            unit_path=tmp_path / CANON,
            linger_dir=str(tmp_path),
            run=run,
            uid_of=lambda name: UID,
            which=_which,
        )
    assert hashed.exists() and inner.states[HASHED] == ("enabled", True)


def test_a_failed_start_of_the_canonical_unit_hands_back_to_the_suffixed_one(
    tmp_path: Path,
) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "start", CANON])
    with pytest.raises(regen.GatewayRegenError, match="start"):
        _migrate(tmp_path, sc)
    assert hashed.exists() and not (tmp_path / CANON).exists()
    assert sc.states[HASHED] == ("enabled", True)


def test_runtime_only_enablement_stays_runtime_only(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled-runtime", True)})
    _migrate(tmp_path, sc)
    assert ["systemctl", "enable", "--runtime", CANON] in sc.mutating
    assert ["systemctl", "enable", CANON] not in sc.mutating


def test_install_reports_a_missing_loginctl(tmp_path: Path) -> None:
    sc = UnitSystemctl({})
    out = regen.install_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(tmp_path),
        run=sc,
        uid_of=lambda name: UID,
        which=lambda name: None if name == "loginctl" else f"/usr/bin/{name}",
    )
    assert out.unit_rewritten and not out.linger_enabled
    assert "no loginctl" in out.message


def test_a_rollback_restores_a_pre_existing_canonical_unit(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    canonical = _old_unit(tmp_path)
    before = canonical.read_text()
    sc = UnitSystemctl(
        {HASHED: ("disabled", False), CANON: ("enabled", True)}, fail=["systemctl", "stop"]
    )
    with pytest.raises(regen.GatewayRegenError):
        _migrate(tmp_path, sc)
    assert canonical.read_text() == before


def test_a_failed_restart_of_a_stale_canonical_unit_keeps_the_suffixed_one(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    canonical = _old_unit(tmp_path)
    before = canonical.read_text()
    sc = UnitSystemctl(
        {HASHED: ("disabled", False), CANON: ("enabled", True)},
        fail=["systemctl", "restart", CANON],
    )
    text_at_start: list[str] = []
    inner = sc.__call__

    def spy(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if list(argv) == ["systemctl", "start", CANON]:
            text_at_start.append(canonical.read_text())
        return inner(argv, **kw)

    with pytest.raises(regen.GatewayRegenError, match="restart") as err:
        _migrate(tmp_path, spy)  # type: ignore[arg-type]
    assert "left stopped" not in str(err.value)
    assert hashed.exists() and canonical.read_text() == before
    # The failed restart left the unit down; the rollback starts it again,
    # on the old text, after the rollback's daemon-reload.
    calls = sc.mutating
    start = calls.index(["systemctl", "start", CANON])
    restart = calls.index(["systemctl", "restart", CANON])
    reloads = [i for i, c in enumerate(calls) if c == ["systemctl", "daemon-reload"]]
    assert restart < max(i for i in reloads if i < start) < start
    assert text_at_start == [before]
    assert sc.states[CANON] == ("enabled", True)


def test_a_rollback_that_cannot_start_the_canonical_unit_says_it_is_left_stopped(
    tmp_path: Path,
) -> None:
    _hashed_unit(tmp_path)
    _old_unit(tmp_path)
    sc = UnitSystemctl(
        {HASHED: ("disabled", False), CANON: ("enabled", True)},
        fail=["systemctl", "restart", CANON],
        also_fail=[["systemctl", "start", CANON]],
    )
    with pytest.raises(regen.GatewayRegenError, match=f"{CANON} left stopped"):
        _migrate(tmp_path, sc)
    assert sc.states[CANON] == ("enabled", False)


# ── #2950: mixed and interrupted states ──────────────────────────────────────


def test_the_state_capture_reads_the_suffixed_unit_after_an_interrupted_move(
    tmp_path: Path,
) -> None:
    """#2950 item 1: a move killed after writing the canonical unit leaves it
    disabled and stopped beside the enabled suffixed unit. The outer callers'
    capture must read the suffixed unit, by the same rule the move uses."""
    _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("disabled", False)})
    unit_path = tmp_path / CANON
    assert regen.gateway_state_unit(unit_path=unit_path, run=sc) == HASHED
    assert regen.effective_gateway_state(unit_path=unit_path, run=sc) == ("enabled", True)
    # ...but an enabled, running or masked canonical unit is the operator's.
    for canon in [("enabled", False), ("disabled", True), ("masked-runtime", False)]:
        sc = UnitSystemctl({HASHED: ("enabled", True), CANON: canon})
        assert regen.gateway_state_unit(unit_path=unit_path, run=sc) == CANON
    assert sc.mutating == []


def test_a_rollback_of_a_resumed_move_turns_the_canonical_unit_back_off(
    tmp_path: Path,
) -> None:
    """#2950 item 3: the canonical unit was disabled and stopped (an interrupted
    move); this run enabled it and its start failed. The rollback must disable
    it again, or both units stay enabled and the next boot starts two pollers."""
    hashed = _hashed_unit(tmp_path)
    canonical = _new_unit(tmp_path)
    before = canonical.read_text()
    sc = UnitSystemctl(
        {HASHED: ("enabled", True), CANON: ("disabled", False)},
        fail=["systemctl", "start", CANON],
    )
    with pytest.raises(regen.GatewayRegenError, match="start"):
        _migrate(tmp_path, sc)
    assert hashed.exists() and canonical.read_text() == before
    assert sc.states[CANON] == ("disabled", False)
    assert ["systemctl", "disable", CANON] in sc.mutating
    assert sc.states[HASHED] == ("enabled", True)


def test_a_runtime_only_rollback_disables_runtime_only(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl(
        {HASHED: ("enabled-runtime", True), CANON: ("disabled", False)},
        fail=["systemctl", "start", CANON],
    )
    with pytest.raises(regen.GatewayRegenError):
        _migrate(tmp_path, sc)
    assert ["systemctl", "disable", "--runtime", CANON] in sc.mutating


@pytest.mark.parametrize("unit", [HASHED, CANON])
@pytest.mark.parametrize("failure", ["timeout", "exit 1"])
def test_a_failed_is_active_probe_aborts_before_any_change(
    tmp_path: Path, unit: str, failure: str
) -> None:
    """#2950 item 4: a timed-out or failed ``is-active`` is not "stopped". Read
    as stopped, a disabled-but-running suffixed gateway would be stopped and
    removed with nothing started in its place."""
    hashed = _hashed_unit(tmp_path)
    if unit == CANON:
        _new_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", True), CANON: ("disabled", False)})

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if list(argv[:2]) == ["systemctl", "is-active"] and argv[-1] == unit:
            sc.calls.append(list(argv))
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 30)
            return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")
        return sc(argv, **kw)

    with pytest.raises(regen.GatewayRegenError, match="cannot read whether"):
        _migrate(tmp_path, run)  # type: ignore[arg-type]
    assert hashed.exists() and sc.mutating == []
    assert sc.states[HASHED] == ("disabled", True)


@pytest.mark.parametrize(
    "extra",
    ["User=root\n", 'Environment="HERMES_HOME=/root/.hermes"\n'],
)
def test_a_unit_with_a_second_identity_assignment_is_not_hal0s(tmp_path: Path, extra: str) -> None:
    """#2950 item 5: systemd lets a later ``User=`` or ``HERMES_HOME=`` override
    the first. A hand-edited unit with one is not hal0's to remove."""
    unit = _hashed_unit(tmp_path)
    text = unit.read_text()
    unit.write_text(text.replace("[Install]", extra + "[Install]"), encoding="utf-8")
    assert "[Install]" in text
    assert regen.hal0_hashed_units(tmp_path) == []
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    assert _migrate(tmp_path, sc).action == "noop"
    assert unit.exists() and sc.mutating == []


def test_a_linked_canonical_unit_is_not_a_mask(tmp_path: Path) -> None:
    """#2950: a canonical unit put in place by ``systemctl link`` is a symlink to
    a real file, not to /dev/null. Read as masked, the suffixed gateway would be
    stopped and removed with nothing started in its place."""
    elsewhere = tmp_path / "opt"
    elsewhere.mkdir()
    target = elsewhere / CANON
    target.write_text(regen.render_unit(UID), encoding="utf-8")
    canonical = tmp_path / CANON
    canonical.symlink_to(target)
    assert not regen.is_masked(canonical)
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("linked", False)})
    _migrate(tmp_path, sc)
    assert not hashed.exists()
    assert canonical.is_file() and not canonical.is_symlink()
    assert sc.states[CANON] == ("enabled", True)


def test_only_a_dev_null_symlink_is_a_mask(tmp_path: Path) -> None:
    mask = tmp_path / "mask.service"
    mask.symlink_to("/dev/null")
    regular = tmp_path / "plain.service"
    regular.write_text("[Unit]\n")
    assert regen.is_masked(mask)
    assert not regen.is_masked(regular) and not regen.is_masked(tmp_path / "absent.service")


def test_a_runtime_masked_canonical_unit_is_never_enabled_by_the_move(tmp_path: Path) -> None:
    """masked-runtime lives under /run, so the /etc file is a regular one. The
    move must still read it as the operator's off switch."""
    hashed = _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("masked-runtime", False)})
    _migrate(tmp_path, sc)
    assert not hashed.exists()
    assert not [c for c in sc.mutating if c[-1] == CANON and c[1] in ("enable", "start")]


def test_a_failed_unlink_raises_the_cleanup_error(tmp_path: Path, monkeypatch: Any) -> None:
    """#2950 review residual: the CLI tells a finished move from a failed one."""
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    real_unlink = Path.unlink

    def unlink(self: Path, *a: Any, **k: Any) -> None:
        if self == hashed:
            raise OSError("busy")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(regen.GatewayCleanupError, match="busy"):
        _migrate(tmp_path, sc)


def test_main_migrate_needs_root(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(regen.os, "geteuid", lambda: 1000)
    assert regen.main(["migrate"]) == 1
    assert "migrate needs root" in capsys.readouterr().err


# ── #3020 review follow-ups ──────────────────────────────────────────────────


def _unlink_fails(monkeypatch: Any, hashed: Path) -> None:
    real_unlink = Path.unlink

    def unlink(self: Path, *a: Any, **k: Any) -> None:
        if self == hashed:
            raise OSError("busy")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_a_failed_rollback_disable_is_reported(tmp_path: Path) -> None:
    """(d) The rollback of a resumed move cannot disable the canonical unit it
    enabled: say so, never leave both units enabled silently."""
    _hashed_unit(tmp_path)
    _new_unit(tmp_path)
    sc = UnitSystemctl(
        {HASHED: ("enabled", True), CANON: ("disabled", False)},
        fail=["systemctl", "start", CANON],
        also_fail=[["systemctl", "disable", CANON]],
    )
    with pytest.raises(regen.GatewayRegenError, match=f"{CANON} left enabled: disable failed"):
        _migrate(tmp_path, sc)


def test_a_failed_rollback_disable_of_a_new_canonical_unit_is_reported(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl(
        {HASHED: ("enabled", True)},
        fail=["systemctl", "start", CANON],
        also_fail=[["systemctl", "disable", "--now", CANON]],
    )
    with pytest.raises(regen.GatewayRegenError, match="left enabled: disable --now failed"):
        _migrate(tmp_path, sc)


def test_a_new_runtime_only_canonical_unit_is_rolled_back_runtime_only(tmp_path: Path) -> None:
    """(h) `enable --runtime` lives under /run; only `disable --runtime` undoes it."""
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled-runtime", True)}, fail=["systemctl", "start", CANON])
    with pytest.raises(regen.GatewayRegenError):
        _migrate(tmp_path, sc)
    assert ["systemctl", "disable", "--runtime", "--now", CANON] in sc.mutating
    assert ["systemctl", "disable", "--now", CANON] not in sc.mutating


def test_a_reload_failure_after_a_failed_unlink_still_raises_the_cleanup_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """(e) The gateway moved; a reload failure on top of the leftover file must
    not turn the cleanup error into a plain one (the old wrong message)."""
    hashed = _hashed_unit(tmp_path)
    reloads = {"n": 0}
    sc = UnitSystemctl({HASHED: ("enabled", True)})

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if list(argv) == ["systemctl", "daemon-reload"]:
            reloads["n"] += 1
            if reloads["n"] == 2:  # the reload after the removal
                return subprocess.CompletedProcess(argv, 1, "", "reload boom")
        return sc(argv, **kw)

    _unlink_fails(monkeypatch, hashed)
    with pytest.raises(regen.GatewayCleanupError, match="busy") as err:
        _migrate(tmp_path, run)  # type: ignore[arg-type]
    assert "reload boom" in str(err.value)
    assert err.value.result is not None and sc.states[CANON] == ("enabled", True)


def test_install_still_turns_linger_on_after_a_cleanup_failure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """(c) install_gateway_unit runs its linger tail, then raises the cleanup
    error carrying everything it did."""
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("disabled", False)})
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir()
    _unlink_fails(monkeypatch, hashed)
    with pytest.raises(regen.GatewayCleanupError) as err:
        regen.install_gateway_unit(
            unit_path=tmp_path / CANON,
            linger_dir=str(linger_dir),
            run=sc,
            uid_of=lambda name: UID,
            which=_which,
        )
    assert ["loginctl", "enable-linger", "hal0"] in sc.calls
    assert err.value.result is not None and "linger on for hal0" in err.value.result.message


def test_main_exits_3_on_a_cleanup_failure(monkeypatch: Any, capsys: Any) -> None:
    """(b) The installer tells a finished move with a leftover file (exit 3)
    from a failed install."""
    monkeypatch.setattr(regen.os, "geteuid", lambda: 0)
    done = regen.RegenResult("installed", "hermes-gateway.service: enabled, started")

    def boom() -> regen.RegenResult:
        raise regen.GatewayCleanupError("remove x: busy failed: left behind", done)

    monkeypatch.setattr(regen, "install_gateway_unit", boom)
    assert regen.main(["install"]) == 3
    out = capsys.readouterr()
    assert "enabled, started" in out.out and "left behind" in out.err


# ── #3024: a runtime mask with no /etc canonical file ────────────────────────


def test_a_runtime_mask_with_no_canonical_file_is_never_shadowed(tmp_path: Path) -> None:
    """#3024 (CT150 smoke): a 1.6.0 nightly box has no /etc
    hermes-gateway.service; a /run mask makes is-enabled report masked-runtime.
    The move must stop and remove the suffixed unit and write nothing to /etc,
    which would shadow the mask, and never enable or start the canonical unit."""
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("masked-runtime", False)})
    out = _migrate(tmp_path, sc)
    assert not hashed.exists()
    assert not (tmp_path / CANON).exists() and not (tmp_path / CANON).is_symlink()
    assert not [c for c in sc.mutating if c[-1] == CANON]
    assert "masked" in out.message


def test_install_writes_nothing_next_to_a_runtime_mask(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("masked-runtime", False)})
    out = regen.install_gateway_unit(
        unit_path=tmp_path / CANON,
        linger_dir=str(tmp_path),
        run=sc,
        uid_of=lambda name: UID,
        which=_which,
    )
    assert out.action == "noop" and not hashed.exists()
    assert not (tmp_path / CANON).exists()
    assert not [c for c in sc.mutating if c[-1] == CANON]


def test_the_state_capture_reads_a_runtime_mask_with_no_canonical_file(tmp_path: Path) -> None:
    _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True), CANON: ("masked-runtime", False)})
    unit_path = tmp_path / CANON
    assert regen.gateway_state_unit(unit_path=unit_path, run=sc) == CANON
    assert regen.effective_gateway_state(unit_path=unit_path, run=sc) == (
        "masked-runtime",
        False,
    )
    # No mask: the suffixed unit's state is the operator's, as before.
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    assert regen.gateway_state_unit(unit_path=unit_path, run=sc) == HASHED


def test_a_removed_suffixed_unit_is_reset_failed(tmp_path: Path) -> None:
    """After the move the removed suffixed unit stays listed as `not-found
    failed` in `systemctl --failed` until `reset-failed` (CT150 smoke)."""
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    _migrate(tmp_path, sc)
    calls = sc.mutating
    assert not hashed.exists()
    reset = calls.index(["systemctl", "reset-failed", HASHED])
    assert reset > max(i for i, c in enumerate(calls) if c == ["systemctl", "daemon-reload"])


def test_a_failed_reset_failed_is_ignored(tmp_path: Path) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)}, fail=["systemctl", "reset-failed"])
    out = _migrate(tmp_path, sc)
    assert out.action == "migrated" and not hashed.exists()
    assert sc.states[CANON] == ("enabled", True)


def test_a_suffixed_unit_left_on_disk_is_not_reset_failed(tmp_path: Path, monkeypatch: Any) -> None:
    hashed = _hashed_unit(tmp_path)
    sc = UnitSystemctl({HASHED: ("enabled", True)})
    _unlink_fails(monkeypatch, hashed)
    with pytest.raises(regen.GatewayCleanupError):
        _migrate(tmp_path, sc)
    assert ["systemctl", "reset-failed", HASHED] not in sc.mutating
