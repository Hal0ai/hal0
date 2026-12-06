"""``hal0 memory migrate fold-in``: flags, exit codes and output (the work is tested in tests/memory)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from hal0.cli import memory_fold_in_commands as cmd
from hal0.cli.main import app
from hal0.memory import fold_in as fi

runner = CliRunner()


class FakeFoldIn:
    """Records how it was built and answers each entry point with a canned result."""

    built: ClassVar[list[dict[str, Any]]] = []
    plan: ClassVar[dict[str, Any]] = {}
    result: ClassVar[dict[str, Any]] = {}
    error: Exception | None = None

    def __init__(self, _client: Any, **kwargs: Any) -> None:
        FakeFoldIn.built.append(kwargs)

    async def preflight(self) -> dict[str, Any]:
        return FakeFoldIn.plan

    async def run(self) -> dict[str, Any]:
        if FakeFoldIn.error is not None:
            raise FakeFoldIn.error
        return FakeFoldIn.result

    async def resume(self) -> dict[str, Any]:
        return FakeFoldIn.result

    def status(self) -> dict[str, Any]:
        return {
            "journal": None,
            "gate": None,
            "summary": "no fold-in is in progress",
            "archives_needed": ["/var/lib/hal0/backups/memory-fold-in-x-1"],
        }

    def clear_gate(self) -> dict[str, Any]:
        return {"status": "gate_cleared", "run_id": "r1", "phase": "incomplete", "cut_over": False}


class _Client:
    async def aclose(self) -> None:
        return None


@pytest.fixture(autouse=True)
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    monkeypatch.setattr(cmd, "FoldIn", FakeFoldIn)
    monkeypatch.setattr(cmd, "_client", _Client)
    FakeFoldIn.built = []
    FakeFoldIn.plan = {"banks": [], "refusals": [], "warnings": []}
    FakeFoldIn.result = {"folded": ["shared"], "left": [], "banks": [], "targets": {}}
    FakeFoldIn.error = None


def invoke(*args: str):
    return runner.invoke(app, ["memory", "migrate", "fold-in", *args])


def test_a_dry_run_is_the_default_and_passes_the_options_through() -> None:
    out = invoke(
        "--owner", "Claude-Code=laptop", "--map", "hal0-mono=claude-code", "--bank", "x", "--json"
    )
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["applied"] is False
    assert FakeFoldIn.built[0]["owners"] == {"claude-code": "laptop"}
    assert FakeFoldIn.built[0]["maps"] == {"hal0-mono": "claude-code"}
    assert FakeFoldIn.built[0]["only"] == ["x"]
    assert FakeFoldIn.built[0]["allow_exposed_engine"] is False
    assert invoke("--allow-exposed-engine", "--json").exit_code == 0
    assert FakeFoldIn.built[1]["allow_exposed_engine"] is True


def test_skip_and_clear_gate_reach_the_fold_in() -> None:
    out = invoke("--skip", "hal0-mono", "--json")
    assert out.exit_code == 0, out.output
    assert FakeFoldIn.built[0]["skips"] == ["hal0-mono"]
    assert FakeFoldIn.built[0]["forget_skips"] == []
    out = invoke("--forget-skip", "old-bank", "--json")
    assert out.exit_code == 0, out.output
    assert FakeFoldIn.built[1]["forget_skips"] == ["old-bank"]
    out = invoke("--clear-gate")  # built[2]
    assert out.exit_code == 0, out.output
    assert "Memory writes are open again" in out.output
    assert "old layout" in out.output


def test_status_names_the_archives_to_keep() -> None:
    out = invoke("--status")
    assert out.exit_code == 0, out.output
    assert "keep until the cutover" in out.output
    assert "memory-fold-in-x-1" in out.output


def test_a_dry_run_shows_the_config_each_target_gets() -> None:
    FakeFoldIn.plan = {
        "banks": [],
        "refusals": [],
        "warnings": [],
        "target_config": {
            "shared": {
                "target": "hal0:shared",
                "updates": {"retain_strategies": {}, "observations_mission": "m"},
                "sources": {
                    "retain_strategies": {"gitlog": "Hal0::Agents", "survey": "pi-coder"},
                    "observations_mission": "Hal0::Agents",
                },
            },
            "private": {"target": "hal0:private", "updates": {}, "sources": {}},
        },
    }
    out = runner.invoke(
        app, ["memory", "migrate", "fold-in"], env={"COLUMNS": "400"}, catch_exceptions=False
    )
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.split())
    assert "config for hal0:shared: observations_mission from Hal0::Agents" in text
    assert "retain_strategies (gitlog from Hal0::Agents; survey from pi-coder)" in text
    assert "config for hal0:private: nothing to set" in text


def test_a_refused_dry_run_exits_1() -> None:
    FakeFoldIn.plan = {"banks": [], "refusals": [{"code": "x", "message": "no"}], "warnings": []}
    out = invoke()
    assert out.exit_code == 1
    assert "refused: no" in out.output


@pytest.mark.parametrize(
    "args", [["--apply", "--resume"], ["--status", "--resume"], ["--clear-gate", "--apply"]]
)
def test_modes_are_one_at_a_time(args: list[str]) -> None:
    assert invoke(*args).exit_code == 2


@pytest.mark.parametrize("flag", ["--owner", "--map"])
def test_a_pair_without_an_equals_sign_is_a_usage_error(flag: str) -> None:
    assert invoke(flag, "claude-code").exit_code == 2


def test_status_prints_without_an_engine() -> None:
    out = invoke("--status")
    assert out.exit_code == 0
    assert "no fold-in is in progress" in out.output


def test_apply_reports_the_folded_and_left_banks_and_exits_3_without_a_cutover() -> None:
    FakeFoldIn.result = {
        "status": "incomplete",
        "folded": ["shared"],
        "left": ["pi-coder"],
        "pending": ["private__brain"],
        "retry": "sudo hal0 memory migrate fold-in --apply --bank pi-coder --bank private__brain",
        "banks": [{"bank": "pi-coder", "step": "left", "note": "ids taken"}],
        "targets": {"shared": "hal0:shared", "private": "hal0:private"},
        "archive_dir": "/x",
    }
    out = invoke("--apply")
    assert out.exit_code == cmd.INCOMPLETE_EXIT, out.output
    assert "1 bank(s) folded" in out.output
    assert "No cutover" in out.output
    assert "--bank pi-coder --bank private__brain" in out.output
    assert "not in this run: private__brain" in out.output
    assert invoke("--apply", "--json").exit_code == cmd.INCOMPLETE_EXIT


def test_apply_that_cuts_over_exits_0() -> None:
    FakeFoldIn.result = {
        "status": "folded",
        "folded": ["shared"],
        "left": [],
        "banks": [],
        "targets": {"shared": "hal0:shared", "private": "hal0:private"},
        "archive_dir": "/x",
    }
    out = invoke("--apply")
    assert out.exit_code == 0, out.output
    assert "The store is on the two banks" in out.output


def test_a_cutover_lists_the_skipped_banks_and_says_nothing_reads_them() -> None:
    FakeFoldIn.result = {
        "status": "folded",
        "cut_over": True,
        "folded": ["shared"],
        "left": [],
        "banks": [],
        "targets": {"shared": "hal0:shared", "private": "hal0:private"},
        "archive_dir": "/x",
        "skipped": [{"bank": "hal0-mono", "class": "unclassified", "facts": 7, "documents": 2}],
        "skipped_note": fi.SKIPPED_NOTE,
    }
    out = invoke("--apply")
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.replace("│", " ").split())
    assert "hal0-mono: 7 fact(s), 2 document(s)" in text
    assert "nothing reads them after the cutover" in text
    payload = json.loads(invoke("--apply", "--json").output)
    assert payload["skipped"][0] == {
        "bank": "hal0-mono",
        "class": "unclassified",
        "facts": 7,
        "documents": 2,
    }
    assert "nothing reads them" in payload["skipped_note"]


def test_the_dry_run_says_what_it_will_not_carry_and_whether_it_cuts_over() -> None:
    FakeFoldIn.plan = {
        "banks": [
            {
                "bank": "private__hermes",
                "class": "private",
                "agent": "hermes",
                "action": "fold",
                "fold": {
                    "mental_models": {"private": 2, "dropped_private": 1},
                    "unreadable_shared_facts": 0,
                },
            },
            {
                "bank": "Hal0::Agents",
                "class": "coding",
                "action": "fold",
                "fold": {
                    "unreadable_shared_facts": 4,
                    "mixed_owner_documents": [{"document": "d", "owners": ["a", "b"]}],
                },
            },
        ],
        "pending": ["pi-coder"],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.split())
    assert "2 mental model(s) go to the private bank" in text
    assert "1 mental model(s) are not carried" in text
    assert "4 shared fact(s) will be readable by no agent" in text
    assert "the bank will be left" in text
    assert "cutover: not in this run" in text


def test_the_dry_run_names_the_pages_a_pseudo_owner_will_hold() -> None:
    names = [f"Page {i}" for i in range(12)]
    FakeFoldIn.plan = {
        "banks": [
            {
                "bank": "coding-agent::hal0-mono",
                "class": "coding",
                "action": "fold",
                "fold": {"knowledge_pages": {"pseudo_owned": names}},
            }
        ],
        "pending": [],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.split())
    assert "coding-agent::hal0-mono: 12 knowledge page(s) will be filed under a reserved" in text
    assert "Page 0" in text and "Page 9" in text and "Page 10" not in text
    assert "and 2 more" in text
    assert "--owner" in text and "HARNESS=CLIENT" in text


def test_the_dry_run_counts_the_pages_it_carries_empty() -> None:
    FakeFoldIn.plan = {
        "banks": [
            {
                "bank": "Hal0::Agents",
                "class": "coding",
                "action": "fold",
                "fold": {
                    "knowledge_pages": {
                        "content_cleared_tag_project": 5,
                        "content_cleared_unscoped": 0,
                    }
                },
            }
        ],
        "pending": [],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.replace("│", " ").split())
    assert "Hal0::Agents: 5 knowledge page(s) are carried into their project folder empty" in text
    assert "5 from a bank whose project comes from tags, 0 whose old trigger" in text


def test_the_dry_run_and_the_result_count_the_observations_left_to_rebuild() -> None:
    FakeFoldIn.plan = {
        "banks": [
            {
                "bank": "pi-coder",
                "class": "coding",
                "action": "fold",
                "fold": {"observations_to_rebuild": 4},
            }
        ],
        "pending": [],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.replace("│", " ").split())
    assert "pi-coder: about 4 observation(s) rest on documents already in the target" in text
    assert "(observations_to_rebuild)" in text
    FakeFoldIn.result = {
        "status": "folded",
        "folded": ["pi-coder"],
        "left": [],
        "banks": [
            {
                "bank": "pi-coder",
                "step": "folded",
                "report": {"observations_to_rebuild": 4, "facts_requeued_for_rebuild": 3},
            }
        ],
        "targets": {"shared": "hal0:shared", "private": "hal0:private"},
        "archive_dir": "/x",
    }
    out = invoke("--apply")
    assert out.exit_code == 0, out.output
    text = " ".join(out.output.replace("│", " ").split())
    assert "pi-coder: 4 observation(s) were not carried (observations_to_rebuild)" in text
    assert "only for the 3 facts requeued" in text


def test_a_failed_run_says_writes_stay_paused_when_a_journal_is_left(monkeypatch) -> None:
    FakeFoldIn.error = fi.FoldInError("engine gone", resumable=True)
    monkeypatch.setattr(cmd, "interrupted_fold_in", lambda: {"archive_dir": "/x"})
    out = invoke("--apply", "--json")
    assert out.exit_code == 1
    payload = json.loads(out.output)
    assert payload["resume_needed"] is True and payload["error"] == "engine gone"


def test_the_kill_hook_needs_both_variables(monkeypatch) -> None:
    monkeypatch.setenv(cmd.KILL_AT_ENV, "paused")
    assert cmd._kill_hook() is None
    monkeypatch.setenv(cmd.TEST_HOOKS_ENV, "1")
    assert cmd._kill_hook() is not None


def test_the_dry_run_reasons_stay_readable_at_80_columns(monkeypatch) -> None:
    # CT143: piped (no tty) at 80 columns, the action column was squashed to a
    # few characters and its reasons could not be read.
    from rich.console import Console

    monkeypatch.setattr(cmd, "console", Console(width=80))
    reason = (
        "folded by run r-20261112; exported and checked again, and only what the "
        "targets are missing is sent"
    )
    FakeFoldIn.plan = {
        "banks": [
            {
                "bank": "coding-agent::hal0",
                "class": "coding",
                "action": "recheck",
                "reason": reason,
                "counts": {"facts": 12345, "documents": 678},
            },
            {"bank": "hal0:shared", "class": "target", "action": "none", "reason": "a target"},
        ],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    assert out.exit_code == 0, out.output
    assert max(len(line) for line in out.output.splitlines()) <= 80
    text = " ".join(out.output.split())
    assert f"coding-agent::hal0: recheck: {reason}" in text
    assert "hal0:shared: none: a target" in text
    # Too narrow for ten columns: one line per bank, names whole.
    assert "coding-agent::hal0 (coding) recheck: 12345 facts, 678 documents" in text
    assert "…" not in out.output.split("while it runs")[0]


def test_a_wide_console_gets_the_bank_table_with_reasons_under_it(monkeypatch) -> None:
    from rich.console import Console

    monkeypatch.setattr(cmd, "console", Console(width=160))
    FakeFoldIn.plan = {
        "banks": [
            {"bank": "shared", "class": "platform", "action": "fold", "reason": None},
            {"bank": "hal0:shared", "class": "target", "action": "none", "reason": "a target"},
        ],
        "refusals": [],
        "warnings": [],
    }
    out = invoke()
    rows = [line for line in out.output.splitlines() if "hal0:shared" in line and "│" in line]
    assert rows and "a target" not in rows[0]
    assert "hal0:shared: none: a target" in " ".join(out.output.split())


# ── #4312 review: nothing another account chose reaches root's terminal raw ──

_ESC = "\x1b]8;;evil\x07link\x1b[31m"


def _printed(monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any]) -> str:
    import io

    from rich.console import Console

    buf = io.StringIO()
    monkeypatch.setattr(cmd, "console", Console(file=buf, force_terminal=True, width=200))
    cmd._print_plan(plan, applied=False)
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["link out of the home", "link to a directory in the home"])
def test_a_hostile_name_in_a_client_config_refusal_prints_no_escape(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd as _pwd

    home = tmp_path / "me"
    (home / ".hindsight").mkdir(parents=True)
    if kind == "link out of the home":
        target = tmp_path / f"out{_ESC}.json"
        target.write_text("{}")
    else:
        target = home / f"dir{_ESC}"
        target.mkdir()
    (home / ".hindsight" / "coding-agent.json").symlink_to(target)
    monkeypatch.setattr(fi.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(_pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    with pytest.raises(fi.ClientConfigsUnreadable) as caught:
        fi._default_client_configs()
    [(path, why)] = caught.value.unreadable
    assert "\x1b" not in why and "\\x1b" in why  # quoted where the reason is built
    plan = {"refusals": [{"code": "client_configs_unreadable", "message": f"{path}: {why}"}]}
    out = _printed(monkeypatch, plan)
    assert "\x1b]8;;evil" not in out and "link\x1b[31m" not in out


def test_a_warning_or_refusal_line_with_control_characters_is_cleaned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = {
        "warnings": [f"a name {_ESC} here\nrefused: forged"],
        "refusals": [{"code": "x", "message": f"also {_ESC}"}],
    }
    out = _printed(monkeypatch, plan)
    assert "\x1b]8;;evil" not in out and "link\x1b[31m" not in out
    assert "⏎" in out  # the line break is shown, not kept
    assert not any(line.lstrip("│ ").startswith("refused: forged") for line in out.splitlines())


def test_every_plan_printer_cleans_engine_values(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from rich.console import Console

    value = f"engine value {_ESC}\nforged: line"
    plan = {
        "banks": [
            {
                "bank": value,
                "class": value,
                "action": value,
                "reason": value,
                "agent": value,
                "counts": {key: value for key in cmd.COUNT_KEYS},
                "fold": {
                    "private_facts": value,
                    "ownerless_facts": value,
                    "owners": {
                        value: {
                            "owner": value,
                            "source": value,
                            "part": value,
                            "facts": value,
                        }
                    },
                    "projects": {value: value},
                    "mental_models": {"private": value, "dropped_private": value},
                    "unreadable_shared_facts": value,
                    "knowledge_pages": {"pseudo_owned": [value]},
                    "mixed_owner_documents": [{"document": value, "owners": [value]}],
                },
                "earlier": {"state": "left", "run_id": value, "note": value},
            }
        ],
        "layout": {"layout": value, "platform_bank": value},
        "targets": {"shared": value, "private": value},
        "target_config": {
            "shared": {"target": value, "updates": {value: {}}, "sources": {value: value}}
        },
        "owners": {value: value},
        "blocking": [{"bank": value, "reason": value, "fix": value}],
        "pending": [value],
        "warnings": [value],
        "refusals": [{"message": value}],
    }
    buf = io.StringIO()
    monkeypatch.setattr(cmd, "console", Console(file=buf, width=10000))
    cmd._print_plan(plan, applied=False)
    out = buf.getvalue()
    assert "\x1b]8;;evil" not in out
    assert "⏎" in out
    assert not any(line.lstrip("│ ").startswith("forged: line") for line in out.splitlines())


def test_status_printer_cleans_journal_gate_and_ledger_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from rich.console import Console

    buf = io.StringIO()
    monkeypatch.setattr(cmd, "console", Console(file=buf, width=200))
    value = f"engine value {_ESC}\nforged: line"
    cmd._print_status(
        {
            "journal": {
                "run_id": value,
                "phase": value,
                "started_at": value,
                "archive_dir": value,
                "banks": [{"bank": value, "step": value, "note": value}],
                "error": value,
            },
            "journal_source": value,
            "journal_error": value,
            "gate": {"since": value, "reason": value, "run_id": value},
            "private_port": value,
            "ledger": {value: {"state": "left", "run_id": value, "note": value}},
            "ledger_error": value,
            "archives_needed": [value],
            "summary": value,
        }
    )
    out = buf.getvalue()
    assert "\x1b]8;;evil" not in out
    assert "⏎" in out
    assert not any(line.lstrip("│ ").startswith("forged: line") for line in out.splitlines())


def test_apply_progress_and_summary_clean_engine_values(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from rich.console import Console

    buf = io.StringIO()
    monkeypatch.setattr(cmd, "_progress", Console(file=buf, width=10000))
    monkeypatch.setattr(cmd, "console", Console(file=buf, width=10000))
    value = f"engine value {_ESC}\nforged: line"

    async def run(self: FakeFoldIn) -> dict[str, Any]:
        FakeFoldIn.built[-1]["progress"](value)
        return {
            "folded": [value],
            "pending": [value],
            "targets": {"shared": value, "private": value},
            "skipped": [1],
            "skipped_note": value,
            "banks": [{"step": "left", "bank": value, "note": value}],
            "blocking": [{"bank": value, "reason": value, "fix": value}],
            "status": "incomplete",
            "retry": value,
            "archive_dir": value,
        }

    monkeypatch.setattr(FakeFoldIn, "run", run)
    out = invoke("--apply")
    joined = buf.getvalue() + out.output
    assert out.exit_code == cmd.INCOMPLETE_EXIT
    assert "\x1b]8;;evil" not in joined
    assert "⏎" in joined
    assert not any(line.lstrip("│ ").startswith("forged: line") for line in joined.splitlines())


def test_a_file_where_the_config_directory_should_be_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd as _pwd

    home = tmp_path / "me"
    home.mkdir()
    (home / ".hindsight").write_text("not a directory")
    monkeypatch.setattr(fi.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(_pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    with pytest.raises(fi.ClientConfigsUnreadable) as caught:
        fi._default_client_configs()
    [(_path, why)] = caught.value.unreadable
    assert why == f"{home / '.hindsight'} is not a directory; not read"
