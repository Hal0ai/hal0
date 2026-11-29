"""Tests for ``hal0 memory bank {list,stats,profile,export,import,delete,consolidate}``.

Mocks the shared API helpers so the CLI runs offline; pins the request
shapes sent to hal0-api's ``/api/memory/banks/...`` passthrough.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from typer.testing import CliRunner

from hal0.cli import memory_bank_commands as bc

runner = CliRunner()


@pytest.fixture
def stub_api(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(bc, "_api_unreachable", lambda _url: False)

    calls: dict[str, list[Any]] = {"get": [], "patch": [], "post": [], "delete": []}
    responses: dict[str, Any] = {}

    def fake_get(path: str, **kw: Any) -> Any:
        calls["get"].append((path, kw))
        if path == "/api/memory/banks":
            return {
                "banks": [
                    {
                        "bank_id": "shared",
                        "name": "shared",
                        "fact_count": 42,
                        "last_document_at": "2026-07-01T00:00:00Z",
                        "created_at": "2026-01-01T00:00:00Z",
                    }
                ]
            }
        if path.endswith("/profile"):
            if path != "/api/memory/banks/shared/profile":
                raise bc.CliApiError("bank 'nope' does not exist", status=404)
            return responses.get(
                "profile",
                {
                    "bank_id": "shared",
                    "name": "shared",
                    "mission": "",
                    "disposition": {"skepticism": 3, "literalism": 3, "empathy": 3},
                },
            )
        if path.endswith("/stats"):
            return {
                "total_nodes": 10,
                "total_links": 5,
                "total_documents": 3,
                "pending_operations": 0,
                "failed_operations": 1,
                "operations_by_status": {"failed": 1, "completed": 9},
                "last_consolidated_at": None,
            }
        return {}

    def fake_patch(path: str, **kw: Any) -> Any:
        calls["patch"].append((path, kw.get("json")))
        return {"bank_id": "shared", "overrides": (kw.get("json") or {}).get("updates", {})}

    def fake_post(path: str, **kw: Any) -> Any:
        calls["post"].append((path, kw.get("json"), kw.get("params")))
        if path.endswith("/consolidation/recover"):
            return responses.get("recover", {"retried_count": 58})
        if path.endswith("/consolidate"):
            if "consolidate_error" in responses:
                raise responses["consolidate_error"]
            return {"operation_id": "op-1", "deduplicated": False}
        return {"imported": True}

    def fake_delete(path: str, **kw: Any) -> Any:
        calls["delete"].append((path, kw.get("params")))
        return {"deleted": True}

    monkeypatch.setattr(bc, "api_get", fake_get)
    monkeypatch.setattr(bc, "api_patch", fake_patch)
    monkeypatch.setattr(bc, "api_post", fake_post)
    monkeypatch.setattr(bc, "api_delete", fake_delete)
    calls["_responses"] = responses  # type: ignore[assignment]
    return calls


def test_bank_list_table(stub_api) -> None:
    result = runner.invoke(bc.app, ["list"])
    assert result.exit_code == 0, result.output
    assert "shared" in result.output
    assert "42" in result.output


def test_bank_list_json(stub_api) -> None:
    result = runner.invoke(bc.app, ["list", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["banks"][0]["bank_id"] == "shared"


def test_bank_stats(stub_api) -> None:
    result = runner.invoke(bc.app, ["stats", "shared", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["total_nodes"] == 10
    assert stub_api["get"][-1][0] == "/api/memory/banks/shared/stats"


def test_profile_get_reads_hal0s_profile_route(stub_api) -> None:
    stub_api["_responses"]["profile"] = {
        "bank_id": "shared",
        "name": "Shared brain",
        "mission": "help the household",
        "disposition": {"skepticism": 4, "literalism": 2, "empathy": 5},
    }
    result = runner.invoke(bc.app, ["profile", "get", "shared", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["disposition"] == {"skepticism": 4, "literalism": 2, "empathy": 5}
    assert stub_api["get"][-1][0] == "/api/memory/banks/shared/profile"


def test_profile_get_unknown_bank_fails(stub_api) -> None:
    result = runner.invoke(bc.app, ["profile", "get", "nope", "--json"])
    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_profile_set_requires_at_least_one_field(stub_api) -> None:
    result = runner.invoke(bc.app, ["profile", "set", "shared"])
    assert result.exit_code != 0
    assert not stub_api["patch"]


def test_profile_set_unknown_bank_fails_before_writing(stub_api) -> None:
    # A config PATCH would create the bank; a typo must not mint one.
    result = runner.invoke(bc.app, ["profile", "set", "nope", "--skepticism", "5"])
    assert result.exit_code != 0
    assert not stub_api["patch"]


def test_profile_set_disposition_goes_through_config_patch(stub_api) -> None:
    result = runner.invoke(bc.app, ["profile", "set", "shared", "--skepticism", "5"])
    assert result.exit_code == 0, result.output
    path, payload = stub_api["patch"][-1]
    assert path == "/api/memory/banks/shared/config"
    # Config updates are partial: only the trait that was passed is sent.
    assert payload == {"updates": {"disposition_skepticism": 5}}


def test_profile_set_min_refresh_interval_goes_through_config_patch(stub_api) -> None:
    """#2920: the per-bank mental-model refresh floor is one more config key."""
    result = runner.invoke(bc.app, ["profile", "set", "shared", "--min-refresh-interval", "14400"])
    assert result.exit_code == 0, result.output
    path, payload = stub_api["patch"][-1]
    assert path == "/api/memory/banks/shared/config"
    assert payload == {"updates": {"mental_model_min_refresh_interval_seconds": 14400}}


def test_profile_set_min_refresh_interval_rejects_negative(stub_api) -> None:
    result = runner.invoke(bc.app, ["profile", "set", "shared", "--min-refresh-interval", "-1"])
    assert result.exit_code != 0
    assert stub_api["patch"] == []


def test_profile_set_mission_fields_go_through_config_patch(stub_api) -> None:
    result = runner.invoke(
        bc.app,
        [
            "profile",
            "set",
            "shared",
            "--retain-mission",
            "extract carefully",
            "--reflect-mission",
            "be terse",
        ],
    )
    assert result.exit_code == 0, result.output
    path, payload = stub_api["patch"][-1]
    assert path == "/api/memory/banks/shared/config"
    assert payload == {
        "updates": {"retain_mission": "extract carefully", "reflect_mission": "be terse"}
    }


def test_profile_set_traits_and_missions_share_one_patch(stub_api) -> None:
    result = runner.invoke(
        bc.app,
        ["profile", "set", "shared", "--empathy", "5", "--observations-mission", "notice patterns"],
    )
    assert result.exit_code == 0, result.output
    assert len(stub_api["patch"]) == 1
    _path, payload = stub_api["patch"][0]
    assert payload == {
        "updates": {"observations_mission": "notice patterns", "disposition_empathy": 5}
    }


def test_export_writes_file(stub_api, tmp_path) -> None:
    out_path = tmp_path / "export.json"
    result = runner.invoke(bc.app, ["export", "shared", "--out", str(out_path)])
    assert result.exit_code == 0, result.output
    assert out_path.exists()


def test_export_stdout(stub_api) -> None:
    result = runner.invoke(bc.app, ["export", "shared"])
    assert result.exit_code == 0, result.output
    assert result.output.strip().startswith("{")


def test_import_rejects_missing_file(stub_api) -> None:
    result = runner.invoke(bc.app, ["import", "shared", "--file", "/nonexistent/path.json"])
    assert result.exit_code != 0
    assert not stub_api["post"]


def test_import_sends_dry_run_param(stub_api, tmp_path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"bank_id": "shared"}))
    result = runner.invoke(bc.app, ["import", "shared", "--file", str(manifest), "--dry-run"])
    assert result.exit_code == 0, result.output
    path, body, params = stub_api["post"][-1]
    assert path == "/api/memory/banks/shared/import"
    assert body == {"bank_id": "shared"}
    assert params == {"dry_run": "true"}


def test_delete_refuses_on_mismatch(stub_api) -> None:
    result = runner.invoke(bc.app, ["delete", "shared", "--confirm", "not-shared"])
    assert result.exit_code != 0
    assert not stub_api["delete"]


def test_delete_sends_confirm_on_match(stub_api) -> None:
    result = runner.invoke(bc.app, ["delete", "shared", "--confirm", "shared"])
    assert result.exit_code == 0, result.output
    path, params = stub_api["delete"][-1]
    assert path == "/api/memory/banks/shared"
    assert params == {"confirm": "shared"}


def test_consolidate_without_scope_sends_no_body(stub_api) -> None:
    result = runner.invoke(bc.app, ["consolidate", "shared", "--json"])
    assert result.exit_code == 0, result.output
    path, body, _params = stub_api["post"][-1]
    assert path == "/api/memory/banks/shared/consolidate"
    assert body is None


def test_consolidate_with_scope_builds_single_scope(stub_api) -> None:
    result = runner.invoke(
        bc.app, ["consolidate", "shared", "--scope", "topic:x", "--scope", "topic:y"]
    )
    assert result.exit_code == 0, result.output
    _path, body, _params = stub_api["post"][-1]
    assert body == {"observation_scopes": [["topic:x", "topic:y"]]}


# ── consolidate --retry-failed (#3762) ───────────────────────────────────────


def test_consolidate_retry_failed_recovers_then_queues(stub_api) -> None:
    """58 facts sat in ``failed_consolidation`` with nothing in hal0 to give
    them another pass. The marks are cleared first, then the run is queued."""
    result = runner.invoke(bc.app, ["consolidate", "shared", "--retry-failed"])
    assert result.exit_code == 0, result.output
    assert [(p, b) for p, b, _q in stub_api["post"]] == [
        ("/api/memory/banks/shared/consolidation/recover", None),
        ("/api/memory/banks/shared/consolidate", None),
    ]
    out = " ".join(result.output.split())
    assert "58 failed memories marked for another pass" in out and "op-1" in out


def test_consolidate_retry_failed_json_carries_the_count(stub_api) -> None:
    result = runner.invoke(bc.app, ["consolidate", "shared", "--retry-failed", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["retried_count"] == 58 and payload["operation_id"] == "op-1"


def test_consolidate_without_the_flag_recovers_nothing(stub_api) -> None:
    runner.invoke(bc.app, ["consolidate", "shared"])
    assert [p for p, _b, _q in stub_api["post"]] == ["/api/memory/banks/shared/consolidate"]


def test_consolidate_retry_failed_refuses_a_scope(stub_api) -> None:
    result = runner.invoke(
        bc.app, ["consolidate", "shared", "--retry-failed", "--scope", "topic:x"]
    )
    assert result.exit_code != 0
    assert "cannot be combined with --scope" in " ".join(result.output.split())
    assert stub_api["post"] == []


def test_consolidate_retry_failed_says_what_was_done_when_the_run_cannot_be_queued(
    stub_api,
) -> None:
    stub_api["_responses"]["consolidate_error"] = bc.CliApiError("engine busy", status=503)
    result = runner.invoke(bc.app, ["consolidate", "shared", "--retry-failed"])
    assert result.exit_code != 0
    out = " ".join(result.output.split())
    assert "58 failed memories were marked for another pass" in out
    assert "hal0 memory bank consolidate shared" in out and "engine busy" in out


@pytest.mark.parametrize("answer", [{}, {"retried_count": None}, "ok", None, []])
def test_consolidate_retry_failed_says_the_marks_are_cleared_even_without_a_count(
    stub_api, answer
) -> None:
    """The recover call went through but its answer carries no count: if the
    run then cannot be queued, the operator is still told the failed marks
    were cleared, without a number."""
    stub_api["_responses"]["recover"] = answer
    stub_api["_responses"]["consolidate_error"] = bc.CliApiError("engine busy", status=503)
    result = runner.invoke(bc.app, ["consolidate", "shared", "--retry-failed"])
    assert result.exit_code != 0
    out = " ".join(result.output.split())
    assert "the failed memories were marked for another pass" in out
    assert "None" not in out and "0 failed" not in out
    assert "engine busy" in out and "hal0 memory bank consolidate shared" in out


def test_consolidate_retry_failed_says_nothing_was_cleared_when_recover_itself_fails(
    stub_api, monkeypatch
) -> None:
    def fail(path: str, **kw):
        stub_api["post"].append((path, kw.get("json"), kw.get("params")))
        raise bc.CliApiError("recover refused", status=409)

    monkeypatch.setattr(bc, "api_post", fail)
    result = runner.invoke(bc.app, ["consolidate", "shared", "--retry-failed"])
    assert result.exit_code != 0
    out = " ".join(result.output.split())
    assert "recover refused" in out and "marked for another pass" not in out
    assert len(stub_api["post"]) == 1  # the run was never queued
