"""Tests for the ``hal0 update`` CLI subcommand (#510).

The CLI is a thin client over /api/updates/*; these tests stub the
``api_*`` helpers (imported into the update_commands namespace) so the
command logic - target-version normalization, the apply trigger, and the
drift-aware ``--restart-slots`` flag (WS-J, #1111) - is exercised without a
running daemon.
"""

from __future__ import annotations

import inspect
from typing import get_args

import httpx
import pytest
from typer.testing import CliRunner

from hal0.cli import update_commands as uc
from hal0.cli._shared import CliApiError
from hal0.cli.main import app
from hal0.release.policy import ReleaseKind

runner = CliRunner()


@pytest.fixture
def stub_api(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stub the api_* helpers + reachability so update() runs offline.

    Returns a captured-calls dict so assertions can inspect what the CLI
    sent to /api/updates/apply.
    """
    captured: dict = {
        "prepare_json": None,
        "commit_json": None,
        "get_paths": [],
        "put_json": None,
    }

    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    # The test venv is itself an editable install, so the audit-4.1 refusal
    # would fire before staging; pin it off so the apply flow is exercised.
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        captured["get_paths"].append(path)
        # /api/updates/check - advertise an available update so the flow runs.
        return {
            "current": "0.0.0",
            "latest": "9.9.9",
            "channel": "stable",
            "update_available": True,
            "manifest": {},
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/prepare":
            captured["prepare_json"] = json
            return {"id": "prep123", "state": "queued"}
        if path == "/api/updates/commit":
            captured["commit_json"] = json
            return {"id": "commit123", "state": "queued"}
        return {}

    def fake_put(path: str, *, json: object = None, **kwargs: object) -> dict:
        captured["put_json"] = json
        return {"channel": json.get("channel") if isinstance(json, dict) else None}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        # prepare poll → 'prepared' + resolved version + notes; commit poll → 'applied'.
        if "prepared" in terminal:
            return {
                "id": job_id,
                "state": "prepared",
                "resolved_version": "0.1.1",
                "notes": {"markdown": "", "highlights": [], "breaking": [], "migrations": []},
            }
        return {"id": job_id, "state": "applied"}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "api_put", fake_put)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    return captured


def test_update_channel_values_match_shared_release_kinds() -> None:
    assert {channel.value for channel in uc.UpdateChannel} == set(get_args(ReleaseKind))


@pytest.mark.parametrize("channel", get_args(ReleaseKind))
def test_channel_set_posts_shared_release_kind_payload(channel: str, stub_api: dict) -> None:
    result = runner.invoke(app, ["update", "channel", "set", channel])

    assert result.exit_code == 0, result.output
    assert stub_api["put_json"] == {"channel": channel}


def test_channel_help_lists_all_shared_release_kinds() -> None:
    result = runner.invoke(app, ["update", "--help"])

    assert result.exit_code == 0, result.output
    for channel in get_args(ReleaseKind):
        assert channel in result.output


def test_restart_slots_flag_present_and_drift_aware() -> None:
    """``--restart-slots`` is back — but drift-aware, via the API (WS-J, #1111).

    The retired flag bounced ``hal0-slot@*.service`` unconditionally over
    systemd; the new one restarts only drifted slots through
    /api/updates/restart-slots. The old systemd-bouncing helper stays gone.
    """
    sig = inspect.signature(uc.update)
    assert "restart_slots" in sig.parameters
    # The retired systemd-bouncing helper must NOT come back.
    assert not hasattr(uc, "_restart_slots")
    # The new drift-aware helpers exist instead.
    assert hasattr(uc, "_restart_drifted_slots")
    assert hasattr(uc, "_fetch_slot_drift")
    assert hasattr(uc, "_print_drift_banner")


def test_restart_slots_bounces_only_drifted_and_skips_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``hal0 update --restart-slots`` POSTs restart-slots and never runs apply."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    calls: dict = {"get": [], "post": []}

    def fake_get(path: str, **kwargs: object) -> dict:
        calls["get"].append(path)
        if path == "/api/updates/slot-drift":
            return {"count": 1, "slots": [{"slot": "chat", "diffs": []}]}
        return {}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        calls["post"].append(path)
        if path == "/api/updates/restart-slots":
            return {"restarted": ["chat"], "failed": [], "count": 1}
        return {}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--restart-slots"])
    assert result.exit_code == 0, result.output
    # It restarted drifted slots …
    assert "/api/updates/restart-slots" in calls["post"]
    assert "restarted 1 slot" in result.output
    # … and never touched the check / prepare / commit apply path.
    assert "/api/updates/check" not in calls["get"]
    assert "/api/updates/prepare" not in calls["post"]
    assert "/api/updates/commit" not in calls["post"]


def test_restart_slots_scales_timeout_with_drifted_slot_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restart-slots POST must out-wait the whole server-side sweep (#1832).

    ``restart_drifted_slots`` loops ``await sm.restart(name)`` over every
    drifted slot in ONE request, and each restart is unload-then-load. At
    ``api_post``'s generic 10s default the CLI reports failure while the sweep
    goes on bouncing every slot unattended. The floor here is read from the
    server modules, so a server-side retune breaks this test rather than
    silently under-budgeting the client.
    """
    from hal0.providers.container import _HEALTH_TIMEOUT_S
    from hal0.slots.manager import SlotManager

    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    drifted = ["chat", "code", "embed"]
    posted: dict = {}

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {
                "count": len(drifted),
                "slots": [{"slot": name, "diffs": []} for name in drifted],
            }
        return {}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted[path] = {**kwargs, "json": json}
        return {"restarted": drifted, "failed": [], "count": len(drifted)}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--restart-slots"])
    assert result.exit_code == 0, result.output

    kwargs = posted["/api/updates/restart-slots"]
    # The sweep is pinned to the slots the timeout was derived from — the route
    # otherwise recomputes drift and can restart more than we budgeted for.
    assert kwargs["json"] == {"slots": drifted}
    terminate = float(SlotManager._terminate_timeout_s)
    # Per slot: the unload (one terminate) plus the load (health poll + two
    # sequential pre-load evictions), times every drifted slot in the sweep.
    floor = len(drifted) * (terminate + float(_HEALTH_TIMEOUT_S) + 2 * terminate)
    assert "timeout" in kwargs, "restart-slots POST passed no explicit timeout kwarg"
    assert kwargs["timeout"] >= floor, (
        f"timeout={kwargs['timeout']} is under the {floor}s worst case for "
        f"{len(drifted)} drifted slots"
    )


def test_restart_slots_clean_message_when_nothing_drifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean box prints an explicit 'no slots need restart' and skips POST."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    posted: list[str] = []
    monkeypatch.setattr(uc, "api_get", lambda path, **k: {"count": 0, "slots": []})
    monkeypatch.setattr(uc, "api_post", lambda path, **k: posted.append(path) or {})
    result = runner.invoke(app, ["update", "--restart-slots"])
    assert result.exit_code == 0, result.output
    assert "no slots need restart" in result.output
    assert posted == []  # nothing drifted → no restart POST


def test_post_apply_shows_drift_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a successful apply the 'N slots need restart' banner is surfaced."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {"count": 2, "slots": [{"slot": "chat"}, {"slot": "code"}]}
        return {
            "current": "0.0.0",
            "latest": "9.9.9",
            "channel": "stable",
            "update_available": True,
            "manifest": {},
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/prepare":
            return {"id": "p1", "state": "queued"}
        if path == "/api/updates/commit":
            return {"id": "c1", "state": "queued"}
        return {}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        if "prepared" in terminal:
            return {"id": job_id, "state": "prepared", "resolved_version": "9.9.9", "notes": {}}
        return {"id": job_id, "state": "applied"}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0, result.output
    assert "2 slots need restart" in result.output
    # Panel word-wraps at the runner's 80-col width, so match the flag token
    # (which never splits) rather than the full "hal0 update --restart-slots".
    assert "--restart-slots" in result.output


def test_bare_update_exits_2_when_a_component_is_still_pending_after_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The applied branch folds component convergence into its exit-2 rule.

    A hal0 self-update can swap the tree cleanly while a component (e.g.
    hindsight) is still mid-converge or stuck — that must not be reported as
    a clean "update applied.", same as an outstanding ownership migration.
    """
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {"count": 0, "slots": []}
        if path == "/api/updates/components":
            return {"components": [_component_row(status="pending")], "pending": 1}
        return {
            "current": "0.0.0",
            "latest": "9.9.9",
            "channel": "stable",
            "update_available": True,
            "manifest": {},
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/prepare":
            return {"id": "p1", "state": "queued"}
        if path == "/api/updates/commit":
            return {"id": "c1", "state": "queued"}
        return {}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        if "prepared" in terminal:
            return {"id": job_id, "state": "prepared", "resolved_version": "9.9.9", "notes": {}}
        return {"id": job_id, "state": "applied"}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 2, result.output
    assert "NOT fully converged" in result.output
    assert "update applied." not in result.output


def test_target_strips_leading_v(stub_api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--target v0.1.1`` is normalized to ``0.1.1`` before hitting /prepare."""
    result = runner.invoke(app, ["update", "--target", "v0.1.1"])
    assert result.exit_code == 0, result.output
    assert stub_api["prepare_json"] == {"version": "0.1.1"}


def test_target_without_v_is_unchanged(stub_api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--target 0.1.1`` behaves identically to ``--target v0.1.1``."""
    result = runner.invoke(app, ["update", "--target", "0.1.1"])
    assert result.exit_code == 0, result.output
    assert stub_api["prepare_json"] == {"version": "0.1.1"}


def test_prepare_pin_mismatch_never_posts_commit(
    stub_api: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed prepare job stops the CLI before the activation request."""

    def failed_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        return {
            "id": job_id,
            "state": "failed",
            "error": "requested version does not match authenticated channel manifest",
        }

    monkeypatch.setattr(uc, "_poll_job", failed_poll)

    result = runner.invoke(app, ["update", "--target", "0.1.1"])

    assert result.exit_code != 0
    assert "authenticated channel" in result.output
    assert "manifest" in result.output
    assert stub_api["prepare_json"] == {"version": "0.1.1"}
    assert stub_api["commit_json"] is None


def test_prepare_then_commit_flow(stub_api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI stages via /prepare, then activates via /commit with the resolved version."""
    result = runner.invoke(app, ["update", "--target", "0.1.1"])
    assert result.exit_code == 0, result.output
    # prepare got the (normalized) target; commit got the resolved_version from the poll.
    assert stub_api["prepare_json"] == {"version": "0.1.1"}
    assert stub_api["commit_json"] == {"version": "0.1.1"}


def test_update_refuses_on_editable_install(
    stub_api: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An editable/dev install is hard-refused before staging (audit 4.1).

    The refusal names the editable tree and points at the release wheel; it
    must never reach /prepare or /commit.
    """
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)
    monkeypatch.setattr("hal0.updater.updater._editable_install_path", lambda: "/opt/hal0")
    result = runner.invoke(app, ["update", "--target", "0.1.1"])
    assert result.exit_code != 0
    assert "editable mode from /opt/hal0" in result.output
    assert "pip install hal0" in result.output
    # Never staged or committed.
    assert stub_api["prepare_json"] is None
    assert stub_api["commit_json"] is None


def test_yes_flag_present_and_skips_confirm(
    stub_api: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--yes`` is a real flag and drives straight to commit without prompting."""
    assert "yes" in inspect.signature(uc.update).parameters
    # Force an interactive TTY so only --yes can suppress the prompt; if confirm
    # were reached it would flip the flag, so a clean commit proves it skipped.
    monkeypatch.setattr(uc, "_interactive", lambda: True)
    called = {"confirm": False}
    monkeypatch.setattr(
        uc.typer, "confirm", lambda *a, **k: called.__setitem__("confirm", True) or True
    )
    result = runner.invoke(app, ["update", "--target", "0.1.1", "--yes"])
    assert result.exit_code == 0, result.output
    assert called["confirm"] is False
    assert stub_api["commit_json"] == {"version": "0.1.1"}


def test_tty_decline_stages_without_commit(stub_api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a TTY without --yes, declining the prompt stages but never commits."""
    monkeypatch.setattr(uc, "_interactive", lambda: True)
    monkeypatch.setattr(uc.typer, "confirm", lambda *a, **k: False)
    result = runner.invoke(app, ["update", "--target", "0.1.1"])
    assert result.exit_code == 0, result.output
    assert stub_api["prepare_json"] == {"version": "0.1.1"}
    assert stub_api["commit_json"] is None  # declined → no commit


def test_up_to_date_says_nothing_to_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    """An up-to-date box says so and posts nothing."""
    posts: list[str] = []
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)
    monkeypatch.setattr(
        uc,
        "api_get",
        lambda path, **kwargs: {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        },
    )
    monkeypatch.setattr(uc, "api_post", lambda path, **kwargs: posts.append(path) or {})
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0, result.output
    assert "nothing to apply" in result.output
    assert posts == []


#: A realistic /api/updates/rollback response post-#2027/#2145: the route
#: passes through everything Updater.rollback() computed plus the restart
#: contract fields.
_ROLLBACK_BODY = {
    "rolled_back": True,
    "channel": "stable",
    "rolled_back_to": "/usr/lib/hal0/hal0-1.1.0",
    "previous_now": "/usr/lib/hal0/hal0-1.2.0",
    "schema_warning": None,
    "running_version": "1.2.0",
    "restart_required": True,
}


def test_rollback_headless_proceeds_without_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headless/piped (non-TTY) rollback proceeds unattended, like apply."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    posted: list[str] = []

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted.append(path)
        return dict(_ROLLBACK_BODY)

    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "/api/updates/rollback" in posted
    assert "rolled back" in result.output


def test_rollback_names_version_and_prints_restart_remedy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2027/#2145: the banner names the reverted-to version, surfaces
    previous_now, and — because the API still reports the rolled-away-from
    version as running — says a restart is required and prints the command.
    """
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: dict(_ROLLBACK_BODY))
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "1.1.0" in out  # names the version it reverted to
    assert "/usr/lib/hal0/hal0-1.2.0" in out  # previous_now surfaced
    assert "restart required" in out
    assert "1.2.0" in out  # names what is still serving
    assert "systemctl restart hal0-api" in out


def test_rollback_renders_schema_warning_callout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-null schema_warning (forward-only migration data hazard) is
    rendered as its own warning callout, never silently dropped (#2027)."""
    warning = (
        "meta.schema_version on disk is 7; the previous install may not "
        "understand all fields. Forward-only migrations: skipping migration revert."
    )
    body = dict(_ROLLBACK_BODY, schema_warning=warning)
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "Schema warning" in result.output
    assert "meta.schema_version on disk is 7" in result.output


def test_rollback_no_restart_notice_when_running_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A double-rollback that bounced back to the running version needs no
    restart — the banner must not cry wolf."""
    body = dict(
        _ROLLBACK_BODY,
        rolled_back_to="/usr/lib/hal0/hal0-1.2.0",
        previous_now="/usr/lib/hal0/hal0-1.1.0",
        running_version="1.2.0",
        restart_required=False,
    )
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "restart required" not in result.output
    assert "already serving 1.2.0" in result.output


def test_rollback_falls_back_to_health_for_running_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Against an older daemon whose response lacks running_version, the CLI
    reads the running version from /api/health — never from its own
    in-process hal0.__version__, which post-swap resolves through the
    rolled-back tree and would compare the old version against itself."""
    body = {
        "rolled_back": True,
        "channel": "stable",
        "rolled_back_to": "/usr/lib/hal0/hal0-1.1.0",
        "previous_now": "/usr/lib/hal0/hal0-1.2.0",
        "schema_warning": None,
    }
    fetched: list[str] = []
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    monkeypatch.setattr(
        uc, "api_get", lambda path, **k: fetched.append(path) or {"version": "1.2.0"}
    )
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "/api/health" in fetched
    assert "restart required" in result.output
    assert "systemctl restart hal0-api" in result.output


def test_rollback_between_nightly_and_same_numbered_stable_says_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3969: the daemon still serves the nightly; the reverted tree is the
    stable release of the same number. The banner must not say "already
    serving"."""
    body = dict(
        _ROLLBACK_BODY,
        rolled_back_to="/usr/lib/hal0/hal0-1.8.1",
        previous_now="/usr/lib/hal0/hal0-1.8.1-nightly.20261127155122",
        running_version="1.8.1-nightly.20261127155122",
        restart_required=True,
    )
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "already serving" not in result.output
    assert "restart required" in result.output
    assert "1.8.1-nightly.20261127155122" in result.output


def test_rollback_headline_names_the_reverted_tree_not_the_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3969: rolled back to a stable tree while the channel is still nightly.
    The headline describes the tree; the channel is a separate line."""
    body = dict(
        _ROLLBACK_BODY,
        channel="nightly",
        rolled_back_to="/usr/lib/hal0/hal0-1.8.1",
        previous_now="/usr/lib/hal0/hal0-1.8.1-nightly.20261127155122",
        running_version="1.8.1-nightly.20261127155122",
        restart_required=True,
    )
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    out = " ".join(runner.invoke(app, ["update", "--rollback"]).output.split())
    assert "rolled back to 1.8.1 (release)" in out
    assert "1.8.1 (nightly)" not in out
    assert "update channel: nightly" in out

    body = dict(body, rolled_back_to="/usr/lib/hal0/hal0-1.8.1-nightly.20261127155122")
    out = " ".join(runner.invoke(app, ["update", "--rollback"]).output.split())
    assert "rolled back to 1.8.1-nightly.20261127155122 (nightly build)" in out


def test_rollback_health_fallback_prefers_the_full_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A daemon that sends no running_version but reports ``release`` on
    /api/health is compared by release, not by the bare package version."""
    body = {
        "rolled_back": True,
        "channel": "stable",
        "rolled_back_to": "/usr/lib/hal0/hal0-1.8.1",
        "previous_now": "/usr/lib/hal0/hal0-1.8.1-nightly.20261127155122",
        "schema_warning": None,
    }
    health = {"version": "1.8.1", "release": "1.8.1-nightly.20261127155122"}
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    monkeypatch.setattr(uc, "api_get", lambda path, **k: health)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "restart required" in result.output


def test_version_flag_appends_the_installed_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """The line still starts ``hal0 <package version>``; a nightly adds its release."""
    import hal0

    nightly = f"{hal0.__version__}-nightly.20261127155122"
    monkeypatch.setattr("hal0.updater.updater.installed_version", lambda: nightly)
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"hal0 {hal0.__version__} (release {nightly})"


def test_version_flag_is_unchanged_on_a_stable_release(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0

    monkeypatch.setattr("hal0.updater.updater.installed_version", lambda: hal0.__version__)
    result = runner.invoke(app, ["--version"])
    assert result.output.strip() == f"hal0 {hal0.__version__}"


def test_rollback_restart_notice_suppressed_when_api_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No running_version in the body and /api/health unreachable → nothing
    stale is serving, so the restart warning is suppressed (#1541 contract)."""
    body = {
        "rolled_back": True,
        "channel": "stable",
        "rolled_back_to": "/usr/lib/hal0/hal0-1.1.0",
        "previous_now": None,
        "schema_warning": None,
    }

    def dead_get(path: str, **k: object) -> dict:
        raise uc.CliApiError("connection refused")

    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_post", lambda path, **k: body)
    monkeypatch.setattr(uc, "api_get", dead_get)
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert "rolled back" in result.output
    assert "1.1.0" in result.output
    assert "systemctl restart hal0-api" not in result.output


def test_rollback_yes_flag_skips_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--yes`` drives straight to the rollback POST even on a TTY."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: True)
    called = {"confirm": False}
    monkeypatch.setattr(
        uc.typer, "confirm", lambda *a, **k: called.__setitem__("confirm", True) or True
    )
    posted: list[str] = []
    monkeypatch.setattr(
        uc, "api_post", lambda path, **k: posted.append(path) or dict(_ROLLBACK_BODY)
    )
    result = runner.invoke(app, ["update", "--rollback", "--yes"])
    assert result.exit_code == 0, result.output
    assert called["confirm"] is False
    assert "/api/updates/rollback" in posted


def test_rollback_tty_decline_never_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a TTY without --yes, declining the prompt never issues the rollback POST."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: True)
    monkeypatch.setattr(uc.typer, "confirm", lambda *a, **k: False)
    posted: list[str] = []
    monkeypatch.setattr(uc, "api_post", lambda path, **k: posted.append(path) or {})
    result = runner.invoke(app, ["update", "--rollback"])
    assert result.exit_code == 0, result.output
    assert posted == []
    assert "cancelled" in result.output


def test_render_notes_shows_breaking_and_migrations(capsys: pytest.CaptureFixture[str]) -> None:
    """_render_notes surfaces breaking/migration callouts and highlights."""
    uc._render_notes(
        {
            "markdown": "# 0.1.1\nbody",
            "highlights": ["new profiles"],
            "breaking": ["removed rocm-moe"],
            "migrations": ["slots fall back to rocm"],
        }
    )
    out = capsys.readouterr().out
    assert "removed rocm-moe" in out
    assert "slots fall back to rocm" in out
    assert "new profiles" in out


def test_render_notes_none_is_noop(capsys: pytest.CaptureFixture[str]) -> None:
    """No notes → nothing rendered (older releases without a notes payload)."""
    uc._render_notes(None)
    assert capsys.readouterr().out == ""


# ── _print_convergence: post-activation migrations (#1960) ─────────────────────


def test_print_convergence_reports_a_failed_post_swap_migration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A commit() whose post-swap migration subprocess failed must not be
    reported as a clean success — see Updater.commit()'s #1960 failure-mode
    note. The CLI has to say so, loudly, and _print_convergence must return
    False so the caller's exit code reflects it."""
    converged = uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": False,
                "from": 1,
                "to": 1,
                "error": "post-activation migrations failed in the newly activated tree "
                "(rc=1): Hal0Error: kaboom",
                "pass_warnings": [],
            },
            "converged": False,
        }
    )
    out = capsys.readouterr().out
    assert converged is False
    assert "Migration incomplete" in out
    assert "kaboom" in out


def test_print_convergence_points_an_eacces_backups_failure_at_doctor_perms(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#2657: a restart can never fix a backups dir hal0 cannot write, so the
    panel must name the repair instead of only "restart to retry"."""
    converged = uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": False,
                "from": 1,
                "to": 1,
                "error": "post-activation migrations failed in the newly activated tree "
                "(rc=1): RunnerMigrationError: could not write the runner-migration "
                "backup ([Errno 13] Permission denied: "
                "'/var/lib/hal0/backups/runners-20261014T180430.tar.gz'); nothing was changed",
                "pass_warnings": [],
            },
            "converged": False,
        }
    )
    out = capsys.readouterr().out
    assert converged is False
    assert "Migration incomplete" in out
    assert "sudo hal0 doctor perms --fix" in out
    assert "chmod 2775 /var/lib/hal0/backups" in out


def test_print_convergence_generic_failure_has_no_backups_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": False,
                "from": 1,
                "to": 1,
                "error": "Hal0Error: kaboom",
                "pass_warnings": [],
            },
            "converged": False,
        }
    )
    assert "doctor perms" not in capsys.readouterr().out


def test_print_convergence_shows_the_migrated_schema_range_on_success(
    capsys: pytest.CaptureFixture[str],
) -> None:
    converged = uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": True,
                "from": 1,
                "to": 2,
                "error": None,
                "pass_warnings": [],
            },
            "converged": True,
        }
    )
    out = capsys.readouterr().out
    assert converged is True
    # N4: tightened from a loose "v1" / "v2" substring check — this pins
    # the exact rendered phrase so it can't false-positive against
    # unrelated "v1"/"v2" text elsewhere in the panel.
    assert "schema migrated v1 → v2" in out


def test_print_convergence_says_nothing_extra_when_schema_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No migration ran (already-converged box) — no spurious 'v1 -> v1' line."""
    uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": True,
                "from": 1,
                "to": 1,
                "error": None,
                "pass_warnings": [],
            },
            "converged": True,
        }
    )
    out = capsys.readouterr().out
    assert "schema migrated" not in out


def test_print_convergence_reports_a_nonfatal_pass_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1960 B2: a pass that swallowed its own exception into a warning
    (rc=0, ok=True, by design non-fatal) must still be visible to the
    operator, distinct from the red 'Migration incomplete' panel."""
    converged = uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": True,
                "from": 1,
                "to": 1,
                "error": None,
                "pass_warnings": ["updater.vulkan_migration_failed"],
            },
            "converged": True,
        }
    )
    out = capsys.readouterr().out
    assert converged is True
    assert "gpu-vulkan slot relabel" in out
    assert "Migration incomplete" not in out


def test_print_convergence_names_a_slot_file_still_carrying_tuning_keys(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hal0.slot_view import CONVERSION_FIX

    converged = uc._print_convergence(
        {
            "post_activation_migrations": {
                "ok": True,
                "from": 1,
                "to": 1,
                "error": None,
                "conversion_blockers": [
                    {
                        "target": "agent.toml",
                        "slot": "agent",
                        "reason": f"this slot file still carries [model].ctx_size — fix: {CONVERSION_FIX}",
                    }
                ],
            },
            # A parent that predates the check says converged; the report decides.
            "converged": True,
        }
    )
    out = capsys.readouterr().out
    assert converged is False
    assert "agent.toml" in out
    assert "[model].ctx_size" in out  # not eaten as Rich markup
    assert CONVERSION_FIX in out
    assert "fully converged" not in out


# ── _poll_job across the restart window (#1540) ───────────────────────────────
#
# These are the first tests to exercise _poll_job itself. Every pre-existing
# test monkeypatches it out, which is exactly why a successful update shipped
# reporting failure: `commit` restarts hal0-api underneath the poll, and the
# poll treated the resulting connection-refused as fatal.


def _refusing_then(results: list, *, refusals: int):
    """api_get stub: `refusals` transport failures, then `results` in order."""
    calls = {"n": 0}

    def fake_get(path: str, **kwargs: object) -> dict:
        calls["n"] += 1
        if calls["n"] <= refusals:
            raise CliApiError(
                f"GET {path} failed: ConnectError: [Errno 111] Connection refused"
            ) from httpx.ConnectError("[Errno 111] Connection refused")
        return results[min(calls["n"] - refusals - 1, len(results) - 1)]

    return fake_get, calls


def test_poll_job_survives_the_post_restart_connection_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection-refused mid-commit is the restart, not a failure (#1540)."""
    fake_get, calls = _refusing_then([{"id": "c1", "state": "applied"}], refusals=4)
    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc.time, "sleep", lambda _s: None)

    job = uc._poll_job("c1", terminal=("applied", "failed"))

    assert job["state"] == "applied"
    assert calls["n"] == 5, "should have retried through every refusal"


def test_poll_job_still_dies_on_a_live_api_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live API answering 4xx/5xx must still fail fast, not be retried.

    Guards the over-broad-retry regression: blanket-retrying every
    CliApiError would turn a genuine commit failure into a long hang.
    """

    def fake_get(path: str, **kwargs: object) -> dict:
        raise CliApiError("GET /api/updates/status/c1 failed: HTTP 500: boom")

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc.time, "sleep", lambda _s: None)

    with pytest.raises(SystemExit) as excinfo:
        uc._poll_job("c1", terminal=("applied", "failed"))
    assert excinfo.value.code == 1


def test_poll_job_gives_up_once_the_unreachable_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanently dead API fails on the unreachable budget, not the 600s one."""
    fake_get, _calls = _refusing_then([{}], refusals=10_000)
    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc.time, "sleep", lambda _s: None)

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 10.0
        return clock["t"]

    monkeypatch.setattr(uc.time, "monotonic", fake_monotonic)

    with pytest.raises(SystemExit) as excinfo:
        uc._poll_job("c1", terminal=("applied", "failed"))
    assert excinfo.value.code == 1


# ── _print_check placeholder-manifest rendering (#1796) ──────────────────────


def test_print_check_placeholder_manifest_says_no_release(capsys: pytest.CaptureFixture) -> None:
    """A channel with nothing published serves version '0.0.0' + an
    all-zero digest — rendering that as a real "-> 0.0.0 up to date" target
    misleads the operator into thinking there IS a release on this channel."""
    uc._print_check(
        {
            "current": "1.0.0rc4",
            "latest": "0.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {
                "digest_sha256": "0" * 64,
                "released_at": "2026-05-15",
            },
        }
    )
    out = capsys.readouterr().out
    assert "no release published on this channel" in out
    assert "up to date" not in out


def test_print_check_real_manifest_renders_normally(capsys: pytest.CaptureFixture) -> None:
    uc._print_check(
        {
            "current": "1.0.0rc4",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": True,
            "manifest": {"digest_sha256": "a" * 64, "released_at": "2026-08-01"},
        }
    )
    out = capsys.readouterr().out
    assert "no release published" not in out
    assert "1.0.0" in out
    # #2128: no override → output stays exactly the pre-fix shape.
    assert "HAL0_RELEASES_URL" not in out
    assert "overridden" not in out


# ── _print_check HAL0_RELEASES_URL override disclosure (#2128) ────────────────


def test_print_check_discloses_releases_url_override(capsys: pytest.CaptureFixture) -> None:
    """Override set + 'no update' → the pin is disclosed and 'up to date' is
    suppressed: a box pinned to an immutable asset would claim up-to-date
    forever, no matter what ships on the real channel."""
    uc._print_check(
        {
            "current": "1.0.0rc12",
            "latest": "1.0.0-rc.12",
            "channel": "stable",
            "update_available": False,
            "releases_url_override": "https://x.test/p.json",
            "manifest": {"digest_sha256": "a" * 64, "released_at": "2026-08-28"},
        }
    )
    out = capsys.readouterr().out
    assert "overridden" in out
    assert "HAL0_RELEASES_URL" in out
    assert "https://x.test/p.json" in out
    assert "ignored" in out
    assert "up to date" not in out
    assert "pinned" in out


def test_print_check_says_a_channel_switch_may_be_older(capsys: pytest.CaptureFixture) -> None:
    """#3917: a nightly <-> stable move at one base version is called out."""
    uc._print_check(
        {
            "current": "1.8.0-nightly.20261125000000",
            "latest": "1.8.0",
            "channel": "stable",
            "update_available": True,
            "channel_switch": True,
            "manifest": {"digest_sha256": "a" * 64, "released_at": "2026-11-20"},
        }
    )
    out = " ".join(capsys.readouterr().out.split())
    assert "update available" in out
    assert "another channel" in out
    assert "may be older" in out


def test_print_check_ordinary_update_has_no_channel_switch_note(
    capsys: pytest.CaptureFixture,
) -> None:
    uc._print_check(
        {
            "current": "1.7.0",
            "latest": "1.8.0",
            "channel": "stable",
            "update_available": True,
            "channel_switch": False,
            "manifest": {"digest_sha256": "a" * 64, "released_at": "2026-11-20"},
        }
    )
    assert "another channel" not in capsys.readouterr().out


def test_print_check_override_with_update_available_still_disclosed(
    capsys: pytest.CaptureFixture,
) -> None:
    """An available update renders as usual, but the bypass note still prints."""
    uc._print_check(
        {
            "current": "0.9.0",
            "latest": "1.0.0",
            "channel": "nightly",
            "update_available": True,
            "releases_url_override": "https://x.test/p.json",
            "manifest": {"digest_sha256": "a" * 64, "released_at": "2026-08-28"},
        }
    )
    out = capsys.readouterr().out
    assert "update available" in out
    assert "HAL0_RELEASES_URL" in out
    assert "'nightly'" in out
    assert "ignored" in out


def test_print_check_placeholder_manifest_still_discloses_override(
    capsys: pytest.CaptureFixture,
) -> None:
    """The placeholder-manifest branch (#1796) discloses the override too."""
    uc._print_check(
        {
            "current": "1.0.0rc4",
            "latest": "0.0.0",
            "channel": "stable",
            "update_available": False,
            "releases_url_override": "https://x.test/p.json",
            "manifest": {"digest_sha256": "0" * 64, "released_at": "2026-05-15"},
        }
    )
    out = capsys.readouterr().out
    assert "no release published on this channel" in out
    assert "HAL0_RELEASES_URL" in out
    assert "ignored" in out


# ── `hal0 update status` / `hal0 update component` (spec 2026-08-30 §3) ────────


def _component_row(**overrides: object) -> dict:
    row = {
        "id": "hindsight",
        "name": "Hindsight",
        "installed": "1.0.0",
        "pinned": "1.1.0",
        "pin_label": None,
        "status": "pending",
        "error": None,
        "remedy": None,
    }
    row.update(overrides)
    return row


def test_update_status_exits_2_when_a_component_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": [_component_row(status="pending")], "pending": 1}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 2, result.output
    assert "Hindsight" in result.output


def _stub_pending_components(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": rows, "pending": len(rows)}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)


def test_pending_component_without_error_or_remedy_names_the_converge_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2664: a failed migration pass leaves rows pending with error/remedy null."""
    _stub_pending_components(
        monkeypatch,
        [_component_row(id="openwebui", name="Open WebUI"), _component_row(id="hermes")],
    )
    result = runner.invoke(app, ["update", "status"])
    out = " ".join(result.output.split())
    assert result.exit_code == 2, result.output
    assert "hal0 update component openwebui" in out
    assert "hal0 update component hermes" in out


def test_pending_component_keeps_its_remedy_and_still_names_the_converge_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remedy that points at bare `hal0 update` cannot converge the component."""
    _stub_pending_components(
        monkeypatch,
        [_component_row(id="hermes", status="stale", remedy="run 'hal0 update'")],
    )
    result = runner.invoke(app, ["update", "status"])
    out = " ".join(result.output.split())
    assert "run 'hal0 update'" in out
    assert "hal0 update component hermes" in out


def test_pending_component_does_not_repeat_a_remedy_that_names_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pending_components(
        monkeypatch,
        [
            _component_row(
                id="hindsight", error="boom", remedy="run hal0 update component hindsight"
            )
        ],
    )
    result = runner.invoke(app, ["update", "status"])
    assert result.output.count("hal0 update component hindsight") == 1, result.output


def test_pending_component_with_error_and_no_remedy_names_the_command_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback "retry with" text already names the command; no second line."""
    _stub_pending_components(monkeypatch, [_component_row(id="hindsight", error="boom")])
    result = runner.invoke(app, ["update", "status"])
    out = " ".join(result.output.split())
    assert out.count("hal0 update component hindsight") == 1, result.output


def test_nothing_to_apply_still_names_the_converge_command_for_pending_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2664: no update offered, components pending -> table + command, rc 0."""
    _stub_pending_components(monkeypatch, [_component_row(id="openwebui")])
    monkeypatch.setattr(uc, "api_post", lambda path, **kwargs: pytest.fail("posted"))
    result = runner.invoke(app, ["update"])
    out = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "nothing to apply" in out
    assert "hal0 update component openwebui" in out


def test_update_status_exits_0_when_all_components_converged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": [_component_row(status="converged")], "pending": 0}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 0, result.output
    assert "Hindsight" in result.output


def test_update_status_names_the_gateway_regen_when_the_unit_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #2615: `hal0 update` keeps the 0.19.0 gateway unit; say how to fix it,
    # without changing the exit code.
    from hal0.system import linger

    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": [_component_row(status="converged")], "pending": 0}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(
        linger, "gateway_unit_regen_reason", lambda: "systemd linger is off for hal0"
    )
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 0, result.output
    assert "linger is off" in result.output
    assert "sudo hal0 agent install hermes" in result.output


def test_update_component_converges_and_prints_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    posted: dict = {}

    def fake_get(path: str, **kwargs: object) -> dict:
        assert path == "/api/updates/components"
        return {"components": [_component_row(id="hindsight", status="pending")], "pending": 1}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted["path"] = path
        posted["json"] = json
        return {"id": "job1", "state": "queued"}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        assert job_id == "job1"
        return {
            "id": job_id,
            "state": "applied",
            "component_result": {"status": "converged", "from": "1.0.0", "to": "1.1.0"},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    result = runner.invoke(app, ["update", "component", "hindsight"])
    assert result.exit_code == 0, result.output
    assert posted["path"] == "/api/updates/components/hindsight/converge"
    assert "converged" in result.output


def test_update_component_unknown_id_dies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        return {"components": [_component_row(id="hindsight")], "pending": 1}

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "component", "nope"])
    assert result.exit_code == 1, result.output
    assert "nope" in result.output


# ── `hal0 update component hermes --target / --clear-override` (#2865) ──────────

_HERMES_PIN = "caafe5389ae585ef77387a962aee05b1bcf17029"
_HERMES_PREV = "4d04303818b61bf3aa09278af48356315515965b"


def _wire_component_cli(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> dict[str, object]:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    posted: dict[str, object] = {}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted["path"] = path
        posted["json"] = json
        return {"id": "job9", "state": "queued"}

    monkeypatch.setattr(uc, "api_get", lambda path, **kw: {"components": rows, "pending": 0})
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(
        uc,
        "_poll_job",
        lambda job_id, **kw: {
            "id": job_id,
            "state": "applied",
            "component_result": {"status": "override"},
        },
    )
    return posted


def test_update_component_hermes_target_posts_the_vetted_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="hermes", status="pending")])
    result = runner.invoke(app, ["update", "component", "hermes", "--target", _HERMES_PREV])
    assert result.exit_code == 0, result.output
    assert posted["path"] == "/api/updates/components/hermes/converge"
    assert posted["json"] == {"target": _HERMES_PREV}


def test_update_component_hermes_clear_override_posts_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="hermes", status="override")])
    result = runner.invoke(app, ["update", "component", "hermes", "--clear-override"])
    assert result.exit_code == 0, result.output
    assert posted["json"] == {"clear_override": True}


@pytest.mark.parametrize("bad", ["f" * 40, "0.19.0", "==0.19.0", _HERMES_PIN[:12], "v2026.7.20"])
def test_update_component_hermes_target_refuses_anything_but_a_vetted_sha(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="hermes")])
    result = runner.invoke(app, ["update", "component", "hermes", "--target", bad])
    assert result.exit_code == 1
    assert "VETTED_HERMES_REFS" in result.output
    assert posted == {}, "a refused --target must not reach the API"


def test_update_component_target_is_refused_for_other_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="hindsight")])
    result = runner.invoke(app, ["update", "component", "hindsight", "--target", _HERMES_PREV])
    assert result.exit_code == 1 and "not supported" in result.output
    assert posted == {}


def test_update_component_check_cannot_be_combined_with_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="hermes")])
    result = runner.invoke(
        app, ["update", "component", "hermes", "--check", "--target", _HERMES_PREV]
    )
    assert result.exit_code == 1 and "--check" in result.output
    assert posted == {}


def test_update_status_shows_a_hermes_override_with_both_shas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    row = _component_row(
        id="hermes",
        name="Hermes",
        status="override",
        installed=_HERMES_PREV[:12],
        pinned=_HERMES_PIN[:12],
        override=_HERMES_PREV,
    )

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": [row], "pending": 0}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 0, result.output
    assert "override" in result.output
    assert _HERMES_PIN[:12] in result.output and _HERMES_PREV[:12] in result.output
    assert "--clear-override" in result.output


# ── `hal0 update component openwebui --target` (thin client; `update owui` GONE) ─


def test_update_component_openwebui_target_posts_normalized_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    posted: dict = {}
    digest_hex = "a" * 64

    def fake_get(path: str, **kwargs: object) -> dict:
        return {"components": [_component_row(id="openwebui", status="pending")], "pending": 1}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted["path"] = path
        posted["json"] = json
        return {"id": "job2", "state": "queued"}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        return {"id": job_id, "state": "applied", "component_result": {"status": "converged"}}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    result = runner.invoke(app, ["update", "component", "openwebui", "--target", digest_hex])
    assert result.exit_code == 0, result.output
    assert posted["path"] == "/api/updates/components/openwebui/converge"
    assert posted["json"] == {"target": f"sha256:{digest_hex}"}


def test_update_component_openwebui_clear_override_posts_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="openwebui", status="override")])
    result = runner.invoke(app, ["update", "component", "openwebui", "--clear-override", "--yes"])
    assert result.exit_code == 0, result.output
    assert posted["path"] == "/api/updates/components/openwebui/converge"
    assert posted["json"] == {"clear_override": True}


@pytest.mark.parametrize("bad", ["latest", "sha256:abc", "a" * 40])
def test_update_component_openwebui_target_refuses_a_non_digest(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    posted = _wire_component_cli(monkeypatch, [_component_row(id="openwebui")])
    result = runner.invoke(app, ["update", "component", "openwebui", "--target", bad])
    assert result.exit_code == 1 and "not a sha256 digest" in " ".join(result.output.split())
    assert posted == {}


def test_update_owui_is_gone() -> None:
    """No alias: the old verb is an unknown command, and so is its `--tag`."""
    for args in (["update", "owui"], ["update", "owui", "--target", "a" * 64]):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        assert "owui" in result.output


# ── post-apply restart policy for image drift (#2096) ─────────────────────────

_IMG = {"key": "image", "running": "hal0-combined:0824", "rendered": "hal0-combined:0826"}
_ARGV = {"key": "--ctx-size", "running": "4096", "rendered": "131072"}


def _apply_with_drift(
    monkeypatch: pytest.MonkeyPatch,
    stub_api: dict,
    slots: list[dict],
    *,
    args: tuple[str, ...] = (),
    skipped_busy: tuple[str, ...] = (),
    drift_after: list[dict] | None = None,
) -> tuple[object, list[dict]]:
    """Run ``hal0 update --yes`` with a stubbed slot-drift probe.

    The first slot-drift GET returns ``slots``; later ones return
    ``drift_after`` (default: whatever the restart did not clear). Returns the
    CliRunner result and every restart-slots POST body.
    """
    posts: list[dict] = []
    fetches = {"n": 0}
    base_get = uc.api_get
    base_post = uc.api_post

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            fetches["n"] += 1
            cur = slots if fetches["n"] == 1 or drift_after is None else drift_after
            return {"count": len(cur), "slots": cur}
        return base_get(path, **kwargs)

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/restart-slots":
            posts.append(json if isinstance(json, dict) else {})
            asked = (json or {}).get("slots") or [s["slot"] for s in slots]
            done = [n for n in asked if n not in skipped_busy]
            return {
                "restarted": done,
                "failed": [],
                "skipped_busy": [n for n in asked if n in skipped_busy],
                "count": len(done),
            }
        return base_post(path, json=json, **kwargs)

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    if drift_after is None:
        remaining = [s for s in slots if s["slot"] in skipped_busy]
        argv_only = [s for s in slots if not any(d["key"] == "image" for d in s["diffs"])]
        drift_after = [s for s in slots if s in remaining or s in argv_only]
        # argv-only slots stay drifted unless --restart-slots covered them
        if "--restart-slots" in args:
            drift_after = remaining
    fetches["n"] = 0
    result = runner.invoke(app, ["update", "--yes", *args])
    return result, posts


def test_apply_restarts_image_drifted_slots_by_default(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    slots = [{"slot": "brain", "diffs": [_IMG]}, {"slot": "agent", "diffs": [_IMG]}]
    result, posts = _apply_with_drift(monkeypatch, stub_api, slots, drift_after=[])
    assert result.exit_code == 0, result.output
    assert posts == [{"slots": ["brain", "agent"], "skip_busy": True}]
    assert "restarted" in result.output
    assert "update applied." in result.output


def test_apply_leaves_argv_only_drift_alone(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    slots = [{"slot": "chat", "diffs": [_ARGV]}]
    result, posts = _apply_with_drift(monkeypatch, stub_api, slots)
    assert result.exit_code == 0, result.output
    assert posts == []
    assert "1 slot need restart" in result.output


def test_apply_restarts_only_the_image_slots_of_a_mixed_drift(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    slots = [{"slot": "brain", "diffs": [_IMG, _ARGV]}, {"slot": "chat", "diffs": [_ARGV]}]
    result, posts = _apply_with_drift(
        monkeypatch, stub_api, slots, drift_after=[{"slot": "chat", "diffs": [_ARGV]}]
    )
    assert result.exit_code == 0, result.output
    assert posts == [{"slots": ["brain"], "skip_busy": True}]
    assert "chat" in result.output  # argv-only slot still reported as needing restart


def test_no_restart_slots_suppresses_the_image_restart_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    slots = [{"slot": "brain", "diffs": [_IMG]}]
    result, posts = _apply_with_drift(monkeypatch, stub_api, slots, args=("--no-restart-slots",))
    assert posts == []
    assert result.exit_code == 2, result.output
    assert "update applied." not in result.output
    assert "restart" in result.output and "pending" in result.output


def test_busy_image_slot_is_reported_not_restarted_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    slots = [{"slot": "brain", "diffs": [_IMG]}, {"slot": "agent", "diffs": [_IMG]}]
    result, posts = _apply_with_drift(monkeypatch, stub_api, slots, skipped_busy=("agent",))
    assert posts == [{"slots": ["brain", "agent"], "skip_busy": True}]
    assert result.exit_code == 2, result.output
    assert "could not be restarted automatically: in use" in result.output
    assert "update applied." not in result.output


def test_restart_slots_flag_still_restarts_everything_drifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    posts: list[object] = []

    def fake_get(path: str, **kwargs: object) -> dict:
        return {
            "count": 2,
            "slots": [{"slot": "brain", "diffs": [_IMG]}, {"slot": "chat", "diffs": [_ARGV]}],
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posts.append(json)
        return {"restarted": ["brain", "chat"], "failed": [], "count": 2}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--restart-slots"])
    assert result.exit_code == 0, result.output
    assert posts == [{"slots": ["brain", "chat"]}]


def test_restart_slots_and_no_restart_slots_conflict() -> None:
    result = runner.invoke(app, ["update", "--restart-slots", "--no-restart-slots"])
    assert result.exit_code != 0


def test_cli_banner_reports_server_side_restart_and_does_not_double_restart(
    monkeypatch: pytest.MonkeyPatch, stub_api: dict
) -> None:
    """The server already bounced image slots at start (``auto_restart``): the
    CLI shows them as restarted and never POSTs restart-slots for them."""
    posts: list[dict] = []
    base_get = uc.api_get
    base_post = uc.api_post

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {
                "count": 0,
                "slots": [],
                "auto_restart": {
                    "restarted": ["brain"],
                    "skipped_busy": [],
                    "failed": [],
                    "at": "2026-10-08T00:00:00+00:00",
                },
            }
        return base_get(path, **kwargs)

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/restart-slots":
            posts.append(json)
        return base_post(path, json=json, **kwargs)

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--yes"])
    assert result.exit_code == 0, result.output
    assert posts == []
    assert "restarted 1 slot" in result.output and "brain" in result.output


# ── ADR-0029: profile-conversion blockers after an update ──────────────────────


def _run_update_with_convergence(
    monkeypatch: pytest.MonkeyPatch, convergence: dict, components: list[dict] | None = None
) -> object:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {"count": 0, "slots": []}
        if path == "/api/updates/components":
            return {"components": components or [], "pending": 0}
        return {
            "current": "0.0.0",
            "latest": "9.9.9",
            "channel": "stable",
            "update_available": True,
            "manifest": {},
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/prepare":
            return {"id": "p1", "state": "queued"}
        if path == "/api/updates/commit":
            return {"id": "c1", "state": "queued"}
        return {}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        if "prepared" in terminal:
            return {"id": job_id, "state": "prepared", "resolved_version": "9.9.9", "notes": {}}
        return {"id": job_id, "state": "applied", "convergence": convergence}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    return runner.invoke(app, ["update"])


def _convergence() -> dict:
    return {
        "post_activation_migrations": {
            "ok": True,
            "from": 1,
            "to": 1,
            "error": None,
            "pass_warnings": [],
        },
        "converged": True,
    }


def test_a_converged_update_exits_0(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_update_with_convergence(monkeypatch, _convergence())
    assert result.exit_code == 0, result.output
    assert "update applied." in result.output


# ── #2660: a slot that cannot re-render ────────────────────────────────────────

_RERR = "slot 'brain' still carries [model].context_size (ADR-0029)"
_RENDER_SLOT = {
    "slot": "brain",
    "render_error": _RERR,
    "diffs": [
        {"key": "render_error", "running": None, "rendered": None, "error": _RERR},
        {"key": "image", "running": "x:0824", "rendered": "x:0826"},
    ],
}


def test_drift_banner_clean_does_not_promise_no_restart(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#3044: the probe ran on the pre-restart API, so zero drift is not a promise."""
    uc._print_drift_banner({"count": 0, "slots": []})
    out = " ".join(capsys.readouterr().out.split())
    assert "no slots need restart" not in out
    assert "next load" in out


def test_drift_banner_shows_render_error(capsys: pytest.CaptureFixture[str]) -> None:
    uc._print_drift_banner({"count": 1, "slots": [_RENDER_SLOT]})
    out = capsys.readouterr().out
    assert "no slots need restart" not in out
    assert "brain" in out
    assert "context_size" in out


def test_auto_restart_image_drift_leaves_render_error_slot_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list = []
    monkeypatch.setattr(uc, "api_post", lambda path, **k: posted.append(k) or {})
    out = uc._auto_restart_image_drift({"count": 1, "slots": [_RENDER_SLOT]})
    assert out == {}
    assert posted == []


def test_restart_slots_flag_does_not_name_render_error_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--restart-slots`` restarts the other drifted slots and reports why the
    render-error slot was left running."""
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    chat = {"slot": "chat", "diffs": [{"key": "--ctx-size", "running": "1", "rendered": "2"}]}
    monkeypatch.setattr(
        uc, "api_get", lambda path, **k: {"count": 2, "slots": [_RENDER_SLOT, chat]}
    )
    posted: dict = {}

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        posted[path] = json
        return {"restarted": ["chat"], "failed": [], "count": 1}

    monkeypatch.setattr(uc, "api_post", fake_post)
    result = runner.invoke(app, ["update", "--restart-slots"])
    assert result.exit_code == 0, result.output
    assert posted["/api/updates/restart-slots"] == {"slots": ["chat"]}
    assert "brain" in result.output
    assert "context_size" in result.output


# ── #2694/#2696: an unassigned model, and a verdict that names a remedy that works ─

_UNASSIGNED = {
    "slot": "brain",
    "model": "hal0-brain-sft-q8-rocmfpx",
    "quant": "ROCmFP8",
    "remedy": "assign a plain GGUF build: `hal0 slot edit brain --model <id>` (e.g. lfm2.5-2.6b)",
}


def test_print_convergence_reports_an_unassigned_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    convergence = _convergence()
    convergence["post_activation_migrations"]["unassigned_models"] = [_UNASSIGNED]
    uc._print_convergence(convergence)
    out = " ".join(capsys.readouterr().out.split())
    assert "slot brain" in out
    assert "hal0-brain-sft-q8-rocmfpx" in out
    assert "ROCmFP8" in out
    assert "hal0 slot edit brain --model <id>" in out
    assert "lfm2.5-2.6b" in out


def test_update_prints_the_unassigned_model(monkeypatch: pytest.MonkeyPatch) -> None:
    convergence = _convergence()
    convergence["post_activation_migrations"]["unassigned_models"] = [_UNASSIGNED]
    result = _run_update_with_convergence(monkeypatch, convergence)
    out = " ".join(result.output.split())
    assert "hal0-brain-sft-q8-rocmfpx" in out
    assert "hal0 slot edit brain --model <id>" in out


_NO_MODEL_ERR = (
    "slot 'brain' has no model assigned ([model].default is empty); assign a plain GGUF "
    "build: `hal0 slot edit brain --model <id>` (e.g. lfm2.5-2.6b)"
)


def _run_update_with_drift(monkeypatch: pytest.MonkeyPatch, slots: list[dict]) -> object:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/slot-drift":
            return {"count": len(slots), "slots": slots}
        if path == "/api/updates/components":
            return {"components": [], "pending": 0}
        return {
            "current": "0.0.0",
            "latest": "9.9.9",
            "channel": "stable",
            "update_available": True,
            "manifest": {},
        }

    def fake_post(path: str, *, json: object = None, **kwargs: object) -> dict:
        if path == "/api/updates/prepare":
            return {"id": "p1", "state": "queued"}
        if path == "/api/updates/commit":
            return {"id": "c1", "state": "queued"}
        return {"restarted": [], "skipped_busy": [], "failed": []}

    def fake_poll(
        job_id: str, *, terminal: tuple = ("applied", "failed"), **kwargs: object
    ) -> dict:
        if "prepared" in terminal:
            return {"id": job_id, "state": "prepared", "resolved_version": "9.9.9", "notes": {}}
        return {"id": job_id, "state": "applied", "convergence": _convergence()}

    monkeypatch.setattr(uc, "api_get", fake_get)
    monkeypatch.setattr(uc, "api_post", fake_post)
    monkeypatch.setattr(uc, "_poll_job", fake_poll)
    return runner.invoke(app, ["update", "--no-restart-slots"])


def _flat(output: str) -> str:
    """The output with Rich panel borders removed and whitespace collapsed."""
    return " ".join(output.replace("\u2502", " ").split())


def test_verdict_does_not_send_a_render_error_slot_to_restart_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2696: `--restart-slots` refuses a render_error slot, so the exit-2
    verdict must name the slot's own remedy instead."""
    brain = {
        "slot": "brain",
        "render_error": _NO_MODEL_ERR,
        "diffs": [
            {"key": "render_error", "running": None, "rendered": None, "error": _NO_MODEL_ERR},
            {"key": "image", "running": "x:0824", "rendered": "x:0826"},
        ],
    }
    result = _run_update_with_drift(monkeypatch, [brain])
    assert result.exit_code == 2, result.output
    out = _flat(result.output)
    assert "restarts are pending" not in out
    assert "Run `hal0 update --restart-slots` once the slot is idle" not in out
    assert "to bounce the drifted slots" not in out
    assert "hal0 slot edit brain --model <id>" in out
    assert "update applied." not in out


def test_verdict_splits_render_error_slots_from_restartable_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brain = {
        "slot": "brain",
        "render_error": _NO_MODEL_ERR,
        "diffs": [{"key": "image", "running": "x:0824", "rendered": "x:0826"}],
    }
    chat = {"slot": "chat", "diffs": [{"key": "image", "running": "x:0824", "rendered": "x:0826"}]}
    result = _run_update_with_drift(monkeypatch, [brain, chat])
    assert result.exit_code == 2, result.output
    out = _flat(result.output)
    assert "restarts are pending: chat still run the old runner image" in out
    assert "restarts are pending: brain" not in out
    assert "hal0 slot edit brain --model <id>" in out


# ── #2661: rollback POST must outlive the server's synchronous pip reinstall ──


class _SlowRollbackServer:
    """Loopback stub answering ``POST /api/updates/rollback`` after ``delay_s``.

    Mirrors the real route: it holds the request open while the prior tree is
    re-pip'd, then answers with the real response shape.
    """

    def __init__(self, delay_s: float) -> None:
        import json as _json
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        payload = _json.dumps(_ROLLBACK_BODY).encode()
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                outer.hits += 1
                time.sleep(delay_s)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass  # client gave up first

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def slow_rollback(monkeypatch: pytest.MonkeyPatch):
    servers: list[_SlowRollbackServer] = []

    def make(delay_s: float) -> _SlowRollbackServer:
        srv = _SlowRollbackServer(delay_s)
        servers.append(srv)
        monkeypatch.setenv("HAL0_API_URL", srv.url)
        monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
        monkeypatch.setattr(uc, "_interactive", lambda: False)
        return srv

    yield make
    for s in servers:
        s.close()


def test_rollback_post_budget_covers_a_slow_reinstall() -> None:
    """The budget must clear the 13 s reinstall seen on a 32-core box (#2661)
    with real headroom for slower hardware, not api_post's 10 s default."""
    assert uc._ROLLBACK_TIMEOUT_S >= 120


def test_rollback_waits_for_slow_server_and_renders_result(
    monkeypatch: pytest.MonkeyPatch, slow_rollback
) -> None:
    """A server that answers after the old 10 s default would have expired
    still gets its result rendered. The old default is simulated by scaling:
    the stub answers in 1.5 s against a 0.5 s api_post default."""
    import hal0.cli._shared as shared

    real_post = shared.api_post
    seen: list[float] = []

    def post_with_small_default(path: str, *, timeout: float = 0.5, **kw: object):
        seen.append(timeout)
        return real_post(path, timeout=timeout, **kw)

    monkeypatch.setattr(uc, "api_post", post_with_small_default)
    monkeypatch.setattr(uc, "_ROLLBACK_TIMEOUT_S", 10.0)
    slow_rollback(1.5)
    result = runner.invoke(app, ["update", "--rollback", "--yes"])
    assert result.exit_code == 0, result.output
    assert seen == [10.0]
    assert "rolled back" in result.output
    assert "1.1.0" in result.output
    assert "systemctl restart hal0-api" in result.output


def test_rollback_timeout_warns_server_may_still_be_rolling_back(
    monkeypatch: pytest.MonkeyPatch, slow_rollback
) -> None:
    """Past the bound: exit non-zero and say the rollback may have finished,
    how to check, and that a second --rollback would flip back (#2661)."""
    monkeypatch.setattr(uc, "_ROLLBACK_TIMEOUT_S", 0.3)
    srv = slow_rollback(1.5)
    result = runner.invoke(app, ["update", "--rollback", "--yes"])
    assert result.exit_code == 1, result.output
    out = " ".join(result.output.split())
    assert "did not respond within" in out
    assert "may still be rolling back" in out
    assert "hal0 update --check" in out
    assert "journalctl -u hal0-api" in out
    assert "current/VERSION" in out
    assert "flip back" in out
    assert srv.hits == 1


def test_component_table_prints_a_note_on_a_converged_row(capsys) -> None:
    printed: list[str] = []
    import hal0.cli.update_commands as m

    orig = m.console.print
    try:
        m.console.print = lambda *a, **k: printed.append(str(a[0]) if a else "")  # type: ignore[method-assign]
        ok = m._print_component_table(
            [_component_row(id="hermes", status="converged", note="Hermes config keys applied")]
        )
    finally:
        m.console.print = orig  # type: ignore[method-assign]
    assert ok is True
    assert any("Hermes config keys applied" in line for line in printed)


def test_update_status_prints_a_component_note_under_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real CLI printer, fed the row hal0-api serves after `hal0 update`."""
    from hal0.system import linger

    note = "Hermes config keys applied; restart hal0-agent@hermes to load agent.system_prompt"
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(linger, "gateway_unit_regen_reason", lambda: None)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            row = _component_row(id="hermes", name="Hermes", status="converged", note=note)
            return {"components": [row], "pending": 0}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "hermes: Hermes config keys applied; restart hal0-agent@hermes" in flat
    assert flat.index("Hermes config keys applied") > flat.index("Components")


# ── #2991: Pi's row is advisory, because `hal0 update` cannot re-pin it ───────

_PI_ADVISORY = ["update-available", "newer-than-pin", "unknown"]


def _pi_row(status: str) -> dict:
    return _component_row(id="pi", name="Pi", status=status, note=f"pi note {status}")


@pytest.mark.parametrize("status", _PI_ADVISORY)
def test_update_status_exits_0_on_a_pi_advisory_row(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/components":
            return {"components": [_pi_row(status)], "pending": 0}
        return {
            "current": "1.0.0",
            "latest": "1.0.0",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", "status"])
    assert result.exit_code == 0, result.output
    assert f"pi note {status}" in result.output


@pytest.mark.parametrize("status", _PI_ADVISORY)
def test_update_exits_0_on_a_pi_advisory_row(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    result = _run_update_with_convergence(
        monkeypatch, {"converged": True}, components=[_pi_row(status)]
    )
    assert result.exit_code == 0, result.output
    assert f"pi note {status}" in result.output
    assert "update applied." in result.output


# #3970: `hal0 update channel set` and `--channel` without --check save the
# channel and say what changed; `--check --channel X` previews X and saves nothing.


def _channel_run(
    monkeypatch: pytest.MonkeyPatch,
    saved: str | None,
    args: list[str],
    *,
    checked: list[str] | None = None,
) -> tuple[str, list[object]]:
    puts: list[object] = []
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_put", lambda path, **k: puts.append(k.get("json")) or {})

    def fake_get(path: str, **kwargs: object) -> dict:
        if path == "/api/updates/channel":
            if saved is None:
                raise uc.CliApiError("older daemon")
            return {"channel": saved}
        if checked is not None:
            checked.append(path)
        previewed = path.partition("?channel=")[2]
        return {
            "current": "1.8.1",
            "latest": "1.8.1",
            "channel": previewed or saved or "stable",
            "configured_channel": saved or "stable",
            # As the route: a preview only when it reads another channel than the saved one.
            "preview": bool(previewed) and previewed != (saved or "stable"),
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", fake_get)
    result = runner.invoke(app, ["update", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split()), puts


def test_channel_with_check_previews_and_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3970 step 2: the pair is a true preview, read from the check endpoint."""
    checked: list[str] = []
    out, puts = _channel_run(
        monkeypatch, "stable", ["--channel", "nightly", "--check"], checked=checked
    )
    assert puts == []
    assert checked == ["/api/updates/check?channel=nightly"]
    assert "preview of the nightly channel" in out
    assert "this box still follows stable" in out
    assert "nothing was saved" in out


def test_channel_set_saves_without_checking_or_updating(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    out, puts = _channel_run(monkeypatch, "stable", ["channel", "set", "nightly"], checked=checked)
    assert puts == [{"channel": "nightly"}]
    assert checked == []
    assert "update channel changed from stable to nightly" in out
    assert "saved" in out


def test_channel_without_check_names_old_and_new(monkeypatch: pytest.MonkeyPatch) -> None:
    out, puts = _channel_run(monkeypatch, "nightly", ["--channel", "stable"])
    # An update follows, so the daemon keeps the replaced hal0.toml (#4442).
    assert puts == [{"channel": "stable", "for_update": True}]
    assert "update channel changed from nightly to stable" in out
    assert "--check only stops" not in out


def test_channel_unchanged_says_already(monkeypatch: pytest.MonkeyPatch) -> None:
    out, _ = _channel_run(monkeypatch, "stable", ["channel", "set", "stable"])
    assert "update channel is already stable" in out
    assert "nothing to save" in out


def test_channel_message_survives_an_unreadable_saved_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, puts = _channel_run(monkeypatch, None, ["channel", "set", "nightly"])
    assert puts == [{"channel": "nightly"}]
    assert "update channel set to nightly" in out


def test_help_says_check_with_channel_is_a_preview() -> None:
    # Read the option definitions, not the rendered help: the rendering wraps
    # and colours the text differently from one terminal to the next.
    params = inspect.signature(uc.update).parameters
    assert "With --check, preview that channel instead: nothing is saved" in (
        params["channel"].default.help
    )
    assert "With --channel, previews that channel and saves nothing" in (
        params["check"].default.help
    )


def test_component_table_counts_a_broken_row_and_skips_the_converge_hint() -> None:
    """A broken component (#4065) fails the status check like a pending one,
    and prints its own repair, not the converge verb that would skip it."""
    printed: list[str] = []
    import hal0.cli.update_commands as m

    orig = m.console.print
    try:
        m.console.print = lambda *a, **k: printed.append(str(a[0]) if a else "")  # type: ignore[method-assign]
        ok = m._print_component_table(
            [
                _component_row(
                    id="hindsight",
                    status="broken",
                    installed=None,
                    error="no usable install was found, but its service is enabled and cannot start",
                    remedy="re-run the installer (`sudo bash install.sh`) to reinstall it",
                )
            ]
        )
    finally:
        m.console.print = orig  # type: ignore[method-assign]
    assert ok is False
    text = "\n".join(printed)
    assert "install.sh" in text
    assert "hal0 update component hindsight" not in text


def test_status_footer_names_the_converge_verbs_only_when_they_help() -> None:
    import hal0.cli.update_commands as m

    broken = _component_row(id="hindsight", status="broken")
    pending = _component_row(id="hermes", status="pending")
    only_broken = m._unconverged_footer([broken])
    assert "hal0 update component" not in only_broken and "repair" in only_broken
    mixed = m._unconverged_footer([broken, pending])
    assert "hal0 update component <id>" in mixed and "broken row" in mixed
    plain = m._unconverged_footer([pending])
    assert "hal0 update component <id>" in plain and "broken" not in plain


def test_a_preview_answered_for_another_channel_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """An API not yet restarted ignores ?channel= and answers like the old route.

    The CLI must not show that answer under the requested channel's name.
    """
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: False)
    monkeypatch.setattr(uc, "_interactive", lambda: False)
    monkeypatch.setattr(uc, "api_put", lambda path, **k: pytest.fail("nothing may be saved"))

    def old_route(path: str, **kwargs: object) -> dict:
        return {
            "current": "1.8.1",
            "latest": "1.8.1",
            "channel": "stable",
            "update_available": False,
            "manifest": {},
        }

    monkeypatch.setattr(uc, "api_get", old_route)
    result = runner.invoke(app, ["update", "--channel", "nightly", "--check"])
    out = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "cannot preview the nightly channel" in out
    assert "systemctl restart hal0-api" in out
    assert "preview of the nightly channel" not in out
    assert "1.8.1" not in out


def test_a_check_of_the_channel_the_box_follows_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    out, puts = _channel_run(monkeypatch, "stable", ["--channel", "stable", "--check"])
    assert puts == []
    assert "stable is the channel this box already follows" in out
    assert "preview of the" not in out
    assert "channel set" not in out


# ── _print_check next-major announcement (#4485) ──────────────────────────────


def test_print_check_says_a_next_major_is_out(capsys: pytest.CaptureFixture) -> None:
    uc._print_check(
        {
            "current": "1.9.0",
            "latest": "1.9.0",
            "channel": "stable",
            "update_available": False,
            "next_major": {"version": "2.0.0", "url": "https://elsewhere.invalid/"},
        }
    )
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "hal0 2.0.0 is out. It is a fresh install, not an update: settings and agents "
        "are not carried over. Your model files are kept."
    ) in out
    # The link is the constant in code, not whatever the payload carried.
    assert "https://hal0.dev/docs/guides/moving-to-2-0/" in out
    assert "elsewhere.invalid" not in out


@pytest.mark.parametrize("value", [None, "2.0.0", {}, {"url": "x"}])
def test_print_check_is_silent_without_a_next_major(
    capsys: pytest.CaptureFixture, value: object
) -> None:
    body = {"current": "1.9.0", "latest": "1.9.0", "channel": "stable", "update_available": False}
    if value is not None:
        body["next_major"] = value
    uc._print_check(body)
    assert "is out" not in capsys.readouterr().out
