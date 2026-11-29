"""Tests for the portable profile routes — export/import over HTTP.

Mirrors tests/api/test_stacks_routes.py + the profiles CRUD route style:
fresh TestClient over a tmp_hal0_home-isolated app, asserting status codes
and error ``code`` fields.

Targeted file run only (full suite hangs):
    ~/dev/hal0/.venv/bin/python -m pytest tests/api/test_profiles_portable_routes.py -q
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.config.schema import SEED_PROFILES, ProfileConfig
from hal0.profiles import ProfileCatalog


@pytest.fixture
def app(tmp_hal0_home: str) -> FastAPI:
    """Fresh app; tmp_hal0_home means no profiles.toml → seeds returned."""
    return create_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _seed_name() -> str:
    return next(iter(SEED_PROFILES))


def _create_custom(client: TestClient, name: str = "my-custom") -> None:
    r = client.post(
        "/api/profiles",
        json={
            "name": name,
            "flags": "-fa on",
            "ctx_size": 49152,
            "enable_thinking": True,
            "vision": "off",
            "speculation": "off",
            "intent": "My workload",
        },
    )
    assert r.status_code == 201


# ── POST /api/profiles/{name}/export ────────────────────────────────────────


class TestExportRoute:
    def test_export_seed_profile_200_valid_envelope(self, client: TestClient) -> None:
        name = _seed_name()
        r = client.post(f"/api/profiles/{name}/export")
        assert r.status_code == 200
        env = r.json()
        assert env["kind"] == "hal0.profile"
        assert env["name"] == name
        assert env["checksum"].startswith("sha256:")
        assert "image" not in env["profile"]

    def test_export_custom_profile_200_valid_envelope(self, client: TestClient) -> None:
        _create_custom(client)
        r = client.post("/api/profiles/my-custom/export")
        assert r.status_code == 200
        env = r.json()
        assert env["kind"] == "hal0.profile"
        assert env["name"] == "my-custom"
        assert env["schema_version"] == 2
        body = env["profile"]
        assert body["flags"] == "-fa on"
        assert body["ctx_size"] == 49152
        assert body["enable_thinking"] is True
        assert body["vision"] == "off"
        assert body["speculation"] == "off"
        assert not {"device_class", "backend", "quant"} & set(body)

    def test_export_carries_reasoning_knobs(self, client: TestClient) -> None:
        ProfileCatalog().create(
            "reasoner", ProfileConfig(reasoning_effort="high", reasoning_budget=2048)
        )
        r = client.post("/api/profiles/reasoner/export")
        assert r.status_code == 200
        body = r.json()["profile"]
        assert body["reasoning_effort"] == "high"
        assert body["reasoning_budget"] == 2048

    def test_export_unknown_404(self, client: TestClient) -> None:
        r = client.post("/api/profiles/does-not-exist/export")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "profiles.not_found"


# ── POST /api/profiles/import (dry_run) ─────────────────────────────────────


class TestImportDryRun:
    def test_dry_run_shape_and_checksum_ok(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env, "dry_run": True})
        assert r.status_code == 200
        body = r.json()
        assert body["dry_run"] is True
        assert body["valid"] is True
        assert body["checksum_ok"] is True
        assert body["name"] == _seed_name()
        assert body["schema_version"] == env["schema_version"]
        assert isinstance(body["collides"], bool)

    def test_dry_run_collides_true_for_existing_name(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        # Default target name is the envelope's own (seed) name → collides.
        r = client.post("/api/profiles/import", json={"envelope": env, "dry_run": True})
        assert r.json()["collides"] is True

    def test_dry_run_collides_false_for_fresh_name(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "brand-new-name", "dry_run": True},
        )
        assert r.json()["collides"] is False

    def test_dry_run_reports_the_envelope_runtime_and_family(self, client: TestClient) -> None:
        """The preview names the runtime the envelope drags along, so the
        operator sees it before committing."""
        _create_custom(client, "pf-runner")
        client.put("/api/profiles/pf-runner", json={"runner": "cuda"})
        env = client.post("/api/profiles/pf-runner/export").json()
        assert env["profile"]["runner"] == "cuda"

        r = client.post("/api/profiles/import", json={"envelope": env, "dry_run": True})
        body = r.json()
        assert body["runner"] == "cuda"
        assert body["runner_stripped"] is False
        assert body["runtime_family"] == "llama-server"

    def test_dry_run_treats_a_retired_alias_key_as_unavailable(self, client: TestClient) -> None:
        """The runner registry has no aliases (ADR-0028): a superseded key such as
        ``vulkanfpx`` is an unknown runtime, so the preview says the import lands
        as Auto instead of silently folding it onto ``standard``."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["runner"] = "vulkanfpx"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "fresh-alias", "dry_run": True, "force": True},
        )
        body = r.json()
        assert body["runner_stripped"] is True
        assert body["runner"] == "vulkanfpx"

    def test_dry_run_flags_a_runtime_this_box_does_not_have(self, client: TestClient) -> None:
        """An unavailable runtime is a WARNING, not a block: the dry run names
        the key it will drop and says the import lands as Auto."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["runner"] = "strix-next"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "fresh-name", "dry_run": True, "force": True},
        )
        body = r.json()
        assert r.status_code == 200
        assert body["valid"] is True
        assert body["runner"] == "strix-next"
        assert body["runner_stripped"] is True

    def test_dry_run_checksum_ok_false_when_tampered(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["flags"] = "-fa off TAMPERED"
        r = client.post("/api/profiles/import", json={"envelope": env, "dry_run": True})
        assert r.json()["checksum_ok"] is False


# ── POST /api/profiles/import (commit) ──────────────────────────────────────


class TestImportCommit:
    def test_commit_creates_profile(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "imported-one"})
        assert r.status_code == 201
        body = r.json()
        assert body["dry_run"] is False
        assert body["profile"]["name"] == "imported-one"
        # Now resolvable via GET /api/profiles/{name}.
        got = client.get("/api/profiles/imported-one")
        assert got.status_code == 200
        assert got.json()["name"] == "imported-one"

    def test_commit_imports_an_unavailable_runtime_as_auto(self, client: TestClient) -> None:
        """Same substitution on the commit path, reported the same way — the
        profile lands, its runtime does not."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["runner"] = "strix-next"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "as-auto", "force": True},
        )
        assert r.status_code == 201
        body = r.json()
        assert body["runner_stripped"] is True
        assert body["profile"]["runner"] is None

    def test_commit_keeps_an_available_runtime(self, client: TestClient) -> None:
        _create_custom(client, "pf-keep")
        client.put("/api/profiles/pf-keep", json={"runner": "cuda"})
        env = client.post("/api/profiles/pf-keep/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "pf-keep-copy"})
        assert r.status_code == 201
        assert r.json()["runner_stripped"] is False
        assert r.json()["profile"]["runner"] == "cuda"

    def test_commit_without_name_400(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "profiles.import_no_name"

    @pytest.mark.parametrize("name", ["dense\n", "dense\r\n", "dense\t", "dense\x00"])
    def test_commit_refuses_a_name_with_a_newline_or_control_character_409(
        self, client: TestClient, name: str
    ) -> None:
        """#4152: ``dense\n`` used to import with a 201 and be stored."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env, "name": name})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "profiles.invalid_name"
        assert all(p["name"] != name for p in client.get("/api/profiles").json())

    def test_commit_duplicate_name_409(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        client.post("/api/profiles/import", json={"envelope": env, "name": "dup"})
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "dup"})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "profiles.exists"

    def test_commit_bad_envelope_400(self, client: TestClient) -> None:
        r = client.post(
            "/api/profiles/import",
            json={"envelope": {"kind": "nope"}, "name": "whatever"},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "profiles.bad_envelope"

    def test_commit_too_new_schema_400(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["schema_version"] = env["schema_version"] + 1
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "too-new"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "profiles.envelope_too_new"

    def test_commit_and_dry_run_refuse_a_schema_1_envelope(self, client: TestClient) -> None:
        """A 1.4-era envelope (bool mtp, device_class, quant) is refused whole —
        never silently stripped — with a pointer to re-export."""
        env = {
            "kind": "hal0.profile",
            "schema_version": 1,
            "name": "old",
            "profile": {"flags": "--jinja -fa on", "mtp": False, "device_class": "gpu"},
        }
        for body in (
            {"envelope": env, "name": "old-import"},
            {"envelope": env, "name": "old-import", "dry_run": True},
        ):
            r = client.post("/api/profiles/import", json=body)
            assert r.status_code == 400, r.text
            err = r.json()["error"]
            assert err["code"] == "profiles.envelope_schema_unsupported"
            assert "re-export from hal0 1.5" in err["message"]
        assert client.get("/api/profiles/old-import").status_code == 404

    def test_commit_tampered_checksum_400(self, client: TestClient) -> None:
        """#1416 — the exact envelope ``dry_run`` reports ``checksum_ok: false``
        for used to commit anyway. Same input, both calls, asserted together so
        the two paths can never disagree again."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["flags"] = "-fa off TAMPERED"

        dry = client.post("/api/profiles/import", json={"envelope": env, "dry_run": True})
        assert dry.json()["checksum_ok"] is False

        r = client.post("/api/profiles/import", json={"envelope": env, "name": "tampered"})
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "profiles.checksum_mismatch"
        # …and nothing was written.
        assert client.get("/api/profiles/tampered").status_code == 404

    def test_commit_checksumless_envelope_still_imports(self, client: TestClient) -> None:
        """A hand-authored envelope omitting ``checksum`` is not corruption."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env.pop("checksum")
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "no-sum"})
        assert r.status_code == 201, r.text


# ── #1416: commit verifies the checksum + screens the flags ──────────────────
#
# `verify_checksum` used to be referenced ONLY inside the `if dry_run:` branch,
# so the checksum was decorative on the one path that writes: a tampered or
# transport-corrupted envelope imported with a 200. The flag screen the POST and
# PUT both apply was missing from the same path, letting an envelope back-door
# `-ngl`/`-dev`/`--port` into the catalog.


class TestImportCommitIntegrity:
    def test_commit_rejects_tampered_checksum(self, client: TestClient) -> None:
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["checksum"] = "sha256:deadbeef"
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "tampered"})
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "profiles.checksum_mismatch"
        # And nothing was written.
        assert client.get("/api/profiles/tampered").status_code == 404

    def test_commit_rejects_drifted_body(self, client: TestClient) -> None:
        """The checksum covers the profile body, so editing the body without
        restamping is the same failure — this is the shape a lossy transport or
        a hand-edit produces."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["profile"]["flags"] = "-fa off"
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "drifted"})
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "profiles.checksum_mismatch"
        assert client.get("/api/profiles/drifted").status_code == 404

    def test_commit_force_bypasses_the_checksum(self, client: TestClient) -> None:
        """`force` is the documented escape hatch for a deliberately hand-edited
        envelope — it waives the INTEGRITY check only."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        env["checksum"] = "sha256:deadbeef"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "forced", "force": True},
        )
        assert r.status_code == 201, r.text
        assert client.get("/api/profiles/forced").status_code == 200

    def test_commit_screens_slot_hardware_flags(self, client: TestClient) -> None:
        """An envelope may not back-door a §5 hardware flag past the guard the
        POST/PUT paths both apply — not even with `force`."""
        _create_custom(client, name="hw-src")
        env = client.post("/api/profiles/hw-src/export").json()
        env["profile"]["flags"] = "-fa on -dev ROCm0"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "hw-import", "force": True},
        )
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "slot.hardware_flag_denied"
        assert client.get("/api/profiles/hw-import").status_code == 404

    def test_commit_screens_model_fact_flags(self, client: TestClient) -> None:
        """--jinja / --no-mmproj are the model's and the ``vision`` switch's —
        an envelope may not carry them in, not even with `force`."""
        _create_custom(client, name="mf-src")
        env = client.post("/api/profiles/mf-src/export").json()
        for flags in ("--jinja -fa on", "-fa on --no-mmproj"):
            env["profile"]["flags"] = flags
            r = client.post(
                "/api/profiles/import",
                json={"envelope": env, "name": "mf-import", "force": True},
            )
            assert r.status_code == 400, r.text
            assert r.json()["error"]["code"] == "profiles.model_fact_flag_denied"
            assert client.get("/api/profiles/mf-import").status_code == 404

    def test_commit_screens_managed_flags(self, client: TestClient) -> None:
        _create_custom(client, name="mg-src")
        env = client.post("/api/profiles/mg-src/export").json()
        env["profile"]["flags"] = "-fa on --port 9999"
        r = client.post(
            "/api/profiles/import",
            json={"envelope": env, "name": "mg-import", "force": True},
        )
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "slot.managed_arg_denied"
        assert client.get("/api/profiles/mg-import").status_code == 404

    def test_untampered_commit_still_succeeds(self, client: TestClient) -> None:
        """Regression fence: the happy path must not need `force`."""
        env = client.post(f"/api/profiles/{_seed_name()}/export").json()
        r = client.post("/api/profiles/import", json={"envelope": env, "name": "clean-import"})
        assert r.status_code == 201, r.text
        assert client.get("/api/profiles/clean-import").status_code == 200


# ── round-trip over HTTP ────────────────────────────────────────────────────


class TestRoundTripHttp:
    def test_export_then_import_under_new_name_appears_in_list(self, client: TestClient) -> None:
        _create_custom(client, name="source")
        env = client.post("/api/profiles/source/export").json()

        r = client.post("/api/profiles/import", json={"envelope": env, "name": "round-tripped"})
        assert r.status_code == 201

        names = {p["name"] for p in client.get("/api/profiles").json()}
        assert "round-tripped" in names

        imported = client.get("/api/profiles/round-tripped").json()
        assert imported["flags"] == "-fa on"
        assert imported["intent"] == "My workload"
        assert imported["ctx_size"] == 49152
        assert imported["enable_thinking"] is True
        assert imported["vision"] == "off"
        assert imported["speculation"] == "off"
