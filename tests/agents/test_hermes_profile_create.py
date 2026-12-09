"""Creating a Hermes profile from the Agents page leaves a whole profile or nothing."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.agents import hermes_cli_runner, hermes_profile_create
from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.agents2 import router
from hal0.identity import Grants, IdentityStore
from hal0.identity.caller import Caller
from hal0.security.exposure import AuthClass, classify

ADMIN = "admin-key-for-profile-create-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}


class FakeHermes:
    """Stands in for the ``hermes`` binary: ``profile create|delete|list``."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[list[str]] = []
        self.fail_create = False
        self.timeout_create = False
        self.fail_delete = False
        self.on_create: Any = None

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        assert kw.get("check") is True and "shell" not in kw
        assert kw.get("timeout")
        verb, rest = argv[2], argv[3:]
        if verb == "list":
            names = sorted(p.name for p in (self.home / "profiles").glob("*"))
            out = "Profile  Model\n ◆default  hal0/agent\n" + "".join(f"{n}  x\n" for n in names)
            return subprocess.CompletedProcess(argv, 0, out, "")
        name = rest[-1]
        target = self.home / "profiles" / name
        if verb == "create":
            if self.timeout_create:
                target.mkdir(parents=True)
                raise subprocess.TimeoutExpired(argv, 1)
            if self.fail_create:
                raise subprocess.CalledProcessError(1, argv)
            target.mkdir(parents=True)
            # What the real `create --no-alias --no-credentials` leaves (no config.yaml:
            # the model seed is skipped, hermes_cli/profiles.py:1325).
            (target / ".env").write_text("# Hermes profile secrets\n")
            (target / ".env").chmod(0o600)
            (target / "SOUL.md").write_text("")
            for sub in ("skills", "sessions", "memories", "home", "workspace"):
                (target / sub).mkdir()
            if self.on_create:
                self.on_create()
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.fail_delete:
            raise subprocess.CalledProcessError(1, argv)
        shutil.rmtree(target)
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    home = tmp_path / "hermes"
    (home / "profiles").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "model:\n  default: hal0/agent\n  provider: custom\n  base_url: http://x/v1\n"
        "providers:\n  custom:\n    name: hal0\n    base_url: http://x/v1\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "h0"))
    monkeypatch.setattr(hermes_cli_runner, "run_mode", lambda: "direct")
    monkeypatch.setattr(hermes_profile_create, "_LOCK", threading.Lock())
    fake = FakeHermes(home)
    monkeypatch.setattr(subprocess, "run", fake)
    store = IdentityStore(tmp_path / "hal0.db")
    yield {"home": home, "fake": fake, "store": store, "tmp": tmp_path}


def _make(box: dict[str, Any], name: str, slot: str = "agent") -> Any:
    return hermes_profile_create.create_profile(box["store"], name, slot, home=box["home"])


def _refused(box: dict[str, Any], name: object) -> hermes_profile_create.ProfileCreateError:
    with pytest.raises(hermes_profile_create.ProfileCreateError) as info:
        _make(box, name)  # type: ignore[arg-type]
    return info.value


def _nothing_left(box: dict[str, Any], name: str) -> None:
    assert not (box["home"] / "profiles" / name).exists()
    assert box["store"].get_agent(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "-x",
        "a/b",
        "ab\n",
        "a\0b",
        "\u0430dmin",
        "\uff41dmin",
        "a" * 300,
        "A",
        "x_y",
        "",
        "9a",
    ],
)
def test_bad_names_are_refused_before_any_call(box: dict[str, Any], name: str) -> None:
    assert _refused(box, name).code == "agent.invalid"
    assert box["fake"].calls == []


@pytest.mark.parametrize("name", ["default", "hermes", "hal0-brain"])
def test_reserved_names(box: dict[str, Any], name: str) -> None:
    assert _refused(box, name).code == "agent.reserved"
    assert box["fake"].calls == []


def test_existing_names_refused_across_all_three_sources(box: dict[str, Any]) -> None:
    box["store"].create_agent("taken", "claude-code", Grants())
    assert _refused(box, "taken").code == "agent.exists"
    (box["home"] / "profiles" / "ondisk").mkdir()
    assert _refused(box, "ondisk").code == "agent.exists"
    assert all(c[2] != "create" for c in box["fake"].calls)


def test_creates_a_wired_profile_with_least_grants(box: dict[str, Any]) -> None:
    agent = _make(box, "writer", "agent")
    assert agent.kind == "hermes-profile" and agent.name == "writer"
    assert agent.grants == Grants(
        slots=("agent",), default_slot="agent", private_read=True, private_write=True
    )
    create = next(c for c in box["fake"].calls if c[2] == "create")
    assert create[3:] == ["--no-alias", "--no-credentials", "writer"]
    cfg = yaml.safe_load((box["home"] / "profiles" / "writer" / "config.yaml").read_text())
    assert cfg["model"]["default"] == "hal0/agent" and cfg["model"]["provider"] == "custom"
    assert "mcp_servers" not in cfg and "memory" not in cfg
    assert cfg["plugins"]["enabled"] == ["hal0"]
    assert "terminal" in cfg["hal0"]["terminal_disabled_added"]
    env = (box["home"] / "profiles" / "writer" / ".env").read_text()
    assert "API_SERVER_KEY=" in env
    assert (box["home"] / "profiles" / "writer" / ".env").stat().st_mode & 0o077 == 0


def test_toolsets_and_terminal_match_other_profiles(box: dict[str, Any]) -> None:
    _make(box, "first")
    _make(box, "second")
    a, b = (
        yaml.safe_load((box["home"] / "profiles" / n / "config.yaml").read_text())
        for n in ("first", "second")
    )
    assert a.get("terminal") == b.get("terminal")
    assert a.get("platform_toolsets") == b.get("platform_toolsets")
    assert a.get("agent") == b.get("agent")
    assert a["hal0"] == b["hal0"]


def test_no_secret_in_logs_or_audit(box: dict[str, Any], capfd: pytest.CaptureFixture[str]) -> None:
    _make(box, "quiet")
    key = (box["home"] / "profiles" / "quiet" / ".env").read_text().split("=", 1)[1].strip()
    out = capfd.readouterr()
    assert key not in out.out + out.err


def test_cli_failure_leaves_nothing(box: dict[str, Any]) -> None:
    box["fake"].fail_create = True
    assert _refused(box, "bad").code == "agent.hermes_failed"
    _nothing_left(box, "bad")


def test_cli_timeout_is_cleaned_up(box: dict[str, Any]) -> None:
    box["fake"].timeout_create = True
    assert _refused(box, "slow").code == "agent.hermes_failed"
    _nothing_left(box, "slow")


def test_wiring_failure_removes_profile(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    monkeypatch.setattr(
        hp, "wire_profile", lambda *_a, **_k: {"wired": False, "error": "config.yaml refused"}
    )
    assert _refused(box, "broken").code == "agent.wire_failed"
    _nothing_left(box, "broken")


def test_identity_conflict_removes_profile(box: dict[str, Any]) -> None:
    store = box["store"]
    box["fake"].on_create = lambda: store.create_agent("race", "claude-code", Grants())
    err = _refused(box, "race")
    assert err.conflict and err.code == "agent.exists"
    assert not (box["home"] / "profiles" / "race").exists()
    assert store.get_agent("race").kind == "claude-code"


def test_failed_rollback_is_said(box: dict[str, Any]) -> None:
    box["fake"].on_create = lambda: (box["home"] / "profiles" / "stuck" / "config.yaml").unlink()
    box["fake"].fail_delete = True
    err = _refused(box, "stuck")
    assert "could not be removed" in str(err)
    assert box["store"].get_agent("stuck") is None


def test_key_failure_leaves_nothing(box: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.agents import hermes_api

    monkeypatch.setattr(hermes_api, "ensure_profile_key", lambda *a, **k: False)
    assert _refused(box, "nokey").code == "agent.wire_failed"
    _nothing_left(box, "nokey")


def test_concurrent_create_is_refused_not_mixed(box: dict[str, Any]) -> None:
    seen: list[str] = []

    def during() -> None:
        try:
            _make(box, "other")
        except hermes_profile_create.ProfileCreateError as exc:
            seen.append(exc.code)
            assert exc.conflict

    box["fake"].on_create = during
    _make(box, "winner")
    assert seen == ["agent.busy"]
    assert box["store"].get_agent("other") is None and box["store"].get_agent("winner")


def test_runner_refuses_root_and_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    for mode in ("refuse", "seam"):
        monkeypatch.setattr(hermes_cli_runner, "run_mode", lambda m=mode: m)
        with pytest.raises(hermes_cli_runner.HermesRunRefused):
            hermes_cli_runner.profile_create(
                "x", hermes_bin=Path("/b"), hermes_home=Path("/h"), env={}, run=lambda *a, **k: 1
            )


# -- the route ---------------------------------------------------------------------------


def _principal(scope: Any, *, verify_bridge: bool = True) -> auth_mod.AuthPrincipal:
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def client(box: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = box["store"]
    audit = AuditStore(box["tmp"] / "activity.db")
    audit.init_schema()
    app.state.audit = audit
    box["store"].create_agent("claude-code", "claude-code", Grants())
    yield TestClient(app)


URL = "/api/identity/agents/hermes-profile"


def test_route_creates_and_never_returns_a_key(client: TestClient, box: dict[str, Any]) -> None:
    r = client.post(URL, json={"name": "writer"}, headers=OP)
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "writer" and r.json()["kind"] == "hermes-profile"
    key = (box["home"] / "profiles" / "writer" / ".env").read_text().split("=", 1)[1].strip()
    assert key not in r.text
    rows = client.app.state.audit.query(action="agent.create_hermes_profile")
    assert len(rows) == 1 and key not in str(tuple(rows[0]))


def test_route_refuses_extra_fields(client: TestClient) -> None:
    for extra in ({"grants": {"shared": "write"}}, {"model": "x"}, {"toolsets": []}, {"path": "/"}):
        r = client.post(URL, json={"name": "writer", **extra}, headers=OP)
        assert r.status_code == 422


def test_route_refuses_agent_key_and_run_token(client: TestClient) -> None:
    store: IdentityStore = client.app.state.identity
    _, key = store.add_install("claude-code", "laptop")
    assert (
        client.post(
            URL, json={"name": "a1"}, headers={"Authorization": f"Bearer {key}"}
        ).status_code
        == 403
    )

    agent = store.get_agent("claude-code")

    class Resolver:
        def resolve(self, token: str) -> Caller | None:
            return Caller(kind="run", agent=agent, run_id="r1") if token == "run-tok" else None

    client.app.state.run_tokens = Resolver()
    assert (
        client.post(
            URL, json={"name": "a2"}, headers={"Authorization": "Bearer run-tok"}
        ).status_code
        == 403
    )
    assert client.post(URL, json={"name": "a3"}).status_code in (401, 403)
    assert store.get_agent("a1") is None and store.get_agent("a2") is None


def test_route_status_codes(client: TestClient) -> None:
    assert client.post(URL, json={"name": "../x"}, headers=OP).status_code == 400
    assert client.post(URL, json={"name": "ok"}, headers=OP).status_code == 201
    assert client.post(URL, json={"name": "ok"}, headers=OP).status_code == 409


def test_exposure_class_is_the_identity_rule() -> None:
    assert classify("POST", "/api/identity/agents/hermes-profile") is AuthClass.OPEN


def test_foreign_directory_survives_a_failed_create(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory made outside hal0 after the existence check is not ours to delete."""
    foreign = box["home"] / "profiles" / "mine"
    real_list = box["fake"].__call__

    def fake(argv: list[str], **kw: Any) -> Any:
        out = real_list(argv, **kw)
        if argv[2] == "list":
            foreign.mkdir()
            (foreign / "keep.txt").write_text("not hal0's")
        return out

    monkeypatch.setattr(subprocess, "run", fake)
    box["fake"].fail_create = True
    # the fake's create would mkdir over the foreign one; failing first leaves it untouched
    assert _refused(box, "mine").code == "agent.hermes_failed"
    assert (foreign / "keep.txt").read_text() == "not hal0's"
    assert all(c[2] != "delete" for c in box["fake"].calls)
    assert box["store"].get_agent("mine") is None


def test_written_profile_disables_the_default_profiles_toolsets(box: dict[str, Any]) -> None:
    from hal0.agents import hermes_provision as hp

    _make(box, "scout")
    cfg = yaml.safe_load((box["home"] / "profiles" / "scout" / "config.yaml").read_text())
    disabled = set(cfg["agent"]["disabled_toolsets"])
    assert {"terminal", "code_execution", "delegation"} <= disabled
    default = hp._profile_wire_desired_for(hp.DEFAULT_PROFILE_AGENT_ID, terminal_enabled=False)({})
    assert disabled == set(default["agent"]["disabled_toolsets"])
    assert cfg["terminal"]["backend"] == default["terminal"]["backend"]


def test_audit_row_holds_no_key(client: TestClient, box: dict[str, Any]) -> None:
    assert client.post(URL, json={"name": "audited"}, headers=OP).status_code == 201
    key = (box["home"] / "profiles" / "audited" / ".env").read_text().split("=", 1)[1].strip()
    assert key
    rows = client.app.state.audit.query(action="agent.create_hermes_profile")
    assert len(rows) == 1
    stored = repr(tuple(rows[0]))
    assert "audited" in stored and key not in stored
    assert all(key not in str(v) for v in (rows[0].keys() if hasattr(rows[0], "keys") else ()))


def test_identity_row_exists_when_wiring_runs_and_is_deleted_on_failure(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    seen: list[bool] = []

    def failing(*_a: Any, **_k: Any) -> dict[str, Any]:
        seen.append(box["store"].get_agent("early") is not None)
        return {"wired": False, "error": "boom"}

    monkeypatch.setattr(hp, "wire_profile", failing)
    assert _refused(box, "early").code == "agent.wire_failed"
    assert seen == [True]
    _nothing_left(box, "early")


# -- round 3: least power ----------------------------------------------------------------

SERVICE_KEY = "SERVICE-KEY-must-not-appear-0123456789"


def _env(profile: Path) -> dict[str, str]:
    out = {}
    for line in (profile / ".env").read_text().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


@pytest.fixture
def service_key(monkeypatch: pytest.MonkeyPatch) -> str:
    from hal0 import service_identity

    monkeypatch.setattr(service_identity, "service_key", lambda **_k: SERVICE_KEY)
    return SERVICE_KEY


def test_no_admin_or_memory_mcp_entry_and_no_service_key(
    box: dict[str, Any], service_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    # the grep can find it: the old wiring does carry it
    assert service_key in str(hp._build_profile_mcp_servers("x"))
    _make(box, "lean")
    profile = box["home"] / "profiles" / "lean"
    cfg = yaml.safe_load((profile / "config.yaml").read_text())
    assert "hal0-admin" not in str(cfg) and "hal0-memory" not in str(cfg)
    assert not cfg.get("mcp_servers")
    for f in (p for p in profile.rglob("*") if p.is_file()):
        assert service_key.encode() not in f.read_bytes(), f
    # the sweep that wires every other profile adds no MCP entry here
    _sweep(box, monkeypatch)
    assert not yaml.safe_load((profile / "config.yaml").read_text()).get("mcp_servers")


def test_key_file_and_env(box: dict[str, Any]) -> None:
    import os

    _make(box, "keyed")
    profile = box["home"] / "profiles" / "keyed"
    path = profile / "hal0-agent.key"
    st = path.stat()
    assert st.st_mode & 0o777 == 0o600 and st.st_uid == os.getuid()
    key = path.read_text().strip()
    install = box["store"].find_install_by_key(key)
    assert install is not None and install.agent == "keyed"
    env = _env(profile)
    assert env["HAL0_AGENT_KEY_FILE"] == str(path)
    assert env["HAL0_AGENT_NAME"] == "keyed" and env["HAL0_API_BASE"].startswith("http")
    assert key not in (profile / "config.yaml").read_text()


def test_bundle_is_installed_in_the_profile(box: dict[str, Any]) -> None:
    _make(box, "plug")
    plugin = box["home"] / "profiles" / "plug" / "plugins" / "hal0"
    names = {p.name for p in plugin.iterdir()}
    assert {"__init__.py", "_http.py", "memory.py", "runs.py", "plugin.yaml"} <= names
    assert (plugin / "_http.py").read_bytes() == (
        Path(hermes_profile_create.__file__).parent / "hermes" / "bundle" / "_http.py"
    ).read_bytes()


def test_bundle_with_the_profiles_key_stays_in_its_own_bank(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os
    import urllib.error
    from types import SimpleNamespace

    from hal0.agents.hermes.bundle import _http, memory
    from hal0.memory.store2 import Memory2Store
    from tests.api.test_memory2 import FakeEngine

    monkeypatch.setattr(os, "geteuid", os.getuid)  # the key file check reads the real owner
    _make(box, "keeper")
    box["store"].create_agent("other", "claude-code", Grants(shared="write", private_write=True))
    env = _env(box["home"] / "profiles" / "keeper")
    for k, v in env.items():
        if k.startswith("HAL0_"):
            monkeypatch.setenv(k, v)

    engine = FakeEngine()
    app = FastAPI()
    error_codes.install(app)
    from hal0.api.routes.memory2 import router as memory_router

    app.include_router(memory_router)
    app.state.identity = box["store"]
    app.state.memory2 = Memory2Store(box["tmp"] / "hal0.db")
    app.state.memory_provider = SimpleNamespace(hindsight_client=engine)
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    tc = TestClient(app)

    class Opener:
        def open(self, req: Any, timeout: float = 0) -> Any:
            r = tc.request(
                req.get_method(), req.selector, content=req.data, headers=dict(req.header_items())
            )
            if r.status_code >= 400:
                raise urllib.error.HTTPError(
                    req.full_url, r.status_code, "", {}, io.BytesIO(r.content)
                )  # type: ignore[arg-type]

            class Resp:
                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *_a: Any) -> None: ...

                def read(self, _n: int = -1) -> bytes:
                    return r.content

            return Resp()

    monkeypatch.setattr(_http, "_opener", Opener())
    saved = json.loads(memory.remember({"text": "keeper note", "private": True}))
    assert saved["bank"] == "hal0:agent:keeper"
    got = json.loads(memory.recall({"query": "note"}))
    assert [i["text"] for i in got["items"]] == ["keeper note"]
    assert set(engine.banks) == {"hal0:agent:keeper"}
    # the shared bank is not this agent's
    with pytest.raises(_http.Hal0Error) as refused:
        memory.remember({"text": "to everyone", "private": False})
    assert refused.value.status == 403
    assert set(engine.banks) == {"hal0:agent:keeper"}
    # another agent's private note is not read back
    box["store"].create_agent("peer", "claude-code", Grants(private_read=True, private_write=True))
    _, raw = box["store"].add_install("peer", "x")
    tc.post(
        "/api/memory2/save",
        json={"text": "peer note", "private": True},
        headers={"Authorization": f"Bearer {raw}"},
    )
    got = json.loads(memory.recall({"query": "note"}))
    assert [i["text"] for i in got["items"]] == ["keeper note"]


# -- round 4: the sweep decides from hal0's record, not the profile's files ---------------


def _sweep(box: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from hal0.agents import hermes_provision as hp
    from hal0.identity import IdentityStore as Real

    monkeypatch.setattr("hal0.identity.IdentityStore", lambda *a, **k: box["store"])
    assert Real  # the sweep imports the class lazily, so the patch above is what it sees
    return hp.wire_named_profiles(box["home"], terminal_enabled=False)


def test_sweep_ignores_a_wire_mcp_marker_in_the_agents_own_config(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch, service_key: str
) -> None:
    _make(box, "marked")
    profile = box["home"] / "profiles" / "marked"
    cfg_path = profile / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["hal0"] = {**cfg.get("hal0", {}), "wire_mcp": True}
    cfg_path.write_text(yaml.safe_dump(cfg))
    report = _sweep(box, monkeypatch)
    assert "marked" in report["skipped"] and "marked" not in report["wired"]
    assert not yaml.safe_load(cfg_path.read_text()).get("mcp_servers")
    for f in (p for p in profile.rglob("*") if p.is_file()):
        assert service_key.encode() not in f.read_bytes(), f


def test_sweep_still_wires_a_profile_with_no_hermes_profile_row(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    default = box["home"] / "profiles" / "hermes"
    default.mkdir()
    (default / "config.yaml").write_text("model: {}\n")
    report = _sweep(box, monkeypatch)
    assert "hermes" in report["wired"]
    assert set(yaml.safe_load((default / "config.yaml").read_text())["mcp_servers"]) >= {
        "hal0-admin",
        "hal0-memory",
    }


def test_sweep_wires_nothing_when_the_store_cannot_be_read(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    def broken(*_a: Any, **_k: Any) -> Any:
        raise OSError("db locked")

    monkeypatch.setattr("hal0.identity.IdentityStore", broken)
    (box["home"] / "profiles" / "old").mkdir()
    (box["home"] / "profiles" / "old" / "config.yaml").write_text("model: {}\n")
    report = hp.wire_named_profiles(box["home"], terminal_enabled=False)
    assert report["wired"] == [] and "identity" in report["errors"]
    assert "mcp_servers" not in (box["home"] / "profiles" / "old" / "config.yaml").read_text()


# -- round 5: the real CLI leaves no config.yaml ----------------------------------------


def test_fake_cli_matches_the_real_one_for_no_credentials(box: dict[str, Any]) -> None:
    """Hermes skips the model seed under --no-credentials (hermes_cli/profiles.py:1325)."""
    subprocess.run(
        ["hermes", "profile", "create", "--no-alias", "--no-credentials", "probe"],
        check=True,
        timeout=5,
    )
    assert not (box["home"] / "profiles" / "probe" / "config.yaml").exists()


def test_profile_gets_a_config_written_only_from_hal0_keys(
    box: dict[str, Any], service_key: str
) -> None:
    secret_provider = "PROVIDER-KEY-from-default-config-777"
    env_secret = "ENV-PROVIDER-KEY-from-default-env-888"
    (box["home"] / "config.yaml").write_text(
        "model:\n  default: hal0/agent\n  provider: custom\n  base_url: http://x/v1\n"
        f"  api_key: {secret_provider}\n"
        "providers:\n  custom:\n    name: hal0\n    base_url: http://x/v1\n"
        f"    api_key: {secret_provider}\n"
        f"mcp_servers:\n  hal0-admin:\n    headers:\n      Authorization: Bearer {service_key}\n"
    )
    (box["home"] / ".env").write_text(f"OPENAI_API_KEY={env_secret}\nAPI_SERVER_KEY=boxkey-999\n")
    _make(box, "bare")
    profile = box["home"] / "profiles" / "bare"
    assert (profile / "config.yaml").is_file()
    cfg = yaml.safe_load((profile / "config.yaml").read_text())
    assert set(cfg) <= {"model", "providers", "plugins", "agent", "terminal", "hal0", "tools"}

    # The placeholder is gone: the profile holds its own inference key (#4551).
    assert cfg["providers"]["custom"]["api_key"].startswith("h0m_")
    for f in (p for p in profile.rglob("*") if p.is_file()):
        data = f.read_bytes()
        for secret in (secret_provider, env_secret, service_key, "boxkey-999"):
            assert secret.encode() not in data, (f, secret)


# -- round 6: key mirror and tool visibility -------------------------------------------


def test_written_config_keeps_the_bundle_tools_out_of_tool_search(box: dict[str, Any]) -> None:
    """Hermes defers plugin tools behind tool_search unless this is off (tools/tool_search.py)."""
    _make(box, "tools")
    cfg = yaml.safe_load((box["home"] / "profiles" / "tools" / "config.yaml").read_text())
    assert cfg["tools"]["tool_search"]["enabled"] == "off"
    assert cfg["plugins"]["enabled"] == ["hal0"]


@pytest.fixture
def mirror_app(
    box: dict[str, Any], client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Any, dict[str, str]]]:
    from hal0.agents import hermes_upstreams
    from hal0.upstreams.registry import UpstreamRegistry

    environ: dict[str, str] = {}
    monkeypatch.setattr("hal0.identity.IdentityStore", lambda *a, **k: box["store"])
    registry = UpstreamRegistry()
    client.app.state.upstreams = registry
    real = hermes_upstreams.reconcile_hermes_upstreams

    async def reconcile(reg: Any, **kw: Any) -> Any:
        return await real(reg, environ=environ, **kw)

    monkeypatch.setattr(hermes_upstreams, "reconcile_hermes_upstreams", reconcile)
    yield client, registry, environ


def _hermes_upstreams(registry: Any) -> set[str]:
    from hal0.agents import hermes_upstreams

    return {u.name for u in registry.list() if u.managed_by == hermes_upstreams.MANAGED_BY}


def test_create_mirrors_the_profile_key_at_once(mirror_app: Any) -> None:
    client, registry, environ = mirror_app
    assert client.post(URL, json={"name": "first"}, headers=OP).status_code == 201
    assert _hermes_upstreams(registry) == {"hermes.first"}
    assert environ["HAL0_HERMES_API_KEY__FIRST"]


def test_rollback_leaves_no_mirrored_key_and_other_profiles_alone(
    mirror_app: Any, box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    client, registry, environ = mirror_app
    client.post(URL, json={"name": "keeper"}, headers=OP)
    before = (_hermes_upstreams(registry), dict(environ))
    monkeypatch.setattr(hp, "wire_profile", lambda *_a, **_k: {"wired": False, "error": "x"})
    assert client.post(URL, json={"name": "doomed"}, headers=OP).status_code == 400
    assert not (box["home"] / "profiles" / "doomed").exists()
    assert (_hermes_upstreams(registry), dict(environ)) == before
    assert "HAL0_HERMES_API_KEY__DOOMED" not in environ


def test_profile_deleted_after_mirroring_loses_only_its_own_entry(
    mirror_app: Any, box: dict[str, Any]
) -> None:
    import asyncio
    import shutil

    from hal0.agents.hermes_upstreams import sync_hermes_upstreams

    client, registry, environ = mirror_app
    client.post(URL, json={"name": "alpha"}, headers=OP)
    client.post(URL, json={"name": "beta"}, headers=OP)
    assert _hermes_upstreams(registry) == {"hermes.alpha", "hermes.beta"}
    beta_key = environ["HAL0_HERMES_API_KEY__BETA"]
    shutil.rmtree(box["home"] / "profiles" / "alpha")
    asyncio.run(sync_hermes_upstreams(registry, model_cache=None))
    assert _hermes_upstreams(registry) == {"hermes.beta"}
    assert "HAL0_HERMES_API_KEY__ALPHA" not in environ
    assert environ["HAL0_HERMES_API_KEY__BETA"] == beta_key


def test_busy_refusal_does_not_mirror(mirror_app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 409 while another create holds the lock must not see that profile half made."""
    from hal0.agents import hermes_upstreams

    client, _registry, _environ = mirror_app
    calls: list[str] = []

    async def spy(*_a: Any, **_k: Any) -> dict[str, Any]:
        calls.append("sync")
        return {}

    monkeypatch.setattr(hermes_upstreams, "sync_hermes_upstreams", spy)
    assert hermes_profile_create._LOCK.acquire(blocking=False)
    try:
        resp = client.post(URL, json={"name": "second"}, headers=OP)
    finally:
        hermes_profile_create._LOCK.release()
    assert resp.status_code == 409
    assert calls == []


def test_sync_passes_never_overlap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import asyncio

    from hal0.agents import hermes_api, hermes_upstreams
    from hal0.upstreams.registry import UpstreamRegistry

    monkeypatch.setattr(hermes_api, "ensure_profile_keys", lambda _h: [])
    monkeypatch.setattr(hermes_api, "ensure_profile_mcp", lambda _h: {"changed": [], "errors": {}})
    active = 0
    peak = 0

    async def reconcile(_reg: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {}

    monkeypatch.setattr(hermes_upstreams, "reconcile_hermes_upstreams", reconcile)

    async def both() -> None:
        registry = UpstreamRegistry()
        await asyncio.gather(
            *(hermes_upstreams.sync_hermes_upstreams(registry, home=tmp_path) for _ in range(3))
        )

    asyncio.run(both())
    asyncio.run(both())  # a second loop gets its own lock
    assert peak == 1


# --- the profile's own inference key (#4551) --------------------------------------


def _config(box: dict[str, Any], name: str) -> dict[str, Any]:
    return yaml.safe_load((box["home"] / "profiles" / name / "config.yaml").read_text())


def test_a_new_profile_gets_its_own_inference_key(
    box: dict[str, Any], capfd: pytest.CaptureFixture[str]
) -> None:
    from hal0.agents import hermes_provision as hp
    from hal0.api import auth as auth_mod

    _make(box, "keyed")
    key = _config(box, "keyed")["providers"]["custom"]["api_key"]
    assert key.startswith("h0m_") and key != hp.DISCOVERY_API_KEY
    cfg_path = box["home"] / "profiles" / "keyed" / "config.yaml"
    assert cfg_path.stat().st_mode & 0o777 == 0o600
    assert cfg_path.stat().st_uid == cfg_path.parent.stat().st_uid
    install = box["store"].find_install_by_model_key(key)
    assert install is not None and install.agent == "keyed" and install.revoked_at is None
    # The raw key is in the config file only: not in the store, the logs, the audit rows.
    out = capfd.readouterr()
    assert key not in out.out + out.err
    assert key not in str(box["store"].list_installs("keyed"))
    assert auth_mod.MODEL_KEY_SOURCE == "model_key"


def test_two_profiles_get_different_keys(box: dict[str, Any]) -> None:
    _make(box, "one")
    _make(box, "two")
    assert (
        _config(box, "one")["providers"]["custom"]["api_key"]
        != _config(box, "two")["providers"]["custom"]["api_key"]
    )


def test_a_failed_create_leaves_no_key(
    box: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import hermes_provision as hp

    def boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(hp, "wire_profile", boom)
    assert _refused(box, "doomed").code == "agent.wire_failed"
    _nothing_left(box, "doomed")
    assert box["store"].list_installs("doomed") == []


def test_the_create_response_never_carries_the_key(box: dict[str, Any]) -> None:
    app = FastAPI()
    app.include_router(router)
    error_codes.install(app) if hasattr(error_codes, "install") else None
    app.state.identity = box["store"]
    agent = _make(box, "plain")
    assert "h0m_" not in json.dumps(agent.to_dict() if hasattr(agent, "to_dict") else str(agent))
