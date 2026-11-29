"""A refused ``.env`` is told apart from one with no key (#4179)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.agents import agent_files as af
from hal0.agents import hermes_api as ha

KEY = "k" * 32


def _refused_env(path: Path, tmp_path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    os.link(path, tmp_path / "second-name")


def test_dotenv_get_raises_for_a_refused_file_and_returns_none_when_absent(
    tmp_path: Path,
) -> None:
    env = tmp_path / "home" / ".env"
    assert af.dotenv_get(env, "API_SERVER_KEY") is None
    assert af.dotenv_refusal(env) is None
    _refused_env(env, tmp_path)
    with pytest.raises(af.RefusedFile):
        af.dotenv_get(env, "API_SERVER_KEY")
    assert af.dotenv_refusal(env) == "more than one link"
    assert ha.api_key_for(ha.DEFAULT_PROFILE, env.parent) is None
    assert ha.env_refusal(ha.DEFAULT_PROFILE, env.parent) == "more than one link"


def test_the_key_repair_skips_a_refused_file_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / "home" / "profiles" / "alpha" / ".env"
    _refused_env(env, tmp_path)
    before = env.read_bytes()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(ha.log, "warning", lambda event, **kw: events.append((event, kw)))
    assert ha._append_env_key(env, KEY) is False
    assert env.read_bytes() == before
    assert events == [
        ("hermes_api.key_skipped", {"path": str(env), "refused": "more than one link"})
    ]


def test_the_root_mirror_names_the_refused_default_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.cli import agent_commands as ac

    home = tmp_path / "home"
    env = home / ".env"
    env.parent.mkdir(parents=True)
    env.write_text("OTHER=1\n", encoding="utf-8")
    os.link(env, tmp_path / "second-name")
    monkeypatch.setattr(ha, "hermes_home", lambda: home)
    printed: list[str] = []
    monkeypatch.setattr(ac.console, "print", lambda msg, *a, **k: printed.append(str(msg)))
    ac._mirror_default_key_as_root()
    assert any(f"skipped {env}" in p and "more than one link" in p for p in printed)


def test_the_doctor_row_says_the_env_was_refused_and_why(tmp_path: Path) -> None:
    from hal0.cli import doctor_all as da

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    (home / ".env").write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    _refused_env(home / "profiles" / "alpha" / ".env", tmp_path)

    c = da.check_hermes_api_upstreams(
        home=home,
        probe=lambda url: 200,
        http_get=lambda url, headers: (200, {"data": [{"id": "x"}]}),
        upstreams_payload=[{"name": "hermes"}, {"name": "hermes.alpha"}],
        slots_payload=None,
        gateway_expected=lambda: True,
    )
    assert c.status == "warn"
    assert "profile alpha:" in c.detail
    assert "is refused, so hal0 reads no key from it (more than one link)" in c.detail
    assert "has no usable API key" not in c.detail


def test_the_key_append_refuses_a_result_over_the_env_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    body = "# padding\n" * ((af.ENV_CAP - 40) // 10)
    env.write_text(body, encoding="utf-8")
    assert len(body) <= af.ENV_CAP
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(ha.log, "warning", lambda event, **kw: events.append((event, kw)))
    assert ha._append_env_key(env, KEY) is False
    assert env.read_text(encoding="utf-8") == body
    assert events == [
        (
            "hermes_api.key_skipped",
            {"path": str(env), "refused": f"the file would be larger than {af.ENV_CAP} bytes"},
        )
    ]


def test_the_control_character_log_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / "profile.env"
    env.write_bytes(b"API_SERVER_KEY=a\x01b\n")
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(af, "_log_once", lambda path, reason: seen.append((str(path), reason)))
    assert af.dotenv_get(env, "API_SERVER_KEY") is None
    assert seen == [(str(env), "API_SERVER_KEY: a control character in the value")]


def test_a_linked_profile_gets_no_lock_and_no_env_and_its_target_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "config.yaml").write_text("model: x\n", encoding="utf-8")
    (home / "profiles" / "linked").symlink_to(target, target_is_directory=True)
    (home / "profiles" / "plain").mkdir()
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    monkeypatch.setattr(ha, "_SKIPPED_PROFILES", set())
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(ha.log, "warning", lambda event, **kw: events.append((event, kw)))
    for _ in range(2):
        written = ha.ensure_profile_keys(home)
    assert "linked" not in written
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before
    assert not (target / ".env").exists() and not (target / ".env.lock").exists()
    skipped = [kw for e, kw in events if kw.get("path") == str(home / "profiles" / "linked")]
    assert skipped == [
        {
            "path": str(home / "profiles" / "linked"),
            "refused": "the profile is a link or not a directory",
        }
    ]
    assert ha.ensure_profile_key("linked", home) is False
    assert {p.name for p in target.iterdir()} == set(before)
