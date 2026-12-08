"""Tests for hal0.updater.Updater — apply, rollback, check semantics.

These tests run entirely against ``HAL0_HOME`` tmp dirs and ``file://``
release manifests; no network and no cryptographic claims. Most happy-path
swap tests use the ``cosign_skip`` verification seam. Preview rehearsal tests
instead execute the real :func:`hal0.updater.updater._verify_cosign` subprocess
path against a hermetic fake ``cosign`` executable that validates and records
its bundle/blob arguments; cosign remains mandatory in production.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

import hal0.updater as updater_package
import hal0.updater.updater as updater_module
from hal0.config import paths as hal0_paths
from hal0.updater import (
    ReleaseInfo,
    ReleaseManifest,
    UpdateCosignFailed,
    UpdateCosignMissing,
    UpdateDownloadError,
    UpdateError,
    UpdateExtractError,
    UpdateManifestInvalid,
    Updater,
    UpdateRollbackUnavailable,
    UpdateSwapError,
    UpdateUpgradePathUnsupported,
    UpdateVerifyError,
    releases_url,
    releases_url_override,
)
from hal0.updater.updater import (
    _atomic_symlink_swap,
    _current_symlink,
    _is_newer,
    _naive_version_key,
    _parse_manifest,
    _previous_record,
    _read_release_notes,
    _version_tuple,
    _versioned_install_dir,
    is_channel_switch,
)

# ── helpers ────────────────────────────────────────────────────────────────────


_IDENTITY_PREFIX = (
    r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
    r"\.github/workflows/release\.yml@"
)
_MAIN_IDENTITY = _IDENTITY_PREFIX + r"refs/heads/main$"


def _test_exact_identity(release_kind: str, version: str) -> str:
    if release_kind == "nightly":
        return _MAIN_IDENTITY
    return _IDENTITY_PREFIX + "refs/tags/v" + version.replace(".", r"\.") + "$"


VALID_MANIFEST: dict[str, Any] = {
    "_schema": "hal0.releases.v1",
    "version": "1.0.0",
    "channel": "stable",
    "release_kind": "stable",
    "url": "https://example.test/hal0.tar.gz",
    "bundle_url": "https://example.test/hal0.tar.gz.bundle",
    "digest_sha256": "0" * 64,
    "signer_identity": (
        r"^https://github\.com/(Hal0ai|hal0ai)/hal0/"
        r"\.github/workflows/release\.yml@refs/tags/v1\.0\.0$"
    ),
}


def _build_release_tarball(
    *, tmp: Path, version: str, contents: dict[str, str] | None = None
) -> Path:
    """Build a synthetic ``hal0-<version>.tar.gz`` with a top-level prefix."""
    contents = contents or {
        "bin/hal0": "#!/usr/bin/env bash\necho hal0 stub\n",
        "site-packages/hal0/__init__.py": f'__version__ = "{version}"\n',
        "ui/index.html": f"<!doctype html><html>hal0 {version}</html>\n",
        "VERSION": version,
    }
    src = tmp / f"hal0-{version}"
    src.mkdir(parents=True, exist_ok=True)
    for rel, body in contents.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    tar_path = tmp / f"hal0-{version}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src, arcname=f"hal0-{version}")
    shutil.rmtree(src)
    return tar_path


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_release_manifest(
    *,
    manifest_path: Path,
    tarball: Path,
    version: str,
    bundle: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write a full hal0.releases.v1 manifest pointing at file:// URLs.

    The synthetic manifest has the production ``bundle_url`` shape, but its
    placeholder bundle bytes are only for exercising test verification seams;
    they are not cryptographic signatures.
    """
    bundle = bundle if bundle is not None else Path(f"{tarball}.bundle")
    if not bundle.exists():
        bundle.write_bytes(b"sigstore-bundle-placeholder\n")
    payload: dict[str, Any] = {
        "_schema": "hal0.releases.v1",
        "version": version,
        "channel": "stable",
        "url": f"file://{tarball}",
        "bundle_url": f"file://{bundle}",
        "digest_sha256": _sha256_of(tarball),
        "signer_issuer": "https://token.actions.githubusercontent.com",
        "min_data_version": 1,
        "released_at": "2026-05-15T12:00:00Z",
        "notes_url": "https://example.test/notes",
        "runners": {},
    }
    if overrides:
        payload.update(overrides)
    payload.setdefault(
        "signer_identity",
        _test_exact_identity(str(payload.get("release_kind", "stable")), version),
    )
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    Path(f"{manifest_path}.bundle").write_bytes(b"manifest-bundle-placeholder\n")
    return payload


# A "#!" line cannot name an interpreter whose path has a space in it: the kernel
# splits the line there. So a Python stub starts under /bin/sh and re-executes
# itself. To the shell the three lines after "#!/bin/sh" are a no-op and an exec;
# to Python they are one string it throws away.
_PYTHON_STUB_HEAD = f"#!/bin/sh\n''':'\nexec {shlex.quote(sys.executable)} \"$0\" \"$@\"\n'''\n"


def _install_fake_cosign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reject: bool = False
) -> Path:
    """Install a hermetic cosign verifier that validates pairs and logs argv.

    This exercises the updater's real subprocess wrapper, not cryptography.
    The executable requires the exact production ``verify-blob`` argument
    shape, existing files, and a sibling ``<blob>.bundle`` path.
    """
    fake_bin = tmp_path / "fake-cosign-bin"
    fake_bin.mkdir(exist_ok=True)
    log_path = tmp_path / "fake-cosign-invocations.jsonl"
    fake = fake_bin / "cosign"
    fake.write_text(
        _PYTHON_STUB_HEAD
        + """import hashlib
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if len(args) != 8 or args[0] != "verify-blob":
    print(f"unexpected cosign argv: {args!r}", file=sys.stderr)
    raise SystemExit(64)
if args[1] != "--bundle" or args[3] != "--certificate-identity-regexp":
    print(f"unexpected cosign flags: {args!r}", file=sys.stderr)
    raise SystemExit(64)
if args[5] != "--certificate-oidc-issuer":
    print(f"unexpected cosign flags: {args!r}", file=sys.stderr)
    raise SystemExit(64)

bundle = Path(args[2])
blob = Path(args[7])
if bundle != Path(f"{blob}.bundle"):
    print(f"bundle/blob mismatch: {bundle} != {blob}.bundle", file=sys.stderr)
    raise SystemExit(65)
if not blob.is_file() or not bundle.is_file():
    print(f"missing verification input: blob={blob} bundle={bundle}", file=sys.stderr)
    raise SystemExit(66)

entry = {
    "args": args,
    "blob": str(blob),
    "bundle": str(bundle),
    "blob_sha256": hashlib.sha256(blob.read_bytes()).hexdigest(),
    "bundle_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
}
with Path(os.environ["HAL0_FAKE_COSIGN_LOG"]).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
if os.environ.get("HAL0_FAKE_COSIGN_MODE") == "reject":
    print("synthetic signature rejection", file=sys.stderr)
    raise SystemExit(1)
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HAL0_FAKE_COSIGN_LOG", str(log_path))
    monkeypatch.setenv("HAL0_FAKE_COSIGN_MODE", "reject" if reject else "accept")
    return log_path


def _fake_cosign_calls(log_path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def cosign_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub out cosign verification for happy-path tests.

    Cosign verification has no runtime bypass in production; tests that
    don't care about the actual ``cosign verify-blob`` invocation stub the
    verify step directly so the swap orchestration can be exercised without
    a real signed artifact or a `cosign` binary on PATH.
    """
    monkeypatch.setattr(
        "hal0.updater.updater._verify_cosign",
        lambda *a, **k: None,
    )


@pytest.fixture
def synthetic_release(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Build a synthetic v0.0.1 release on disk and point HAL0_RELEASES_URL at it."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "0.0.1"
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "latest.json"
    payload = _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    # Simulate a prod (non-editable) install so apply() does not hit the
    # editable-install guard added in #625.  Individual tests that want to
    # exercise that guard override this back to True themselves.
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    # Stub out the venv reinstall step — the synthetic release tree is not a
    # real pip-installable package, and tests that want to verify reinstall
    # behaviour substitute their own stub explicitly.
    monkeypatch.setattr(
        "hal0.updater.updater._reinstall_into_venv",
        lambda install_dir, *, job_id=None: None,
    )
    return {
        "version": version,
        "tarball": tarball,
        "manifest_path": manifest_path,
        "payload": payload,
    }


@pytest.fixture
def synthetic_preview_release(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Build local alpha bytes for the updater's synthetic verification seam.

    The bundle files are placeholders accepted by the fake cosign executable;
    this fixture does not represent or claim real cryptographic verification.
    """
    artifacts = tmp_path / "preview-artifacts"
    artifacts.mkdir()
    version = "1.99.0-alpha.1"
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "preview-manifest.json"
    payload = _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
        overrides={
            "channel": "preview",
            "release_kind": "preview",
            "prerelease_stage": "alpha",
        },
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", manifest_path.as_uri())
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    return {
        "version": version,
        "tarball": tarball,
        "manifest_path": manifest_path,
        "payload": payload,
    }


# ── releases_url ───────────────────────────────────────────────────────────────


def test_releases_url_defaults_per_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the override env var the URL is per-channel under releases.hal0.dev."""
    monkeypatch.delenv("HAL0_RELEASES_URL", raising=False)
    assert releases_url("stable") == "https://releases.hal0.dev/stable.json"
    assert releases_url("preview") == "https://releases.hal0.dev/preview.json"
    assert releases_url("nightly") == "https://releases.hal0.dev/nightly.json"


def test_releases_url_honours_override_for_file_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file:// override is used verbatim regardless of channel."""
    monkeypatch.setenv("HAL0_RELEASES_URL", str(tmp_path / "rel.json"))
    assert releases_url("stable") == str(tmp_path / "rel.json")
    assert releases_url("nightly") == str(tmp_path / "rel.json")


def test_releases_url_appends_channel_for_http_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An http(s) override is rewritten with ?channel= for non-stable channels."""
    monkeypatch.setenv("HAL0_RELEASES_URL", "https://example.test/releases.json")
    assert releases_url("stable") == "https://example.test/releases.json"
    assert releases_url("nightly") == "https://example.test/releases.json?channel=nightly"


def test_releases_url_override_reports_the_active_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2128: the override is exposed structurally so surfaces can disclose it."""
    monkeypatch.setenv("HAL0_RELEASES_URL", str(tmp_path / "rel.json"))
    assert releases_url_override() == str(tmp_path / "rel.json")


def test_releases_url_override_is_none_when_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override (or a whitespace-only one) reports None — nothing to disclose."""
    monkeypatch.delenv("HAL0_RELEASES_URL", raising=False)
    assert releases_url_override() is None
    monkeypatch.setenv("HAL0_RELEASES_URL", "   ")
    assert releases_url_override() is None


# ── manifest schema validation ─────────────────────────────────────────────────


def test_manifest_schema_accepts_full_payload(tmp_path: Path) -> None:
    """A full v1 manifest validates and round-trips through ReleaseManifest."""
    tarball = _build_release_tarball(tmp=tmp_path, version="0.0.1")
    payload = _write_release_manifest(
        manifest_path=tmp_path / "latest.json",
        tarball=tarball,
        version="0.0.1",
    )
    m = ReleaseManifest.model_validate(payload)
    assert m.version == "0.0.1"
    assert m.signer_identity.startswith("^https://github")
    assert len(m.digest_sha256) == 64


def test_manifest_schema_carries_the_runner_pin_table(tmp_path: Path) -> None:
    """The release manifest mirrors manifest.json's ``runners`` table (the
    ``toolbox_images`` block it replaced is gone)."""
    tarball = _build_release_tarball(tmp=tmp_path, version="0.0.1")
    pins = {
        "standard": {
            "image": "ghcr.io/hal0ai/hal0-runner-standard",
            "tag": "b1-r1",
            "digest": "sha256:" + "a" * 64,
            "lanes_gated": ["rocm", "vulkan"],
        }
    }
    payload = _write_release_manifest(
        manifest_path=tmp_path / "latest.json",
        tarball=tarball,
        version="0.0.1",
        overrides={"runners": pins},
    )
    m = ReleaseManifest.model_validate(payload)
    assert m.runners == pins
    assert not hasattr(m, "toolbox_images")
    assert ReleaseManifest.model_validate({**VALID_MANIFEST, "version": "0.0.1"}).runners == {}


@pytest.mark.parametrize(
    "version",
    [
        "1.2.3",
        "1.2.3-alpha.0",
        "1.2.3-beta.2",
        "1.2.3-rc.1",
        "1.2.3-nightly.20260721060000",
    ],
)
def test_manifest_schema_accepts_canonical_release_versions(version: str) -> None:
    manifest = ReleaseManifest.model_validate({**VALID_MANIFEST, "version": version})
    assert manifest.version == version


def test_manifest_schema_accepts_legacy_date_only_nightly_version() -> None:
    version = "1.2.3-nightly.20260721"
    manifest = _parse_manifest(
        {
            **VALID_MANIFEST,
            "version": version,
            "channel": "nightly",
            "release_kind": "nightly",
        }
    )
    assert manifest.version == version


@pytest.mark.parametrize(
    "version",
    [
        "../../outside",
        "1.2.3/../../outside",
        r"1.2.3\..\outside",
        "/tmp/outside",
        " 1.2.3 ",
        "1.2.3-preview.1",
        "1.2.3-alpha1",
        "1.2.3-nightly.2026072",
        "1.2.3-nightly.202607210",
        "1.2.3-nightly.2026072106",
        "1.2.3-nightly.2026072106000",
        "1.2.3-nightly.202607210600000",
    ],
)
def test_manifest_schema_rejects_hostile_or_noncanonical_versions(version: str) -> None:
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest({**VALID_MANIFEST, "version": version})


def test_manifest_schema_rejects_missing_required_fields() -> None:
    """The pydantic schema rejects manifests without bundle_url / digest_sha256."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest({"version": "9.9.9", "url": "https://x/y.tar.gz"})


@pytest.mark.parametrize(
    ("schema_value", "missing"),
    [
        pytest.param(None, True, id="missing"),
        pytest.param("hal0.releases.v2", False, id="unknown"),
        pytest.param(1, False, id="number"),
        pytest.param(None, False, id="null"),
    ],
)
def test_manifest_schema_requires_exact_v1_schema(schema_value: object, missing: bool) -> None:
    payload = dict(VALID_MANIFEST)
    if missing:
        payload.pop("_schema")
    else:
        payload["_schema"] = schema_value

    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(payload)


def test_manifest_schema_rejects_malformed_digest() -> None:
    """digest_sha256 must be hex; garbage strings fail validation."""
    payload = {
        "_schema": "hal0.releases.v1",
        "version": "0.0.1",
        "url": "file:///x",
        "bundle_url": "file:///x.bundle",
        "digest_sha256": "not-a-real-digest",
        "signer_identity": "^https://github.com/x/.*",
    }
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(payload)


def test_manifest_schema_defaults_revoked_false(tmp_path: Path) -> None:
    """An older manifest without a ``revoked`` field parses with revoked=False."""
    tarball = _build_release_tarball(tmp=tmp_path, version="0.0.1")
    payload = _write_release_manifest(
        manifest_path=tmp_path / "latest.json",
        tarball=tarball,
        version="0.0.1",
    )
    m = _parse_manifest(payload)
    assert m.revoked is False
    assert m.revoked_reason == ""


def test_manifest_schema_rejects_no_signing_scheme() -> None:
    """A manifest without a bundle_url is invalid — it's the only signing scheme accepted."""
    payload = {
        "_schema": "hal0.releases.v1",
        "version": "0.0.1",
        "url": "file:///x",
        "digest_sha256": "0" * 64,
        "signer_identity": "^https://github.com/x/.*",
    }
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(payload)


def test_manifest_schema_accepts_revoked(tmp_path: Path) -> None:
    """A manifest with ``revoked: true`` + reason parses and round-trips."""
    tarball = _build_release_tarball(tmp=tmp_path, version="0.0.1")
    payload = _write_release_manifest(
        manifest_path=tmp_path / "latest.json",
        tarball=tarball,
        version="0.0.1",
        overrides={"revoked": True, "revoked_reason": "bad cosign cert"},
    )
    m = _parse_manifest(payload)
    assert m.revoked is True
    assert m.revoked_reason == "bad cosign cert"


# ── preview / release-kind manifest validation ────────────────────────────────


def test_preview_manifest_accepts_preview_channel() -> None:
    manifest = _parse_manifest(
        {
            **VALID_MANIFEST,
            "channel": "preview",
            "release_kind": "preview",
            "prerelease_stage": "alpha",
        }
    )
    assert updater_module.validate_manifest_for_channel(manifest, "preview") is manifest


def test_promoted_stable_manifest_is_accepted_by_preview_channel() -> None:
    manifest = _parse_manifest(
        {
            **VALID_MANIFEST,
            "channel": "preview",
            "release_kind": "stable",
            "prerelease_stage": None,
        }
    )
    assert updater_module.validate_manifest_for_channel(manifest, "preview") is manifest


def test_stable_channel_rejects_preview_manifest() -> None:
    manifest = _parse_manifest(
        {
            **VALID_MANIFEST,
            "channel": "preview",
            "release_kind": "preview",
            "prerelease_stage": "alpha",
        }
    )
    with pytest.raises(ValueError, match=r"requested channel.*stable"):
        updater_module.validate_manifest_for_channel(manifest, "stable")


def test_requested_channel_must_match_manifest_channel() -> None:
    manifest = _parse_manifest({**VALID_MANIFEST, "channel": "nightly", "release_kind": "nightly"})
    with pytest.raises(ValueError, match=r"manifest channel.*nightly"):
        updater_module.validate_manifest_for_channel(manifest, "preview")


def test_unknown_requested_channel_is_rejected() -> None:
    manifest = _parse_manifest(VALID_MANIFEST)
    with pytest.raises(ValueError, match="unknown requested channel"):
        updater_module.validate_manifest_for_channel(manifest, "beta")


def test_manifest_schema_accepts_alpha_preview() -> None:
    """A full alpha preview manifest parses with new fields."""
    manifest = ReleaseManifest.model_validate(
        {
            "_schema": "hal0.releases.v1",
            "version": "1.0.0-alpha.1",
            "channel": "preview",
            "release_kind": "preview",
            "prerelease_stage": "alpha",
            "rollback_policy": "safe",
            "upgrade_from": ">=0.9.8",
            "operator_migrations": [],
            "url": "https://example.test/hal0.tar.gz",
            "bundle_url": "https://example.test/hal0.tar.gz.bundle",
            "digest_sha256": "0" * 64,
            "signer_identity": "release-workflow",
        }
    )
    assert manifest.prerelease_stage == "alpha"
    assert manifest.release_kind == "preview"
    assert manifest.rollback_policy == "safe"
    assert manifest.upgrade_from == ">=0.9.8"
    assert manifest.operator_migrations == []


def test_manifest_schema_rejects_preview_without_stage() -> None:
    """A preview manifest without a prerelease_stage raises ValueError."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(
            {
                "_schema": "hal0.releases.v1",
                "version": "1.0.0",
                "channel": "preview",
                "release_kind": "preview",
                "url": "https://example.test/hal0.tar.gz",
                "bundle_url": "https://example.test/hal0.tar.gz.bundle",
                "digest_sha256": "0" * 64,
                "signer_identity": "release-workflow",
            }
        )


def test_manifest_schema_rejects_preview_with_wrong_channel() -> None:
    """A preview manifest with channel='stable' raises ValueError."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(
            {
                "_schema": "hal0.releases.v1",
                "version": "1.0.0-alpha.1",
                "channel": "stable",
                "release_kind": "preview",
                "prerelease_stage": "alpha",
                "url": "https://example.test/hal0.tar.gz",
                "bundle_url": "https://example.test/hal0.tar.gz.bundle",
                "digest_sha256": "0" * 64,
                "signer_identity": "release-workflow",
            }
        )


def test_manifest_schema_rejects_stable_with_prerelease_stage() -> None:
    """A stable manifest with a prerelease_stage raises ValueError."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(
            {
                "_schema": "hal0.releases.v1",
                "version": "1.0.0",
                "channel": "stable",
                "release_kind": "stable",
                "prerelease_stage": "rc",
                "url": "https://example.test/hal0.tar.gz",
                "bundle_url": "https://example.test/hal0.tar.gz.bundle",
                "digest_sha256": "0" * 64,
                "signer_identity": "release-workflow",
            }
        )


def test_manifest_schema_rejects_stable_with_wrong_channel() -> None:
    """A stable release_kind with channel='nightly' raises ValueError."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(
            {
                "_schema": "hal0.releases.v1",
                "version": "1.0.0",
                "channel": "nightly",
                "release_kind": "stable",
                "url": "https://example.test/hal0.tar.gz",
                "bundle_url": "https://example.test/hal0.tar.gz.bundle",
                "digest_sha256": "0" * 64,
                "signer_identity": "release-workflow",
            }
        )


def test_manifest_schema_rejects_migrations_with_safe_rollback() -> None:
    """Non-empty operator_migrations requires backup-required or blocked rollback."""
    with pytest.raises(UpdateManifestInvalid):
        _parse_manifest(
            {
                "_schema": "hal0.releases.v1",
                "version": "1.0.0",
                "channel": "stable",
                "release_kind": "stable",
                "rollback_policy": "safe",
                "operator_migrations": ["migrate-db"],
                "url": "https://example.test/hal0.tar.gz",
                "bundle_url": "https://example.test/hal0.tar.gz.bundle",
                "digest_sha256": "0" * 64,
                "signer_identity": "release-workflow",
            }
        )


def test_manifest_schema_defaults_for_old_stable() -> None:
    """An old stable v1 manifest without new fields parses with safe defaults."""
    payload = {
        "_schema": "hal0.releases.v1",
        "version": "0.5.0",
        "channel": "stable",
        "url": "https://example.test/hal0.tar.gz",
        "bundle_url": "https://example.test/hal0.tar.gz.bundle",
        "digest_sha256": "0" * 64,
        "signer_identity": "^https://github\\.example/haloai/hal0/.*",
    }
    m = _parse_manifest(payload)
    assert m.release_kind == "stable"
    assert m.prerelease_stage is None
    assert m.rollback_policy == "safe"
    assert m.upgrade_from == ""
    assert m.operator_migrations == []


# ── check ──────────────────────────────────────────────────────────────────────


def test_check_returns_typed_release_info(
    synthetic_release: dict[str, Any], cosign_skip: None
) -> None:
    """Updater.check() returns a ReleaseInfo dataclass with the manifest fields."""
    info = asyncio.run(Updater().check())
    assert isinstance(info, ReleaseInfo)
    assert info.latest == "0.0.1"
    assert info.channel == "stable"
    assert info.digest_sha256 == synthetic_release["payload"]["digest_sha256"]
    assert info.signer_identity == synthetic_release["payload"]["signer_identity"]
    assert info.update_available is True or info.update_available is False  # type sanity
    # #2128: the fixture points HAL0_RELEASES_URL at the synthetic manifest, so
    # check() must report the override structurally — `channel` was not consulted.
    assert info.releases_url_override == str(synthetic_release["manifest_path"])


def test_preview_check_and_prepare_exercise_cosign_subprocess_without_activation(
    synthetic_preview_release: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Rehearse preview verification plumbing with synthetic file:// inputs."""
    cosign_log = _install_fake_cosign(tmp_path, monkeypatch)
    download_urls: list[str] = []
    original_download = updater_module._download

    async def record_local_download(url: str, destination: Path) -> None:
        download_urls.append(url)
        await original_download(url, destination)

    monkeypatch.setattr(updater_module, "_download", record_local_download)

    updater = Updater(channel="preview")
    info = asyncio.run(updater.check())

    version = synthetic_preview_release["version"]
    manifest_path = synthetic_preview_release["manifest_path"]
    payload = synthetic_preview_release["payload"]
    assert info.latest == version
    assert info.channel == "preview"
    assert info.raw_manifest["release_kind"] == "preview"
    assert not updater_module._cache_dir(version).exists()

    prepared = asyncio.run(updater.prepare())

    assert prepared["version"] == version
    assert Path(prepared["install_dir"]).is_dir()
    assert updater_module._manifest_cache_path(version).is_file()
    assert not _current_symlink().is_symlink()
    assert download_urls == [
        f"{manifest_path.as_uri()}.bundle",
        f"{manifest_path.as_uri()}.bundle",
        payload["url"],
        payload["bundle_url"],
    ]
    assert all(url.startswith("file://") for url in download_urls)

    verification_calls = _fake_cosign_calls(cosign_log)
    assert [Path(call["blob"]).name for call in verification_calls] == [
        "manifest.json",
        "manifest.json",
        "manifest.json",
        "manifest.json",
        synthetic_preview_release["tarball"].name,
    ]
    manifest_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    manifest_bundle_digest = hashlib.sha256(
        Path(f"{manifest_path}.bundle").read_bytes()
    ).hexdigest()
    for index, call in enumerate(verification_calls[:4]):
        assert call["blob_sha256"] == manifest_digest
        assert call["bundle_sha256"] == manifest_bundle_digest
        expected_identity = (
            updater_module.manifest_admission_identity("preview")
            if index % 2 == 0
            else payload["signer_identity"]
        )
        assert call["args"] == [
            "verify-blob",
            "--bundle",
            call["bundle"],
            "--certificate-identity-regexp",
            expected_identity,
            "--certificate-oidc-issuer",
            updater_module._MANIFEST_SIGNER_ISSUER,
            call["blob"],
        ]

    artifact_call = verification_calls[4]
    # #1738: the artifact is verified inside a root-only staging dir under the
    # install root, never in the service-writable /var/lib/hal0 cache.
    staged_tarball = Path(artifact_call["blob"])
    assert staged_tarball.name == f"hal0-{version}.tar.gz"
    assert staged_tarball.parent.name.startswith(".stage-")
    assert staged_tarball.parent.parent == updater_module._usr_lib_root()
    assert updater_module._cache_dir(version) not in staged_tarball.parents
    assert artifact_call["bundle"] == f"{staged_tarball}.bundle"
    assert artifact_call["blob_sha256"] == _sha256_of(synthetic_preview_release["tarball"])
    assert artifact_call["args"] == [
        "verify-blob",
        "--bundle",
        str(Path(f"{staged_tarball}.bundle")),
        "--certificate-identity-regexp",
        payload["signer_identity"],
        "--certificate-oidc-issuer",
        payload["signer_issuer"],
        str(staged_tarball),
    ]


@pytest.mark.parametrize("operation", ["check", "prepare"])
def test_preview_manifest_verification_failure_leaves_no_staged_state(
    operation: str,
    synthetic_preview_release: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A fake-cosign rejection cannot reach artifact staging or activation."""
    cosign_log = _install_fake_cosign(tmp_path, monkeypatch, reject=True)
    download_urls: list[str] = []
    original_download = updater_module._download

    async def record_local_download(url: str, destination: Path) -> None:
        download_urls.append(url)
        await original_download(url, destination)

    monkeypatch.setattr(updater_module, "_download", record_local_download)

    updater = Updater(channel="preview")
    with pytest.raises(UpdateCosignFailed):
        asyncio.run(getattr(updater, operation)())

    version = synthetic_preview_release["version"]
    manifest_path = synthetic_preview_release["manifest_path"]
    assert download_urls == [f"{manifest_path.as_uri()}.bundle"]
    assert len(_fake_cosign_calls(cosign_log)) == 1
    assert not updater_module._cache_dir(version).exists()
    assert not updater_module._manifest_cache_path(version).exists()
    assert not _versioned_install_dir(version).exists()
    assert not _current_symlink().is_symlink()


def test_check_uses_channel_admission_before_parsing_untrusted_manifest(
    synthetic_release: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Untrusted JSON fields cannot influence the first verification identity."""
    payload = synthetic_release["payload"]
    payload.update(
        release_kind="nightly",
        signer_identity=_MAIN_IDENTITY,
    )
    synthetic_release["manifest_path"].write_text(json.dumps(payload), encoding="utf-8")
    events: list[tuple[str, str]] = []
    original_decode = updater_module._decode_release_manifest

    def record_verify(
        blob: Path,
        bundle: Path,
        *,
        identity_regexp: str,
        issuer: str,
        job_id: str | None = None,
    ) -> None:
        events.append(("verify", identity_regexp))

    def record_decode(raw_bytes: bytes, url: str) -> dict[str, Any]:
        events.append(("decode", ""))
        return original_decode(raw_bytes, url)

    monkeypatch.setattr(updater_module, "_verify_cosign", record_verify)
    monkeypatch.setattr(updater_module, "_decode_release_manifest", record_decode)

    with pytest.raises(UpdateManifestInvalid):
        asyncio.run(Updater(channel="stable").check())

    assert events == [
        ("verify", updater_module.manifest_admission_identity("stable")),
        ("decode", ""),
    ]
    assert _MAIN_IDENTITY not in [value for event, value in events if event == "verify"]


def test_authenticated_manifest_rejects_broad_signer_before_exact_reverify(
    synthetic_release: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = synthetic_release["payload"]
    payload["signer_identity"] = updater_module.manifest_admission_identity("preview")
    synthetic_release["manifest_path"].write_text(json.dumps(payload), encoding="utf-8")
    identities: list[str] = []

    def record_verify(
        blob: Path,
        bundle: Path,
        *,
        identity_regexp: str,
        issuer: str,
        job_id: str | None = None,
    ) -> None:
        identities.append(identity_regexp)

    monkeypatch.setattr(updater_module, "_verify_cosign", record_verify)

    with pytest.raises(UpdateManifestInvalid, match="signer_identity"):
        asyncio.run(Updater(channel="stable").check())

    assert identities == [updater_module.manifest_admission_identity("stable")]


@pytest.mark.parametrize("operation", ["check", "prepare"])
def test_authenticated_manifest_rejects_forged_issuer_before_artifact_download(
    operation: str,
    synthetic_release: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = synthetic_release["payload"]
    payload["signer_issuer"] = "https://issuer.attacker.example"
    synthetic_release["manifest_path"].write_text(json.dumps(payload), encoding="utf-8")
    verified_issuers: list[str] = []
    downloads: list[str] = []
    original_download = updater_module._download

    def record_verify(
        blob: Path,
        bundle: Path,
        *,
        identity_regexp: str,
        issuer: str,
        job_id: str | None = None,
    ) -> None:
        verified_issuers.append(issuer)

    async def record_download(url: str, destination: Path) -> None:
        downloads.append(url)
        await original_download(url, destination)

    monkeypatch.setattr(updater_module, "_verify_cosign", record_verify)
    monkeypatch.setattr(updater_module, "_download", record_download)

    with pytest.raises(UpdateManifestInvalid, match="signer_issuer"):
        asyncio.run(getattr(Updater(channel="stable"), operation)())

    manifest_path = synthetic_release["manifest_path"]
    assert verified_issuers == [updater_module._MANIFEST_SIGNER_ISSUER]
    assert downloads == [f"{manifest_path}.bundle"]
    assert not updater_module._cache_dir(synthetic_release["version"]).exists()
    assert not _current_symlink().exists()


@pytest.mark.parametrize(
    ("channel", "accepted", "rejected"),
    [
        (
            "stable",
            "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/tags/v1.2.3",
            "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/heads/main",
        ),
        (
            "preview",
            "https://github.com/hal0ai/hal0/.github/workflows/release.yml@refs/tags/v1.2.3-rc.1",
            "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/heads/main",
        ),
        (
            "nightly",
            "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/heads/main",
            "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/tags/v1.2.3-nightly.20260722123000",
        ),
    ],
)
def test_manifest_admission_identity_is_channel_scoped(
    channel: str, accepted: str, rejected: str
) -> None:
    identity = updater_module.manifest_admission_identity(channel)
    assert re.fullmatch(identity, accepted)
    assert re.fullmatch(identity, rejected) is None


def test_preview_admission_accepts_promoted_stable_tag() -> None:
    identity = updater_module.manifest_admission_identity("preview")
    subject = "https://github.com/Hal0ai/hal0/.github/workflows/release.yml@refs/tags/v1.2.3"
    assert re.fullmatch(identity, subject)


@pytest.mark.parametrize(
    ("release_kind", "version", "expected"),
    [
        ("stable", "1.2.3", _test_exact_identity("stable", "1.2.3")),
        ("preview", "1.2.3-beta.4", _test_exact_identity("preview", "1.2.3-beta.4")),
        ("nightly", "1.2.3-nightly.20260722123000", _MAIN_IDENTITY),
        ("nightly", "1.2.3-nightly.20260722", _MAIN_IDENTITY),
    ],
)
def test_exact_manifest_identity_matrix(release_kind: str, version: str, expected: str) -> None:
    assert updater_module.exact_manifest_identity(release_kind, version) == expected


def test_check_handles_missing_manifest(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A nonexistent manifest surfaces UpdateError, not a raw OSError."""
    monkeypatch.setenv("HAL0_RELEASES_URL", str(tmp_path / "nope.json"))
    with pytest.raises(UpdateError):
        asyncio.run(Updater().check())


def test_check_rejects_wrong_channel_manifest(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cosign_skip: None,
) -> None:
    """check() rejects a manifest that prepare() would reject for the channel."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    tarball = _build_release_tarball(tmp=artifacts, version="1.99.0")
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version="1.99.0",
        overrides={"channel": "nightly", "release_kind": "nightly"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater(channel="stable").check())

    assert exc_info.value.code == "system.update_manifest_invalid"
    assert exc_info.value.details["channel"] == "stable"


def test_prepare_rejects_wrong_channel_before_download_or_cache_write(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cosign_skip: None,
) -> None:
    """prepare() validates channel coherence before creating staged state."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    tarball = _build_release_tarball(tmp=artifacts, version="1.99.0")
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version="1.99.0",
        overrides={"channel": "nightly", "release_kind": "nightly"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    downloads: list[str] = []

    async def record_download(url: str, destination: Path) -> None:
        downloads.append(url)

    monkeypatch.setattr(updater_module, "_download", record_download)

    with pytest.raises(UpdateManifestInvalid):
        asyncio.run(Updater(channel="stable").prepare())

    assert downloads == [f"{manifest_path}.bundle"]
    assert not updater_module._cache_dir("1.99.0").exists()


def test_validate_manifest_for_channel_is_public_export() -> None:
    """The shared channel validator is available from the updater package."""
    assert "validate_manifest_for_channel" in updater_package.__all__
    assert (
        updater_package.validate_manifest_for_channel
        is updater_module.validate_manifest_for_channel
    )


def test_check_does_not_recommend_revoked_latest(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cosign_skip: None,
) -> None:
    """A revoked latest manifest is NOT reported as an available update."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "1.99.0"  # far ahead of __version__ so it WOULD update if not revoked
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
        overrides={"revoked": True, "revoked_reason": "yanked: broken slot load"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))

    info = asyncio.run(Updater().check())
    assert info.latest == version
    assert info.update_available is False
    assert info.revoked is True
    assert info.revoked_reason == "yanked: broken slot load"


def test_check_recommends_non_revoked_newer_latest(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cosign_skip: None,
) -> None:
    """A non-revoked newer manifest IS reported as an available update."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "1.99.0"
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))

    info = asyncio.run(Updater().check())
    assert info.latest == version
    assert info.update_available is True
    assert info.revoked is False


# ── atomic symlink swap ────────────────────────────────────────────────────────


def test_atomic_symlink_swap_creates_link(tmp_path: Path) -> None:
    """First swap creates the symlink; prior is None."""
    target = tmp_path / "v1"
    target.mkdir()
    link = tmp_path / "current"
    prior = _atomic_symlink_swap(target, link)
    assert prior is None
    assert link.is_symlink()
    assert os.readlink(link) == str(target)


def test_atomic_symlink_swap_replaces_existing(tmp_path: Path) -> None:
    """A second swap returns the prior target and points at the new one."""
    a = tmp_path / "vA"
    a.mkdir()
    b = tmp_path / "vB"
    b.mkdir()
    link = tmp_path / "current"
    _atomic_symlink_swap(a, link)
    prior = _atomic_symlink_swap(b, link)
    assert prior == Path(str(a))
    assert os.readlink(link) == str(b)


def test_atomic_symlink_swap_chaos_no_temp_left(tmp_path: Path) -> None:
    """After 50 rapid swaps no .swap-* turds remain in the install root.

    Stress-tests the os.symlink-then-os.replace pattern under load to
    confirm the rename really is atomic and we never leak a half-formed
    tmp symlink.
    """
    targets = []
    for i in range(4):
        t = tmp_path / f"v{i}"
        t.mkdir()
        targets.append(t)
    link = tmp_path / "current"
    for i in range(50):
        _atomic_symlink_swap(targets[i % len(targets)], link)
    # No .current.swap-* leftovers
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".current.swap")]
    assert leftovers == [], leftovers
    # Final state is a valid symlink
    assert link.is_symlink()
    assert Path(os.readlink(link)).exists()


# ── apply happy path ───────────────────────────────────────────────────────────


def test_apply_happy_path_swaps_symlink(
    synthetic_release: dict[str, Any], cosign_skip: None
) -> None:
    """End-to-end apply: download → sha verify → extract → symlink swap."""
    res = asyncio.run(Updater().apply())
    assert res["version"] == "0.0.1"

    link = _current_symlink()
    assert link.is_symlink()
    install = _versioned_install_dir("0.0.1")
    assert Path(os.readlink(link)).resolve() == install.resolve()
    # The extracted tree has the files we packed.
    assert (install / "VERSION").read_text().strip() == "0.0.1"
    assert (install / "site-packages" / "hal0" / "__init__.py").exists()


def test_apply_records_previous_for_rollback(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a second apply, /var/lib/hal0/hal0.previous points at the old tree."""
    # First install — bootstrap previous from an existing symlink.
    asyncio.run(Updater().apply())
    first_install = _versioned_install_dir("0.0.1")
    assert first_install.exists()

    # Build a second release v0.0.2 and rewire the manifest to it.
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    manifest_path = Path(os.environ["HAL0_RELEASES_URL"])
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball2,
        version="0.0.2",
    )

    asyncio.run(Updater().apply())
    record = _previous_record()
    assert record.exists()
    assert "hal0-0.0.1" in record.read_text(encoding="utf-8")
    assert _versioned_install_dir("0.0.2").exists()
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"


# ── apply re-pip into venv (#495) ────────────────────────────────────────────────


def test_apply_repips_swapped_tree_when_not_editable(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prod (non-editable) apply re-pips the swapped-in tree into the venv."""
    calls: list[Path] = []
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr(
        "hal0.updater.updater._reinstall_into_venv",
        lambda install_dir, *, job_id=None: calls.append(install_dir),
    )

    res = asyncio.run(Updater().apply())

    assert res["version"] == "0.0.1"
    assert calls == [_versioned_install_dir("0.0.1")]
    # Re-pip succeeded → the swap stands.
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"


def test_apply_hard_refuses_in_editable_mode_not_skip(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editable/dev installs raise UpdateError — they no longer silently skip re-pip.

    Pre-#625 behaviour was to skip the re-pip step and succeed; now apply()
    hard-refuses so the caller knows the update was not applied (#625).
    """
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)

    with pytest.raises(UpdateError) as exc_info:
        asyncio.run(Updater().apply())

    assert "editable" in str(exc_info.value).lower()


def test_apply_repip_failure_rolls_back_symlink(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed re-pip rolls `current` back to the prior tree (consistency)."""
    # First apply (non-editable, noop reinstall) lands current → 0.0.1.
    # (synthetic_release fixture already stubs _is_editable_install → False
    # and _reinstall_into_venv → noop, so this just exercises the swap.)
    asyncio.run(Updater().apply())
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"

    # Build v0.0.2 and rewire the manifest.
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )

    # Now force non-editable mode with a re-pip that blows up.
    def _boom(install_dir: Path, *, job_id: str | None = None) -> None:
        raise UpdateError("pip reinstall failed", details={})

    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._reinstall_into_venv", _boom)

    with pytest.raises(UpdateError):
        asyncio.run(Updater().apply())

    # Rolled back: current still points at the prior (0.0.1) tree.
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"


# ── prepare / commit split ─────────────────────────────────────────────────────


def test_prepare_rejects_mismatched_pin_before_staging_paths(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An authenticated channel manifest cannot be staged under a caller label."""
    requested_version = "0.0.2"
    manifest = ReleaseManifest.model_validate({**VALID_MANIFEST, "version": "0.0.1"})

    async def fake_fetch(
        channel: str, *, job_id: str | None = None
    ) -> tuple[dict[str, Any], ReleaseManifest, str]:
        return manifest.model_dump(by_alias=True), manifest, "https://example.test/stable.json"

    async def unexpected_download(url: str, dest: Path) -> None:
        raise AssertionError(f"artifact download reached for mismatched pin: {url} -> {dest}")

    def unexpected_path(version: str) -> Path:
        raise AssertionError(f"staging path constructed for mismatched pin: {version}")

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "_fetch_verified_release_manifest", fake_fetch)
    monkeypatch.setattr(updater_module, "_download", unexpected_download)
    monkeypatch.setattr(updater_module, "_cache_dir", unexpected_path)
    monkeypatch.setattr(updater_module, "_versioned_install_dir", unexpected_path)

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater(channel="stable").prepare(requested_version))

    assert exc_info.value.details == {
        "channel": "stable",
        "requested_version": requested_version,
        "manifest_version": "0.0.1",
    }


@pytest.mark.parametrize(
    "requested_version",
    [
        "../../outside",
        "1.2.3/../../outside",
        r"1.2.3\..\outside",
        "/tmp/outside",
        " 0.0.1 ",
        "1.2.3-preview.1",
        "1.2.3-nightly.2026072",
        "1.2.3-nightly.202607210",
        "1.2.3-nightly.2026072106",
    ],
)
def test_prepare_rejects_invalid_pin_before_staging_paths(
    requested_version: str,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = ReleaseManifest.model_validate({**VALID_MANIFEST, "version": "0.0.1"})

    async def fake_fetch(
        channel: str, *, job_id: str | None = None
    ) -> tuple[dict[str, Any], ReleaseManifest, str]:
        return manifest.model_dump(by_alias=True), manifest, "https://example.test/stable.json"

    def unexpected_path(version: str) -> Path:
        raise AssertionError(f"staging path constructed for invalid pin: {version}")

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "_fetch_verified_release_manifest", fake_fetch)
    monkeypatch.setattr(updater_module, "_cache_dir", unexpected_path)
    monkeypatch.setattr(updater_module, "_manifest_cache_path", unexpected_path)
    monkeypatch.setattr(updater_module, "_versioned_install_dir", unexpected_path)

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater(channel="stable").prepare(requested_version))

    assert exc_info.value.status == 400
    assert exc_info.value.details["requested_version"] == requested_version


@pytest.mark.parametrize("manifest_version", ["../../outside", "/tmp/outside", r"1.2.3\x"])
def test_prepare_revalidates_manifest_version_before_staging_paths(
    manifest_version: str,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defense in depth holds even if a caller bypasses pydantic construction."""
    manifest = ReleaseManifest.model_validate({**VALID_MANIFEST, "version": "0.0.1"}).model_copy(
        update={"version": manifest_version}
    )

    async def fake_fetch(
        channel: str, *, job_id: str | None = None
    ) -> tuple[dict[str, Any], ReleaseManifest, str]:
        return {**VALID_MANIFEST, "version": manifest_version}, manifest, "https://example.test/x"

    def unexpected_path(version: str) -> Path:
        raise AssertionError(f"staging path constructed for invalid manifest: {version}")

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "_fetch_verified_release_manifest", fake_fetch)
    monkeypatch.setattr(updater_module, "_cache_dir", unexpected_path)
    monkeypatch.setattr(updater_module, "_manifest_cache_path", unexpected_path)
    monkeypatch.setattr(updater_module, "_versioned_install_dir", unexpected_path)

    with pytest.raises(UpdateManifestInvalid):
        asyncio.run(Updater(channel="stable").prepare())


def test_prepare_matching_pin_stages_authenticated_manifest_version(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
) -> None:
    """An exact optimistic pin preserves the normal prepare flow."""
    res = asyncio.run(Updater().prepare("0.0.1"))

    assert res["version"] == "0.0.1"
    assert _versioned_install_dir("0.0.1").is_dir()
    assert updater_module._manifest_cache_path("0.0.1").is_file()


def test_legacy_nightly_exact_prepare_pin_and_commit_are_accepted(
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cosign_skip: None,
) -> None:
    """Legacy date-only nightlies remain readable, stageable, and installable."""
    version = "1.2.3-nightly.20260721"
    artifacts = tmp_path / "legacy-nightly-artifacts"
    artifacts.mkdir()
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "nightly.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
        overrides={"channel": "nightly", "release_kind": "nightly"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(
        updater_module,
        "_reinstall_into_venv",
        lambda install_dir, *, job_id=None: None,
    )

    updater = Updater(channel="nightly")
    prepared = asyncio.run(updater.prepare(version))
    committed = asyncio.run(updater.commit(version))

    assert prepared["version"] == version
    assert committed["version"] == version
    assert Path(os.readlink(_current_symlink())).name == f"hal0-{version}"


def test_apply_mismatched_pin_never_commits(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The single-step apply propagates pin mismatch without activation."""
    manifest = ReleaseManifest.model_validate({**VALID_MANIFEST, "version": "0.0.1"})
    committed = False

    async def fake_fetch(
        channel: str, *, job_id: str | None = None
    ) -> tuple[dict[str, Any], ReleaseManifest, str]:
        return manifest.model_dump(by_alias=True), manifest, "https://example.test/stable.json"

    async def fake_commit(version: str) -> dict[str, Any]:
        nonlocal committed
        committed = True
        return {}

    updater = Updater(channel="stable")
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "_fetch_verified_release_manifest", fake_fetch)
    monkeypatch.setattr(updater, "commit", fake_commit)

    with pytest.raises(UpdateManifestInvalid):
        asyncio.run(updater.apply("0.0.2"))

    assert committed is False
    assert not _current_symlink().exists()


def test_prepare_stages_without_swap(synthetic_release: dict[str, Any], cosign_skip: None) -> None:
    """prepare() downloads + verifies + extracts but activates nothing.

    The staged tree lands under /usr/lib/hal0-<version>/ yet the `current`
    symlink is untouched — an abandoned prepare is discarded by deleting the
    staged dir.
    """
    res = asyncio.run(Updater().prepare())
    assert res["version"] == "0.0.1"
    assert "notes" in res

    # The versioned tree is staged …
    install = _versioned_install_dir("0.0.1")
    assert install.exists()
    assert (install / "VERSION").read_text().strip() == "0.0.1"

    # … but nothing was activated: the `current` symlink does not resolve to it.
    link = _current_symlink()
    assert not link.is_symlink() or (Path(os.readlink(link)).resolve() != install.resolve())


def test_commit_without_prepare_raises(tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """commit() with nothing staged for the version raises UpdateError.

    A fresh HAL0_HOME means no prepare() has run, so `_versioned_install_dir`
    and the cached manifest are both absent.
    """
    # Pretend prod (non-editable) so we reach the staged-manifest guard rather
    # than the editable-install refusal.
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    with pytest.raises(UpdateError):
        asyncio.run(Updater().commit("0.0.1"))


@pytest.mark.parametrize(
    "commit_version",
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
def test_commit_rejects_invalid_version_before_any_staging_path(
    commit_version: str,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_path(version: str) -> Path:
        raise AssertionError(f"staging path constructed for invalid commit: {version}")

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "_cache_dir", unexpected_path)
    monkeypatch.setattr(updater_module, "_manifest_cache_path", unexpected_path)
    monkeypatch.setattr(updater_module, "_versioned_install_dir", unexpected_path)

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater().commit(commit_version))

    assert exc_info.value.status == 400
    assert exc_info.value.details["commit_version"] == commit_version
    home = Path(tmp_hal0_home)
    assert not (home / "var-lib" / "hal0" / "cache").exists()
    assert not (home / "usr-lib" / "hal0").exists()


def test_commit_rejects_cached_manifest_for_different_version(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """commit() never activates a staged tree whose cached manifest names another version."""
    target_version = "0.0.1"
    install_dir = _versioned_install_dir(target_version)
    install_dir.mkdir(parents=True)
    manifest_path = updater_module._manifest_cache_path(target_version)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps({**VALID_MANIFEST, "version": "0.0.2"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater(channel="stable").commit(target_version))

    assert exc_info.value.details == {
        "channel": "stable",
        "target_version": target_version,
        "manifest_version": "0.0.2",
    }
    assert not _current_symlink().exists()


def test_check_does_not_offer_a_later_major(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cosign_skip: None,
) -> None:
    """A release of a later major is reported, but never as an update (#4461)."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "2.0.0"
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(manifest_path=manifest_path, tarball=tarball, version=version)
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr(updater_module, "installed_version", lambda: "1.9.0")

    info = asyncio.run(Updater().check())

    assert info.latest == version
    assert info.update_available is False


def test_commit_refuses_a_staged_later_major(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tree an older updater staged is refused at commit, before any swap (#4461)."""
    target_version = "2.0.0"
    install_dir = _versioned_install_dir(target_version)
    install_dir.mkdir(parents=True)
    manifest_path = updater_module._manifest_cache_path(target_version)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps({**VALID_MANIFEST, "version": target_version}),
        encoding="utf-8",
    )
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(updater_module, "installed_version", lambda: "1.9.0")

    with pytest.raises(UpdateUpgradePathUnsupported) as exc_info:
        asyncio.run(Updater(channel="stable").commit(target_version))

    assert exc_info.value.details["target_version"] == target_version
    assert not _current_symlink().exists()


def test_commit_revalidates_cached_manifest_channel_before_activation(
    synthetic_preview_release: dict[str, Any],
    cosign_skip: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = synthetic_preview_release["version"]
    asyncio.run(Updater(channel="preview").prepare())
    side_effects: list[str] = []

    def unexpected_migration(*args: Any, **kwargs: Any) -> tuple[int, int]:
        side_effects.append("migration")
        return (1, 1)

    def unexpected_swap(*args: Any, **kwargs: Any) -> None:
        side_effects.append("symlink")

    monkeypatch.setattr(updater_module, "_maybe_run_config_migrations", unexpected_migration)
    monkeypatch.setattr(updater_module, "_atomic_symlink_swap", unexpected_swap)

    with pytest.raises(UpdateManifestInvalid) as exc_info:
        asyncio.run(Updater(channel="stable").commit(version))

    assert exc_info.value.details["channel"] == "stable"
    assert side_effects == []
    assert not _current_symlink().exists()
    assert _versioned_install_dir(version).is_dir()


def test_preview_commit_accepts_promoted_stable_manifest(
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cosign_skip: None,
) -> None:
    version = "1.99.0"
    artifacts = tmp_path / "promoted-stable-artifacts"
    artifacts.mkdir()
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "preview.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
        overrides={"channel": "preview", "release_kind": "stable"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr(
        updater_module,
        "_reinstall_into_venv",
        lambda install_dir, *, job_id=None: None,
    )

    updater = Updater(channel="preview")
    asyncio.run(updater.prepare())
    committed = asyncio.run(updater.commit(version))

    assert committed["version"] == version
    assert Path(os.readlink(_current_symlink())).name == f"hal0-{version}"


def test_prepare_then_commit_swaps(synthetic_release: dict[str, Any], cosign_skip: None) -> None:
    """prepare() then commit() reaches the same end state as apply()."""
    asyncio.run(Updater().prepare())
    # Not yet activated after prepare.
    assert not _current_symlink().is_symlink()

    res = asyncio.run(Updater().commit("0.0.1"))
    assert res["version"] == "0.0.1"

    link = _current_symlink()
    assert link.is_symlink()
    install = _versioned_install_dir("0.0.1")
    assert Path(os.readlink(link)).resolve() == install.resolve()


# ── post-activation migrations run post-swap (#1960) ────────────────────────────


def test_commit_runs_post_activation_migrations_after_the_swap(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1960: migrations must execute the INCOMING version's code against the
    activated tree — a subprocess of the just-repipped venv, run AFTER
    seam.activate()'s symlink swap, exactly mirroring
    _rerender_units_after_swap's own reasoning.

    Before the fix, ``run_post_activation_migrations`` ran in-process
    (``asyncio.to_thread``) BEFORE ``seam.activate()`` — this process's own
    already-imported modules (the OUTGOING version), never the incoming
    release's. This test fails against that code two ways: no subprocess
    call for the migrations exists at all, and even once one exists, it
    would fire before the symlink pointed at the new tree.
    """
    calls: list[list[str]] = []
    symlink_targets_when_migrations_ran: list[str | None] = []

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        cmd = list(cmd)
        calls.append(cmd)
        if any("run_post_activation_migrations" in part for part in cmd):
            link = _current_symlink()
            symlink_targets_when_migrations_ran.append(
                Path(os.readlink(link)).name if link.is_symlink() else None
            )
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: {"from": 1, "to": 2}})
            return _Completed(stdout=envelope)
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    migration_calls = [
        c for c in calls if any("run_post_activation_migrations" in part for part in c)
    ]
    assert len(migration_calls) == 1, (
        f"expected exactly one post-activation-migrations subprocess call, got: {calls}"
    )
    assert symlink_targets_when_migrations_ran == ["hal0-0.0.1"], (
        "post-activation migrations ran before the symlink pointed at the incoming "
        "release — the outgoing version's code would have executed instead (#1960)"
    )
    assert result["migrations"] == {"from": 1, "to": 2}
    assert result["convergence"]["post_activation_migrations"] == {
        "ok": True,
        "from": 1,
        "to": 2,
        "error": None,
        "pass_warnings": [],
        "unassigned_models": [],
        "model_bundles": [],
        "conversion_blockers": [],
    }
    assert result["convergence"]["converged"] is True


def test_commit_carries_the_unassigned_models_without_failing_convergence(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2694: a slot whose model the runner-system conversion unassigned is
    relayed into the convergence dict so `hal0 update` can print it. The
    conversion did what ADR-0028 §7 says, so this alone is not a blocker."""
    entry = {"slot": "brain", "model": "m", "quant": "ROCmFP8", "remedy": "r"}

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        if any("run_post_activation_migrations" in part for part in list(cmd)):
            payload = {"from": 1, "to": 1, "unassigned_models": [entry]}
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: payload})
            return _Completed(stdout=envelope)
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    post = result["convergence"]["post_activation_migrations"]
    assert post["unassigned_models"] == [entry]
    assert result["convergence"]["converged"] is True


def test_commit_is_not_converged_while_a_slot_file_carries_tuning_keys(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0029: such a slot refuses to launch, so the update must not call the
    install converged."""
    entry = {"target": "agent.toml", "slot": "agent", "reason": "still carries ctx_size"}

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        if any("run_post_activation_migrations" in part for part in list(cmd)):
            payload = {"from": 1, "to": 1, "conversion_blockers": [entry]}
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: payload})
            return _Completed(stdout=envelope)
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    post = result["convergence"]["post_activation_migrations"]
    assert post["conversion_blockers"] == [entry]
    assert post["ok"] is True
    assert result["convergence"]["converged"] is False


@pytest.mark.parametrize(
    ("event", "converged"),
    [
        # #3852: the shipped Hermes plugins did not land, so not converged.
        ("updater.hermes_plugin_mirror_failed", False),
        ("updater.hermes_plugin_mirror_pass_failed", False),
        # Any other pass warning stays a warning only.
        ("updater.vulkan_migration_failed", True),
    ],
)
def test_commit_reports_a_failed_plugin_mirror_and_is_not_converged(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    converged: bool,
) -> None:
    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        if any("run_post_activation_migrations" in part for part in list(cmd)):
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: {"from": 1, "to": 1}})
            stderr = (
                f"2026-11-20 00:00:00 [warning  ] {event} reason='[Errno 13] Permission denied'\n"
            )
            return _Completed(stdout=envelope, stderr=stderr)
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    post = result["convergence"]["post_activation_migrations"]
    assert post["ok"] is True
    assert post["pass_warnings"] == [event]
    assert result["convergence"]["converged"] is converged


@pytest.mark.parametrize("migrations_fail", [False, True])
def test_commit_reports_a_failed_plugin_tree_repair_from_activation(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    monkeypatch: pytest.MonkeyPatch,
    migrations_fail: bool,
) -> None:
    """#3886: the root activation step's plugin-tree repair failure reaches
    ``pass_warnings``. It is a warning, not a convergence failure on its own:
    the mirror that follows reports whether the shipped plugins landed."""
    from hal0.updater import privileged

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        if any("run_post_activation_migrations" in part for part in list(cmd)):
            if migrations_fail:
                return _Completed(returncode=1, stderr="boom\n")
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: {"from": 1, "to": 1}})
            return _Completed(stdout=envelope)
        return _Completed()

    real_activate = privileged.activate_release

    def _activate(name: str, *, job_id: str | None = None) -> dict[str, Any]:
        result = real_activate(name, job_id=job_id)
        return {**result, "hermes_plugin_trees_error": "chown denied"}

    monkeypatch.setattr(privileged, "activate_release", _activate)
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    post = result["convergence"]["post_activation_migrations"]
    assert post["pass_warnings"] == ["updater.hermes_plugin_trees_converge_failed"]
    assert result["convergence"]["converged"] is not migrations_fail


def test_commit_carries_a_failed_model_bundle_pull_without_failing_convergence(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2739: the kokoro-v1 bundle pass's report reaches the convergence dict;
    a failed (offline) pull is reported with its remedy, never a blocker."""
    entry = {
        "model": "kokoro-v1",
        "outcome": "failed",
        "path": "/s/tts/kokoro-v1",
        "remedy": "hal0 model pull kokoro-v1",
        "error": "network unreachable",
    }

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        if any("run_post_activation_migrations" in part for part in list(cmd)):
            payload = {"from": 1, "to": 1, "model_bundles": [entry]}
            envelope = json.dumps({updater_module._MIGRATION_RESULT_KEY: payload})
            return _Completed(stdout=envelope)
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())

    post = result["convergence"]["post_activation_migrations"]
    assert post["model_bundles"] == [entry]
    assert result["convergence"]["converged"] is True


def test_commit_post_activation_migration_failure_is_non_fatal_but_loud(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed post-swap migration subprocess must not abort commit() — the
    tree is already active by that point (the symlink swap and venv re-pip
    already succeeded), so raising would misreport a completed activation as
    a failed update (#1960). It must instead be LOUD: an ERROR-level journal
    line, plus a ``convergence.post_activation_migrations`` block that makes
    ``hal0 update`` refuse to call the run a clean success.
    """
    from structlog.testing import capture_logs

    class _Completed:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd, *a, **k):
        cmd = list(cmd)
        if any("run_post_activation_migrations" in part for part in cmd):
            return _Completed(returncode=1, stderr="Hal0Error: schema migration exploded")
        return _Completed()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    with capture_logs() as logs:
        result = asyncio.run(Updater().apply())

    # The swap itself must stand — the release IS active despite the failure.
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"

    post = result["convergence"]["post_activation_migrations"]
    assert post["ok"] is False
    assert "schema migration exploded" in post["error"]
    assert result["convergence"]["converged"] is False

    errors = [e for e in logs if e.get("event") == "updater.post_swap_migration_failed"]
    assert len(errors) == 1
    assert errors[0]["log_level"] == "error"
    assert "schema migration exploded" in errors[0]["error"]


def test_commit_survives_a_migration_subprocess_timeout(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1960 B1 (reviewer-reproduced): subprocess.run can raise
    TimeoutExpired rather than return a non-zero CompletedProcess. The old
    call site only caught UpdateError, so this propagated straight out of
    commit() — the symlink was already swapped, but the whole update was
    reported as failed and _try_restart_hal0_api was never reached. The
    non-fatal-but-loud design has to hold for this failure shape too, the
    same way _rerender_units_after_swap contains its own subprocess call.
    """
    import subprocess as subprocess_mod

    def _fake_run(cmd, *a, **k):
        cmd = list(cmd)
        if any("run_post_activation_migrations" in part for part in cmd):
            raise subprocess_mod.TimeoutExpired(cmd=cmd, timeout=300)

        class _OK:
            returncode = 0
            stdout = ""
            stderr = ""

        return _OK()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())  # must NOT raise

    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"
    post = result["convergence"]["post_activation_migrations"]
    assert post["ok"] is False
    assert "timed out" in post["error"]
    assert result["convergence"]["converged"] is False


def test_commit_survives_a_migration_subprocess_launch_failure(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1960 B1 (reviewer-reproduced): subprocess.run can raise OSError
    (the child interpreter could not even be launched) — same containment
    gap as the TimeoutExpired case, different exception type."""

    def _fake_run(cmd, *a, **k):
        cmd = list(cmd)
        if any("run_post_activation_migrations" in part for part in cmd):
            raise OSError("Cannot allocate memory")

        class _OK:
            returncode = 0
            stdout = ""
            stderr = ""

        return _OK()

    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    result = asyncio.run(Updater().apply())  # must NOT raise

    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"
    post = result["convergence"]["post_activation_migrations"]
    assert post["ok"] is False
    assert "could not be launched" in post["error"]
    assert result["convergence"]["converged"] is False


def test_prepare_reads_release_notes(
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cosign_skip: None,
) -> None:
    """prepare() reads RELEASE_NOTES.md + release.json from the verified tree.

    Both files ship at the tarball ROOT (so they're covered by the sha256 +
    cosign verification) and surface on the returned ``notes`` dict.
    """
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "0.0.1"
    contents = {
        "site-packages/hal0/__init__.py": f'__version__ = "{version}"\n',
        "VERSION": version,
        "RELEASE_NOTES.md": "# 0.0.1\n- did xyz\n",
        "release.json": json.dumps({"highlights": ["h"], "breaking": ["b"], "migrations": ["m"]}),
    }
    tarball = _build_release_tarball(tmp=artifacts, version=version, contents=contents)
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    res = asyncio.run(Updater().prepare())
    notes = res["notes"]
    assert "did xyz" in notes["markdown"]
    assert notes["highlights"] == ["h"]
    assert notes["breaking"] == ["b"]
    assert notes["migrations"] == ["m"]


def test_read_release_notes_missing_is_empty(tmp_path: Path) -> None:
    """A tree with no notes files yields all-empty lists + empty markdown."""
    notes = _read_release_notes(tmp_path)
    assert notes["markdown"] == ""
    assert notes["highlights"] == []
    assert notes["breaking"] == []
    assert notes["migrations"] == []


def test_read_release_notes_truncates_on_line_boundary_with_marker(tmp_path: Path) -> None:
    """Oversized notes are cut at a line boundary and end with a continuation marker."""
    from hal0.updater.updater import _MAX_NOTES_BYTES

    line = "- a fixed thing with some words in it\n"
    (tmp_path / "RELEASE_NOTES.md").write_text(line * (_MAX_NOTES_BYTES // len(line) * 2))
    md = _read_release_notes(tmp_path)["markdown"]
    assert "truncated" in md.splitlines()[-1]
    assert "CHANGELOG" in md.splitlines()[-1]
    body = md.rsplit("\n\n", 1)[0]
    assert all(ln == line.strip() for ln in body.splitlines())
    assert len(md.encode()) <= _MAX_NOTES_BYTES + 300


def test_read_release_notes_small_notes_untouched(tmp_path: Path) -> None:
    (tmp_path / "RELEASE_NOTES.md").write_text("# hi\n- x\n")
    assert _read_release_notes(tmp_path)["markdown"] == "# hi\n- x\n"


# ── apply error paths ──────────────────────────────────────────────────────────


def test_apply_sha_mismatch_raises_typed_error(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cosign_skip: None
) -> None:
    """A tampered digest in the manifest produces UpdateVerifyError."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    tarball = _build_release_tarball(tmp=artifacts, version="0.0.1")
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version="0.0.1",
        overrides={"digest_sha256": "0" * 64},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    with pytest.raises(UpdateVerifyError) as exc_info:
        asyncio.run(Updater().apply())
    assert exc_info.value.code == "system.update_verify_failed"


def test_apply_refuses_when_install_dir_exists_with_foreign_content(
    synthetic_release: dict[str, Any], cosign_skip: None
) -> None:
    """If /usr/lib/hal0-<version>/ exists with foreign content, refuse.

    Foreign = no VERSION file and no hal0 pyproject.toml. We will not
    silently destroy whatever the operator parked there.
    """
    install = _versioned_install_dir("0.0.1")
    install.mkdir(parents=True, exist_ok=True)
    (install / "stale-marker").write_text("leftover")

    with pytest.raises(UpdateExtractError):
        asyncio.run(Updater().apply())


def test_apply_quarantines_stale_hal0_install_and_retries(
    synthetic_release: dict[str, Any], cosign_skip: None
) -> None:
    """A prior half-finished hal0 extract should be moved aside, not block."""
    install = _versioned_install_dir("0.0.1")
    install.mkdir(parents=True, exist_ok=True)
    # Marker that _looks_like_hal0_install() recognises.
    (install / "VERSION").write_text("0.0.1\n")
    (install / "leftover.txt").write_text("from prior failed apply")

    asyncio.run(Updater().apply())

    # Fresh extract landed.
    assert (install / "VERSION").read_text().strip() == "0.0.1"
    assert not (install / "leftover.txt").exists()
    # Old contents are recoverable next to it.
    siblings = [p for p in install.parent.iterdir() if p.name.startswith(f"{install.name}.stale-")]
    assert siblings, (
        f"expected one quarantine dir alongside {install}, got {list(install.parent.iterdir())}"
    )
    assert (siblings[0] / "leftover.txt").read_text() == "from prior failed apply"


def test_apply_download_failure_surfaces_typed_error(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cosign_skip: None
) -> None:
    """A missing tarball URL produces UpdateDownloadError, not a stack trace."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    # Manifest points at a tarball that doesn't exist.
    manifest_path = artifacts / "latest.json"
    payload = {
        "_schema": "hal0.releases.v1",
        "version": "9.9.9",
        "url": f"file://{tmp_path / 'nope.tar.gz'}",
        "bundle_url": f"file://{tmp_path / 'nope.tar.gz.bundle'}",
        "digest_sha256": "a" * 64,
        "signer_identity": "^https://github.com/.*",
    }
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    with pytest.raises(UpdateDownloadError):
        asyncio.run(Updater().apply())


# ── cosign ─────────────────────────────────────────────────────────────────────


def test_cosign_missing_surfaces_typed_error(
    synthetic_release: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When cosign isn't installed, apply raises UpdateCosignMissing with
    install hints rather than silently falling back to unsigned acceptance."""
    # Force "cosign not found" by emptying PATH.
    monkeypatch.setenv("PATH", "")

    with pytest.raises(UpdateCosignMissing) as exc_info:
        asyncio.run(Updater().apply())
    assert exc_info.value.code == "system.update_cosign_missing"
    assert "install_hint_arch" in exc_info.value.details


def test_cosign_failure_surfaces_typed_error(
    synthetic_release: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When cosign exists but rejects the signature, apply raises UpdateCosignFailed."""
    # Plant a fake `cosign` on PATH that always exits non-zero.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake = fake_bin / "cosign"
    fake.write_text("#!/usr/bin/env bash\necho 'bad signature' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    with pytest.raises(UpdateCosignFailed) as exc_info:
        asyncio.run(Updater().apply())
    assert exc_info.value.code == "system.update_cosign_failed"
    assert "stderr" in exc_info.value.details


# ── rollback ───────────────────────────────────────────────────────────────────


def test_rollback_without_record_raises(tmp_hal0_home: str) -> None:
    """With no /var/lib/hal0/hal0.previous, rollback raises UpdateRollbackUnavailable."""
    with pytest.raises(UpdateRollbackUnavailable) as exc_info:
        asyncio.run(Updater().rollback())
    assert exc_info.value.code == "system.update_rollback_unavailable"


def test_rollback_swaps_symlink_back(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
) -> None:
    """Apply v1 → apply v2 → rollback restores v1 and updates the record."""
    # v0.0.1
    asyncio.run(Updater().apply())
    v1_dir = _versioned_install_dir("0.0.1")

    # v0.0.2
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    manifest_path = Path(os.environ["HAL0_RELEASES_URL"])
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"

    # rollback → back to v0.0.1
    res = asyncio.run(Updater().rollback())
    assert "hal0-0.0.1" in res["rolled_back_to"]
    assert Path(os.readlink(_current_symlink())).resolve() == v1_dir.resolve()
    # The previous record now points at v0.0.2 (so a second rollback bounces),
    # and the result reports it — the CLI renders it (#2027/#2145).
    assert "hal0-0.0.2" in _previous_record().read_text(encoding="utf-8")
    assert res["previous_now"] is not None
    assert "hal0-0.0.2" in res["previous_now"]
    # schema_warning is always present in the result (None when the on-disk
    # schema is not ahead of the reverted tree).
    assert "schema_warning" in res


def test_rollback_restores_slot_tune_when_activate_fails(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0045: the rollback strips each slot's ``[tune]`` before the symlink swap; if
    the swap fails the current release stays active, so every slot file must get its
    ``[tune]`` back (byte-identical) and no backup is left behind."""
    from hal0.config import paths
    from hal0.updater.privileged import UpdateSeam

    asyncio.run(Updater().apply())
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())

    slots_dir = paths.slots_config_dir()
    slots_dir.mkdir(parents=True, exist_ok=True)
    tuned = slots_dir / "tuned.toml"
    tuned.write_text(
        '# keep me\nname = "tuned"\nport = 8101\n[tune]\nvision = "off"\n', encoding="utf-8"
    )
    original = tuned.read_bytes()

    def _boom(self: Any, *_a: Any, **_k: Any) -> Any:
        raise UpdateSwapError("symlink swap failed")

    monkeypatch.setattr(UpdateSeam, "activate", _boom)
    with pytest.raises(UpdateSwapError):
        asyncio.run(Updater().rollback())

    assert tuned.read_bytes() == original
    assert not list(slots_dir.glob("*.bak-*"))
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"


def _two_release_rollback_setup(tmp_path: Path) -> None:
    asyncio.run(Updater().apply())
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())


def _tuned_slot() -> tuple[Path, bytes]:
    from hal0.config import paths

    d = paths.slots_config_dir()
    d.mkdir(parents=True, exist_ok=True)
    f = d / "tuned.toml"
    f.write_text('# keep\nname = "tuned"\n[tune]\nvision = "off"\n', encoding="utf-8")
    return f, f.read_bytes()


def test_rollback_restores_slot_tune_on_cancellation(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hal0.updater.privileged import UpdateSeam

    _two_release_rollback_setup(tmp_path)
    tuned, original = _tuned_slot()

    def _cancel(self: Any, *_a: Any, **_k: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(UpdateSeam, "activate", _cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Updater().rollback())
    assert tuned.read_bytes() == original
    assert not list(tuned.parent.glob("*.bak-*"))


def _tuned_catalogs() -> dict[Path, bytes]:
    from hal0.config import paths

    profiles = paths.profiles_toml()
    profiles.parent.mkdir(parents=True, exist_ok=True)
    profiles.write_text(
        '# keep\n[profile.tuned]\nflags = "-fa on"\nreasoning_effort = "high"\n', encoding="utf-8"
    )
    stacks = paths.stacks_toml()
    stacks.write_text(
        '# keep\n[stack.lab]\n[[stack.lab.slots]]\nslot = "chat"\n'
        "[stack.lab.slots.tune]\nctx_size = 4096\n",
        encoding="utf-8",
    )
    return {f: f.read_bytes() for f in (profiles, stacks)}


def test_rollback_restores_tune_catalogs_when_activate_fails(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The swap failing leaves the current release active, and that release reads
    the reasoning keys and stack ``tune``: both catalogs come back byte-identical."""
    from hal0.config import paths
    from hal0.updater.privileged import UpdateSeam

    _two_release_rollback_setup(tmp_path)
    originals = _tuned_catalogs()

    def _boom(self: Any, *_a: Any, **_k: Any) -> Any:
        raise UpdateSwapError("symlink swap failed")

    monkeypatch.setattr(UpdateSeam, "activate", _boom)
    with pytest.raises(UpdateSwapError):
        asyncio.run(Updater().rollback())

    assert {f: f.read_bytes() for f in originals} == originals
    assert not list(paths.etc().glob("*.bak-*"))


def test_rollback_reports_every_file_it_stripped(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
) -> None:
    from hal0.config import paths

    _two_release_rollback_setup(tmp_path)
    tuned, _original = _tuned_slot()
    _tuned_catalogs()

    result = asyncio.run(Updater().rollback())

    assert result["tune_stripped"] == [
        str(tuned),
        str(paths.profiles_toml()),
        str(paths.stacks_toml()),
    ]


def test_restore_skips_a_file_edited_after_the_strip(tmp_hal0_home: str, tmp_path: Path) -> None:
    from hal0.updater import updater as upd

    tuned, _original = _tuned_slot()
    older = tmp_path / "hal0-1.7.1"
    older.mkdir()
    backups: dict[str, Any] = {}
    upd._strip_tune_config_for(older, job_id=None, backups_out=backups)
    tuned.write_text(tuned.read_text() + "# operator edit\n", encoding="utf-8")
    edited = tuned.read_bytes()
    assert upd._restore_tune_backups(backups, job_id=None) == []
    assert tuned.read_bytes() == edited
    assert len(list(tuned.parent.glob("tuned.toml.bak-*"))) == 1  # backup kept


def test_failed_backup_copy_leaves_no_partial_file(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.updater import updater as upd

    tuned, original = _tuned_slot()

    def _partial(src: Any, dst: Any, **_k: Any) -> None:
        Path(dst).write_bytes(b"trunc")
        raise OSError("no space")

    monkeypatch.setattr(upd.shutil, "copy2", _partial)
    older = tmp_path / "hal0-1.7.1"
    older.mkdir()
    with pytest.raises(OSError, match="no space"):
        upd._strip_tune_config_for(older, job_id=None)
    assert tuned.read_bytes() == original
    assert [p.name for p in tuned.parent.iterdir()] == ["tuned.toml"]


# ── rollback and the upstream catalog (#3800) ─────────────────────────────────

_CONVERTED_UPSTREAMS = (
    "# keep\n"
    '[[upstream]]\nname = "peer"\nurl = "http://peer.example/v1"\n'
    'auth_style = "bearer"\nauth_value_env = "PEER_KEY"\n'
    'curated = true\ncatalog_id = "openrouter"\nbudget_monthly_usd = 5.0\n'
    '[[upstream.models]]\nid = "a"\nenabled = true\n'
    '[[upstream]]\nname = "later"\nurl = "http://later.example/v1"\n'
)
_PRE_CONVERT_UPSTREAMS = (
    '[[upstream]]\nname = "peer"\nurl = "http://peer.example/v1"\n'
    '[upstream.model_filters]\ninclude = ["a*"]\n'
)


def _upstreams_file(content: str | None, pre_convert: str | None = None) -> Path:
    from hal0.config import paths

    f = paths.etc() / "upstreams.toml"
    f.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        f.write_text(content, encoding="utf-8")
    if pre_convert is not None:
        f.with_name("upstreams.toml.pre-convert").write_text(pre_convert, encoding="utf-8")
    return f


def _old_tree(tmp_path: Path, *, catalog: bool) -> Path:
    tree = tmp_path / "hal0-prior"
    tree.mkdir()
    if catalog:
        marker = tree / "src/hal0/upstreams/catalog.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("", encoding="utf-8")
    return tree


def test_rollback_across_catalog_boundary_leaves_a_file_the_old_schema_accepts(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
) -> None:
    """Strip keeps every row and its credential reference, drops only the new keys,
    and the result validates against the schema before the catalog (no ``curated``)."""
    import tomllib

    from hal0.config import paths
    from hal0.config.loader import load_upstreams_config

    _two_release_rollback_setup(tmp_path)
    f = _upstreams_file(_CONVERTED_UPSTREAMS, _PRE_CONVERT_UPSTREAMS)
    pre = f.with_name("upstreams.toml.pre-convert").read_bytes()

    result = asyncio.run(Updater().rollback())

    assert result["catalog_stripped"] == [str(f)]
    rows = tomllib.loads(f.read_text())["upstream"]
    assert [r["name"] for r in rows] == ["peer", "later"]  # post-conversion row kept
    assert rows[0]["auth_value_env"] == "PEER_KEY"
    assert rows[0]["model_filters"] == {"include": ["a*"]}  # pre-conversion advertising back
    for r in rows:
        assert not {"curated", "models", "catalog_id", "budget_monthly_usd"} & r.keys()
    assert load_upstreams_config(f).upstream  # still loads; conversion can run again
    assert not any(e.curated for e in load_upstreams_config(f).upstream)
    assert f.with_name("upstreams.toml.pre-convert").read_bytes() == pre
    assert len(list(paths.etc().glob("upstreams.toml.bak-*"))) == 1


def test_rollback_within_catalog_aware_releases_changes_nothing(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.updater import updater as upd

    f = _upstreams_file(_CONVERTED_UPSTREAMS, _PRE_CONVERT_UPSTREAMS)
    before = f.read_bytes()
    assert upd._strip_upstream_catalog_for(_old_tree(tmp_path, catalog=True), job_id=None) == []
    assert f.read_bytes() == before
    assert not list(f.parent.glob("upstreams.toml.bak-*"))


def test_rollback_strips_without_a_pre_convert_backup(tmp_hal0_home: str, tmp_path: Path) -> None:
    import tomllib

    from hal0.updater import updater as upd

    f = _upstreams_file(_CONVERTED_UPSTREAMS)
    assert upd._strip_upstream_catalog_for(_old_tree(tmp_path, catalog=False), job_id=None) == [
        str(f)
    ]
    rows = tomllib.loads(f.read_text())["upstream"]
    assert [r["name"] for r in rows] == ["peer", "later"]
    assert "model_filters" not in rows[0] and "curated" not in rows[0]


def test_rollback_with_no_upstreams_file_is_a_noop(tmp_hal0_home: str, tmp_path: Path) -> None:
    from hal0.config import paths
    from hal0.updater import updater as upd

    assert upd._strip_upstream_catalog_for(_old_tree(tmp_path, catalog=False), job_id=None) == []
    assert not (paths.etc() / "upstreams.toml").exists()


def test_rollback_leaves_an_unconverted_upstreams_file_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.updater import updater as upd

    f = _upstreams_file(_PRE_CONVERT_UPSTREAMS)
    before = f.read_bytes()
    assert upd._strip_upstream_catalog_for(_old_tree(tmp_path, catalog=False), job_id=None) == []
    assert f.read_bytes() == before


def test_rollback_restores_upstreams_when_activate_fails(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The swap failing leaves the current (catalog-aware) release active: the
    converted file comes back byte-identical and no backup is left."""
    from hal0.updater.privileged import UpdateSeam

    _two_release_rollback_setup(tmp_path)
    f = _upstreams_file(_CONVERTED_UPSTREAMS, _PRE_CONVERT_UPSTREAMS)
    before = f.read_bytes()

    def _boom(self: Any, *_a: Any, **_k: Any) -> Any:
        raise UpdateSwapError("symlink swap failed")

    monkeypatch.setattr(UpdateSeam, "activate", _boom)
    with pytest.raises(UpdateSwapError):
        asyncio.run(Updater().rollback())
    assert f.read_bytes() == before
    assert not list(f.parent.glob("upstreams.toml.bak-*"))


# ── rollback re-pip into venv (#980) ──────────────────────────────────────────


def test_rollback_repips_prior_tree_when_not_editable(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prod (non-editable) rollback re-pips the prior tree into the venv (#980).

    After apply() v1 → apply() v2 → rollback(), _reinstall_into_venv must be
    called with the v1 (prior) install directory so the next hal0-api restart
    actually runs v1, not the v2 code still in site-packages.
    """
    # Land v0.0.1.
    asyncio.run(Updater().apply())
    v1_dir = _versioned_install_dir("0.0.1")

    # Build and apply v0.0.2.
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"

    # Capture _reinstall_into_venv calls during rollback.
    calls: list[Path] = []

    def _capture(install_dir: Path, *, job_id: str | None = None) -> None:
        calls.append(install_dir)

    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._reinstall_into_venv", _capture)

    res = asyncio.run(Updater().rollback())

    # rollback returned the prior (v0.0.1) path.
    assert "hal0-0.0.1" in res["rolled_back_to"]
    # _reinstall_into_venv was called exactly once with the v0.0.1 dir.
    assert calls == [v1_dir]
    # Symlink points at v0.0.1.
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.1"


def test_rollback_rerenders_slot_units_when_not_editable(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GH #1475: rollback re-renders slot units, mirroring commit()'s step 8c.

    commit() re-renders every slot unit through a fresh interpreter after
    the venv re-pip so a subsequent start (crash-restart, reboot,
    `systemctl restart`) uses argv from the NEW code — rollback did the
    symlink swap and the #980 re-pip of the prior tree and then stopped, so
    a rolled-back box kept units carrying argv rendered by the version it
    just rolled AWAY from.
    """
    asyncio.run(Updater().apply())

    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())

    # Capture subprocess.run calls made during rollback (both the re-pip's
    # own `pip install` call and the re-render's `python -c ...` call go
    # through this same seam).
    calls: list[list[str]] = []

    class _OK:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        return _OK()

    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)

    asyncio.run(Updater().rollback())

    rerender_calls = [c for c in calls if any("rerender_slot_units" in part for part in c)]
    assert len(rerender_calls) == 1, (
        f"expected exactly one rerender_slot_units subprocess call during rollback, got: {calls}"
    )


def test_rollback_repip_failure_re_swaps_symlink_forward(
    synthetic_release: dict[str, Any],
    cosign_skip: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing re-pip during rollback swaps `current` forward again (#980).

    If _reinstall_into_venv raises during rollback, the symlink must be
    restored to the version we just rolled *away from* (current_target) so
    that the symlink and the venv's installed code remain consistent.
    """
    # Land v0.0.1.
    asyncio.run(Updater().apply())

    # Build and apply v0.0.2.
    artifacts = tmp_path / "v2"
    artifacts.mkdir()
    tarball2 = _build_release_tarball(tmp=artifacts, version="0.0.2")
    _write_release_manifest(
        manifest_path=Path(os.environ["HAL0_RELEASES_URL"]),
        tarball=tarball2,
        version="0.0.2",
    )
    asyncio.run(Updater().apply())
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"

    # Force the re-pip to fail.
    def _boom(install_dir: Path, *, job_id: str | None = None) -> None:
        raise UpdateError("pip reinstall failed during rollback", details={})

    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._reinstall_into_venv", _boom)

    with pytest.raises(UpdateError):
        asyncio.run(Updater().rollback())

    # Symlink should be restored to v0.0.2 (the version we tried to leave).
    assert Path(os.readlink(_current_symlink())).name == "hal0-0.0.2"


# ── channel switching ─────────────────────────────────────────────────────────


def test_check_uses_per_channel_url(
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cosign_skip: None,
) -> None:
    """The check() method honours its channel argument when looking up the URL."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    version = "0.0.1-nightly.20260722123000"
    tarball = _build_release_tarball(tmp=artifacts, version=version)
    manifest_path = artifacts / "latest.json"
    _write_release_manifest(
        manifest_path=manifest_path,
        tarball=tarball,
        version=version,
        overrides={"channel": "nightly", "release_kind": "nightly"},
    )
    monkeypatch.setenv("HAL0_RELEASES_URL", str(manifest_path))

    info = asyncio.run(Updater(channel="stable").check(channel="nightly"))
    assert info.channel == "nightly"


# ── #510: dead-code sweep ──────────────────────────────────────────────────────


def test_default_releases_url_export_removed() -> None:
    """The stale DEFAULT_RELEASES_URL export (pointed at /latest.json) is gone."""
    import hal0.updater as pkg
    import hal0.updater.updater as mod

    assert not hasattr(mod, "DEFAULT_RELEASES_URL")
    assert not hasattr(pkg, "DEFAULT_RELEASES_URL")
    assert "DEFAULT_RELEASES_URL" not in mod.__all__
    assert "DEFAULT_RELEASES_URL" not in pkg.__all__


def test_updater_pull_alias_removed() -> None:
    """Updater.pull (no callers) is removed; apply() is the only entrypoint."""
    assert not hasattr(Updater, "pull")


def test_release_manifest_channel_does_not_advertise_dev() -> None:
    """The manifest channel description does not advertise a dev channel."""
    desc = ReleaseManifest.model_fields["channel"].description or ""
    assert "dev" not in desc


# ── editable-install guard (#625) ─────────────────────────────────────────────


def test_apply_hard_refuses_on_editable_install(
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Updater.apply() must raise UpdateError immediately on an editable install.

    Before #625, apply() silently extracted + swapped but never re-pipped,
    so `hal0 update` appeared to succeed while changing nothing.  The fix
    adds an early guard that hard-refuses with a clear message.
    """
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)

    with pytest.raises(UpdateError) as exc_info:
        asyncio.run(Updater().apply())

    err = exc_info.value
    # Must be an UpdateError (not a silent success or a generic exception).
    assert isinstance(err, UpdateError)
    # The message must guide the user toward the correct alternative.
    assert "editable" in str(err).lower() or "git pull" in str(err).lower()
    # No network call, no file I/O — the guard fires before Step 1.
    # (Verified implicitly: no HAL0_RELEASES_URL env → would fail if reached.)


# ── _version_tuple ordering — nightly timestamp monotonicity ──────────────────


def test_version_tuple_timestamp_nightly_beats_date_only_same_base() -> None:
    """A 14-digit UTC timestamp nightly sorts strictly above a date-only nightly.

    The nightly workflow now emits YYYYMMDDHHMMSS so same-day re-cuts produce
    a strictly larger version that the updater will recognise as newer.  Legacy
    YYYYMMDD tags still order below any timestamp tag with the same base (because
    20260615 < 20260615000000 as integers).
    """
    assert _version_tuple("0.5.1-nightly.20260615120000") > _version_tuple("0.5.1-nightly.20260615")
    assert _version_tuple("0.5.1-nightly.20260615") > _version_tuple("0.5.0-nightly.20260615")


# ── _is_newer — PEP 440 comparison (regression for the 0.8.0b3→0.8.1-beta.1 miss) ──


def test_is_newer_beta_across_patch_boundary() -> None:
    """Regression: a pip-normalised beta (``0.8.0b3``) must order *below* the next
    patch's beta in tag form (``0.8.1-beta.1``).

    The old ``_version_tuple`` digit-parser read ``0.8.0b3`` as ``(0, 8, 3)`` and
    ``0.8.1-beta.1`` as ``(0, 8, 1, 1)``, so every box on a ``0.8.0bN`` beta saw the
    new ``0.8.1`` as "not newer" and ``hal0 update`` reported nothing to apply.
    """
    assert _is_newer("0.8.1-beta.1", "0.8.0b3") is True
    assert _is_newer("0.8.0b3", "0.8.1-beta.1") is False
    # Same release (tag form vs pip-normalised) is not an upgrade.
    assert _is_newer("0.8.1-beta.1", "0.8.1b1") is False
    # Within a beta line still advances.
    assert _is_newer("0.8.1-beta.2", "0.8.1-beta.1") is True


def test_is_newer_falls_back_to_tuple_for_nightly() -> None:
    """Nightly tags are not valid PEP 440, so ``_is_newer`` falls back to the
    digit-tuple compare and keeps timestamp monotonicity."""
    assert _is_newer("0.5.1-nightly.20260615120000", "0.5.1-nightly.20260615") is True
    assert _is_newer("0.5.1-nightly.20260615", "0.5.0-nightly.20260615") is True


# ── _naive_version_key — the non-PEP-440 fallback ordering ───────────────────
#
# ``_is_newer`` uses ``packaging`` and only drops to ``_naive_version_key`` for
# strings that are not valid PEP 440 (nightly timestamp tags). The key still has
# to order a prerelease before its own GA when one side is such a string, so
# pin its ordering directly.


def test_naive_key_orders_rc_before_its_own_ga() -> None:
    """``1.0.0rc1`` (pip-normalised) sorts below ``1.0.0`` GA and ``1.0.1``."""
    assert _naive_version_key("1.0.0") > _naive_version_key("1.0.0rc1")
    assert _naive_version_key("1.0.1") > _naive_version_key("1.0.0rc1")


def test_naive_key_handles_tag_derived_rc_form() -> None:
    """Same orderings against the tag-derived manifest form (``1.0.0-rc.1``)."""
    assert _naive_version_key("1.0.0") > _naive_version_key("1.0.0-rc.1")
    assert _naive_version_key("1.0.1") > _naive_version_key("1.0.0-rc.1")
    assert _naive_version_key("1.0.0-rc.2") > _naive_version_key("1.0.0-rc.1")


def test_naive_key_keeps_nightly_timestamp_monotonicity() -> None:
    assert _naive_version_key("0.5.1-nightly.20260615120000") > _naive_version_key(
        "0.5.1-nightly.20260615"
    )
    assert _naive_version_key("0.5.1-nightly.20260615") > _naive_version_key(
        "0.5.0-nightly.20260615"
    )


class TestVenvRefreshIsCommitAgnostic:
    """The venv refresh must NOT gate on the version string.

    Operator finding: ``hal0 update --source git`` on an unchanged version
    (0.9.8) left OLD code running because a plain ``pip install <tree>`` is a
    no-op when pip sees the same version already satisfied. The src-side
    refresh (:func:`_reinstall_into_venv`, used by every commit/apply/rollback)
    must therefore ALWAYS force-reinstall so a same-version-but-different-commit
    tree still lands its new code. This test locks that invariant.

    (The install.sh ``--source git`` path is out of this lane's fence — the
    corresponding ``pip install --force-reinstall`` delta is in the report.)
    """

    def test_reinstall_forces_and_does_not_version_gate(self, monkeypatch, tmp_path) -> None:
        from hal0.updater.updater import _reinstall_into_venv

        captured: dict[str, Any] = {}

        class _OK:
            returncode = 0
            stdout = ""
            stderr = ""

        def _fake_run(cmd, *a, **k):
            captured["cmd"] = cmd
            return _OK()

        monkeypatch.setattr("hal0.updater.updater.subprocess.run", _fake_run)
        _reinstall_into_venv(tmp_path / "hal0-0.9.8")

        cmd = captured["cmd"]
        assert "install" in cmd
        # Commit-agnostic: force-reinstall regardless of version equality.
        assert "--force-reinstall" in cmd
        # Never conditions the pip call on a version comparison.
        assert str(tmp_path / "hal0-0.9.8") in cmd


# ── installed_version — current/VERSION beats wheel metadata (nightly loop) ──
#
# A nightly wheel carries the BASE version in its pip metadata (PEP 440 has
# no shape for v<base>-nightly.<stamp>), so hal0.__version__ can't say which
# nightly is installed. Boxes on the newest nightly compared
# 1.1.0 < 1.1.0-nightly.<stamp> and saw "update available" forever, re-staging
# the same release on every `hal0 update` (ct105 + ct150, 2026-09-01).


def test_installed_version_prefers_current_version_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.updater.updater import installed_version

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    release = tmp_path / "usr-lib" / "hal0" / "hal0-1.1.0-nightly.20260901025155"
    release.mkdir(parents=True)
    (release / "VERSION").write_text("1.1.0-nightly.20260901025155\n", encoding="utf-8")
    current = tmp_path / "usr-lib" / "hal0" / "current"
    current.symlink_to(release)

    assert installed_version() == "1.1.0-nightly.20260901025155"


def test_installed_version_falls_back_to_wheel_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hal0
    from hal0.updater.updater import installed_version

    # No current symlink at all (source/dev install) → wheel metadata.
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    assert installed_version() == hal0.__version__

    # An EMPTY VERSION file degrades the same way, never answers "".
    release = tmp_path / "usr-lib" / "hal0" / "hal0-x"
    release.mkdir(parents=True)
    (release / "VERSION").write_text("", encoding="utf-8")
    (tmp_path / "usr-lib" / "hal0" / "current").symlink_to(release)
    assert installed_version() == hal0.__version__


def test_nightly_box_on_latest_nightly_sees_no_update() -> None:
    # The loop itself: same nightly on both sides must not read as newer.
    assert _is_newer("1.1.0-nightly.20260901025155", "1.1.0-nightly.20260901025155") is False


def test_same_base_nightly_and_stable_are_offered_across_channels() -> None:
    # #3893: a box on 1.8.0-nightly.<stamp> that selects stable is offered 1.8.0.
    assert _is_newer("1.8.0", "1.8.0-nightly.20261120171000") is True
    # A stable 1.8.0 box that selects nightly is offered the nightlies cut after
    # 1.8.0 shipped, which still carry the 1.8.0 base until the next release commit.
    assert _is_newer("1.8.0-nightly.20261121135446", "1.8.0") is True
    # Same kind on both sides: nothing to offer, and nightlies order by stamp.
    assert _is_newer("1.8.0", "1.8.0") is False
    assert _is_newer("1.8.0-nightly.20261121000000", "1.8.0-nightly.20261120171000") is True
    assert _is_newer("1.8.0-nightly.20261120171000", "1.8.0-nightly.20261121000000") is False


def test_is_channel_switch_flags_same_base_nightly_and_stable() -> None:
    # #3917: nightly <-> stable at one base is a channel move that may be older code.
    assert is_channel_switch("1.8.0", "1.8.0-nightly.20261120171000") is True
    assert is_channel_switch("1.8.0-nightly.20261121135446", "1.8.0") is True
    assert is_channel_switch("v1.8.0", "1.8.0-nightly.20261120171000") is True


def test_is_channel_switch_ignores_ordinary_and_same_kind_updates() -> None:
    # A newer version, or two builds of the same kind, is not a channel switch.
    assert is_channel_switch("1.8.1", "1.8.0-nightly.20261120171000") is False
    assert is_channel_switch("1.8.1-nightly.20261122000000", "1.8.0") is False
    assert is_channel_switch("1.8.1", "1.8.0") is False
    assert is_channel_switch("1.8.0", "1.8.0") is False
    assert (
        is_channel_switch("1.8.0-nightly.20261121000000", "1.8.0-nightly.20261120171000") is False
    )
    assert is_channel_switch(None, "1.8.0") is False  # type: ignore[arg-type]
    assert is_channel_switch("", "") is False


def test_is_newer_tolerates_a_missing_version() -> None:
    assert _is_newer(None, "1.8.0") is False  # type: ignore[arg-type]
    assert _is_newer("1.8.0", None) is True  # type: ignore[arg-type]
    assert _is_newer("", "1.8.0") is False


def test_nightly_against_a_different_base_orders_by_base() -> None:
    assert _is_newer("1.8.1", "1.8.0-nightly.20261120171000") is True
    assert _is_newer("1.8.1-nightly.20261122000000", "1.8.0") is True
    assert _is_newer("1.8.0", "1.8.1-nightly.20261122000000") is False
    assert _is_newer("1.7.1-nightly.20261102071057", "1.8.0") is False


# ── release-tree lock (#3711) ──────────────────────────────────────────────────


def test_second_stage_during_activate_is_refused_and_tree_survives(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3711: a stage that starts while another job's activate is re-pipping is refused.

    The box report: two updates to one version overlapped, and the second
    prepare's extract quarantined ``hal0-<version>/`` to ``.stale-<ts>`` and
    re-extracted it while the first job's ``pip install`` read it, so that
    activate failed with rc=1. Here the second stage runs from inside the first
    activate's venv reinstall, which is exactly where the box collided.
    """
    from hal0.updater.updater import (
        UpdateInProgress,
        activate_release,
        release_dir_name,
        stage_release,
    )

    version = synthetic_release["version"]
    asyncio.run(stage_release("stable", version))
    install = _versioned_install_dir(version)
    inode_before = install.stat().st_ino
    seen: dict[str, Any] = {}

    def reinstall_while_other_job_stages(install_dir: Path, *, job_id: str | None = None) -> None:
        try:
            asyncio.run(stage_release("stable", version, job_id="second"))
        except UpdateInProgress as exc:
            seen["refused"] = exc
        # The tree pip is reading is still the one this activate swapped in.
        seen["inode"] = Path(install_dir).stat().st_ino

    monkeypatch.setattr(updater_module, "_reinstall_into_venv", reinstall_while_other_job_stages)
    activate_release(release_dir_name(version))

    assert isinstance(seen.get("refused"), UpdateInProgress), seen
    assert seen["refused"].status == 409
    assert seen["inode"] == inode_before
    assert not list(install.parent.glob(f"{install.name}.stale-*"))


def test_release_tree_lock_refuses_activate_and_discard_while_held(
    synthetic_release: dict[str, Any], cosign_skip: None
) -> None:
    """#3711: activate and discard take the same lock, so neither runs under a stage."""
    from hal0.updater.updater import (
        UpdateInProgress,
        _release_tree_lock,
        activate_release,
        discard_release,
        release_dir_name,
        stage_release,
    )

    version = synthetic_release["version"]
    asyncio.run(stage_release("stable", version))
    name = release_dir_name(version)
    with _release_tree_lock("stage", job_id="first"):
        with pytest.raises(UpdateInProgress):
            activate_release(name)
        with pytest.raises(UpdateInProgress):
            discard_release(name)
        with pytest.raises(UpdateInProgress):
            asyncio.run(stage_release("stable", version))
    # Released on exit: the next primitive gets it.
    activate_release(name)
    lock = _versioned_install_dir(version).parent / ".update.lock"
    assert lock.is_file()
    assert lock.stat().st_mode & 0o777 == 0o600


def test_commit_survives_a_failed_config_snapshot_write(
    synthetic_release: dict[str, Any], cosign_skip: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4442: the swap is done by then, so an OSError saving hal0.toml for
    rollback is a note on the result, not a failed update. The channel
    pre-image stays, since nothing recorded the config."""
    old = updater_module._usr_lib_root() / "hal0-0.0.1"
    old.mkdir(parents=True)
    updater_module._current_symlink().parent.mkdir(parents=True, exist_ok=True)
    os.symlink(old, updater_module._current_symlink())
    toml = hal0_paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text('schema_version = 1\n[telemetry]\nchannel = "nightly"\n', encoding="utf-8")
    updater_module.remember_config_before_channel_switch(b"schema_version = 1\n")

    real = updater_module._write_atomic_text

    def flaky(path: Path, content: str) -> None:
        if path == updater_module._config_snapshot_path():
            raise OSError(28, "No space left on device")
        real(path, content)

    monkeypatch.setattr(updater_module, "_write_atomic_text", flaky)
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)

    result = asyncio.run(Updater().apply())

    assert "No space left" in result["config_snapshot_note"]
    assert updater_module._channel_preimage_path().exists()
    assert not updater_module._config_snapshot_path().exists()
