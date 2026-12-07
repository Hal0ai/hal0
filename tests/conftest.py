"""Shared pytest fixtures for hal0 tests."""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import tempfile
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.exceptions import StarletteDeprecationWarning

# Test collection must not import the application against the host's FHS
# config. In particular, /etc/hal0/hal0.toml may be root-only on a deployed
# machine. Set an isolated root before importing hal0.api below.
#
# #1490: unlike every other test's isolation root, this one is NOT a
# `tmp_path`-family fixture dir, so pytest's own `tmp_path_retention_*`
# settings never see it — it was leaking one directory per collection
# forever. It's cheap (import-time scaffolding only, not a fixture that
# writes model/registry payloads), but a leak is a leak; clean it up
# ourselves at interpreter exit.
_collection_hal0_home: str | None = None
if not os.environ.get("HAL0_HOME") and not os.access("/etc/hal0/hal0.toml", os.R_OK):
    _collection_hal0_home = tempfile.mkdtemp(prefix="hal0-pytest-")
    os.environ["HAL0_HOME"] = _collection_hal0_home
    atexit.register(shutil.rmtree, _collection_hal0_home, ignore_errors=True)

from fastapi import FastAPI  # noqa: E402

# starlette >= 1.3 warns at import time that its TestClient wants `httpx2`
# instead of `httpx`. That warning fires exactly once, in this module, so it is
# silenced here and not in pyproject's `filterwarnings`: an ini filter loses to a
# command-line `-W error` (which is applied after it), so `pytest -W error`
# died at conftest import. A filter installed by the module itself wins over
# both.
warnings.filterwarnings("ignore", category=StarletteDeprecationWarning)

from fastapi.testclient import TestClient  # noqa: E402

from hal0.api import create_app, memory_source  # noqa: E402
from tests.fixtures.memory_budget import MemoryBudgetStub  # noqa: E402

# The real collector, held before any test patches it (``real_memory_budget`` restores it).
_real_collect_memory_budget = memory_source.collect_memory_budget

# Keep the isolated root only for application import/collection. Tests that
# assert default FHS paths must see HAL0_HOME unset; runtime fixtures provide
# their own temporary roots when isolation is required.
if _collection_hal0_home is not None:
    os.environ.pop("HAL0_HOME", None)

# [memory].enabled defaults to True in the schema, so the bulk of the suite
# — which exercises the memory MCP, the /api/memory/* routes, and the
# Hermes memory provider with memory PRESENT — gets it for free via the
# `app`/`client` fixtures' `tmp_hal0_home` isolation, no env var needed. The
# dedicated gate test (tests/api/test_memory_gate.py) writes memory.enabled
# = false explicitly per-test to cover the off path.

pytest_plugins = ()


# Verbs that mutate system-daemon state. Each one trips polkit on a real
# host: the test hangs on an "Authentication is required to manage system
# service or unit files" dialog until its subprocess timeout expires, and
# on a headless/CI box it silently fails instead. Read-only verbs
# (is-active, show, list-units, ...) are left alone — they need no
# authorization and several probes legitimately shell out to them.
_SYSTEMCTL_MUTATING_VERBS = frozenset(
    {
        "start",
        "stop",
        "restart",
        "try-restart",
        "reload",
        "reload-or-restart",
        "enable",
        "disable",
        "mask",
        "unmask",
        "daemon-reload",
        "daemon-reexec",
        "set-property",
        "kill",
    }
)


# The privilege seam (installer/wrappers/hal0-systemctl, reached as
# `sudo -n /usr/lib/hal0/bin/hal0-systemctl <verb> <id>`) is the SUPPORTED way
# to reach a mutating verb off root — so the production code the guard below
# protects against now legitimately spells its argv as `sudo ...` rather than
# `systemctl ...`. From a test that is still a real escalation attempt against
# the real host, just one indirection further out, so it must be rejected on
# exactly the same terms. Unwrap `sudo [-n|-u X|...] <bin> ...` and judge the
# wrapped command instead of stopping at argv[0].
_SUDO_NAMES = frozenset({"sudo", "doas", "pkexec"})
_SEAM_BIN_NAMES = frozenset({"hal0-systemctl"})


def _strip_sudo(parts: list[str]) -> list[str]:
    """Drop a leading ``sudo``/``doas``/``pkexec`` and its option words."""
    if not parts or Path(parts[0]).name not in _SUDO_NAMES:
        return parts
    rest = parts[1:]
    while rest and rest[0].startswith("-"):
        # -u/--user take a value; the flags hal0 actually uses (-n) do not.
        takes_value = rest[0] in {"-u", "--user", "-g", "--group"}
        rest = rest[2:] if takes_value and len(rest) > 1 else rest[1:]
    return rest


def _reject_privileged_systemctl(argv: object) -> None:
    """Raise if ``argv`` is a systemctl invocation that would need polkit.

    Called from the autouse guard below on every ``subprocess`` entry
    point. Anything that mutates units must go through an injected fake;
    reaching the real system bus from a test is always a bug in the test
    (a missing mock), never intended behavior.

    Covers three shapes, all equivalent in effect:
      * ``systemctl stop <unit>``                     — bare escalation.
      * ``sudo -n .../hal0-systemctl stop-agent <id>`` — via the privilege seam.
      * ``sudo systemctl stop <unit>``                 — sudo'd bare systemctl.
    """
    if isinstance(argv, str):
        parts = argv.split()
    elif isinstance(argv, (list, tuple)):
        parts = [str(a) for a in argv]
    else:
        return
    if not parts:
        return

    inner = _strip_sudo(parts)
    if not inner:
        return
    program = Path(inner[0]).name

    if program in _SEAM_BIN_NAMES:
        # Seam verbs are `<systemctl-verb>` (slot family) or
        # `<systemctl-verb>-agent` (agent family); both mutate. The
        # non-systemctl file verbs (write-quadlet, remove-quadlet, ...) mutate
        # /etc as root, which a test must never do either.
        #
        # `help`, `check-dropin`, `check-quadlet` and `check-dnat` are the
        # exceptions: all four are pure — they read stdin/argv (and, for
        # check-dnat, LIST the nft ruleset and running containers), write
        # nothing, and never touch systemd or the firewall. Running the real
        # script IS the point for those (tests/installer's #1716 + #1740 +
        # #1814 suites exercise the root-side allow-lists against the shipped
        # bash), and none needs sudo or root. `dnat-snapshot` (#3724) is the
        # same: a pure listing, exercised against stub nft/iptables/podman.
        # `check-hs-decide-unit` (#3757) is pure too: it prints the unit its
        # argv renders to and writes nothing.
        seam_verb = next((p for p in inner[1:] if not p.startswith("-")), "")
        if seam_verb and seam_verb not in {
            "help",
            "",
            "check-dropin",
            "check-quadlet",
            "check-dnat",
            "dnat-snapshot",
            "check-hs-decide-unit",
        }:
            raise AssertionError(
                f"test tried to run the hal0-systemctl privilege seam for real: {parts!r}. "
                "Inject a fake runner (or patch hal0.system.seam.agent_unit_argv) instead — "
                "this shells out to sudo on a developer machine."
            )
        return

    if program != "systemctl":
        return
    verbs = [p for p in inner[1:] if not p.startswith("-")]
    if verbs and verbs[0] in _SYSTEMCTL_MUTATING_VERBS:
        raise AssertionError(
            f"test tried to run privileged systemctl against the real system bus: {parts!r}. "
            "Inject a fake runner (or monkeypatch the probe) instead — this raises a polkit "
            "password prompt on a developer machine and hangs the suite."
        )


@pytest.fixture(autouse=True)
def _brain_lane_record_in_tmp(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the brain lane's write record (#4225) out of the real state directory.

    The lane runs in every app lifespan; without this a test run on a machine
    with a writable /var/lib/hal0 would write its record there, and one test's
    record would make the next one skip its publishes.
    """
    from hal0.memory import brain_lane_record

    monkeypatch.setattr(
        brain_lane_record, "record_path", lambda: tmp_path / "state" / "memory-brain-lane.json"
    )


@pytest.fixture(autouse=True)
def _no_real_systemctl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard-fail any test that shells out to a mutating ``systemctl``.

    Regression guard: ``HermesDriver._stop_services`` was a staticmethod
    calling the module-global ``subprocess``, bypassing the driver's own
    ``runner`` injection point, so all twelve ``uninstall()`` tests ran
    ``systemctl stop`` + ``systemctl disable hal0-agent@hermes.service``
    on the host. That's invisible in the test output — it shows up as a
    slow suite and a stack of polkit dialogs. Fail loudly at the call
    site instead so the next such leak is a one-line traceback.

    Only ``Popen`` is patched: ``run``/``call``/``check_call``/
    ``check_output`` all resolve ``Popen`` from module globals at call
    time, so one choke point covers them — including callers that
    captured ``subprocess.run`` by reference at import time. Rebinding
    the functions themselves would also break identity assertions like
    ``InstallIO.run is subprocess.run``.
    """
    import subprocess as _sp

    real_popen = _sp.Popen

    class _GuardedPopen(real_popen):  # type: ignore[misc,valid-type]
        def __init__(self, args: object, *pargs: object, **kwargs: object) -> None:
            _reject_privileged_systemctl(args)
            super().__init__(args, *pargs, **kwargs)

    monkeypatch.setattr(_sp, "Popen", _GuardedPopen)


#: The account running the suite, captured before any test fakes ``geteuid``.
_REAL_EUID = os.geteuid()


@pytest.fixture(autouse=True)
def _suite_account_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the account running the suite stand in for root in ``nofollow``.

    Many tests fake ``os.geteuid() == 0`` to drive a root branch against a
    ``tmp_path`` tree, which the real euid owns. ``hal0.security.nofollow``
    trusts directories owned by root or the euid, so under the fake it would
    refuse every such tree as "not root's". Tests that exercise the ownership
    check set ``_trusted_uids`` themselves, after this fixture.
    """
    from hal0.security import nofollow

    monkeypatch.setattr(nofollow, "_trusted_uids", lambda: frozenset({0, _REAL_EUID}))


@pytest.fixture(autouse=True)
def _hermetic_port_dnat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the slot-side DNAT audit (#3724) off the host's real firewall.

    The watchdog audits a slot's port at its /health strike threshold, and
    every slot start schedules a box-wide recheck. Unstubbed, a test would
    shell out to nft/iptables/podman on the developer's machine (and could
    reload its networks). The audit reports "unavailable" instead, which is
    the generic path every existing test expects; DNAT tests override this
    with their own fake snapshot.
    """
    from hal0.slots import port_dnat
    from hal0.system import netavark

    def _unavailable() -> netavark.DnatSnapshot:
        raise netavark.NetavarkUnavailable("test suite: no firewall")

    monkeypatch.setattr(port_dnat, "_read_snapshot", _unavailable)
    netavark.RELOAD_GATE.reset()


@pytest.fixture(autouse=True)
def _no_static_slot_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence the lifespan's static slot-TOML seeding (flm/tts/rerank/
    utility/img/agent/brain — #1218) for the whole suite by default.

    That hook exists so `hal0 update` converges an existing box; every
    other test's contract (documented on ``app`` below) is an EMPTY
    config tree on TestClient boot — first_run flags, slot-capacity
    math, and install/apply model-pick logic all assume zero slots
    pre-exist. tests/api/test_startup_slot_seed.py overrides this
    fixture (same name) to exercise the real behavior.
    """
    import hal0.install.static_seeds as static_seeds_mod

    monkeypatch.setattr(static_seeds_mod, "seed_static_slots", lambda **_kw: [])


@pytest.fixture(autouse=True)
def _hermetic_port_listeners(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blind the port registry to the HOST's real sockets, suite-wide.

    ``hal0.ports`` counts live LISTEN sockets inside the port pool as
    claims — correct on a real box, where auto-assign must not hand out a
    port something is bound to. In a unit test it makes the result depend on
    whatever the dev/CI box happens to be listening on: with 8081 bound, a
    slot asking for 8081 is granted 8082 instead, and the test fails on the
    ambient network rather than on the slot code it means to exercise.

    This fixture is the single owner of that blindness for the whole suite
    (it used to live separately in ``tests/api/conftest.py`` and
    ``tests/golden_paths/conftest.py``, which is why ``tests/slots`` kept
    depending on the host's free ports — #3465). A test that WANTS the
    listener behaviour overrides ``hal0.ports._listener_claims`` itself.
    """
    from hal0 import ports as _ports

    monkeypatch.setattr(_ports, "_listener_claims", lambda start, end: [])


@pytest.fixture(autouse=True)
def _no_boot_openwebui_reconcile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence the lifespan's Open WebUI bridge-client mint and env render.

    ``hal0.api._boot_openwebui_bridge_client`` mints the ``openwebui`` bridge client and
    re-renders ``openwebui.env`` once per boot. Tests that boot the app rarely care, and
    on a dev box with Open WebUI installed it would reach for the real unit. It runs on a
    worker thread, so letting it run would also race the first request of every test.
    tests/api/test_boot_bridge.py overrides this to prove the hook fires.
    """
    from hal0.components import openwebui_arm

    monkeypatch.setattr(openwebui_arm, "reconcile_openwebui_env_at_boot", lambda: None)


@pytest.fixture(autouse=True)
def _no_store_change_left_over() -> Iterator[None]:
    """Start and end every test with the model store neither claimed nor held (#3987).

    The claim and the writers' holds are process-wide state in
    ``hal0.registry.model_store``. A test that stops in the middle of a change
    or a writer (a failed assertion, a cancelled task, a loop torn down under
    it) would otherwise leave every later test in the run refused with 409
    ``models.store_migration_running`` or ``models.store_busy``.
    """
    from hal0.api.routes import settings as settings_routes
    from hal0.registry import model_store

    model_store.end_store_change()
    model_store._STORE_WRITERS.clear()
    yield
    model_store.end_store_change()
    model_store._STORE_WRITERS.clear()
    settings_routes._STORE_CHANGES.clear()


@pytest.fixture(autouse=True)
def _slot_output_sanity_passes_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the slot output-sanity gate (#1922) without a model server.

    Every ``load()`` of a ``type=llm`` slot now ends with one real completion
    against the slot's port — the gate that stops a garbage backend from being
    published as READY (#1888). No unit test has a llama-server behind that
    port: the probe would resolve to a connection error and fail every load in
    the suite, which is a fact about the test environment, not about the code
    under test. Default the verdict to "the model answered correctly", the
    same claim every container-provider double already makes about its unit.

    Tests that exercise the gate override this: ``tests/slots/conftest.py``'s
    ``container_stub`` routes the probe at the fake provider's ``sanity_output``,
    and ``tests/slots/test_output_sanity_gate.py`` drives the real probe
    against a real loopback server.
    """
    from hal0.slots.output_sanity import SanityVerdict

    async def _passing_probe(port: int, **_kw: object) -> SanityVerdict:
        return SanityVerdict(ok=True, status="ok", sample="Paris")

    monkeypatch.setattr("hal0.slots.output_sanity.probe", _passing_probe)


@pytest.fixture(autouse=True)
def _flm_id_tag_memo_isolated() -> Iterator[None]:
    """Start and end every test with an empty FLM ``-FLM`` id -> tag memo.

    ``flm_id_to_tag`` memoizes resolved ids at module scope; without this a
    test that resolved ``gemma4-it-e2b-FLM`` against a fake catalog would
    answer for every later test that expects the id to be unknown.
    """
    from hal0.providers import flm

    flm._FLM_ID_TAG_MEMO.clear()
    yield
    flm._FLM_ID_TAG_MEMO.clear()


@pytest.fixture(autouse=True)
def _store_not_nfs_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force ``hal0.config.store.is_nfs_path`` to False for the whole suite.

    ML-3's NFS-relabel-omission fix (plan §23.3d) detects the REAL host's
    ``/proc/mounts`` — on a dev box that happens to NFS-mount
    ``/mnt/ai-models`` (a common hal0 deployment shape), that's a true
    positive: mount-rendering tests hardcoding ``/mnt/ai-models`` as their
    model-store literal would otherwise pass/fail based on the CI host's
    actual mount table, not the code under test. Force the deterministic
    "local filesystem" default suite-wide; ``tests/config/test_store.py``
    overrides this per-test to exercise the real NFS-detection branch.
    """
    monkeypatch.setattr("hal0.config.store.is_nfs_path", lambda _p: False)


@pytest.fixture(autouse=True)
def _auth_dev_open_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the KB-1/§1 auth middleware into dev-open for the whole suite.

    ``require_auth_enabled()`` derives its default from process env: it
    enforces when the bind host is non-loopback OR a key is configured.
    Some tests legitimately write those into ``os.environ`` (e.g.
    ``tests/install/test_answers.py`` asserts the answers-apply path sets
    ``HAL0_BIND_HOST=0.0.0.0``), and that value LEAKS to later tests in the
    same pytest process — flipping the middleware on and 401-ing every
    unrelated endpoint test that hits ``/v1`` or an ``/api`` admin route
    anonymously. Pinning ``HAL0_REQUIRE_AUTH=0`` here makes the ~700-test
    suite deterministically dev-open regardless of leakage; the auth tests
    that need enforcement opt in explicitly (their own ``monkeypatch.setenv``
    runs after this fixture and wins), and the posture-derivation tests in
    ``tests/api/test_auth_core.py`` ``delenv`` it first to exercise the
    bind/key-derived default.

    #1822 added a SECOND consumer of the same leaked ``HAL0_BIND_HOST``: the
    posture-coupled ADMIN gate (``hal0.api.auth._lan_admin_gate``) fires
    whenever the bind reads non-loopback, an admin key is configured, AND the
    request's own peer isn't loopback — and it does that regardless of
    ``HAL0_REQUIRE_AUTH``. ``TestClient``'s default peer is
    ``("testclient", 50000)``, not loopback, so a leaked
    ``HAL0_BIND_HOST=0.0.0.0`` plus any test that also sets
    ``HAL0_ADMIN_KEY`` would 401 unrelated ADMIN-route tests the same way the
    old bind-derived ``require_auth_enabled()`` default used to. Pinning
    ``HAL0_BIND_HOST=127.0.0.1`` here closes that the same way: tests that
    need the LAN-bound gate set their own ``HAL0_BIND_HOST`` after this
    fixture runs and win.
    """
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "0")
    monkeypatch.setenv("HAL0_BIND_HOST", "127.0.0.1")


def _test_only_absent_record_policy(scope):
    """TEST SUITE ONLY: a connection record for a request no real server accepted.

    ``TestClient`` and ``httpx.ASGITransport`` never run hal0's uvicorn
    protocol, so no request they send carries the accept-time record
    (``hal0.api.local_attribution``). In production a missing record is
    unattributed. Here a loopback peer reads as root and anything else as a
    network caller, so tests that use a loopback peer keep behaving as a
    caller at the console would (#4184). This lives in ``tests/`` only:
    ``tests/security/test_local_attribution_fallback_guard.py`` fails if
    ``src/`` names it or reads an environment variable to pick a policy.
    """
    import ipaddress

    from hal0.api import local_attribution as la

    client = scope.get("client")
    try:
        loopback = bool(client) and ipaddress.ip_address(str(client[0])).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        return la.Attribution("attributed", uid=0, path="test-fallback", peer=tuple(client))
    return la.Attribution("network", peer=tuple(client) if client else None)


@pytest.fixture(autouse=True)
def _local_attribution_trusts_test_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install :func:`_test_only_absent_record_policy` for every test (#4184).

    A test that needs production's answer for a missing record sets
    ``hal0.api.local_attribution._absent_record_policy`` back to
    ``_production_absent_record_policy`` itself.
    """
    from hal0.api import local_attribution

    monkeypatch.setattr(local_attribution, "_absent_record_policy", _test_only_absent_record_policy)


@pytest.fixture(autouse=True)
def _bridge_enabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the agent bridge recorded as enabled (ADR-0043).

    ``[bridge].enabled`` is process state on :mod:`hal0.api.auth`, recorded by
    the ``bridge_store`` boot phase. A test that boots an app with the bridge
    disabled would otherwise leave it off for every later test in the same
    worker that drives the auth middleware without booting an app.
    """
    from hal0.api import auth

    monkeypatch.setattr(auth, "_bridge_enabled", True)


@pytest.fixture(autouse=True)
def _isolate_hal0_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests away from host FHS state, including non-API unit tests.

    Also keeps app boot off the network: no runner-image catalogue sync.
    """
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    monkeypatch.setenv("HAL0_RUNNER_CATALOGUE_SYNC", "0")
    # No refresh-policy task at app boot (hal0.memory.refresh_runner).
    monkeypatch.setenv("HAL0_MEMORY_REFRESH_POLICY", "0")
    # App boot runs the Hermes key sweep (hermes_api.ensure_profile_keys),
    # which appends API_SERVER_KEY to profile .env files under HERMES_HOME. A
    # suite run on a box with a live Hermes tree must never touch it.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))


@pytest.fixture(autouse=True)
def _isolate_privileged_host_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep ``activate_release`` and its ``refresh_*`` helpers off the host's system paths.

    ``activate_release`` runs every root-gated writer unconditionally: it links
    the running venv's ``hal0`` / ``hal0-agent`` shims into ``HAL0_PATH_LINK_DST``,
    installs the sudo wrappers and sudoers grants, refreshes the GPU-perms unit,
    and ``remove_retired_artifacts`` unlinks retired wrappers, sudoers files and
    ``hal0-slot@*`` units. Under ``os.geteuid() == 0`` a suite run on an installed
    box would rewrite or delete the real files; the PATH links were observed
    dangling into an ephemeral uv env (#2261). Point every one of those
    destinations under ``tmp_path`` for every test.

    Tests that care about a destination (``test_path_link_refresh``,
    ``test_wrapper_refresh``'s ``seam_dirs``, ``test_retired_artifacts``,
    ``test_gpu_perms_unit``) patch it themselves after this fixture and win.
    """
    monkeypatch.setattr(
        "hal0.updater.updater.HAL0_PATH_LINK_DST", tmp_path / "usr-local-bin" / "hal0"
    )
    monkeypatch.setattr("hal0.system.seam_check.SEAM_BIN_DIR", tmp_path / "usr-lib-hal0-bin")
    monkeypatch.setattr("hal0.system.seam_check.SUDOERS_DIR", tmp_path / "etc-sudoers.d")
    monkeypatch.setattr("hal0.updater.updater.SYSTEMD_UNIT_DIR", tmp_path / "etc-systemd-system")
    monkeypatch.setattr(
        "hal0.updater.updater.GPU_PERMS_UNIT_DST",
        tmp_path / "etc-systemd-system" / "hal0-gpu-perms.service",
    )
    # #4003: the memory engine's offline-gate drop-in and the gate's runtime
    # file, read by the offline-start report (the gate itself is found under
    # SEAM_BIN_DIR above).
    monkeypatch.setattr(
        "hal0.memory.offline_start.GATE_DROPIN_PATH",
        tmp_path / "etc-systemd-system" / "hindsight-api.service.d" / "zzzz-hal0-offline-gate.conf",
    )
    monkeypatch.setattr(
        "hal0.memory.offline_start.RUNTIME_ENV_FILE",
        tmp_path / "run-hal0-hindsight" / "offline.env",
    )
    # ... and the host's systemd version (`systemctl --version`), read by the
    # report and by the updater's drop-in delivery: a box new enough by default.
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: 259)


@contextlib.contextmanager
def restore_hal0_logger() -> Iterator[None]:
    """Put the ``hal0`` logger's handlers, propagate flag and level back afterwards.

    ``hal0 serve`` installs hal0's own log handler and stops the ``hal0`` tree
    propagating to the root (#4087). A test that runs the real ``serve``
    through ``CliRunner`` would otherwise leave that for the rest of the
    worker, bound to the runner's swapped stderr, and a later ``caplog`` test
    on a ``hal0.*`` logger would capture nothing.
    """
    import logging

    logger = logging.getLogger("hal0")
    handlers, propagate, level = list(logger.handlers), logger.propagate, logger.level
    try:
        yield
    finally:
        logger.handlers[:] = handlers
        logger.propagate = propagate
        logger.setLevel(level)


@pytest.fixture(autouse=True)
def _hal0_logger_restored() -> Iterator[None]:
    """Every test leaves the ``hal0`` logger as it found it (#4087)."""
    with restore_hal0_logger():
        yield


@pytest.fixture(autouse=True)
def _isolate_memory_engine_evidence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the memory embedder record off the host's ``hindsight-api`` unit (#3518).

    Rendering the engine environment, the embedder status route and two doctor
    rows ask what the engine runs: ``systemctl show``, the engine's
    ``/proc/<pid>/environ`` and ``/etc/hal0/hindsight-llm.env``. On a box with
    hal0 installed that is the real engine, and a test would record or render
    whatever it happens to be on. By default no engine is running, no unit is
    known and the environment file is absent, so only hal0's own drop-in file
    (itself redirected by the tests that write one) can name an embedder.

    A test that wants evidence passes ``evidence=`` to the record functions,
    passes its own layers (they win over these defaults), or patches
    ``hal0.memory.embedder_record.engine_evidence`` itself.
    """
    from hal0.memory import embedder_record, extraction_env

    real = extraction_env.effective_engine_embedder

    def _no_host_engine(**kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("read_process_env", lambda _keys: None)
        kwargs.setdefault("env_file", tmp_path / "no-hindsight-llm.env")
        if kwargs.get("unit_env") is None and kwargs.get("show_unit_env") is None:
            kwargs["unit_env"] = {}
        return real(**kwargs)

    monkeypatch.setattr(embedder_record, "engine_evidence", _no_host_engine)


@pytest.fixture(scope="function")
def app(tmp_hal0_home: str) -> FastAPI:
    """Return a fresh FastAPI app instance, filesystem-isolated under tmp_hal0_home.

    Auto-applying tmp_hal0_home means every TestClient-driven test starts
    against an empty config tree — no host /etc/hal0/slots/*.toml leaks
    into upstream registration, no host /var/lib/hal0/registry leaks into
    the model list. Tests that need to populate config should write into
    ``Path(tmp_hal0_home) / "etc" / "hal0" / ...`` before constructing
    the client.
    """
    return create_app()


@pytest.fixture(scope="function")
def client(app: FastAPI) -> Iterator[TestClient]:
    """TestClient with lifespan executed (so app.state singletons exist)."""
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="function")
def tmp_hal0_home(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> str:
    """Set HAL0_HOME to a temporary directory for filesystem isolation.

    Also opts the systemd-override renderer into the HAL0_HOME branch so
    unit-template tests write under tmp_path instead of /etc/systemd/system,
    and points the avahi services dir under the same tree so the ownership
    table's /etc/avahi/services row (#2059) never observes — or drifts
    against — the host's real avahi install.
    """
    home = str(tmp_path)
    monkeypatch.setenv("HAL0_HOME", home)
    monkeypatch.setenv("HAL0_OVERRIDE_DIR", "hal0_home")
    monkeypatch.setenv("HAL0_AVAHI_SERVICES_DIR", str(tmp_path / "etc" / "avahi" / "services"))
    return home


@pytest.fixture(autouse=True)
def _clear_image_present_cache():
    """Reset slot_view's process-global image-presence TTL cache per test.

    The cache exists so the dashboard's 2.5 s poll doesn't re-run
    ``podman image inspect`` per slot per poll; across tests it would leak
    one test's patched ``image_present`` answer into the next.
    """
    from hal0 import slot_view

    slot_view._image_present_cache.clear()
    yield
    slot_view._image_present_cache.clear()


@pytest.fixture(autouse=True)
def memory_budget(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryBudgetStub]:
    """Give every test a fixed memory budget, so none reads this machine's RAM, cgroup or GPU.

    ``hal0.api.memory_source.collect_memory_budget`` is replaced by a stub (see
    ``tests/fixtures/memory_budget.py``) that answers a box with no GPU lane: its fit is
    unknown, so an image render is never refused on it. A test of a fit sets
    ``memory_budget.result`` (a ``MemoryBudget``, or an exception to raise) and may read
    ``memory_budget.apps``. The stub is checked against the collector's real signature, and a
    call that does not match it fails the test at teardown even where the caller swallows
    the error. A test that needs the real collector asks for ``real_memory_budget``.
    """
    stub = MemoryBudgetStub()
    monkeypatch.setattr("hal0.api.memory_source.collect_memory_budget", stub)
    yield stub
    assert not stub.drift, (
        f"collect_memory_budget was called with a signature it does not have: {stub.drift}"
    )


@pytest.fixture(autouse=True)
def _component_unit_enabled_stub(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No test asks the host's systemd whether a component's unit is enabled (#4065).

    ``component_status_snapshot`` runs ``systemctl is-enabled`` for a component
    whose install probe finds nothing, and many tests reach the snapshot
    (status, the updater routes, the agents overview). On a machine where that
    unit happens to be enabled the row would read ``broken`` and the test would
    depend on its host. The probe answers "not enabled" here; a test of the
    probe itself asks for ``real_component_unit_enabled``. Yields the real
    function for that fixture.
    """
    from hal0.components import status

    real = status._unit_enabled
    monkeypatch.setattr(status, "_unit_enabled", lambda _service_id: False)
    return real


@pytest.fixture
def real_component_unit_enabled(
    _component_unit_enabled_stub: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opt a test out of the stub above: the real probe runs (patch ``subprocess.run``)."""
    from hal0.components import status

    monkeypatch.setattr(status, "_unit_enabled", _component_unit_enabled_stub)


@pytest.fixture
def real_memory_budget(memory_budget: MemoryBudgetStub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt a test out of the ``memory_budget`` stub: the real collector answers again.

    The test then owns what the collector reads (patch ``memory_source.read_ram``, set
    ``app.state.hardware_stats``, and so on). Depending on ``memory_budget`` first makes this
    patch land after the stub's, so it is undone before it.
    """
    monkeypatch.setattr("hal0.api.memory_source.collect_memory_budget", _real_collect_memory_budget)


def _coverage_active(config: pytest.Config) -> bool:
    """True when pytest-cov is tracing this run (``--cov``; CI no longer passes it, so in
    practice a local coverage run)."""
    return config.pluginmanager.hasplugin("_cov") and bool(
        getattr(config.option, "cov_source", None)
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="Run only shard I of N (1-based). Whole test files are assigned to shards "
        "by test count, so the N shards together run every test exactly once.",
    )


def assign_shards(nodeids: list[str], total: int) -> dict[str, int]:
    """Map each test file to a 1-based shard, balancing the number of tests.

    Files are placed largest first onto the shard with the fewest tests so far
    (ties go to the lowest shard, then the path). Every shard collects the same
    items in CI, so each computes the same map. Whole files stay together,
    which keeps module- and class-scoped fixtures in one process.
    """
    counts: dict[str, int] = {}
    for nodeid in nodeids:
        path = nodeid.split("::", 1)[0]
        counts[path] = counts.get(path, 0) + 1
    load = [0] * total
    assignment: dict[str, int] = {}
    for path, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        slot = load.index(min(load))
        load[slot] += count
        assignment[path] = slot + 1
    return assignment


def _parse_shard(spec: str) -> tuple[int, int]:
    try:
        index, total = (int(part) for part in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard expects I/N, got {spec!r}") from None
    if total < 1 or not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {spec}: I must be between 1 and N")
    return index, total


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply ``--shard``, then skip ``@pytest.mark.timing`` tests under coverage.

    A wall-clock bound measures the code, not the tracer: under ``--cov`` the
    redaction scans run 5-14x slower on 3.12/3.13, so a linear-time guard
    fails on main pushes while the code is fine (it passes in ~1s untraced).
    The PR leg runs without coverage and still enforces every bound.
    """
    spec = config.getoption("--shard")
    if spec:
        index, total = _parse_shard(spec)
        assignment = assign_shards([item.nodeid for item in items], total)
        kept, dropped = [], []
        for item in items:
            mine = assignment[item.nodeid.split("::", 1)[0]] == index
            (kept if mine else dropped).append(item)
        if dropped:
            items[:] = kept
            config.hook.pytest_deselected(items=dropped)
    if not _coverage_active(config):
        return
    skip = pytest.mark.skip(reason="wall-clock bound is meaningless under coverage tracing")
    for item in items:
        if "timing" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _empty_lane_dropin_dir(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Config migration v5 reads the engine's drop-in directory; never the host's /etc."""
    from hal0.config.migrations import v5

    monkeypatch.setattr(v5, "DROP_IN_DIR", tmp_path_factory.mktemp("lane-dropins"))


@pytest.fixture(autouse=True)
def _no_host_decision_unit(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Config migration v6 reads whether the decision unit file exists (#3757).

    Point it at a path that does not exist so no test reads the host's /etc;
    a test that needs the unit patches ``v6.DECISION_UNIT_PATH`` itself.
    """
    from hal0.config.migrations import v6

    monkeypatch.setattr(
        v6, "DECISION_UNIT_PATH", tmp_path_factory.getbasetemp() / "no-hal0-hs-decide.service"
    )
