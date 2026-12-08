"""`hal0 agent install hermes` foreground-provision flow.

Regression for the clean-install 409 loop (upstream `hermes` not on the
daemon's PATH). Hermes now provisions into the hal0-managed venv via the
foreground CLI rather than gating on a pre-existing pipx install. This
test pins the call sequence: toolchain prereqs → bootstrap pipeline →
best-effort daemon register/switch.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

import pytest

import hal0.cli.agent_commands as ac


class _Rec:
    """Records calls in order so the test can assert sequencing."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []


class _FakeAgentManager:
    """Stand-in for :class:`hal0.agents.manager.AgentManager` — records
    ``uninstall`` calls without touching disk, and reports a fixed
    ``installed_names()`` so tests control the single-pick check
    (:func:`hal0.cli.agent_commands._enforce_hermes_single_pick`)
    deterministically, independent of whatever's really on the host box.
    """

    def __init__(self, installed: list[str] | None = None) -> None:
        self._installed = list(installed or [])
        self.uninstalled: list[str] = []

    def installed_names(self) -> list[str]:
        return list(self._installed)

    def uninstall(self, name: str) -> bool:
        self.uninstalled.append(name)
        if name in self._installed:
            self._installed.remove(name)
            return True
        return False


@pytest.fixture(autouse=True)
def _fake_bundled_agent_manager(monkeypatch: pytest.MonkeyPatch) -> _FakeAgentManager:
    """Insulate every test in this module from real host `/etc/hal0` agent
    state and from single-pick enforcement (Finding 11) by default — no
    incumbent, so ``_install_hermes`` proceeds exactly like before this
    fixture existed. Tests exercising the single-pick check itself
    override this via their own ``monkeypatch.setattr(ac,
    "_bundled_agent_manager", ...)`` call (last setattr wins).
    """
    fake = _FakeAgentManager([])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _euid_nonroot_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the CLI install suite to a NON-root euid — the in-process
    provisioning path (§7.4 _provision_hermes). Keeps the suite hermetic even
    when tests/agents/conftest.py (which patches the global os.geteuid to 0)
    runs in the same session. The root-drop test overrides per-test.
    """
    monkeypatch.setattr("os.geteuid", lambda: 1000)


def test_install_hermes_runs_prereqs_then_bootstrap_then_register(
    monkeypatch,
) -> None:
    rec = _Rec()

    def _fake_subprocess_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        rec.events.append(("subprocess", list(argv)))

        class _Done:
            returncode = 0

        return _Done()

    def _fake_bootstrap_cli(**kwargs):  # type: ignore[no-untyped-def]
        rec.events.append(("bootstrap_cli", kwargs))
        return 0

    def _fake_api_post(path, *, json=None, **_k):  # type: ignore[no-untyped-def]
        rec.events.append(("api_post", (path, json)))
        return {}

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr(
        "hal0.agents.hermes_provision.bootstrap_cli", _fake_bootstrap_cli, raising=True
    )
    monkeypatch.setattr(ac, "api_post", _fake_api_post)
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    # Isolate the core sequence: no systemctl (skip enable/start). chown is
    # geteuid-guarded so it no-ops under the test runner anyway. The
    # privilege/writability guard is its own concern (tested below) — neutralise
    # it here so this test exercises only the toolchain→bootstrap→register order.
    monkeypatch.setattr("shutil.which", lambda _n: None)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    # (§7.4 F.7 removed the post-provision chown-back; nothing to neutralise —
    # provisioning drops to hal0 so the trees are born hal0:hal0.)

    # Gateway wiring is its own concern (tested in the "gateway" section
    # below) — disable it here so this test exercises only the
    # toolchain->bootstrap->register sequence.
    ac._install_hermes(switch=True, gateway=False)

    kinds = [e[0] for e in rec.events]
    # Toolchain prereqs run BEFORE provisioning; provisioning BEFORE register.
    assert kinds == ["subprocess", "bootstrap_cli", "api_post"], kinds

    # Step 1 shells the prereq script.
    assert rec.events[0][1][0] == "bash"
    assert rec.events[0][1][1].endswith("/installer/agents/hermes-prereqs.sh")

    # Step 3 registers via the API and forwards --switch.
    path, payload = rec.events[2][1]
    assert path == "/api/agents/install"
    assert payload == {"name": "hermes", "switch": True}


def test_install_hermes_no_longer_accepts_adopt(monkeypatch) -> None:
    """O14: `--adopt` is spec-retired — the CLI parser must reject the flag.

    The single-managed HERMES_HOME model owns the tree by construction, so
    there is no foreign install to capture. `hal0 agent install --help` must
    not mention adopt, and an explicit `--adopt` fails with unknown-flag.
    """
    from typer.testing import CliRunner

    runner = CliRunner()
    # Help text carries no adopt/capture wording.
    help_res = runner.invoke(ac.app, ["install", "--help"])
    assert help_res.exit_code == 0
    assert "adopt" not in help_res.output.lower()
    assert "capture" not in help_res.output.lower()

    # An explicit --adopt is now an unknown flag (non-zero exit, never routed
    # into provisioning).
    def _boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("provisioning must not run for a retired flag")

    monkeypatch.setattr(ac, "_install_hermes", _boom)
    res = runner.invoke(ac.app, ["install", "hermes", "--adopt"])
    assert res.exit_code != 0
    assert "no such option" in res.output.lower() or "adopt" in res.output.lower()


def test_install_hermes_aborts_when_provisioning_fails(monkeypatch) -> None:
    """A non-zero bootstrap rc must stop the flow before the API register —
    we don't want to mark a half-provisioned agent installed."""
    rec = _Rec()

    def _fake_subprocess_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        class _Done:
            returncode = 0

        return _Done()

    def _fail_bootstrap(**_k):  # type: ignore[no-untyped-def]
        return 3

    def _fake_api_post(path, *, json=None, **_k):  # type: ignore[no-untyped-def]
        rec.events.append(("api_post", (path, json)))
        return {}

    # die() raises SystemExit/typer.Exit — assert it stops us.
    import pytest
    import typer

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", _fail_bootstrap, raising=True)
    monkeypatch.setattr(ac, "api_post", _fake_api_post)
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)

    with pytest.raises((SystemExit, typer.Exit)):
        ac._install_hermes(switch=False, gateway=False)

    assert rec.events == [], "must not register after a failed provision"


def test_enable_and_start_unit_invokes_systemctl_when_present(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")

    def _fake_run(argv, *_a, **_k):
        calls.append(list(argv))

        class _Done:
            returncode = 0

        return _Done()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    ac._enable_and_start_hermes_unit()
    assert calls == [["systemctl", "enable", "--now", "hal0-agent@hermes"]]


def test_enable_and_start_unit_noops_without_systemd(monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _n: None)
    called = {"ran": False}

    def _fake_run(*_a, **_k):
        called["ran"] = True

        class _Done:
            returncode = 0

        return _Done()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    ac._enable_and_start_hermes_unit()
    assert called["ran"] is False


# ── privilege/writability guard (issue: Fedora non-root `agent install`) ─────
#
# `hal0 agent install hermes` provisions into root-owned /var/lib/hal0 and is
# built to run as root on a system install (it chowns the trees to the `hal0`
# agent user afterwards). Run as a normal login user it used to crash several
# phases deep with a raw PermissionError and leave half-owned trees behind.
# The guard must abort BEFORE the toolchain/bootstrap steps, with a sudo hint.


def test_install_hermes_guard_aborts_non_root_when_unwritable(monkeypatch) -> None:
    import os

    import pytest

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("hal0.agents.hermes_provision.path_is_writable", lambda _p: False)

    ran = {"toolchain": False, "bootstrap": False}
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: ran.__setitem__("toolchain", True))
    monkeypatch.setattr(
        "hal0.agents.hermes_provision.bootstrap_cli",
        lambda **_k: ran.__setitem__("bootstrap", True),
        raising=True,
    )

    with pytest.raises(SystemExit):
        ac._install_hermes(switch=False)

    # The guard fired first: no toolchain shell-out, no bootstrap, no half-state.
    assert ran == {"toolchain": False, "bootstrap": False}


def test_install_hermes_guard_noop_when_root(monkeypatch) -> None:
    """Root writes anywhere — the guard must not even probe the filesystem."""
    import os

    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def _boom(_p):  # pragma: no cover - must never be called
        raise AssertionError("path_is_writable probed despite running as root")

    monkeypatch.setattr("hal0.agents.hermes_provision.path_is_writable", _boom)
    ac._ensure_hermes_writable_or_die()  # returns cleanly, no raise


def test_install_hermes_guard_noop_when_writable(monkeypatch) -> None:
    """Dev / rootless install already owns the trees — proceed silently."""
    import os

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("hal0.agents.hermes_provision.path_is_writable", lambda _p: True)
    ac._ensure_hermes_writable_or_die()  # no raise


# ── Gateway (Telegram/Discord) fold-in — issue #1102 / Q9 ────────────────────
#
# installer/install.sh only wires the gateway when THAT run just provisioned
# (or found already-provisioned) Hermes — a box that deferred Hermes at
# install time (HAL0_SKIP_HERMES=1) and installs it later via this CLI never
# hit that bash block. These tests pin the deferred path to the same wiring.


def test_install_hermes_runs_gateway_by_default(monkeypatch) -> None:
    """`hal0 agent install hermes` (no flags) enables the gateway — parity
    with install-time provisioning, no opt-in required."""
    rec = _Rec()

    def _fake_subprocess_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        class _Done:
            returncode = 0

        return _Done()

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 0, raising=True)
    monkeypatch.setattr(ac, "api_post", lambda *_a, **_k: {})
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    monkeypatch.setattr("shutil.which", lambda _n: None)
    monkeypatch.setattr(ac, "_install_hermes_gateway", lambda: rec.events.append(("gateway", None)))

    ac._install_hermes(switch=False)  # gateway defaults to True

    assert ("gateway", None) in rec.events


def test_install_hermes_no_gateway_flag_skips_it(monkeypatch) -> None:
    rec = _Rec()

    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: type("_D", (), {"returncode": 0})())
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 0, raising=True)
    monkeypatch.setattr(ac, "api_post", lambda *_a, **_k: {})
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    monkeypatch.setattr("shutil.which", lambda _n: None)
    monkeypatch.setattr(ac, "_install_hermes_gateway", lambda: rec.events.append(("gateway", None)))

    ac._install_hermes(switch=False, gateway=False)

    assert rec.events == []


def test_install_hermes_gateway_noop_when_venv_missing(monkeypatch) -> None:
    """No provisioned hermes binary → nothing to wire the gateway onto."""
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: False)
    called = {"ran": False}
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: called.__setitem__("ran", True))

    ac._install_hermes_gateway()

    assert called["ran"] is False


def _template_install(monkeypatch, gateway_unit, events: list | None = None):  # type: ignore[no-untyped-def]
    """Stub hal0's root-side unit template (#2943) and record the call."""
    from hal0.agents import hermes_gateway_regen as regen

    def _fake(**_k):  # type: ignore[no-untyped-def]
        if events is not None:
            events.append("gateway-install")
        gateway_unit.write_text("[Unit]\n")
        return regen.RegenResult("installed", "hermes-gateway.service: wrote it")

    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr(regen, "install_gateway_unit", _fake)


def test_install_hermes_gateway_installs_and_enables_unit(monkeypatch, tmp_path) -> None:
    """Happy path: hal0's template lays the unit down, systemctl enables and
    confirms it active, mirroring installer/install.sh's block."""
    gateway_unit = tmp_path / "hermes-gateway.service"
    calls: list[list[str]] = []

    def _fake_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        calls.append(list(argv))
        return type("_Done", (), {"returncode": 0})()

    _template_install(monkeypatch, gateway_unit)
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: True)
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", str(gateway_unit))
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(ac, "_wait_active_unit", lambda _unit, timeout=15.0: True)
    monkeypatch.setattr("hal0.agents.hermes_provision._detect_foreign_gateways", lambda **_k: [])

    ac._install_hermes_gateway()

    assert not any(c and c[0] == ac._HERMES_BIN for c in calls)
    assert ["systemctl", "daemon-reload"] in calls
    assert ["systemctl", "enable", "--now", "hermes-gateway.service"] in calls


def test_install_hermes_gateway_never_runs_hermes_as_root(monkeypatch, tmp_path) -> None:
    """#2943: under the v0.22.4 pin, upstream's `hermes gateway install
    --system` run as root resolves root's account home, writes
    hermes-gateway-<hash>.service with a baked release path and creates
    /root/.hermes. hal0 writes the unit from its own template instead, as root,
    without dropping to hal0 (#2061) and without executing anything from the
    Hermes release tree."""
    gateway_unit = tmp_path / "hermes-gateway.service"
    ran: list[list[str]] = []
    _template_install(monkeypatch, gateway_unit)
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: True)
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", str(gateway_unit))
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(ac, "_wait_active_unit", lambda _unit, timeout=15.0: True)
    monkeypatch.setattr("hal0.agents.hermes_provision._detect_foreign_gateways", lambda **_k: [])

    def _record(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        ran.append(list(argv))
        return type("_D", (), {"returncode": 0})()

    monkeypatch.setattr(subprocess, "run", _record)

    def _boom(argv: list[str], *, stdin: Any = None, extra_env: Any = None) -> int:
        raise AssertionError("gateway install must not drop to hal0 when root (#2061)")

    monkeypatch.setattr(ac, "_run_as_hal0", _boom)

    ac._install_hermes_gateway()

    assert gateway_unit.exists()
    assert not any(c and c[0] == ac._HERMES_BIN for c in ran)


def test_install_hermes_gateway_writes_dropin_before_gateway_install(monkeypatch, tmp_path) -> None:
    """The secrets drop-in must be laid down BEFORE the unit file lands, so the
    first start already has the platform tokens and hal0 never sees its own
    drop-in-less unit as a foreign poller."""
    import hal0.agents.hermes_provision as hp

    gateway_unit = tmp_path / "hermes-gateway.service"
    events: list[str] = []

    def _fake_dropin(**_k):  # type: ignore[no-untyped-def]
        events.append("dropin")
        return hp.GatewayDropinResult(outcome="written", dropin_path=str(gateway_unit))

    def _fake_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        events.append(" ".join(argv))

        class _Done:
            returncode = 0

        return _Done()

    _template_install(monkeypatch, gateway_unit, events)
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: True)
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", str(gateway_unit))
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(ac, "_wait_active_unit", lambda _unit, timeout=15.0: True)
    monkeypatch.setattr("hal0.agents.hermes_provision._detect_foreign_gateways", lambda **_k: [])
    monkeypatch.setattr("hal0.agents.hermes_provision.write_gateway_secrets_dropin", _fake_dropin)

    ac._install_hermes_gateway()

    assert "dropin" in events and "gateway-install" in events
    assert events.index("dropin") < events.index("gateway-install")


def test_install_hermes_gateway_skips_enable_on_foreign_gateway(monkeypatch, tmp_path) -> None:
    """A live foreign hermes-gateway means enabling hal0's unit too would put a
    SECOND poller on the same Telegram token (HTTP 409). The gate must skip the
    `systemctl enable --now` and leave the operator a stop command."""
    gateway_unit = tmp_path / "hermes-gateway.service"
    calls: list[list[str]] = []

    def _fake_run(argv, *_a, **_k):  # type: ignore[no-untyped-def]
        calls.append(list(argv))

        class _Done:
            returncode = 0

        return _Done()

    _template_install(monkeypatch, gateway_unit)
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: True)
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", str(gateway_unit))
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(
        "hal0.agents.hermes_provision._detect_foreign_gateways",
        lambda **_k: [
            {
                "scope": "user",
                "detail": "user-scope hermes-gateway.service at /root/.config/...",
                "stop_cmd": "systemctl --user disable --now hermes-gateway.service",
            }
        ],
    )

    ac._install_hermes_gateway()  # must not raise

    # The unit still landed, but hal0 did NOT enable/start a second poller.
    assert gateway_unit.exists()
    assert ["systemctl", "enable", "--now", "hermes-gateway.service"] not in calls


def test_install_hermes_gateway_warns_without_raising_when_unit_missing(monkeypatch) -> None:
    """`hermes gateway install` failing to lay down the unit must not raise —
    best-effort, matches install.sh's `|| warn ... continuing` posture."""
    monkeypatch.setattr(ac, "_hermes_venv_ready", lambda: True)
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", "/nonexistent/hermes-gateway.service")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: type("_D", (), {"returncode": 1})())

    ac._install_hermes_gateway()  # must not raise


# ── --reset-personas (explicit, opt-in canonical persona overwrite) ──────────
#
# RELOCATE(brain-lane) moved persona seeding out of `_INSTALL_STEPS` and into
# the hal0-api boot lifespan's `_boot_seeds` phase, which seeds idempotently
# (overwrite=False — never touches an existing persona file). That silently
# dropped `hal0 agent install hermes --repair`'s old implicit force-reset of
# personas to canonical. `--reset-personas` is the explicit, opt-in
# replacement: it reuses `hermes_provision._phase_persona_seed`'s existing
# overwrite path (no persona-writing logic duplicated in the CLI layer) via
# `ac._reset_hermes_personas`.


def test_reset_hermes_personas_overwrites_divergent_file(monkeypatch, tmp_path) -> None:
    """`_reset_hermes_personas` force-overwrites even a hand-edited persona
    file back to canonical — the exact behavior --repair used to have."""
    from hal0.agents import personas as _personas

    var_lib_root = tmp_path / "var-lib"
    monkeypatch.setattr("hal0.config.paths.var_lib", lambda: var_lib_root)

    # First call seeds the canonical defaults fresh (nothing existed yet).
    ac._reset_hermes_personas()
    persona_path = var_lib_root / "personas" / "hermes.toml"
    assert persona_path.exists()
    assert _personas.load_persona("hermes", root=persona_path.parent).display_name == "Hermes"

    # Operator hand-edits the persona (diverges from canonical).
    persona_path.write_text('[persona]\nid = "hermes"\ndisplay_name = "Custom"\n', encoding="utf-8")
    assert _personas.load_persona("hermes", root=persona_path.parent).display_name == "Custom"

    # --reset-personas forces it back to canonical, overwriting the edit.
    ac._reset_hermes_personas()
    assert _personas.load_persona("hermes", root=persona_path.parent).display_name == "Hermes"


def test_install_hermes_without_reset_personas_flag_leaves_personas_untouched(
    monkeypatch,
) -> None:
    """Default `hal0 agent install hermes` (no --reset-personas) never calls
    the overwrite path — existing personas are preserved exactly as-is."""
    called = {"reset": False}
    monkeypatch.setattr(ac, "_reset_hermes_personas", lambda: called.__setitem__("reset", True))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: type("_D", (), {"returncode": 0})())
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 0, raising=True)
    monkeypatch.setattr(ac, "api_post", lambda *_a, **_k: {})
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    monkeypatch.setattr("shutil.which", lambda _n: None)

    ac._install_hermes(switch=False, gateway=False)  # reset_personas defaults to False

    assert called["reset"] is False


def test_install_hermes_reset_personas_flag_triggers_overwrite_path(monkeypatch) -> None:
    """`_install_hermes(reset_personas=True)` calls the overwrite path after
    provisioning succeeds."""
    called = {"reset": False}
    monkeypatch.setattr(ac, "_reset_hermes_personas", lambda: called.__setitem__("reset", True))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: type("_D", (), {"returncode": 0})())
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 0, raising=True)
    monkeypatch.setattr(ac, "api_post", lambda *_a, **_k: {})
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    monkeypatch.setattr("shutil.which", lambda _n: None)

    ac._install_hermes(switch=False, gateway=False, reset_personas=True)

    assert called["reset"] is True


def test_install_hermes_reset_personas_cli_flag_parses_and_forwards(monkeypatch) -> None:
    """`hal0 agent install hermes --reset-personas` — the Typer flag itself
    parses and forwards through to `_install_hermes`."""
    from typer.testing import CliRunner

    captured: dict[str, Any] = {}

    def _fake_install_hermes(*, switch, gateway=True, reset_personas=False, terminal_tool=None):  # type: ignore[no-untyped-def]
        captured["switch"] = switch
        captured["gateway"] = gateway
        captured["reset_personas"] = reset_personas
        captured["terminal_tool"] = terminal_tool

    monkeypatch.setattr(ac, "_install_hermes", _fake_install_hermes)

    runner = CliRunner()
    res = runner.invoke(ac.app, ["install", "hermes", "--reset-personas"])

    assert res.exit_code == 0, res.output
    assert captured["reset_personas"] is True

    # Absent by default — the wiring doesn't force it on.
    captured.clear()
    res2 = runner.invoke(ac.app, ["install", "hermes"])
    assert res2.exit_code == 0, res2.output
    assert captured["reset_personas"] is False


# ── Terminal-tool opt-in (#1863) ────────────────────────────────────────────


def test_install_hermes_terminal_tool_flag_is_tri_state(monkeypatch) -> None:
    """`--terminal-tool` / `--no-terminal-tool` forward; omitting it stays None.

    ``None`` matters: it means "the operator did not answer here", which lets
    the provisioner apply its default-off / preserve-an-existing-setting rule
    instead of an install-time re-run silently flipping a working box.
    """
    from typer.testing import CliRunner

    captured: dict[str, Any] = {}

    def _fake_install_hermes(*, switch, gateway=True, reset_personas=False, terminal_tool=None):  # type: ignore[no-untyped-def]
        captured["terminal_tool"] = terminal_tool

    monkeypatch.setattr(ac, "_install_hermes", _fake_install_hermes)
    runner = CliRunner()

    assert runner.invoke(ac.app, ["install", "hermes"]).exit_code == 0
    assert captured["terminal_tool"] is None

    assert runner.invoke(ac.app, ["install", "hermes", "--terminal-tool"]).exit_code == 0
    assert captured["terminal_tool"] is True

    assert runner.invoke(ac.app, ["install", "hermes", "--no-terminal-tool"]).exit_code == 0
    assert captured["terminal_tool"] is False


def test_provision_hermes_forwards_terminal_answer_across_the_privilege_drop(
    monkeypatch,
) -> None:
    """The answer must ride an explicit env assignment, not inheritance.

    ``_run_as_hal0``'s sudo fallback resets the environment, so an inherited
    HAL0_HERMES_TERMINAL would be silently dropped there and the operator's
    opt-in would evaporate on exactly the boxes without runuser/setpriv.
    """
    from hal0.agents.hermes_provision import HERMES_TERMINAL_ENV

    captured: dict[str, Any] = {}
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/local/bin/hal0")
    monkeypatch.setattr(ac, "_hermes_root_prelude", lambda env=None: None)
    monkeypatch.setattr(ac, "_restart_hermes_after_posture_change", lambda: None)

    def _fake_run_as_hal0(argv: list[str], *, extra_env: Any = None, stdin: Any = None) -> int:
        captured["extra_env"] = extra_env
        return 0

    monkeypatch.setattr(ac, "_run_as_hal0", _fake_run_as_hal0)

    assert ac._provision_hermes(terminal_tool=True) == 0
    assert captured["extra_env"] == {HERMES_TERMINAL_ENV: "1", ac._RESTART_OWNER_ENV: "parent"}

    assert ac._provision_hermes(terminal_tool=False) == 0
    assert captured["extra_env"] == {HERMES_TERMINAL_ENV: "0", ac._RESTART_OWNER_ENV: "parent"}

    # No flag and nothing in the environment → nothing forced.
    monkeypatch.delenv(HERMES_TERMINAL_ENV, raising=False)
    assert ac._provision_hermes() == 0
    assert captured["extra_env"] == {ac._RESTART_OWNER_ENV: "parent"}

    # No flag but the installer exported an answer → forwarded verbatim.
    monkeypatch.setenv(HERMES_TERMINAL_ENV, "1")
    assert ac._provision_hermes() == 0
    assert captured["extra_env"] == {HERMES_TERMINAL_ENV: "1", ac._RESTART_OWNER_ENV: "parent"}


def test_posture_change_restarts_the_running_hermes_as_root(monkeypatch) -> None:
    """Root restarts both consumers directly — `enable --now` only activates an
    already-running unit, so without this an opt-out would report success while
    live sessions kept the execution tools."""
    calls: list[list[str]] = []
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr("os.geteuid", lambda: 0)

    class _Done:
        returncode = 0

    monkeypatch.setattr(
        subprocess, "run", lambda argv, *_a, **_k: (calls.append(list(argv)), _Done())[1]
    )

    ac._restart_hermes_after_posture_change()

    assert calls == [
        ["systemctl", "try-restart", "hal0-agent@hermes.service"],
        ["systemctl", "try-restart", "hermes-gateway.service"],
    ]


def test_posture_restart_routes_through_the_seam_when_unprivileged(monkeypatch) -> None:
    """A bare systemctl from an unprivileged euid escalates through polkit — it
    prompts (nobody is there) or fails, and the provisioning command would still
    report success. Both consumers go through the sudo -n seam instead."""
    from hal0.system.seam import SEAM_BIN

    calls: list[list[str]] = []
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr("os.geteuid", lambda: 1000)

    class _Done:
        returncode = 0

    monkeypatch.setattr(
        subprocess, "run", lambda argv, *_a, **_k: (calls.append(list(argv)), _Done())[1]
    )

    ac._restart_hermes_after_posture_change()

    assert calls == [
        ["sudo", "-n", SEAM_BIN, "try-restart-agent", "hermes"],
        ["sudo", "-n", SEAM_BIN, "svc-try-restart", "hermes-gateway"],
    ]


def test_posture_restart_covers_every_provisioning_entry_point(monkeypatch) -> None:
    """The restart lives in `_provision_hermes`, which `install`, `reprovision`,
    `bootstrap` and `upgrade` all funnel through — an opt-out via any of them
    must reach the live agent, not just the install path."""
    seen: list[str] = []
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 0, raising=True)
    monkeypatch.setattr(ac, "_restart_hermes_after_posture_change", lambda: seen.append("restart"))
    monkeypatch.delenv("HAL0_HERMES_TERMINAL", raising=False)

    ac._provision_hermes()
    assert seen == [], "no answer given — nothing to re-apply to a running agent"

    ac._provision_hermes(terminal_tool=False)
    assert seen == ["restart"]

    # The env interface is an answer too (installer/install.sh exports it).
    seen.clear()
    monkeypatch.setenv("HAL0_HERMES_TERMINAL", "0")
    ac._provision_hermes()
    assert seen == ["restart"]

    # A failed provision likewise leaves the old posture in place.
    seen.clear()
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", lambda **_k: 3, raising=True)
    assert ac._provision_hermes() == 3
    assert seen == []


def test_root_prelude_receives_the_flag_answer(monkeypatch) -> None:
    """The prelude is the only place that can write the root-only marker, so it
    has to see the CLI flag — resolving from this process' environment alone
    would record the OLD posture, and the privilege-dropped child cannot fix it."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/local/bin/hal0")
    monkeypatch.setattr(ac, "_run_as_hal0", lambda *_a, **_k: 0)
    monkeypatch.setattr(ac, "_restart_hermes_after_posture_change", lambda: None)
    monkeypatch.setattr(ac, "_hermes_root_prelude", lambda env=None: seen.update(env=env))
    monkeypatch.delenv("HAL0_HERMES_TERMINAL", raising=False)

    ac._provision_hermes(terminal_tool=True)
    assert seen["env"] == {"HAL0_HERMES_TERMINAL": "1"}

    ac._provision_hermes(terminal_tool=False)
    assert seen["env"] == {"HAL0_HERMES_TERMINAL": "0"}


def test_run_as_hal0_places_extra_env_as_env_assignments(monkeypatch) -> None:
    import subprocess as _sp

    captured: dict[str, Any] = {}

    class _Done:
        returncode = 0

    monkeypatch.setattr(_sp, "run", lambda cmd, **_k: (captured.update(cmd=cmd), _Done())[1])
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/runuser" if name == "runuser" else None
    )

    ac._run_as_hal0(
        ["hal0", "agent", "reprovision", "hermes"], extra_env={"HAL0_HERMES_TERMINAL": "1"}
    )

    cmd = captured["cmd"]
    # `env … NAME=VALUE … command` — assignments must precede the command.
    assert "HAL0_HERMES_TERMINAL=1" in cmd
    assert cmd.index("HAL0_HERMES_TERMINAL=1") < cmd.index("agent")


# ── Single-pick enforcement (Finding 11) ─────────────────────────────────────
#
# `hal0 agent install hermes` provisions locally (toolchain + bootstrap_cli)
# and writes the manager's seed TOML itself, well before it ever calls the
# daemon's /api/agents/install to honour --switch. That ordering used to let
# hermes install ALONGSIDE an existing pi-coder/opencode: by the time the
# daemon saw the request, hermes was already on disk, so AgentManager.install()
# took its "already installed" idempotent no-op path instead of raising
# AgentAlreadyInstalledError. _enforce_hermes_single_pick() closes the gap by
# checking disk-truth installed_names() up front, before any provisioning
# side effect.


def test_enforce_single_pick_noop_when_nothing_installed(monkeypatch) -> None:
    fake = _FakeAgentManager([])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    ac._enforce_hermes_single_pick(switch=False)  # must not raise

    assert fake.uninstalled == []


def test_enforce_single_pick_noop_when_only_hermes_installed(monkeypatch) -> None:
    """A bare re-install of hermes itself (no other incumbent) is not a
    single-pick conflict — the manager's own idempotent no-op handles it
    downstream."""
    fake = _FakeAgentManager(["hermes"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    ac._enforce_hermes_single_pick(switch=False)  # must not raise

    assert fake.uninstalled == []


def test_enforce_single_pick_dies_on_incumbent_without_switch(monkeypatch) -> None:
    fake = _FakeAgentManager(["pi-coder"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    with pytest.raises(SystemExit):
        ac._enforce_hermes_single_pick(switch=False)

    # Refused before touching the incumbent.
    assert fake.uninstalled == []


def test_enforce_single_pick_uninstalls_incumbent_with_switch(monkeypatch) -> None:
    fake = _FakeAgentManager(["opencode"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    ac._enforce_hermes_single_pick(switch=True)  # must not raise

    assert fake.uninstalled == ["opencode"]


# cli-kind agents (Pi) are not incumbents (#4052). The manager's rule is that
# single-pick holds among daemon-kind agents only; the pre-check used to count
# every installed agent, so a box with Pi could not provision Hermes and
# ``--switch`` removed a Pi that conflicted with nothing.


def _cli_kind_agent(monkeypatch, name: str = "widget") -> None:
    """Declare ``name`` a cli-kind agent: it installs alongside anything."""
    from hal0.agents import manager as manager_mod

    monkeypatch.setattr(manager_mod, "AGENT_KINDS", {**manager_mod.AGENT_KINDS, name: "cli"})


def test_enforce_single_pick_ignores_a_cli_kind_agent(monkeypatch) -> None:
    fake = _FakeAgentManager(["widget"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)
    _cli_kind_agent(monkeypatch)

    ac._enforce_hermes_single_pick(switch=False)  # must not exit

    assert fake.uninstalled == []


def test_enforce_single_pick_ignores_a_cli_kind_agent_beside_hermes(monkeypatch) -> None:
    """The reinstall case: Hermes' seed and a cli-kind agent are both on disk."""
    fake = _FakeAgentManager(["hermes", "widget"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)
    _cli_kind_agent(monkeypatch)

    ac._enforce_hermes_single_pick(switch=False)  # must not exit
    ac._enforce_hermes_single_pick(switch=True)  # nothing to swap either

    assert fake.uninstalled == []


@pytest.mark.parametrize(
    "installed", [["opencode"], ["widget", "opencode"], ["opencode", "widget"]]
)
def test_enforce_single_pick_names_the_daemon_incumbent(
    monkeypatch, capsys, installed: list[str]
) -> None:
    """A daemon-kind incumbent still refuses, and the message names it, not
    the cli-kind agent that happens to sort first."""
    fake = _FakeAgentManager(installed)
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)
    _cli_kind_agent(monkeypatch)

    with pytest.raises(SystemExit):
        ac._enforce_hermes_single_pick(switch=False)

    captured = capsys.readouterr()
    message = captured.out + captured.err
    assert "'opencode'" in message
    assert "'widget'" not in message
    assert fake.uninstalled == []


def test_enforce_single_pick_switch_uninstalls_only_the_daemon(monkeypatch) -> None:
    fake = _FakeAgentManager(["widget", "opencode"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)
    _cli_kind_agent(monkeypatch)

    ac._enforce_hermes_single_pick(switch=True)

    assert fake.uninstalled == ["opencode"]


def test_enforce_single_pick_treats_an_unknown_agent_as_a_daemon(monkeypatch) -> None:
    """An agent with no declared kind gets the stricter rule, as in the
    manager (``agent_kind`` defaults to daemon)."""
    fake = _FakeAgentManager(["some-future-agent"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    with pytest.raises(SystemExit):
        ac._enforce_hermes_single_pick(switch=False)

    ac._enforce_hermes_single_pick(switch=True)
    assert fake.uninstalled == ["some-future-agent"]


def test_install_hermes_refuses_when_incumbent_present_without_switch(monkeypatch) -> None:
    """End-to-end: `hal0 agent install hermes` (no --switch) against an
    existing pi-coder install must abort BEFORE the toolchain/bootstrap run
    — the actual regression this finding covers."""
    fake = _FakeAgentManager(["pi-coder"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    ran = {"toolchain": False, "bootstrap": False}
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: ran.__setitem__("toolchain", True))
    monkeypatch.setattr(
        "hal0.agents.hermes_provision.bootstrap_cli",
        lambda **_k: ran.__setitem__("bootstrap", True),
        raising=True,
    )

    with pytest.raises(SystemExit):
        ac._install_hermes(switch=False, gateway=False)

    assert ran == {"toolchain": False, "bootstrap": False}
    assert fake.uninstalled == []


def test_install_hermes_switch_uninstalls_incumbent_before_provisioning(monkeypatch) -> None:
    """`--switch` clears the incumbent first, THEN provisioning proceeds —
    same atomic-swap contract as AgentManager.install(switch=True)."""
    fake = _FakeAgentManager(["pi-coder"])
    monkeypatch.setattr(ac, "_bundled_agent_manager", lambda: fake)

    events: list[str] = []
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: type("_D", (), {"returncode": 0})())

    def _fake_bootstrap_cli(**_k):  # type: ignore[no-untyped-def]
        events.append("bootstrap_cli")
        return 0

    monkeypatch.setattr(
        "hal0.agents.hermes_provision.bootstrap_cli", _fake_bootstrap_cli, raising=True
    )
    monkeypatch.setattr(ac, "api_post", lambda *_a, **_k: {})
    monkeypatch.setattr(ac, "_api_unreachable", lambda _url: False)
    monkeypatch.setattr(ac, "_ensure_hermes_writable_or_die", lambda: None)
    monkeypatch.setattr("shutil.which", lambda _n: None)

    ac._install_hermes(switch=True, gateway=False)

    assert fake.uninstalled == ["pi-coder"]
    assert events == ["bootstrap_cli"]


# ── §7.4 privilege drop: _provision_hermes ───────────────────────────────────


def test_provision_hermes_non_root_runs_in_process(monkeypatch) -> None:
    """euid != 0 (dev / already-hal0): call bootstrap_cli in-process, no re-exec."""
    monkeypatch.setattr("os.geteuid", lambda: 1000)

    seen: dict[str, Any] = {}

    def _fake_bootstrap_cli(**kwargs):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(
        "hal0.agents.hermes_provision.bootstrap_cli", _fake_bootstrap_cli, raising=True
    )

    def _boom() -> None:
        raise AssertionError("root prelude must not run when non-root")

    monkeypatch.setattr(ac, "_hermes_root_prelude", _boom)
    monkeypatch.setattr(
        ac, "_run_as_hal0", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError())
    )

    rc = ac._provision_hermes(repair=True)

    assert rc == 0
    assert seen["repair"] is True
    assert "adopt" not in seen  # retired flag no longer threaded (O14)


def test_provision_hermes_root_drops_to_hal0(monkeypatch, tmp_path) -> None:
    """euid == 0: run the root prelude then re-exec `agent reprovision hermes` as hal0.

    Re-baselined for #2092: this used to assert the re-exec target came from
    ``shutil.which("hal0")``. That is the defect — on a box with a stale
    wrapper first on PATH (#1844) it silently re-exec'd an older hal0. The
    contract is now "the console script belonging to the RUNNING interpreter",
    so ``which`` is still stubbed here, deliberately, to prove it is NOT what
    gets chosen.
    """
    monkeypatch.setattr("os.geteuid", lambda: 0)

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    running = venv_bin / "hal0"
    running.write_text("#!/bin/sh\n", encoding="utf-8")
    running.chmod(0o755)
    monkeypatch.setattr("sys.executable", str(venv_bin / "python"))

    events: list[str] = []
    monkeypatch.setattr(ac, "_hermes_root_prelude", lambda env=None: events.append("prelude"))
    monkeypatch.setattr("shutil.which", lambda _n: "/usr/local/bin/hal0")

    captured: dict[str, Any] = {}

    def _fake_run_as_hal0(argv: list[str], *, extra_env: Any = None) -> int:
        captured["argv"] = argv
        captured["extra_env"] = extra_env
        events.append("run_as_hal0")
        return 0

    monkeypatch.setattr(ac, "_run_as_hal0", _fake_run_as_hal0)

    def _boom(**_k):  # type: ignore[no-untyped-def]
        raise AssertionError("root path must re-exec, not call bootstrap_cli in-process")

    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", _boom, raising=True)

    rc = ac._provision_hermes(repair=True, verbose=True)

    assert rc == 0
    # Prelude runs BEFORE the drop.
    assert events == ["prelude", "run_as_hal0"]
    argv = captured["argv"]
    assert argv[0] == str(running), "must re-exec the running hal0, not PATH's (#2092)"
    assert argv[1:4] == ["agent", "reprovision", "hermes"]
    assert "--repair" in argv and "--verbose" in argv
    assert "--adopt" not in argv  # retired flag never re-exec'd (O14)
    # #2445: the unsupported preview flags are refused up front, never re-exec'd.
    assert "--dry-run" not in argv and "--skip-phase" not in argv


def test_run_as_hal0_builds_runuser_argv(monkeypatch) -> None:
    """_run_as_hal0 sanitizes the env (strip HERMES_HOME, set HOME) via runuser."""
    monkeypatch.setattr("shutil.which", lambda n: "/usr/sbin/runuser" if n == "runuser" else None)

    captured: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **_k):  # type: ignore[no-untyped-def]
        captured["cmd"] = cmd
        return type("_D", (), {"returncode": 0})()

    # _run_as_hal0 imports subprocess locally; patch the module-level run.
    monkeypatch.setattr("subprocess.run", _fake_run)

    rc = ac._run_as_hal0(["/usr/local/bin/hal0", "agent", "reprovision", "hermes"])

    assert rc == 0
    cmd = captured["cmd"]
    assert cmd[:4] == ["runuser", "-u", "hal0", "--"]
    assert "env" in cmd and "-u" in cmd and "HERMES_HOME" in cmd
    # The actual command is preserved at the tail.
    assert cmd[-4:] == ["/usr/local/bin/hal0", "agent", "reprovision", "hermes"]


@pytest.mark.parametrize(
    ("flags", "named"),
    [
        (["--dry-run"], "--dry-run"),
        (["--skip-phase", "install"], "--skip-phase"),
        (["--dry-run", "--skip-phase", "mcp_wire", "--skip-phase", "smoke_tests"], "--dry-run"),
    ],
)
def test_reprovision_hermes_rejects_unsupported_preview_flags(monkeypatch, flags, named) -> None:
    """#2445: `--dry-run` used to run a full (re)install and only skip the
    report, and `--skip-phase` was parsed then dropped. The installer is one
    linear convergent pass with no plan-only mode, so both flags must fail
    fast — before the root prelude, the re-exec, or any provisioning write."""
    from typer.testing import CliRunner

    def _boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("no provisioning may run for an unsupported flag")

    monkeypatch.setattr(ac, "_provision_hermes", _boom)
    monkeypatch.setattr(ac, "_hermes_root_prelude", _boom)
    monkeypatch.setattr(ac, "_run_as_hal0", _boom)
    monkeypatch.setattr("hal0.agents.hermes_provision.bootstrap_cli", _boom, raising=True)

    res = CliRunner().invoke(ac.app, ["reprovision", "hermes", *flags])
    assert res.exit_code == 2, res.output
    assert "no such option" in res.output.lower()


def test_reprovision_hermes_help_does_not_advertise_preview_flags() -> None:
    """#2445: help must not promise a dry run or phase skipping it cannot do."""
    from typer.testing import CliRunner

    res = CliRunner().invoke(ac.app, ["reprovision", "hermes", "--help"])
    assert res.exit_code == 0
    # Rich styles each option name separately when colour is forced (CI sets
    # GITHUB_ACTIONS), splitting "--offline" with escape codes; compare plain text.
    out = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "--dry-run" not in out
    assert "--skip-phase" not in out
    assert "--offline" in out


@pytest.mark.parametrize("args", [["bootstrap", "hermes"], ["bootstrap", "hermes", "--repair"]])
def test_bootstrap_is_gone_and_provisions_nothing(monkeypatch, args) -> None:
    """#2863: `agent bootstrap` was a second name for `agent reprovision`; it has no alias."""
    from typer.testing import CliRunner

    def _boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("a removed command must not provision")

    monkeypatch.setattr(ac, "_provision_hermes", _boom)
    res = CliRunner().invoke(ac.app, args)
    assert res.exit_code == 2, res.output
    assert "no such command" in res.output.lower()


def test_reprovision_offline_sets_the_variable_the_builder_reads(monkeypatch) -> None:
    import os

    from typer.testing import CliRunner

    monkeypatch.delenv("HAL0_HERMES_OFFLINE", raising=False)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(ac, "_provision_hermes", lambda **kw: seen.update(kw) or 3)
    res = CliRunner().invoke(ac.app, ["reprovision", "hermes", "--offline", "--repair"])
    assert res.exit_code == 3, res.output
    assert seen == {"repair": True, "offline": True, "verbose": False}
    assert os.environ["HAL0_HERMES_OFFLINE"] == "1"
    monkeypatch.delenv("HAL0_HERMES_OFFLINE")


# ── Upstream reconcile after provisioning ───────────────────────────────────


def test_reprovision_reconcile_is_best_effort_when_the_api_is_down(monkeypatch) -> None:
    """A successful reprovision asks hal0-api to reconcile Hermes upstreams; an
    unreachable API only prints a dim hint and never fails the command."""
    from typer.testing import CliRunner

    monkeypatch.setattr(ac, "_provision_hermes", lambda **_k: 0)
    calls: list[str] = []

    def _boom(**_k):  # type: ignore[no-untyped-def]
        calls.append("auth_client")
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ac, "auth_client", _boom)

    res = CliRunner().invoke(ac.app, ["reprovision", "hermes"])

    assert res.exit_code == 0, res.output
    assert calls == ["auth_client"]
    assert "hal0-api not reachable" in res.output


def test_reprovision_calls_reconcile_and_posts_endpoint(monkeypatch) -> None:
    from typer.testing import CliRunner

    monkeypatch.setattr(ac, "_provision_hermes", lambda **_k: 0)
    posted: list[str] = []

    class _Resp:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def post(self, url: str) -> _Resp:
            posted.append(url)
            return _Resp()

    monkeypatch.setattr(ac, "auth_client", lambda **_k: _Client())
    monkeypatch.setattr(ac, "_api_base", lambda: "http://api.test")

    res = CliRunner().invoke(ac.app, ["reprovision", "hermes"])

    assert res.exit_code == 0, res.output
    assert posted == ["http://api.test/api/agents/hermes/reconcile-upstreams"]
    assert "not reachable" not in res.output


def test_failed_provision_skips_reconcile(monkeypatch) -> None:
    from typer.testing import CliRunner

    monkeypatch.setattr(ac, "_provision_hermes", lambda **_k: 3)
    monkeypatch.setattr(
        ac,
        "auth_client",
        lambda **_k: pytest.fail("reconcile must not run after a failed provision"),
    )

    res = CliRunner().invoke(ac.app, ["reprovision", "hermes"])

    assert res.exit_code == 3, res.output


# ── Codex P1: the root prelude mirrors the vault key before the drop ─────────


def test_root_prelude_calls_the_default_key_mirror() -> None:
    import inspect

    assert "_mirror_default_key_as_root()" in inspect.getsource(ac._hermes_root_prelude)


def test_mirror_default_key_as_root_writes_hermes_env(tmp_path, monkeypatch) -> None:
    """A box provisioned before the mirror: the vault has the key, .env does not.
    Only root can read the vault, and the provisioner runs as hal0 after the
    re-exec, so the prelude is where the key reaches $HERMES_HOME/.env."""
    from hal0.agents import hermes_provision as hp

    home = tmp_path / "hermes"
    home.mkdir()
    vault = tmp_path / "vault" / "hermes.env"
    vault.parent.mkdir()
    vault.write_text("API_SERVER_KEY=" + "v" * 43 + "\n")
    monkeypatch.setattr(hp, "HERMES_SECRETS_ENV", vault)
    monkeypatch.setenv("HERMES_HOME", str(home))
    printed: list[str] = []
    monkeypatch.setattr(ac.console, "print", lambda *a, **k: printed.append(str(a[0])))

    ac._mirror_default_key_as_root()
    assert (home / ".env").read_text() == "API_SERVER_KEY=" + "v" * 43 + "\n"
    assert any("mirrored" in line for line in printed)

    printed.clear()
    ac._mirror_default_key_as_root()  # idempotent, silent
    assert (home / ".env").read_text().count("API_SERVER_KEY=") == 1
    assert printed == []


def test_mirror_default_key_as_root_hint_on_oserror(tmp_path, monkeypatch) -> None:
    from hal0.agents import hermes_api

    def boom(_home):
        raise OSError("vault unreadable")

    monkeypatch.setattr(hermes_api, "ensure_default_key", boom)
    printed: list[str] = []
    monkeypatch.setattr(ac.console, "print", lambda *a, **k: printed.append(str(a[0])))
    ac._mirror_default_key_as_root()
    assert printed and "vault unreadable" in printed[0]


# ── --repair restores a missing gateway unit (#4080) ────────────────────────


@pytest.fixture
def _repair_env(monkeypatch, tmp_path):  # type: ignore[no-untyped-def]
    """reprovision with the provision step, the reconcile and the unit path faked."""
    unit = tmp_path / "hermes-gateway.service"
    monkeypatch.setattr(ac, "_HERMES_GATEWAY_UNIT", str(unit))
    monkeypatch.setattr(ac, "_provision_hermes", lambda **_k: 0)
    monkeypatch.setattr(ac, "_reconcile_upstreams_best_effort", lambda: None)
    monkeypatch.delenv(ac._RESTART_OWNER_ENV, raising=False)
    installs: list[str] = []
    monkeypatch.setattr(ac, "_install_hermes_gateway", lambda: installs.append("gateway"))
    return unit, installs


def _reprovision(*args: str):  # type: ignore[no-untyped-def]
    from typer.testing import CliRunner

    return CliRunner().invoke(ac.app, ["reprovision", "hermes", *args])


def test_repair_as_root_writes_a_missing_gateway_unit(_repair_env, monkeypatch) -> None:
    import os

    _unit, installs = _repair_env
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    res = _reprovision("--repair")
    assert res.exit_code == 0, res.output
    assert installs == ["gateway"]
    assert "Restoring the missing gateway unit" in res.output


@pytest.mark.parametrize("present", ["file", "mask-symlink"])
def test_repair_leaves_a_present_unit_or_a_mask_alone(_repair_env, monkeypatch, present) -> None:
    import os

    unit, installs = _repair_env
    if present == "file":
        unit.write_text("[Unit]\n")
    else:
        unit.symlink_to("/dev/null")  # `systemctl mask` leaves exactly this
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    res = _reprovision("--repair")
    assert res.exit_code == 0, res.output
    assert installs == []


def test_plain_reprovision_does_not_touch_the_gateway(_repair_env, monkeypatch) -> None:
    import os

    _unit, installs = _repair_env
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    res = _reprovision()
    assert res.exit_code == 0, res.output
    assert installs == []


def test_the_reexecd_child_leaves_it_to_the_root_parent(_repair_env, monkeypatch) -> None:
    import os

    _unit, installs = _repair_env
    monkeypatch.setattr(os, "geteuid", lambda: 999)
    monkeypatch.setenv(ac._RESTART_OWNER_ENV, "parent")
    res = _reprovision("--repair")
    assert res.exit_code == 0, res.output
    assert installs == []
    assert "missing" not in res.output


def test_repair_not_as_root_names_the_command_that_can(_repair_env, monkeypatch) -> None:
    import os

    _unit, installs = _repair_env
    monkeypatch.setattr(os, "geteuid", lambda: 999)
    res = _reprovision("--repair")
    assert res.exit_code == 0, res.output
    assert installs == []
    assert "hermes-gateway unit missing" in res.output
    assert "sudo hal0 agent reprovision hermes --repair" in res.output


def test_a_failed_repair_does_not_touch_the_gateway(_repair_env, monkeypatch) -> None:
    import os

    _unit, installs = _repair_env
    monkeypatch.setattr(ac, "_provision_hermes", lambda **_k: 4)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    res = _reprovision("--repair")
    assert res.exit_code == 4
    assert installs == []
