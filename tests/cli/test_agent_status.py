"""Tests for ``hal0 agent status --json``.

Regression coverage for m4 (live install-validation, 2026-07-19): the
``--json`` flag on ``hal0 agent status`` didn't exist at all, so
``hal0 agent status hermes --json`` raised a Typer/Click UsageError
("No such option: --json") to stderr and left stdout completely empty —
CI/pipe consumers got nothing to parse. The fix adds a real ``--json``
option that mirrors the Rich-table output as a parseable JSON object.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from hal0.cli import agent_commands

runner = CliRunner()


@pytest.fixture
def provision_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the provision-state-file seam at a tmp_path fixture with a
    populated provision.json, so the CLI runs without touching the real
    (root-owned) /var/lib/hal0 tree.
    """
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True)
    state_file = state_dir / "provision.json"
    state_file.write_text(
        json.dumps(
            {
                "hal0_version": "1.2.3",
                "hermes_version": "0.9.0",
                "completed_at": "2026-07-19T00:00:00Z",
                "phases": {
                    "toolchain": {"status": "ok", "at": "2026-07-19T00:00:00Z"},
                    "provision": {"status": "ok", "at": "2026-07-19T00:00:01Z"},
                },
            }
        )
    )
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    return state_file


def test_status_json_produces_parseable_nonempty_json(provision_state: Path) -> None:
    """``--json`` on a known agent emits real JSON on stdout, exit 0.

    This is the direct regression test for m4: previously ``--json`` was
    an unrecognized option and stdout came back empty.
    """
    result = runner.invoke(agent_commands.app, ["status", "hermes", "--json"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() != ""
    payload = json.loads(result.output)
    assert payload["name"] == "hermes"
    assert payload["provisioned"] is True
    assert payload["hal0_version"] == "1.2.3"
    assert payload["hermes_version"] == "0.9.0"
    assert "toolchain" in payload["phases"]


def test_status_json_before_bootstrap_is_still_valid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No provision.json yet → --json still emits a parseable object, not
    the empty-stdout / UsageError regression."""
    missing = tmp_path / "hermes" / "provision.json"
    monkeypatch.setattr(agent_commands, "_agent_provision_state_file", lambda name: missing)

    result = runner.invoke(agent_commands.app, ["status", "hermes", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == {"name": "hermes", "provisioned": False, "phases": {}}


def test_status_non_json_still_renders_table(provision_state: Path) -> None:
    """Sanity: the pre-existing non-json path is untouched by the fix."""
    result = runner.invoke(agent_commands.app, ["status", "hermes"])
    assert result.exit_code == 0, result.output
    assert "bootstrap status" in result.output
    assert "toolchain" in result.output


@pytest.fixture
def warn_provision_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A provision.json with a smoke_tests phase carrying real failures
    (#1793) — the exact shape that used to render as a silent ``ok``."""
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True)
    state_file = state_dir / "provision.json"
    state_file.write_text(
        json.dumps(
            {
                "hal0_version": "1.2.3",
                "hermes_version": "0.9.0",
                "completed_at": "2026-08-09T00:00:00Z",
                "phases": {
                    "toolchain": {"status": "ok", "at": "2026-08-09T00:00:00Z"},
                    "smoke_tests": {
                        "status": "warn",
                        "at": "2026-08-09T00:00:01Z",
                        "failure_count": 1,
                        "skipped_count": 2,
                        "details": {
                            "failures": ["wrapper_ready: wrapper missing"],
                            "skipped": [
                                "chat_completions: skipped: no chat model loaded",
                                "memory_roundtrip: skipped: no chat model loaded",
                            ],
                        },
                    },
                },
            }
        )
    )
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    return state_file


def test_status_json_surfaces_warn_status_and_counts(warn_provision_state: Path) -> None:
    """#1793: a phase with recorded failures must report itself ``warn`` (not
    ``ok``) and the failure/skip counts must be present for CI/pipe
    consumers, not buried only in the (possibly truncated) Detail text."""
    result = runner.invoke(agent_commands.app, ["status", "hermes", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    smoke = payload["phases"]["smoke_tests"]
    assert smoke["status"] == "warn"
    assert smoke["failure_count"] == 1
    assert smoke["skipped_count"] == 2


def test_status_table_surfaces_warn_phase_and_failure_count(
    warn_provision_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same fixture through the Rich-table path: the status column must not
    read ``ok``, and the dedicated Failures column must show the count
    instead of leaving it only in the (possibly truncated) Detail JSON.

    Force a wide console so Rich doesn't wrap the "1 failed 2 skipped" cell
    across lines and break the substring checks below. Pinned on the module
    console itself: Rich fixes a Console's width from COLUMNS at
    construction (module import), so setting COLUMNS here does not reach
    it, and an xdist worker imports with COLUMNS=80 (#2341).
    """
    monkeypatch.setattr(agent_commands, "console", Console(width=200))
    result = runner.invoke(agent_commands.app, ["status", "hermes"])
    assert result.exit_code == 0, result.output
    assert "warn" in result.output
    assert "1 failed" in result.output
    assert "2 skipped" in result.output


def test_status_table_shows_why_a_skip_only_phase_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A smoke phase whose gated probes only skipped (the agent's model slot
    is cold, so the probes were held back rather than cold-load it) reads
    ``ok`` with the skip reasons in Detail — not a truncated JSON blob, and
    never as a pass or a failure."""
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True)
    chat_skip = (
        "chat_completions: skipped: chat model not loaded (slot agent is offline; "
        "skipped so the smoke test does not cold-load it)"
    )
    (state_dir / "provision.json").write_text(
        json.dumps(
            {
                "phases": {
                    "smoke_tests": {
                        "status": "ok",
                        "at": "2026-10-23T00:00:00Z",
                        "skipped_count": 1,
                        "details": {"results": {}, "failures": [], "skipped": [chat_skip]},
                    }
                }
            }
        )
    )
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    monkeypatch.setattr(agent_commands, "console", Console(width=400))
    result = runner.invoke(agent_commands.app, ["status", "hermes"])
    assert result.exit_code == 0, result.output
    assert "1 skipped" in result.output
    assert "failed" not in result.output
    assert chat_skip in result.output
    assert "recorded failures" not in result.output


@pytest.mark.parametrize(
    "entry",
    [
        {"status": "ok", "skipped_count": 1, "details": {"failures": [], "skipped": ["{line}"]}},
        {"status": "warn", "failure_count": 1, "details": {"failures": ["{line}"]}},
        {"status": "fail", "reason": "{line}"},
    ],
    ids=["skip", "failure", "reason"],
)
def test_status_table_prints_square_brackets_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: dict[str, object]
) -> None:
    """Detail text is the provisioner's plain text, not Rich markup: the
    memory gate's "could not read [memory] from hal0.toml" must not lose
    ``[memory]`` to Rich's tag parser."""
    line = (
        "memory_roundtrip: skipped: memory engine's model not loaded (could not read "
        "[memory] from hal0.toml (permission denied); skipped so the smoke test does "
        "not cold-load a slot)"
    )
    phase = json.loads(json.dumps(entry).replace("{line}", line))
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True)
    (state_dir / "provision.json").write_text(json.dumps({"phases": {"smoke_tests": phase}}))
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    monkeypatch.setattr(agent_commands, "console", Console(width=400))
    result = runner.invoke(agent_commands.app, ["status", "hermes"])
    assert result.exit_code == 0, result.output
    assert "could not read [memory] from hal0.toml" in result.output


# ── An installed agent without a provision report (#4079) ───────────────────


def _flat(text: str) -> str:
    """The output with Rich's line wrapping undone."""
    return " ".join(text.split())


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """A real AgentManager on a tmp tree, no provision report, and a driver
    whose live check says installed. Returns a function that seeds an agent."""
    from hal0.agents import manager as mgr_mod

    manager = mgr_mod.AgentManager(
        etc_root=tmp_path / "etc", var_root=tmp_path / "var", state_root=tmp_path / "state"
    )
    monkeypatch.setattr(agent_commands, "_bundled_agent_manager", lambda: manager)
    monkeypatch.setattr(
        agent_commands,
        "_agent_provision_state_file",
        lambda name: tmp_path / "none" / name / "provision.json",
    )

    class _Driver:
        def status(self) -> str:
            return "installed"

    monkeypatch.setattr(mgr_mod, "_driver_for", lambda name: _Driver())

    def seed(name: str) -> None:
        etc = tmp_path / "etc"
        etc.mkdir(parents=True, exist_ok=True)
        (etc / f"{name}.toml").write_text(
            f'[agent]\nname = "{name}"\ninstalled_at = "2026-11-28T10:00:00Z"\n'
        )

    return seed


def test_status_of_an_installed_pi_reports_the_install_record(installed) -> None:  # type: ignore[no-untyped-def]
    installed("pi")
    result = runner.invoke(agent_commands.app, ["status", "pi"])
    assert result.exit_code == 0, result.output
    assert "no provision.json yet" not in _flat(result.output)
    assert "hal0 agent install pi" not in _flat(result.output)
    assert "pi: installed (installed 2026-11-28T10:00:00Z)" in _flat(result.output)
    assert "no provision phases" in _flat(result.output)


def test_status_json_of_an_installed_pi_carries_the_record(installed) -> None:  # type: ignore[no-untyped-def]
    installed("pi")
    result = runner.invoke(agent_commands.app, ["status", "pi", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["provisioned"] is False and payload["phases"] == {}
    assert payload["installed"] is True
    assert payload["install_record"]["name"] == "pi"
    assert payload["install_record"]["status"] == "installed"
    assert payload["install_record"]["installed_at"] == "2026-11-28T10:00:00Z"


def test_status_of_an_installed_hermes_without_a_report_names_reprovision(installed) -> None:  # type: ignore[no-untyped-def]
    installed("hermes")
    result = runner.invoke(agent_commands.app, ["status", "hermes"])
    assert result.exit_code == 0, result.output
    assert "there is no provision report yet" in _flat(result.output)
    assert "sudo hal0 agent reprovision hermes" in _flat(result.output)


def test_status_of_an_agent_that_is_not_installed_is_unchanged(installed) -> None:  # type: ignore[no-untyped-def]
    result = runner.invoke(agent_commands.app, ["status", "pi"])
    assert result.exit_code == 0, result.output
    assert "pi: no provision.json yet (run `hal0 agent install pi` first)." in _flat(result.output)
    result = runner.invoke(agent_commands.app, ["status", "pi", "--json"])
    assert json.loads(result.output) == {"name": "pi", "provisioned": False, "phases": {}}


def test_a_manager_that_cannot_read_falls_back_to_the_old_line(
    installed, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    def boom() -> None:
        raise PermissionError("no")

    monkeypatch.setattr(agent_commands, "_bundled_agent_manager", boom)
    result = runner.invoke(agent_commands.app, ["status", "pi"])
    assert result.exit_code == 0, result.output
    assert "no provision.json yet" in _flat(result.output)


# ── #4275: a provision report of an unexpected shape ─────────────────────────
# The report is written by whichever release last provisioned the box, and a
# phase may stop half-way. `status` renders what the report holds; an
# unexpected shape reads as "unknown" with the phase name, never a traceback.


def _status_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: object, *args: str):  # type: ignore[no-untyped-def]
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True, exist_ok=True)
    text = report if isinstance(report, str) else json.dumps(report)
    (state_dir / "provision.json").write_text(text)
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    monkeypatch.setattr(agent_commands, "console", Console(width=400))
    return runner.invoke(agent_commands.app, ["status", "hermes", *args])


def test_status_renders_skipped_given_as_a_mapping_of_profile_to_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue's shape: profile_mcp_wire reports `skipped` as {profile: reason}."""
    report = {
        "phases": {
            "profile_mcp_wire": {
                "status": "ok",
                "at": "2026-11-29T00:00:00Z",
                "details": {
                    "wired": ["default"],
                    "skipped": {".deleted": "symlinked profile directory", "old": "invalid"},
                },
            }
        }
    }
    result = _status_of(tmp_path, monkeypatch, report)
    assert result.exit_code == 0, result.output
    assert result.exception is None
    assert ".deleted: symlinked profile directory" in result.output
    assert "old: invalid" in result.output


def test_status_counts_more_than_two_mapped_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skipped = {f"p{i}": "invalid" for i in range(4)}
    report = {"phases": {"profile_mcp_wire": {"status": "ok", "details": {"skipped": skipped}}}}
    result = _status_of(tmp_path, monkeypatch, report)
    assert result.exit_code == 0, result.output
    assert "p0: invalid; p1: invalid (+2 more)" in result.output


@pytest.mark.parametrize(
    "entry",
    [
        "a string where an object belongs",
        ["a", "list"],
        None,
        7,
        {"status": ["not", "a", "string"]},
        {"status": "ok", "at": 1732838400},
        {"status": "ok", "failure_count": "three", "skipped_count": [1]},
        {"status": "warn", "details": {"failures": {"probe": "timed out"}}},
        {"status": "warn", "details": {"failures": [1, None, {"x": 1}]}},
        {"status": "ok", "details": {"skipped": 5}},
        {"status": "ok", "details": {"skipped": "one plain reason"}},
        {"status": "ok", "details": ["not", "a", "mapping"]},
        {"status": "fail", "reason": {"code": 3}},
    ],
    ids=[
        "entry-str",
        "entry-list",
        "entry-null",
        "entry-int",
        "status-list",
        "at-int",
        "counts-wrong-type",
        "failures-mapping",
        "failures-non-str",
        "skipped-int",
        "skipped-str",
        "details-list",
        "reason-mapping",
    ],
)
def test_status_never_raises_on_an_unexpected_phase_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: object
) -> None:
    report = {"phases": {"odd_phase": entry, "toolchain": {"status": "ok"}}}
    result = _status_of(tmp_path, monkeypatch, report)
    assert result.exit_code == 0, result.output
    assert result.exception is None
    assert "odd_phase" in result.output
    assert "toolchain" in result.output


@pytest.mark.parametrize("entry", ["text", ["a"], None, 7])
def test_a_phase_that_is_not_an_object_reads_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: object
) -> None:
    result = _status_of(tmp_path, monkeypatch, {"phases": {"odd_phase": entry}})
    assert result.exit_code == 0, result.output
    row = next(line for line in result.output.splitlines() if "odd_phase" in line)
    assert "unknown" in row


def test_a_status_that_is_not_a_string_reads_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _status_of(tmp_path, monkeypatch, {"phases": {"odd_phase": {"status": {"x": 1}}}})
    assert result.exit_code == 0, result.output
    row = next(line for line in result.output.splitlines() if "odd_phase" in line)
    assert "unknown" in row


@pytest.mark.parametrize(
    "report",
    [
        ["not", "an", "object"],
        json.dumps("just text"),
        42,
        {"phases": ["a", "list"]},
        {"phases": "text"},
    ],
    ids=["list", "str", "int", "phases-list", "phases-str"],
)
def test_a_report_that_is_not_the_expected_object_is_named_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: object
) -> None:
    result = _status_of(tmp_path, monkeypatch, report)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert "unknown" in result.output
    assert "Traceback" not in result.output


def test_a_report_that_is_not_json_is_named_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _status_of(tmp_path, monkeypatch, "{ not json")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "could not be read" in result.output


@pytest.mark.parametrize(
    "config_write",
    [
        "text",
        ["a"],
        {"details": "text"},
        {"details": {"terminal_tool": "on", "terminal_tool_reason": ["x"]}},
    ],
    ids=["entry-str", "entry-list", "details-str", "reason-list"],
)
def test_terminal_posture_tolerates_an_unexpected_config_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_write: object
) -> None:
    result = _status_of(tmp_path, monkeypatch, {"phases": {"config_write": config_write}})
    assert result.exit_code == 0, result.output
    assert result.exception is None


@pytest.mark.parametrize(
    "report",
    [["not", "an", "object"], {"phases": ["a"]}],
    ids=["list", "phases-list"],
)
def test_status_json_of_an_unexpected_report_is_still_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: object
) -> None:
    result = _status_of(tmp_path, monkeypatch, report, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["name"] == "hermes"
    assert payload["provisioned"] is True


# The rule is general, not a fix for one key: whatever a phase's details hold,
# under any key, renders as text (#4275).


def _detail_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, details: object) -> str:
    report = {"phases": {"odd_phase": {"status": "ok", "details": details}}}
    result = _status_of(tmp_path, monkeypatch, report)
    assert result.exit_code == 0, result.output
    assert result.exception is None
    return next(line for line in result.output.splitlines() if "odd_phase" in line)


def test_a_name_to_reason_mapping_under_a_key_never_seen_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _detail_row(tmp_path, monkeypatch, {"declined_by_merge": {"work": "kept local edit"}})
    assert "declined_by_merge: work: kept local edit" in row


def test_a_list_under_an_unknown_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _detail_row(tmp_path, monkeypatch, {"wired": ["a", "b", "c"]})
    assert "wired: a; b (+1 more)" in row


def test_an_empty_mapping_under_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _detail_row(tmp_path, monkeypatch, {"skipped": {}, "wired": {}})
    assert "skipped: none" in row
    assert "wired: none" in row


def test_a_mapping_with_values_that_are_not_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _detail_row(tmp_path, monkeypatch, {"skipped": {"a": 3, "b": None, "c": {"deep": 1}}})
    assert "a: 3; b: null (+1 more)" in row
    row = _detail_row(tmp_path, monkeypatch, {"skipped": {"c": {"deep": 1}, "d": [1]}})
    assert "c: unknown; d: unknown" in row


@pytest.mark.parametrize(
    ("details", "expected"),
    [(["x", "y"], "details: x; y"), ("plain", "details: plain"), (5, "details: 5")],
    ids=["list", "str", "int"],
)
def test_details_that_are_not_a_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, details: object, expected: str
) -> None:
    assert expected in _detail_row(tmp_path, monkeypatch, details)


def test_more_details_keys_than_the_bound_get_a_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _detail_row(tmp_path, monkeypatch, {f"k{i}": i for i in range(5)})
    assert "k0: 0; k1: 1; k2: 2 (+2 more)" in row


def test_detail_values_are_printed_as_plain_text_not_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _detail_row(tmp_path, monkeypatch, {"skipped": {"[bold]p[/bold]": "[red]x[/red]"}})
    assert "[bold]p[/bold]: [red]x[/red]" in row


# Every value from the report is printed as plain text; nothing in it is read
# as console markup, even where several values meet on one line (#4275).

_ANSI = __import__("re").compile(r"\x1b\[[0-9;]*m")


def _terminal_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: object):  # type: ignore[no-untyped-def]
    state_dir = tmp_path / "hermes"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "provision.json").write_text(json.dumps(report))
    monkeypatch.setattr(
        agent_commands, "_agent_provision_state_file", lambda name: state_dir / "provision.json"
    )
    monkeypatch.setattr(
        agent_commands,
        "console",
        Console(width=400, force_terminal=True, color_system="truecolor"),
    )
    return runner.invoke(agent_commands.app, ["status", "hermes"])


def test_two_phase_names_that_only_form_a_tag_when_joined_stay_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = "a[link=https://example.invalid/x", "]b"
    report = {"phases": {first: {"status": "warn"}, second: {"status": "warn"}}}
    result = _terminal_status(tmp_path, monkeypatch, report)
    assert result.exception is None, result.output
    assert "\x1b]8;" not in result.output
    plain = _ANSI.sub("", result.output)
    assert f"warn: {first}, {second} recorded failures" in plain


def test_terminal_posture_with_a_closing_tag_split_across_two_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    details = {
        "terminal_tool": "on",
        "terminal_tool_decision": "x[/yellow",
        "terminal_tool_reason": "]",
    }
    report = {"phases": {"config_write": {"status": "ok", "details": details}}}
    result = _terminal_status(tmp_path, monkeypatch, report)
    assert result.exception is None, result.output
    assert "decision=x[/yellow (])" in _ANSI.sub("", result.output)


def test_a_value_ending_in_a_backslash_does_not_reach_the_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    details = {"terminal_tool": "off", "terminal_tool_reason": "why\\"}
    report = {
        "hal0_version": "1.9.0\\",
        "hermes_version": "0.9\\",
        "phases": {"config_write": {"status": "ok", "details": details}},
    }
    result = _terminal_status(tmp_path, monkeypatch, report)
    assert result.exception is None, result.output
    plain = _ANSI.sub("", result.output)
    assert "(why\\)" in plain
    assert "hal0=1.9.0\\ hermes=0.9\\ completed_at=—" in plain


def test_a_value_that_is_only_an_open_bracket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = {"phases": {"[": {"status": "[", "at": "[", "reason": "["}}}
    result = _terminal_status(tmp_path, monkeypatch, report)
    assert result.exception is None, result.output
    row = next(line for line in _ANSI.sub("", result.output).splitlines() if line.count("[") >= 4)
    assert row.count("[") == 4
