"""Tests for /api/updates — check / apply / status / rollback / channel.

The release-manifest source is parameterised via ``HAL0_RELEASES_URL``;
tests point at a local JSON file written into the pytest tmp dir.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app


def _write_manifest(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _not_editable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the editable-install check off (the test venv is itself editable).

    The apply/prepare routes hard-refuse an editable install with a 409
    (audit 4.1); without this the whole suite would trip that preflight. The
    dedicated refusal test flips it back on explicitly.
    """
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)


@pytest.fixture
def isolated_client(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[TestClient]:
    """TestClient with HAL0_RELEASES_URL pointing at a tmp file."""
    manifest = _write_manifest(
        tmp_path / "latest.json",
        {
            "_schema": "hal0.releases.v1",
            "version": "1.99.9",
            "channel": "stable",
            "release_kind": "stable",
            "url": "https://example.test/hal0-1.99.9.tar.gz",
            "bundle_url": "https://example.test/hal0-1.99.9.tar.gz.bundle",
            "digest_sha256": "0" * 64,
            "signer_identity": (
                r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
                r"\.github/workflows/release\.yml@refs/tags/v1\.99\.9$"
            ),
        },
    )
    Path(f"{manifest}.bundle").write_bytes(b"manifest-bundle-placeholder\n")
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.updater.updater._verify_cosign", lambda *args, **kwargs: None)

    app: FastAPI = create_app()
    with TestClient(app) as c:
        # stash for tests that need to rewrite the manifest mid-flight
        c.headers.update({})  # no-op; pattern hook
        c.__dict__["_manifest_path"] = manifest
        yield c


def test_check_returns_well_formed_envelope_with_update_available(
    isolated_client: TestClient,
) -> None:
    """GET /api/updates/check parses the manifest and computes update_available."""
    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "current" in body
    assert "latest" in body and body["latest"] == "1.99.9"
    assert body["channel"] == "stable"
    assert body["update_available"] is True
    assert body["manifest_url"].endswith("latest.json")
    assert isinstance(body["manifest"], dict)


def test_check_reports_releases_url_override(isolated_client: TestClient) -> None:
    """#2128: with HAL0_RELEASES_URL active, /check names the override URL so
    every consumer can see the configured channel was bypassed."""
    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["releases_url_override"] == str(isolated_client.__dict__["_manifest_path"])


def test_state_reports_releases_url_override(isolated_client: TestClient) -> None:
    """#2128: the dashboard state payload carries the override next to the channel."""
    r = isolated_client.get("/api/updates/state")
    assert r.status_code == 200, r.text
    hal0 = r.json()["hal0"]
    assert hal0["releases_url_override"] == str(isolated_client.__dict__["_manifest_path"])


def test_state_returns_shape_expected_by_dashboard(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/updates/state matches the UpdateState shape in useUpdates.ts.

    flm.current is derived from the bundled toolbox image tag (PR #822),
    not from a subprocess probe. Issue #233.
    """
    from hal0.api.routes import updater as u_mod

    # Stub the image-ref helper so the test is independent of the real constant.
    monkeypatch.setattr(
        u_mod, "_flm_toolbox_image", lambda: "ghcr.io/hal0ai/hal0-toolbox-flm:0.9.44"
    )

    r = isolated_client.get("/api/updates/state")
    assert r.status_code == 200, r.text
    body = r.json()
    # Top-level keys mirror UpdateState in ui/src/api/hooks/useUpdates.ts.
    assert set(body.keys()) == {"hal0", "flm", "autoCheck"}
    assert body["hal0"]["current"]  # __version__ is non-empty
    assert body["hal0"]["available"] == "1.99.9"
    assert body["hal0"]["channel"] == "stable"
    # flm.current comes from the image tag; source is "toolbox-image".
    assert body["flm"]["current"] == "0.9.44"
    assert body["flm"]["source"] == "toolbox-image"
    assert body["autoCheck"] is True


@pytest.mark.parametrize(
    ("ref", "version"),
    [
        ("ghcr.io/hal0ai/hal0-runner-flm:0.9.44-re14329d@sha256:" + "a" * 64, "0.9.44"),
        ("ghcr.io/hal0ai/hal0-runner-flm:0.9.44-re14329d", "0.9.44"),
        ("ghcr.io/hal0ai/hal0-toolbox-flm:0.9.44", "0.9.44"),
        ("localhost:5000/flm:0.9.45", "0.9.45"),
        ("localhost:5000/flm", None),
        ("ghcr.io/hal0ai/hal0-runner-flm@sha256:" + "b" * 64, None),
        ("", None),
    ],
)
def test_parse_flm_version_from_image(ref: str, version: str | None) -> None:
    """The digest is never mistaken for the tag, and the build suffix goes."""
    from hal0.api.routes.updater import _parse_flm_version_from_image

    assert _parse_flm_version_from_image(ref) == version


def test_state_flm_version_from_image_tag(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flm.current is derived from the bundled toolbox image tag, not a probe.

    The source of truth post-PR #822 is the ``_DEFAULT_FLM_IMAGE`` /
    ``_FLM_TOOLBOX_IMAGE`` constant (``ghcr.io/hal0ai/hal0-toolbox-flm:0.9.44``).
    The route parses the tag off the image ref and reports it with
    ``source="toolbox-image"`` — no subprocess probe required.
    """
    from hal0.api.routes import updater as u_mod

    # Stub _flm_toolbox_image to return a known image ref so the test is
    # independent of the real constant's value.
    monkeypatch.setattr(
        u_mod,
        "_flm_toolbox_image",
        lambda: "ghcr.io/hal0ai/hal0-toolbox-flm:0.9.44",
    )

    r = isolated_client.get("/api/updates/state")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["flm"]["current"] == "0.9.44"
    assert body["flm"]["source"] == "toolbox-image"


def test_state_survives_manifest_fetch_failure(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing release-manifest must NOT 5xx /state — degrade hal0.available to None."""
    missing = tmp_path / "nope.json"
    monkeypatch.setenv("HAL0_RELEASES_URL", str(missing))
    from hal0.api.routes import updater as u_mod

    monkeypatch.setattr(u_mod, "_probe_version", lambda _c: None)

    r = isolated_client.get("/api/updates/state")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hal0"]["available"] is None
    assert body["hal0"]["current"]  # still reports our version


def _offer_stable_to_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, installed: str
) -> None:
    manifest = _write_manifest(tmp_path / "cross.json", {"version": "1.8.0"})
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.api.routes.updater.installed_version", lambda: installed)


def test_check_and_state_do_not_offer_a_later_major(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4461: a 2.0 release is reported as latest, never as an update for 1.x."""
    manifest = _write_manifest(tmp_path / "next-major.json", {"version": "2.0.0"})
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.api.routes.updater.installed_version", lambda: "1.9.0")
    body = isolated_client.get("/api/updates/check").json()
    assert body["latest"] == "2.0.0"
    assert body["update_available"] is False
    assert isolated_client.get("/api/updates/state").json()["hal0"]["available"] is None


def test_check_and_state_flag_a_channel_switch(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3917: stable 1.8.0 offered to a 1.8.0 nightly is flagged on both payloads."""
    _offer_stable_to_installed(tmp_path, monkeypatch, installed="1.8.0-nightly.20261125000000")
    body = isolated_client.get("/api/updates/check").json()
    assert body["update_available"] is True
    assert body["channel_switch"] is True
    hal0 = isolated_client.get("/api/updates/state").json()["hal0"]
    assert hal0["available"] == "1.8.0"
    assert hal0["channel_switch"] is True


def test_check_and_state_do_not_flag_an_ordinary_update(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer_stable_to_installed(tmp_path, monkeypatch, installed="1.7.0")
    body = isolated_client.get("/api/updates/check").json()
    assert body["update_available"] is True
    assert body["channel_switch"] is False
    assert isolated_client.get("/api/updates/state").json()["hal0"]["channel_switch"] is False


def test_check_no_update_when_versions_match(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When manifest.version == hal0.__version__, update_available is False."""
    from hal0 import __version__

    manifest = _write_manifest(
        tmp_path / "match.json",
        {"version": __version__},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))

    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 200
    body = r.json()
    assert body["update_available"] is False
    assert body["latest"] == __version__


NIGHTLY = "1.4.0-nightly.20261014214325"


def test_check_uses_installed_version_not_wheel_base(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629: a box on the newest nightly must not offer itself as an update.

    ``hal0.__version__`` is the wheel base version (``1.4.0``) and cannot carry
    the nightly stamp; ``installed_version()`` (``current/VERSION``) can.
    """
    manifest = _write_manifest(tmp_path / "nightly.json", {"version": NIGHTLY})
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.api.routes.updater.installed_version", lambda: NIGHTLY)

    body = isolated_client.get("/api/updates/check").json()
    assert body["current"] == NIGHTLY
    assert body["latest"] == NIGHTLY
    assert body["update_available"] is False

    status = isolated_client.get("/api/updates/state").json()
    assert status["hal0"]["current"] == NIGHTLY
    assert status["hal0"]["available"] is None


def test_check_offers_newer_nightly_than_installed(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 inverse: a newer nightly than the installed one is still offered."""
    newer = "1.4.0-nightly.20261015000000"
    manifest = _write_manifest(tmp_path / "newer.json", {"version": newer})
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.api.routes.updater.installed_version", lambda: NIGHTLY)

    body = isolated_client.get("/api/updates/check").json()
    assert body["current"] == NIGHTLY
    assert body["update_available"] is True

    status = isolated_client.get("/api/updates/state").json()
    assert status["hal0"]["available"] == newer


def test_check_revoked_latest_not_recommended(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revoked latest must report update_available=False + surface the reason."""
    manifest = _write_manifest(
        tmp_path / "revoked.json",
        {
            "version": "99.9.9",
            "url": "https://example.test/hal0-99.9.9.tar.gz",
            "revoked": True,
            "revoked_reason": "yanked: corrupt tarball",
        },
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))

    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["latest"] == "99.9.9"
    assert body["update_available"] is False
    assert body["revoked"] is True
    assert body["revoked_reason"] == "yanked: corrupt tarball"


def test_state_revoked_latest_surfaced(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/updates/state nests revoked info in the hal0 block."""
    from hal0.api.routes import updater as u_mod

    monkeypatch.setattr(u_mod, "_probe_version", lambda _c: None)
    manifest = _write_manifest(
        tmp_path / "revoked.json",
        {
            "version": "99.9.9",
            "url": "https://example.test/hal0-99.9.9.tar.gz",
            "revoked": True,
            "revoked_reason": "yanked: corrupt tarball",
        },
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))

    r = isolated_client.get("/api/updates/state")
    assert r.status_code == 200, r.text
    body = r.json()
    # Top-level shape unchanged for the dashboard contract.
    assert set(body.keys()) == {"hal0", "flm", "autoCheck"}
    # Revoked latest is not advertised as available …
    assert body["hal0"]["available"] is None
    # … but the withdrawal is surfaced so the UI can show a note.
    assert body["hal0"]["revoked"] is True
    assert body["hal0"]["revoked_reason"] == "yanked: corrupt tarball"
    assert body["hal0"]["revoked_version"] == "99.9.9"


def test_check_bad_manifest_returns_envelope(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A garbage manifest file yields the structured update_error envelope."""
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("HAL0_RELEASES_URL", str(bad))

    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 500
    body = r.json()
    assert body["error"]["code"] == "system.update_error"


def test_check_missing_manifest_returns_envelope(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing release-manifest path yields the typed envelope."""
    missing = tmp_path / "does-not-exist.json"
    monkeypatch.setenv("HAL0_RELEASES_URL", str(missing))

    r = isolated_client.get("/api/updates/check")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "system.update_error"


def test_apply_creates_a_queued_job_returning_id(isolated_client: TestClient) -> None:
    """POST /api/updates/apply returns a job with id + state, runs in background.

    Status code is 202 Accepted (issue #37) — the route queues background
    work and returns immediately, matching /api/models/{id}/pull's shape.
    """
    r = isolated_client.post("/api/updates/apply", json={})
    assert r.status_code == 202, r.text
    body = r.json()
    assert "id" in body and isinstance(body["id"], str)
    assert body["state"] in ("queued", "running", "failed")
    assert body["channel"] == "stable"


def test_apply_refuses_editable_install_with_409(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An editable/dev install is refused at the route boundary (audit 4.1).

    Preflight returns a typed 409 before any job is queued, so the operator
    gets an immediate, actionable error instead of a background job that
    silently fails later.
    """
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)
    monkeypatch.setattr("hal0.updater.updater._editable_install_path", lambda: "/opt/hal0")
    r = isolated_client.post("/api/updates/apply", json={})
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "system.update_editable_install"
    assert "editable mode from /opt/hal0" in err["message"]


def test_prepare_refuses_editable_install_with_409(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prepare route shares the same editable preflight (audit 4.1)."""
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)
    monkeypatch.setattr("hal0.updater.updater._editable_install_path", lambda: "/opt/hal0")
    r = isolated_client.post("/api/updates/prepare", json={})
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "system.update_editable_install"


def test_status_unknown_job_returns_envelope(isolated_client: TestClient) -> None:
    """Unknown job id surfaces the typed not_found envelope."""
    r = isolated_client.get("/api/updates/status/does-not-exist")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "system.update_job_not_found"


def test_apply_status_eventually_failed_on_invalid_manifest(
    isolated_client: TestClient,
) -> None:
    """Apply transitions queued -> running -> failed on a bad manifest.

    The isolated_client manifest is minimal ({"version", "url"}) so it
    fails schema validation inside ``Updater.apply()``. The route layer is
    what's under test here - that the background task runs, records its
    error, and the status endpoint reflects it.
    """
    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    # Wait for the background task to land. The deadline is only an upper bound for a
    # stuck job: the loop leaves as soon as the state is final, so a generous value costs
    # nothing on a passing run. Three seconds was too tight on a loaded CI runner.
    deadline = time.monotonic() + 30.0
    final: dict = {}
    while time.monotonic() < deadline:
        s = isolated_client.get(f"/api/updates/status/{job_id}")
        assert s.status_code == 200
        final = s.json()
        if final["state"] in ("failed", "applied"):
            break
        # Give the event loop a chance to run the background task.
        time.sleep(0.05)
    assert final.get("state") == "failed", f"expected failed, got {final}"
    assert final.get("error")


def test_rollback_without_previous_returns_envelope(
    isolated_client: TestClient,
) -> None:
    """Rollback with no previous-version record surfaces the typed envelope.

    ``Updater.rollback()`` raises ``UpdateRollbackUnavailable`` (a typed
    Hal0Error) which the route now surfaces directly instead of wrapping
    it - the dashboard keys off the structured code.
    """
    r = isolated_client.post("/api/updates/rollback")
    assert r.status_code in (400, 500, 501)
    body = r.json()
    assert "error" in body
    assert body["error"]["code"] == "system.update_rollback_unavailable"


class _StubRollbackUpdater:
    """Stands in for Updater on the success path — rollback() is filesystem-
    heavy and privilege-gated, and what's under test here is the route's
    payload contract (#2027/#2145), not the swap."""

    result: ClassVar[dict] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def rollback(self) -> dict:
        return dict(self.result)


def test_rollback_success_payload_carries_all_fields_and_restart_contract(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route passes through everything Updater.rollback() computed
    (rolled_back_to / previous_now / schema_warning, #1541) and states the
    restart contract explicitly (#2027/#2145): the answering process is by
    definition the not-yet-restarted daemon, so running_version is its own
    __version__ and restart_required is True when the reverted-to tree is a
    different version.
    """
    from hal0 import __version__

    _StubRollbackUpdater.result = {
        "rolled_back_to": "/usr/lib/hal0/hal0-0.0.1",
        "previous_now": "/usr/lib/hal0/hal0-0.0.2",
        "schema_warning": "meta.schema_version on disk is 7; the previous install …",
    }
    monkeypatch.setattr("hal0.api.routes.updater.Updater", _StubRollbackUpdater)
    r = isolated_client.post("/api/updates/rollback")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rolled_back"] is True
    assert body["rolled_back_to"] == "/usr/lib/hal0/hal0-0.0.1"
    assert body["previous_now"] == "/usr/lib/hal0/hal0-0.0.2"
    assert body["schema_warning"].startswith("meta.schema_version on disk is 7")
    assert body["running_version"] == __version__
    # "hal0-0.0.1" != the running __version__, so a restart is required.
    assert body["restart_required"] is True


def test_rollback_restart_not_required_when_bounced_back_to_running_version(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A double-rollback that returns to the very version the daemon is
    running needs no restart — restart_required must not cry wolf."""
    from hal0 import __version__

    _StubRollbackUpdater.result = {
        "rolled_back_to": f"/usr/lib/hal0/hal0-{__version__}",
        "previous_now": "/usr/lib/hal0/hal0-0.0.2",
        "schema_warning": None,
    }
    monkeypatch.setattr("hal0.api.routes.updater.Updater", _StubRollbackUpdater)
    r = isolated_client.post("/api/updates/rollback")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["restart_required"] is False
    assert body["running_version"] == __version__


def test_rollback_from_nightly_to_same_numbered_stable_requires_restart(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3969: a nightly and the stable release of one number share
    ``__version__``. The daemon started from the nightly, so rolling back to
    the stable tree must still say a restart is required, and name the nightly
    as what is serving."""
    from hal0 import __version__

    nightly = f"{__version__}-nightly.20260101000000"
    monkeypatch.setattr("hal0.api.routes.updater.serving_release", lambda: nightly)
    _StubRollbackUpdater.result = {
        "rolled_back_to": f"/usr/lib/hal0/hal0-{__version__}",
        "previous_now": f"/usr/lib/hal0/hal0-{nightly}",
        "schema_warning": None,
    }
    monkeypatch.setattr("hal0.api.routes.updater.Updater", _StubRollbackUpdater)
    r = isolated_client.post("/api/updates/rollback")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["running_version"] == nightly
    assert body["restart_required"] is True


def test_rollback_from_stable_to_same_numbered_nightly_requires_restart(
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hal0 import __version__

    nightly = f"{__version__}-nightly.20260101000000"
    monkeypatch.setattr("hal0.api.routes.updater.serving_release", lambda: __version__)
    _StubRollbackUpdater.result = {
        "rolled_back_to": f"/usr/lib/hal0/hal0-{nightly}",
        "previous_now": f"/usr/lib/hal0/hal0-{__version__}",
        "schema_warning": None,
    }
    monkeypatch.setattr("hal0.api.routes.updater.Updater", _StubRollbackUpdater)
    body = isolated_client.post("/api/updates/rollback").json()
    assert body["running_version"] == __version__
    assert body["restart_required"] is True


def test_health_reports_the_serving_release(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0 import __version__

    nightly = f"{__version__}-nightly.20260101000000"
    monkeypatch.setattr("hal0.api.routes.health.serving_release", lambda: nightly)
    body = isolated_client.get("/api/health").json()
    assert body["version"] == __version__
    assert body["release"] == nightly


def test_channel_get_returns_stable_default(isolated_client: TestClient) -> None:
    """GET /api/updates/channel returns the default stable channel."""
    r = isolated_client.get("/api/updates/channel")
    assert r.status_code == 200
    assert r.json() == {"channel": "stable"}


def test_channel_put_persists_to_hal0_toml(isolated_client: TestClient, tmp_hal0_home: str) -> None:
    """PUT /api/updates/channel writes telemetry.channel into hal0.toml."""
    manifest_path = isolated_client.__dict__["_manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(
        version="9.9.9-nightly.20260722123000",
        channel="nightly",
        release_kind="nightly",
        signer_identity=(
            r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
            r"\.github/workflows/release\.yml@refs/heads/main$"
        ),
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    r = isolated_client.put("/api/updates/channel", json={"channel": "nightly"})
    assert r.status_code == 200, r.text
    assert r.json() == {"channel": "nightly"}

    # On disk?
    import tomllib

    toml_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    assert toml_path.exists()
    parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert parsed["telemetry"]["channel"] == "nightly"

    # GET reflects the change.
    r2 = isolated_client.get("/api/updates/channel")
    assert r2.json() == {"channel": "nightly"}


def test_channel_put_accepts_preview(isolated_client: TestClient, tmp_hal0_home: str) -> None:
    manifest_path = isolated_client.__dict__["_manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(
        version="9.9.9-alpha.1",
        channel="preview",
        release_kind="preview",
        prerelease_stage="alpha",
        signer_identity=(
            r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
            r"\.github/workflows/release\.yml@refs/tags/v9\.9\.9-alpha\.1$"
        ),
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    response = isolated_client.put("/api/updates/channel", json={"channel": "preview"})

    assert response.status_code == 200, response.text
    assert response.json() == {"channel": "preview"}


def test_channel_put_keeps_previous_channel_when_validation_fails(
    isolated_client: TestClient, tmp_hal0_home: str
) -> None:
    config_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    initial = isolated_client.put("/api/updates/channel", json={"channel": "stable"})
    assert initial.status_code == 200, initial.text
    previous_contents = config_path.read_bytes()

    # The preview URL resolves, but serves a stable-channel manifest.
    response = isolated_client.put("/api/updates/channel", json={"channel": "preview"})

    assert response.status_code in {400, 502}
    assert config_path.read_bytes() == previous_contents
    assert isolated_client.get("/api/updates/channel").json() == {"channel": "stable"}


def test_same_channel_put_rejects_invalid_manifest_without_mutation(
    isolated_client: TestClient, tmp_hal0_home: str
) -> None:
    """An idempotent PUT must still authenticate the current channel manifest."""
    config_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    initial = isolated_client.put("/api/updates/channel", json={"channel": "stable"})
    assert initial.status_code == 200, initial.text
    previous_contents = config_path.read_bytes()
    previous_config = isolated_client.app.state.hal0_config
    cache_path = Path(tmp_hal0_home) / "var-lib" / "hal0" / "cache"
    assert not cache_path.exists()

    manifest_path = isolated_client.__dict__["_manifest_path"]
    manifest_path.write_text("{not json", encoding="utf-8")

    response = isolated_client.put("/api/updates/channel", json={"channel": "stable"})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "system.update_error"
    assert config_path.read_bytes() == previous_contents
    assert isolated_client.app.state.hal0_config is previous_config
    assert not cache_path.exists()


def test_channel_put_rejects_malformed_target_manifest_without_mutation(
    isolated_client: TestClient, tmp_hal0_home: str
) -> None:
    """Schema-invalid signing metadata cannot authorize a channel switch."""
    config_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    initial = isolated_client.put("/api/updates/channel", json={"channel": "stable"})
    assert initial.status_code == 200, initial.text
    previous_contents = config_path.read_bytes()
    previous_config = isolated_client.app.state.hal0_config

    manifest_path = isolated_client.__dict__["_manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(channel="preview", release_kind="preview", prerelease_stage="beta")
    manifest.pop("bundle_url")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    response = isolated_client.put("/api/updates/channel", json={"channel": "preview"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "system.update_manifest_invalid"
    assert config_path.read_bytes() == previous_contents
    assert isolated_client.app.state.hal0_config is previous_config


def test_channel_put_rejects_signature_invalid_manifest_without_mutation(
    isolated_client: TestClient, tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reachable coherent manifest must not persist unless its bundle verifies."""
    from hal0.updater import UpdateCosignFailed

    config_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    initial = isolated_client.put("/api/updates/channel", json={"channel": "stable"})
    assert initial.status_code == 200, initial.text
    previous_contents = config_path.read_bytes()
    previous_config = isolated_client.app.state.hal0_config
    cache_path = Path(tmp_hal0_home) / "var-lib" / "hal0" / "cache"
    assert not cache_path.exists()

    manifest_path = isolated_client.__dict__["_manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(
        version="9.9.9-rc.1",
        channel="preview",
        release_kind="preview",
        prerelease_stage="rc",
        signer_identity=(
            r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
            r"\.github/workflows/release\.yml@refs/tags/v9\.9\.9-rc\.1$"
        ),
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def reject_signature(*args: object, **kwargs: object) -> None:
        raise UpdateCosignFailed("test signature rejected")

    monkeypatch.setattr("hal0.updater.updater._verify_cosign", reject_signature)

    response = isolated_client.put("/api/updates/channel", json={"channel": "preview"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "system.update_cosign_failed"
    assert config_path.read_bytes() == previous_contents
    assert isolated_client.app.state.hal0_config is previous_config
    assert not cache_path.exists()


def test_channel_put_invalid_value_returns_envelope(isolated_client: TestClient) -> None:
    """Invalid channel value rejects with a typed envelope."""
    r = isolated_client.put("/api/updates/channel", json={"channel": "beta"})
    assert r.status_code in (400, 500)
    body = r.json()
    assert "error" in body
    assert "allowed" in body["error"]["details"]


def test_channel_put_rejects_dev(isolated_client: TestClient) -> None:
    """The ``dev`` channel is not a valid update channel (reconciled #510)."""
    r = isolated_client.put("/api/updates/channel", json={"channel": "dev"})
    assert r.status_code in (400, 500)
    body = r.json()
    assert "error" in body
    assert "dev" not in body["error"]["details"]["allowed"]


# ── #509: durable job store + hal0-api restart on apply ────────────────────────


def test_apply_persists_job_to_disk(isolated_client: TestClient, tmp_hal0_home: str) -> None:
    """A queued apply job is written under /var/lib/hal0/update-jobs/<id>.json."""
    r = isolated_client.post("/api/updates/apply", json={})
    assert r.status_code == 202, r.text
    job_id = r.json()["id"]

    job_file = Path(tmp_hal0_home) / "var-lib" / "hal0" / "update-jobs" / f"{job_id}.json"
    # The queued snapshot is persisted synchronously before the route returns.
    assert job_file.exists(), f"expected on-disk job record at {job_file}"
    on_disk = json.loads(job_file.read_text(encoding="utf-8"))
    assert on_disk["id"] == job_id
    assert "state" in on_disk
    assert "updated_at" in on_disk


def test_status_falls_back_to_disk_after_restart(
    isolated_client: TestClient, tmp_hal0_home: str
) -> None:
    """Status poll resolves from disk even when the in-memory dict was wiped.

    Simulates an ``hal0-api`` restart mid-apply: the process-local
    ``app.state.update_jobs`` dict is cleared, but the durable record on
    disk lets the CLI's status poll still resolve (no 404 -> 600s timeout).
    """
    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    # Wait for the background task to land a terminal state on disk.
    job_file = Path(tmp_hal0_home) / "var-lib" / "hal0" / "update-jobs" / f"{job_id}.json"
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if job_file.exists():
            rec = json.loads(job_file.read_text(encoding="utf-8"))
            if rec.get("state") in ("applied", "failed"):
                break
        time.sleep(0.05)

    # Simulate the restart: blow away the in-memory registry.
    isolated_client.app.state.update_jobs = {}

    s = isolated_client.get(f"/api/updates/status/{job_id}")
    assert s.status_code == 200, s.text
    body = s.json()
    assert body["id"] == job_id
    assert body["state"] in ("queued", "running", "applied", "failed")


def test_apply_success_tries_restart_hal0_api_fail_soft(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful apply records a restart breadcrumb and never tears down.

    We stub ``Updater.apply`` to succeed and capture the systemctl call so
    the test doesn't depend on systemd. A restart failure must be fail-soft
    (logged + recorded), not fatal to the applied job.
    """
    from hal0.api.routes import updater as u_mod

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.9", "installed_at": time.time()}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *a: object, **k: object) -> object:
        calls.append(cmd)

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr(u_mod.subprocess, "run", fake_run)

    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    # "applied" is now persisted BEFORE the restart is attempted (#1540), so a
    # poll can legitimately observe the terminal state with restarted=None
    # while the bounce is still in flight. Wait for the breadcrumb itself.
    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] == "failed" or final.get("restarted") is not None:
            break
        time.sleep(0.05)

    assert final.get("state") == "applied", final
    # systemctl try-restart hal0-api.service was invoked.
    assert any("try-restart" in c and "hal0-api.service" in c for c in calls), calls
    assert final.get("restarted") is True


def test_apply_success_restart_failure_is_fail_soft(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the restart raises, the job is still 'applied' with a breadcrumb."""
    from hal0.api.routes import updater as u_mod

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.9"}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)

    def boom_run(cmd: list[str], *a: object, **k: object) -> object:
        raise OSError("systemctl exploded")

    monkeypatch.setattr(u_mod.subprocess, "run", boom_run)

    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    # As above: wait for the restart breadcrumb, not just the terminal state,
    # which is now persisted first (#1540).
    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] == "failed" or final.get("restarted") is not None:
            break
        time.sleep(0.05)

    # The just-installed tree is NOT torn down: the job stays applied.
    assert final.get("state") == "applied", final
    assert final.get("restarted") is False
    assert final.get("restart_error")


def test_apply_restart_sigterm_is_ambiguous_not_failed(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1691: a signal-killed restart call reports restarted=None, not False.

    --no-block (#1540) makes systemctl return as soon as the restart is
    QUEUED, but that systemctl call is still a child of hal0-api's own
    process -- still inside hal0-api.service's cgroup -- so systemd tearing
    the old unit down can SIGTERM it before it exits cleanly. That negative
    returncode can BE the restart succeeding (it killed its own caller mid
    flight), so it must land as the same 'terminal, bounce still in flight'
    None the job level already uses, not a definite restarted=False -- the
    CLI only warns on False, and a successful update reporting
    'systemctl exited -15' as a failure is the exact bug this closes.
    """
    from hal0.api.routes import updater as u_mod

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.9"}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)

    def signalled_run(cmd: list[str], *a: object, **k: object) -> object:
        class _R:
            returncode = -15  # SIGTERM
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr(u_mod.subprocess, "run", signalled_run)

    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] == "failed" or final.get("restart_error"):
            break
        time.sleep(0.05)

    assert final.get("state") == "applied", final
    assert final.get("restarted") is None
    assert final.get("restart_error")


def test_apply_target_strips_leading_v(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/updates/apply normalizes a leading 'v' on the version.

    ``{"version": "v0.1.1"}`` and ``{"version": "0.1.1"}`` must drive the
    same target so the CLI and direct API callers behave identically (#510).
    """
    from hal0.api.routes import updater as u_mod

    seen: list[str | None] = []

    async def fake_apply(self: object, version: str | None = None) -> dict:
        seen.append(version)
        return {"version": version or "latest"}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)
    monkeypatch.setattr(u_mod.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 0})())

    r = isolated_client.post("/api/updates/apply", json={"version": "v0.1.1"})
    job_id = r.json()["id"]
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if isolated_client.get(f"/api/updates/status/{job_id}").json()["state"] in (
            "applied",
            "failed",
        ):
            break
        time.sleep(0.05)

    assert seen == ["0.1.1"], seen


# ── prepare / commit split ─────────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", ["prepare", "apply"])
def test_version_pin_mismatch_fails_update_job(
    endpoint: str,
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API prepare/apply jobs preserve the updater's typed pin-mismatch failure."""
    from hal0.api.routes import updater as u_mod
    from hal0.updater import UpdateManifestInvalid

    async def reject_pin(self: object, version: str | None = None) -> dict:
        raise UpdateManifestInvalid(
            "requested version does not match authenticated channel manifest",
            details={
                "channel": "stable",
                "requested_version": version,
                "manifest_version": "9.9.9",
            },
        )

    monkeypatch.setattr(u_mod.Updater, endpoint, reject_pin)
    response = isolated_client.post(f"/api/updates/{endpoint}", json={"version": "0.0.1"})
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] in ("prepared", "applied", "failed"):
            break
        time.sleep(0.05)

    assert final.get("state") == "failed", final
    assert final.get("error_code") == "UpdateManifestInvalid"
    assert "authenticated channel manifest" in final.get("error", "")


def test_prepare_route_returns_queued_prepare_job(isolated_client: TestClient) -> None:
    """POST /api/updates/prepare returns a queued job tagged phase=prepare."""
    r = isolated_client.post("/api/updates/prepare", json={})
    assert r.status_code == 202, r.text
    body = r.json()
    assert "id" in body and isinstance(body["id"], str)
    assert body["phase"] == "prepare"
    assert body["state"] == "queued"
    assert body["channel"] == "stable"


def test_prepare_job_reaches_prepared_with_notes(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the bg prepare job runs, status shows prepared + resolved_version + notes.

    ``Updater.prepare`` is stubbed as an async success (same style as the
    apply-route tests stub ``Updater.apply``) so the test exercises the route
    layer's bg-job handling, not the real download/verify path.
    """
    from hal0.api.routes import updater as u_mod

    async def fake_prepare(self: object, version: str | None = None) -> dict:
        return {
            "version": "0.0.1",
            "install_dir": "/tmp/hal0-0.0.1",
            "cache_dir": "/tmp/cache/0.0.1",
            "notes": {
                "markdown": "# 0.0.1\n- did xyz",
                "highlights": ["h"],
                "breaking": [],
                "migrations": [],
            },
        }

    monkeypatch.setattr(u_mod.Updater, "prepare", fake_prepare)

    r = isolated_client.post("/api/updates/prepare", json={})
    job_id = r.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] in ("prepared", "failed"):
            break
        time.sleep(0.05)

    assert final.get("state") == "prepared", final
    assert final.get("resolved_version") == "0.0.1"
    assert final.get("notes")


def test_prepare_job_never_reports_cosign_skipped(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cosign_skipped`` is a removed dead field (#1901) — cosign verification
    is always mandatory (see ``_verify_cosign``'s "no bypass" docstring), so a
    job must never surface a stale/structurally-null key for it, even if a
    caller's ``prepare()`` stub still returns one.
    """
    from hal0.api.routes import updater as u_mod

    async def fake_prepare(self: object, version: str | None = None) -> dict:
        return {
            "version": "0.0.1",
            "install_dir": "/tmp/hal0-0.0.1",
            "cache_dir": "/tmp/cache/0.0.1",
            "cosign_skipped": True,  # a stray value from an old caller shape
            "notes": {"markdown": "# 0.0.1", "highlights": [], "breaking": [], "migrations": []},
        }

    monkeypatch.setattr(u_mod.Updater, "prepare", fake_prepare)

    r = isolated_client.post("/api/updates/prepare", json={})
    job_id = r.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] in ("prepared", "failed"):
            break
        time.sleep(0.05)

    assert final.get("state") == "prepared", final
    assert "cosign_skipped" not in final


@pytest.mark.parametrize(
    ("route", "phase", "body"),
    [
        ("/api/updates/apply", "apply", {}),
        ("/api/updates/prepare", "prepare", {}),
        ("/api/updates/commit", "commit", {"version": "0.0.1"}),
    ],
)
def test_job_runners_thread_job_id_into_updater(
    route: str,
    phase: str,
    body: dict,
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apply/prepare/commit must construct ``Updater`` with the job's own id.

    Regression for #1901 gap 1: every job runner built ``Updater(channel=...)``
    without the ``job_id`` the parameter exists to thread, so every
    parent-side ``updater.*`` journal line logged ``job_id=None`` regardless
    of which job produced it.
    """
    from hal0.api.routes import updater as u_mod

    captured: list[str | None] = []
    real_init = u_mod.Updater.__init__

    def spy_init(self: object, channel: str = "stable", job_id: str | None = None) -> None:
        captured.append(job_id)
        real_init(self, channel=channel, job_id=job_id)

    monkeypatch.setattr(u_mod.Updater, "__init__", spy_init)

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.1"}

    async def fake_prepare(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.1", "notes": {}}

    async def fake_commit(self: object, version: str) -> dict:
        return {"version": "0.0.1"}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)
    monkeypatch.setattr(u_mod.Updater, "prepare", fake_prepare)
    monkeypatch.setattr(u_mod.Updater, "commit", fake_commit)

    r = isolated_client.post(route, json=body)
    assert r.status_code == 202, r.text
    job_id = r.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] not in ("queued", "running"):
            break
        time.sleep(0.05)

    assert final.get("state") != "failed", final
    assert job_id in captured, (job_id, captured)


def test_commit_route_requires_version(isolated_client: TestClient) -> None:
    """POST /api/updates/commit with no version rejects with a typed 400."""
    r = isolated_client.post("/api/updates/commit", json={})
    assert r.status_code == 400, r.text
    body = r.json()
    assert "error" in body


@pytest.mark.parametrize(
    ("supplied", "normalized"),
    [
        ("1.2.3", "1.2.3"),
        ("v1.2.3", "1.2.3"),
        ("1.2.3-rc.1", "1.2.3-rc.1"),
        ("1.2.3-nightly.20260721060000", "1.2.3-nightly.20260721060000"),
        ("1.2.3-nightly.20260721", "1.2.3-nightly.20260721"),
    ],
)
def test_commit_route_accepts_supported_version_before_queueing(
    supplied: str,
    normalized: str,
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Current and legacy-compatible versions queue after leading-v normalization."""
    from hal0.api.routes import updater as u_mod

    def discard_task(request: object, coro: Any) -> None:
        coro.close()

    monkeypatch.setattr(u_mod, "_spawn_update_task", discard_task)
    r = isolated_client.post("/api/updates/commit", json={"version": supplied})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["phase"] == "commit"
    assert body["state"] == "queued"
    assert body["version"] == normalized


@pytest.mark.parametrize(
    "version",
    [
        "../../outside",
        "1.2.3/../../outside",
        r"1.2.3\..\outside",
        "/tmp/outside",
        " 1.2.3 ",
        "1.2.3-preview.1",
        "1.2.3-nightly.2026072",
        "1.2.3-nightly.202607210",
        "1.2.3-nightly.2026072106",
    ],
)
def test_commit_route_rejects_invalid_version_before_queueing(
    version: str,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hostile commit labels return a typed 400 without touching job storage."""
    from hal0.api.routes import updater as u_mod

    def unexpected_jobs(request: object) -> dict:
        raise AssertionError("invalid commit version reached the update queue")

    monkeypatch.setattr(u_mod, "_update_jobs", unexpected_jobs)
    response = isolated_client.post("/api/updates/commit", json={"version": version})

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "validation.invalid"
    assert not (Path(tmp_hal0_home) / "var-lib" / "hal0" / "update-jobs").exists()


# ── terminal state must outlive the self-killing restart (#1540) ──────────────


def test_apply_persists_applied_before_attempting_the_restart(
    isolated_client: TestClient, tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "applied" must already be on disk when the restart is attempted.

    The restart shells `systemctl restart hal0-api.service` from inside the
    unit's own cgroup, so systemd can SIGTERM this process while the call is
    still in flight. Writing the terminal state afterwards meant a successful
    update frequently never recorded its own success: the CLI re-attached
    after the restart, read a stale "running" snapshot, and eventually
    reported failure for an update that worked (#1540).

    This asserts the ordering directly by reading the job file off disk at
    the moment the restart is invoked.
    """
    from hal0.api.routes import updater as u_mod

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.9", "installed_at": time.time()}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)

    # Record the durability timeline: every state _persist_job commits, and
    # the point at which the restart was attempted. Asserting on this order
    # is what matters — whatever has been persisted by the time the restart
    # runs is exactly what survives a SIGTERM from that restart.
    persisted_states: list[str | None] = []
    states_at_restart: list[str | None] = []
    real_persist = u_mod._persist_job

    def spy_persist(job: dict) -> None:
        persisted_states.append(job.get("state"))
        real_persist(job)

    monkeypatch.setattr(u_mod, "_persist_job", spy_persist)

    def fake_run(cmd: list[str], *a: object, **k: object) -> object:
        states_at_restart.extend(persisted_states)

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr(u_mod.subprocess, "run", fake_run)

    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]

    # Wait for the restart itself, not just the terminal state: the whole
    # point of the fix is that "applied" now lands BEFORE the restart runs,
    # so breaking out at "applied" would race fake_run.
    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] == "failed" or final.get("restarted") is not None:
            break
        time.sleep(0.05)

    assert final.get("state") == "applied", final
    assert states_at_restart, "the restart ran without any job state persisted first"
    assert "applied" in states_at_restart, (
        "the terminal state was not durable before the restart that can kill "
        f"this process; states persisted by then were {states_at_restart!r}"
    )


def test_apply_reaches_applied_on_disk_even_if_the_restart_never_returns(
    isolated_client: TestClient, tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart that kills us mid-call must not cost the terminal state.

    Stands in for the SIGTERM: the restart raises, so nothing after it runs.
    The on-disk snapshot must still say "applied".
    """
    from hal0.api.routes import updater as u_mod

    async def fake_apply(self: object, version: str | None = None) -> dict:
        return {"version": "0.0.9", "installed_at": time.time()}

    monkeypatch.setattr(u_mod.Updater, "apply", fake_apply)

    def fake_run(cmd: list[str], *a: object, **k: object) -> object:
        raise OSError("Terminated")

    monkeypatch.setattr(u_mod.subprocess, "run", fake_run)

    r = isolated_client.post("/api/updates/apply", json={})
    job_id = r.json()["id"]
    job_file = Path(tmp_hal0_home) / "var-lib" / "hal0" / "update-jobs" / f"{job_id}.json"

    deadline = time.monotonic() + 6.0
    on_disk: dict = {}
    while time.monotonic() < deadline:
        if job_file.exists():
            on_disk = json.loads(job_file.read_text(encoding="utf-8"))
            if on_disk.get("state") in ("applied", "failed"):
                break
        time.sleep(0.05)

    assert on_disk.get("state") == "applied", on_disk


def test_commit_convergence_is_durable_before_the_restart_that_can_kill_us(
    isolated_client: TestClient, tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1960 B3: convergence must be on disk BEFORE the restart subprocess
    runs, not after — that call is systemd bouncing hal0-api's own unit
    from inside its own cgroup, so it can SIGTERM this very process while
    it's still in flight (#1540's exact mechanism, same file's own
    ``_try_restart_hal0_api`` docstring). The old code set
    ``job["convergence"]`` AFTER ``_try_restart_hal0_api()`` returned, so a
    same-cgroup SIGTERM landing during the restart could strand a completed
    commit with no convergence key on disk at all — and
    ``_print_convergence(None)`` reports a clean success for what may have
    been a red (unconverged) post-swap migration failure.

    Mirrors ``test_apply_persists_applied_before_attempting_the_restart``'s
    exact technique: read what has actually been persisted to disk AT THE
    MOMENT the restart's subprocess is invoked, not after the fact.
    """
    from hal0.api.routes import updater as u_mod

    convergence_payload = {
        "converged": False,
        "post_activation_migrations": {
            "ok": False,
            "from": 1,
            "to": 1,
            "error": "boom",
            "pass_warnings": [],
        },
    }

    async def fake_commit(self: object, version: str) -> dict:
        return {
            "version": "0.0.9",
            "installed_at": time.time(),
            "convergence": convergence_payload,
        }

    monkeypatch.setattr(u_mod.Updater, "commit", fake_commit)

    convergence_at_restart_time: list[Any] = []

    def fake_run(cmd: list[str], *a: object, **k: object) -> object:
        # At the instant the restart's subprocess is invoked, read what has
        # actually been committed to disk so far — exactly the snapshot a
        # same-cgroup SIGTERM landing right here would leave behind.
        #
        # Resolved from the jobs directory itself, NOT from a job id
        # captured by the test's own main thread after the POST returns
        # (the original version of this test did that, and was flaky on
        # loaded CI runners — see #1966). TestClient runs the app on its
        # own portal event loop; once the request handler returns, that
        # loop is free to run the background commit task it just
        # scheduled, and that task can reach this call before the test's
        # main thread finishes crossing back over the transport and
        # executing `r.json()["id"] = ...` — on a contended runner it
        # reliably did, so the captured id was still None and this
        # assertion raced to a false negative regardless of what was
        # actually on disk. The jobs directory has no such race: the route
        # handler (`commit_update`) persists the job SYNCHRONOUSLY —
        # `_persist_job(jobs[job_id])` — before it ever spawns the
        # background task, so by the time that task could possibly reach
        # the restart, the (single) job file this test creates already
        # exists on disk.
        job_files = list(u_mod._jobs_dir().glob("*.json"))
        on_disk: dict[str, Any] = {}
        if job_files:
            on_disk = json.loads(job_files[0].read_text(encoding="utf-8"))
        convergence_at_restart_time.append(on_disk.get("convergence"))

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr(u_mod.subprocess, "run", fake_run)

    r = isolated_client.post("/api/updates/commit", json={"version": "0.0.9"})
    job_id = r.json()["id"]

    deadline = time.monotonic() + 6.0
    final: dict = {}
    while time.monotonic() < deadline:
        final = isolated_client.get(f"/api/updates/status/{job_id}").json()
        if final["state"] == "failed" or final.get("restarted") is not None:
            break
        time.sleep(0.05)

    assert convergence_at_restart_time, "the restart ran without any job state persisted first"
    assert convergence_at_restart_time[-1] == convergence_payload, (
        "convergence was not durable on disk before the restart that can kill this "
        f"process; convergence persisted by then was {convergence_at_restart_time!r}"
    )


# ── /components (Task 8) ─────────────────────────────────────────────────────


def test_components_returns_catalog_rows(isolated_client: TestClient) -> None:
    resp = isolated_client.get("/api/updates/components")
    assert resp.status_code == 200
    body = resp.json()
    assert {r["id"] for r in body["components"]} == {
        "openwebui",
        "runner-images",
        "hermes",
        "pi",
        "memory-decision",
        "hindsight",
    }
    assert isinstance(body["pending"], int)


# ── /components/{id}/converge (Task 9) ───────────────────────────────────────


def test_component_converge_unknown_id_404(isolated_client: TestClient) -> None:
    resp = isolated_client.post("/api/updates/components/nope/converge")
    assert resp.status_code == 404


def test_component_converge_refuses_pi_and_names_the_command(isolated_client: TestClient) -> None:
    r = isolated_client.post("/api/updates/components/pi/converge", json={})
    assert r.status_code == 400
    assert "sudo hal0 update component pi" in r.text


def test_component_converge_returns_job_and_completes(isolated_client: TestClient) -> None:
    with patch(
        "hal0.components.runner.converge_component",
        return_value={"status": "upgraded", "from": "a", "to": "b"},
    ):
        resp = isolated_client.post("/api/updates/components/openwebui/converge")
        assert resp.status_code == 202
        job_id = resp.json()["id"]
        # in-process task: poll until terminal
        for _ in range(50):
            job = isolated_client.get(f"/api/updates/status/{job_id}").json()
            if job["state"] in ("applied", "failed"):
                break
            time.sleep(0.05)
    assert job["state"] == "applied"
    assert job["component_result"]["status"] == "upgraded"


def _converge_kwargs(client: TestClient, component: str, body: dict[str, Any]) -> list[dict]:
    seen: list[dict] = []

    def fake(comp: Any, **kw: Any) -> dict[str, Any]:
        seen.append(kw)
        return {"status": "converged"}

    with patch("hal0.components.runner.converge_component", side_effect=fake):
        resp = client.post(f"/api/updates/components/{component}/converge", json=body)
        if resp.status_code == 202:
            job_id = resp.json()["id"]
            for _ in range(50):
                if client.get(f"/api/updates/status/{job_id}").json()["state"] in (
                    "applied",
                    "failed",
                ):
                    break
                time.sleep(0.05)
    return seen if resp.status_code == 202 else [{"status_code": resp.status_code}]


def test_hermes_converge_passes_a_vetted_target_and_clear_override(
    isolated_client: TestClient,
) -> None:
    sha = "d923a5eb487a17c0a68801bba9ef0f56c81040a8"
    (kw,) = _converge_kwargs(isolated_client, "hermes", {"target": sha, "clear_override": True})
    assert kw["target_ref"] == sha
    assert kw["clear_override"] is True


@pytest.mark.parametrize("bad", ["f" * 40, "0.19.0", "4d043038"])
def test_hermes_converge_rejects_an_unvetted_target_400(
    isolated_client: TestClient, bad: str
) -> None:
    resp = isolated_client.post("/api/updates/components/hermes/converge", json={"target": bad})
    assert resp.status_code == 400
    assert "VETTED_HERMES_REFS" in resp.text


def test_memory_decision_converge_by_name_is_the_install(isolated_client: TestClient) -> None:
    # #3757: opt-in — asking for the component by name installs it; the catalog
    # pass (runner._arm_kwargs) keeps install=False.
    (kw,) = _converge_kwargs(isolated_client, "memory-decision", {})
    assert kw["install"] is True and kw["apply"] is True
    assert "action" not in kw


def test_memory_decision_converge_remove_action(isolated_client: TestClient) -> None:
    (kw,) = _converge_kwargs(
        isolated_client, "memory-decision", {"action": "remove", "purge_model": True}
    )
    assert kw["action"] == "remove" and kw["purge_model"] is True


def test_memory_decision_converge_rejects_an_unknown_action(isolated_client: TestClient) -> None:
    (kw,) = _converge_kwargs(isolated_client, "memory-decision", {"action": "nuke"})
    assert kw == {"status_code": 400}


def test_component_converge_busy_409(isolated_client: TestClient) -> None:
    # Seed a running job into the registry the route reads.
    app = isolated_client.app
    app.state.update_jobs = {"j1": {"id": "j1", "state": "running"}}
    resp = isolated_client.post("/api/updates/components/hindsight/converge")
    assert resp.status_code == 409


# ── components_pending on /check (Task 10) ───────────────────────────────────


def test_check_carries_components_pending(isolated_client: TestClient) -> None:
    resp = isolated_client.get("/api/updates/check")
    assert resp.status_code == 200
    assert isinstance(resp.json()["components_pending"], int)


# ── hermes converge → upstream reconcile ─────────────────────────────────────


async def _run_hermes_job(
    monkeypatch: pytest.MonkeyPatch, status: str, **patches: Any
) -> dict[str, Any]:
    import hal0.api.routes.updater as upd
    import hal0.components.registry as creg
    import hal0.components.runner as crun

    monkeypatch.setattr(creg, "component_by_id", lambda cid: object())
    monkeypatch.setattr(crun, "converge_component", lambda comp, **kw: {"status": status})
    monkeypatch.setattr(upd, "_persist_job", lambda job: None)
    targets = {
        "reconcile_hermes_upstreams": "hal0.agents.hermes_upstreams",
        "ensure_profile_keys": "hal0.agents.hermes_api",
        "hermes_home": "hal0.agents.hermes_api",
    }
    for name, value in patches.items():
        monkeypatch.setattr(f"{targets[name]}.{name}", value)
    jobs: dict[str, dict[str, Any]] = {"j": {"id": "j"}}
    await upd._run_component_job(jobs, "j", "hermes", {}, upstreams="REG", model_cache="CACHE")
    return jobs["j"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["converged", "stale", "upgraded", "override"])
async def test_hermes_converge_reconciles_upstreams(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    seen: list[Any] = []

    async def fake(registry: Any, **kw: Any) -> dict[str, Any]:
        seen.append((registry, kw.get("model_cache")))
        return {"registered": ["hermes"], "removed": []}

    job = await _run_hermes_job(
        monkeypatch,
        status,
        reconcile_hermes_upstreams=fake,
        ensure_profile_keys=lambda home: ["work"],
        hermes_home=lambda: "HOME",
    )
    assert seen == [("REG", "CACHE")]
    assert job["state"] == "applied"
    assert job["component_result"]["hermes_upstreams"] == {
        "registered": ["hermes"],
        "removed": [],
        "keys_written": ["work"],
        "profiles_wired": [],
    }


@pytest.mark.asyncio
async def test_hermes_key_sweep_failure_still_reconciles(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(home: Any) -> list[str]:
        raise OSError("nope")

    async def fake(registry: Any, **_: Any) -> dict[str, Any]:
        return {"registered": ["hermes"], "removed": []}

    job = await _run_hermes_job(
        monkeypatch,
        "converged",
        ensure_profile_keys=boom,
        reconcile_hermes_upstreams=fake,
        hermes_home=lambda: "HOME",
    )
    assert job["state"] == "applied"
    assert job["component_result"]["hermes_upstreams"] == {
        "registered": ["hermes"],
        "removed": [],
        "keys_written": [],
        "profiles_wired": [],
    }


@pytest.mark.asyncio
async def test_hermes_reconcile_failure_does_not_fail_converge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(registry: Any, **_: Any) -> dict[str, Any]:
        raise RuntimeError("nope")

    job = await _run_hermes_job(
        monkeypatch,
        "converged",
        reconcile_hermes_upstreams=boom,
        ensure_profile_keys=lambda home: [],
        hermes_home=lambda: "HOME",
    )
    assert job["state"] == "applied"
    assert "hermes_upstreams" not in job["component_result"]


@pytest.mark.asyncio
async def test_hermes_reconcile_skipped_for_other_status(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(registry: Any, **_: Any) -> dict[str, Any]:
        raise AssertionError("must not run")

    job = await _run_hermes_job(monkeypatch, "noop", reconcile_hermes_upstreams=fake)
    assert "hermes_upstreams" not in job["component_result"]


# ── one update job at a time (#3711) ───────────────────────────────────────────


def _wait_state(client: TestClient, job_id: str, states: tuple[str, ...]) -> dict:
    deadline = time.monotonic() + 6.0
    job: dict = {}
    while time.monotonic() < deadline:
        job = client.get(f"/api/updates/status/{job_id}").json()
        if job.get("state") in states:
            return job
        time.sleep(0.02)
    return job


def test_second_update_job_while_one_runs_is_refused_with_its_id(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3711: a second prepare, commit or apply during a running job gets 409.

    Two clients updating at once (``hal0 update --yes`` and the dashboard) used
    to queue two jobs, and the second prepare re-extracted the release tree
    under the first job's activate. The refusal names the running job so the
    client can follow it instead.
    """
    import threading

    from hal0.api.routes import updater as u_mod

    release = threading.Event()
    started = threading.Event()

    async def blocking_prepare(self: object, version: str | None = None) -> dict:
        import asyncio

        started.set()
        await asyncio.to_thread(release.wait, 5.0)
        return {"version": "9.9.9", "install_dir": "/x", "cache_dir": "/y", "notes": None}

    monkeypatch.setattr(u_mod.Updater, "prepare", blocking_prepare)

    first = isolated_client.post("/api/updates/prepare", json={})
    assert first.status_code == 202, first.text
    first_id = first.json()["id"]
    try:
        assert started.wait(5.0)
        for path, body in (
            ("/api/updates/prepare", {}),
            ("/api/updates/commit", {"version": "9.9.9"}),
            ("/api/updates/apply", {}),
        ):
            r = isolated_client.post(path, json=body)
            assert r.status_code == 409, (path, r.text)
            err = r.json()["error"]
            assert err["code"] == "system.update_busy"
            assert err["details"]["job_id"] == first_id
            assert err["details"]["phase"] == "prepare"
            assert first_id in err["message"]
        # Nothing was queued by the refused calls.
        assert list(isolated_client.app.state.update_jobs) == [first_id]
    finally:
        release.set()

    assert _wait_state(isolated_client, first_id, ("prepared", "failed"))["state"] == "prepared"
    # Once it finished, the next update is accepted.
    r = isolated_client.post("/api/updates/prepare", json={})
    assert r.status_code == 202, r.text


def test_stale_repair_job_does_not_block_an_update(isolated_client: TestClient) -> None:
    """#3711: a repair an earlier hal0-api left ``running`` is reconciled, not obeyed."""
    stale_id = "abcdef012345"
    isolated_client.app.state.update_jobs = {
        stale_id: {
            "id": stale_id,
            "state": "running",
            "phase": "repair:hermes",
            "api_pid": -1,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
    }
    r = isolated_client.post("/api/updates/prepare", json={})
    assert r.status_code == 202, r.text
    assert isolated_client.app.state.update_jobs[stale_id]["state"] == "failed"


# ── #3970: a check can preview another channel without switching to it ──────


def test_check_previews_a_channel_without_saving_it(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hal0.api.routes.updater as updater_routes

    seen: list[str] = []
    real = updater_routes.fetch_release_manifest

    async def recording(channel: str, *args: object, **kwargs: object) -> object:
        seen.append(channel)
        return await real(channel, *args, **kwargs)

    monkeypatch.setattr(updater_routes, "fetch_release_manifest", recording)
    before = isolated_client.get("/api/updates/channel").json()["channel"]

    r = isolated_client.get("/api/updates/check", params={"channel": "nightly"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert seen == ["nightly"]
    assert body["channel"] == "nightly"
    assert body["preview"] is True
    assert body["configured_channel"] == before
    assert isolated_client.get("/api/updates/channel").json()["channel"] == before


def test_check_without_a_channel_is_not_a_preview(isolated_client: TestClient) -> None:
    body = isolated_client.get("/api/updates/check").json()
    assert body["preview"] is False
    assert body["configured_channel"] == body["channel"]


def test_check_refuses_an_unknown_preview_channel(isolated_client: TestClient) -> None:
    r = isolated_client.get("/api/updates/check", params={"channel": "beta"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "channel.unknown"


def test_a_checked_channel_is_the_allow_lists_own_value() -> None:
    """After the check a route carries on with the allow-list's value, never the caller's string."""
    import hal0.api.routes.updater as updater_routes

    asked = "".join(["stab", "le"])  # equal to "stable", but another object
    known = updater_routes._known_channel(asked)
    assert known == "stable"
    assert known is updater_routes._CHANNELS_BY_NAME["stable"]
    for other in ("beta", "../stable", "stable\n", "", None, 1):
        assert updater_routes._known_channel(other) is None


def test_channel_put_keeps_a_pre_image_only_for_an_update(
    isolated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A standalone channel switch must not become a later update's pre-image (#4444)."""
    from hal0.updater import updater as updater_module

    class _Checked:
        def __init__(self, channel: str | None = None) -> None:
            pass

        async def check(self) -> None:
            return None

    monkeypatch.setattr("hal0.api.routes.updater.Updater", _Checked)
    pre_image = updater_module._channel_preimage_path()

    r = isolated_client.put("/api/updates/channel", json={"channel": "nightly"})
    assert r.status_code == 200, r.text
    assert not pre_image.exists()

    r = isolated_client.put("/api/updates/channel", json={"channel": "stable", "for_update": True})
    assert r.status_code == 200, r.text
    assert pre_image.exists()


def test_rollback_refreshes_the_cached_config_after_a_restore(
    isolated_app_client: tuple[FastAPI, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
) -> None:
    """The running API reports the restored channel without a restart (#4444)."""
    app, client = isolated_app_client
    toml_path = Path(tmp_hal0_home) / "etc" / "hal0" / "hal0.toml"
    toml_path.parent.mkdir(parents=True, exist_ok=True)
    toml_path.write_text('schema_version = 1\n[telemetry]\nchannel = "nightly"\n', encoding="utf-8")
    app.state.hal0_config = None

    class _Restoring:
        def __init__(self, channel: str | None = None) -> None:
            pass

        async def rollback(self) -> dict[str, object]:
            toml_path.write_text(
                'schema_version = 1\n[telemetry]\nchannel = "stable"\n', encoding="utf-8"
            )
            return {
                "rolled_back_to": "/usr/lib/hal0/hal0-0.0.1",
                "previous_now": None,
                "config_restored": True,
                "config_note": None,
            }

    monkeypatch.setattr("hal0.api.routes.updater.Updater", _Restoring)
    app.state.hal0_config = None
    r = client.post("/api/updates/rollback")
    assert r.status_code == 200, r.text
    assert r.json()["channel"] == "stable"
    assert app.state.hal0_config.telemetry.channel == "stable"
    assert client.get("/api/updates/channel").json() == {"channel": "stable"}


# ── the next-major announcement (#4485) ───────────────────────────────────────


def _announce(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object, *, installed: str):
    extra = {} if value is _ABSENT else {"next_major": value}
    manifest = _write_manifest(tmp_path / "announce.json", {"version": "1.9.0", **extra})
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest))
    monkeypatch.setattr("hal0.api.routes.updater.installed_version", lambda: installed)


_ABSENT = object()


def test_check_and_state_report_a_next_major(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _announce(tmp_path, monkeypatch, {"version": "2.0.0"}, installed="1.8.0")
    want = {"version": "2.0.0", "url": "https://hal0.dev/docs/guides/moving-to-2-0/"}
    check = isolated_client.get("/api/updates/check").json()
    assert check["next_major"] == want
    # Ordinary update offer is untouched by the announcement.
    assert check["update_available"] is True
    assert isolated_client.get("/api/updates/state").json()["hal0"]["next_major"] == want


@pytest.mark.parametrize(
    "value",
    [
        _ABSENT,
        {"version": "1.9.5"},
        {"version": "2.0.0", "url": "https://example.invalid"},
        {"version": 2},
        "2.0.0",
    ],
)
def test_check_and_state_report_nothing_for_an_absent_or_bad_next_major(
    isolated_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    _announce(tmp_path, monkeypatch, value, installed="1.8.0")
    check = isolated_client.get("/api/updates/check").json()
    assert check["next_major"] is None
    assert check["update_available"] is True
    assert isolated_client.get("/api/updates/state").json()["hal0"]["next_major"] is None


def test_next_major_not_reported_once_installed_is_that_major(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _announce(tmp_path, monkeypatch, {"version": "2.0.0"}, installed="2.0.0")
    assert isolated_client.get("/api/updates/check").json()["next_major"] is None
