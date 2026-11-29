"""agent_files: reads of files the agent account can write (#4179)."""

from __future__ import annotations

import os

import pytest
import yaml

from hal0.agents import agent_files as af


def test_reads_a_regular_file(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("a: 1\n")
    assert af.read_untrusted(p) == b"a: 1\n"
    assert af.read_untrusted_text(p) == "a: 1\n"


def test_missing_file_is_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        af.read_untrusted(tmp_path / "nope.json")
    with pytest.raises(FileNotFoundError):
        af.read_untrusted(tmp_path / "no-dir" / "config.yaml")


def test_refuses_symlink(tmp_path):
    target = tmp_path / "real"
    target.write_text("secret")
    link = tmp_path / ".env"
    link.symlink_to(target)
    with pytest.raises(af.RefusedFile, match="symlink"):
        af.read_untrusted(link)


def test_refuses_hard_link(tmp_path):
    target = tmp_path / "real"
    target.write_text("x")
    link = tmp_path / "config.yaml"
    os.link(target, link)
    with pytest.raises(af.RefusedFile, match="more than one link"):
        af.read_untrusted(link)


def test_refuses_non_regular(tmp_path):
    fifo = tmp_path / "state.json"
    os.mkfifo(fifo)
    with pytest.raises(af.RefusedFile, match="not a regular file"):
        af.read_untrusted(fifo)
    with pytest.raises(af.RefusedFile):
        af.read_untrusted(tmp_path)  # a directory


def test_refuses_symlinked_directory_in_untrusted_parent(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)  # writable by others: nothing in it is followed
    real = tmp_path / "real"
    real.mkdir()
    (real / "config.yaml").write_text("a: 1\n")
    (shared / "home").symlink_to(real)
    # Refused like the file itself would be, so callers handle one type.
    with pytest.raises(af.RefusedFile, match="a directory on the way is a symlink"):
        af.read_untrusted(shared / "home" / "config.yaml")


def test_caps_by_name():
    assert af.cap_for("/x/config.yaml") == 256 * 1024
    assert af.cap_for("/x/.env") == 16 * 1024
    assert af.cap_for("/x/profiles/p/.env") == 16 * 1024
    assert af.cap_for("/x/env-1.json") == 1024 * 1024


def test_env_over_cap_refused(tmp_path):
    p = tmp_path / ".env"
    p.write_bytes(b"A=" + b"x" * (16 * 1024))
    with pytest.raises(af.RefusedFile, match="larger than"):
        af.read_untrusted(p)
    p.write_bytes(b"x" * (16 * 1024))
    assert len(af.read_untrusted(p)) == 16 * 1024


def test_config_over_cap_refused(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_bytes(b"#" * (256 * 1024 + 1))
    with pytest.raises(af.RefusedFile):
        af.read_untrusted(p)


def test_limit_narrows_never_widens(tmp_path):
    p = tmp_path / ".env"
    p.write_bytes(b"x" * 100)
    with pytest.raises(af.RefusedFile):
        af.read_untrusted(p, limit=50)
    big = tmp_path / ".env2.env"
    big.write_bytes(b"x" * (17 * 1024))
    with pytest.raises(af.RefusedFile):
        af.read_untrusted(big, limit=1024 * 1024)


def test_state_file_cap_at_most_one_mib(tmp_path):
    p = tmp_path / "state.json"
    p.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(af.RefusedFile):
        af.read_untrusted(p, limit=8 * 1024 * 1024)


def test_not_utf8_refused(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_bytes(b"\xff\xfe")
    with pytest.raises(af.RefusedFile, match="UTF-8"):
        af.read_untrusted_text(p)


def test_refusal_logged_once(tmp_path, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(af.log, "warning", lambda event, **kw: seen.append((event, kw)))
    af._logged.clear()
    p = tmp_path / "config.yaml"
    p.symlink_to(tmp_path / "elsewhere")
    for _ in range(3):
        with pytest.raises(af.RefusedFile):
            af.read_untrusted(p)
    assert len(seen) == 1
    assert seen[0][0] == "agent_files.refused"


# ── YAML ────────────────────────────────────────────────────────────────────


def test_yaml_plain_mapping():
    assert af.load_yaml("a:\n  b: [1, 2]\n") == {"a": {"b": [1, 2]}}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a: &x 1\nb: *x\n", {"a": 1, "b": 1}),
        ("base: &b {k: 1}\nother:\n  <<: *b\n", {"base": {"k": 1}, "other": {"k": 1}}),
        ("a: &x [1]\n", {"a": [1]}),
    ],
)
def test_yaml_loads_ordinary_anchors_and_aliases(text, expected):
    assert af.load_yaml(text) == expected


def test_yaml_refuses_python_tags():
    with pytest.raises(yaml.YAMLError):
        af.load_yaml("a: !!python/object/apply:os.system ['true']\n")


def test_yaml_refuses_alias_bomb_quickly():
    bomb = "a: &a [x, x, x, x, x, x, x, x, x]\n" + "".join(
        f"{chr(98 + i)}: &{chr(98 + i)} [{', '.join([f'*{chr(97 + i)}'] * 9)}]\n" for i in range(9)
    )
    with pytest.raises(af.UntrustedYAMLError):
        af.load_yaml(bomb)


# ── .env ────────────────────────────────────────────────────────────────────


def test_dotenv_literal_no_expansion():
    env = af.parse_dotenv(
        "A=1\n"
        "export B='two words'\n"
        'C="q\\"x" # comment\n'
        "D=$HOME\n"
        "E=${PATH}\n"
        "F=$(id)\n"
        "G=`id`\n"
        "bad key=1\n"
        "# H=9\n"
        "A=last\n"
    )
    assert env == {
        "A": "last",
        "B": "two words",
        "C": 'q"x',
        "D": "$HOME",
        "E": "${PATH}",
        "F": "$(id)",
        "G": "`id`",
    }


def test_dotenv_get_refused_raises_and_absent_is_none(tmp_path):
    real = tmp_path / "real"
    real.write_text("API_SERVER_KEY=abc\n")
    link = tmp_path / ".env"
    link.symlink_to(real)
    with pytest.raises(af.RefusedFile):
        af.dotenv_get(link, "API_SERVER_KEY")
    assert af.dotenv_refusal(link) == "a symlink"
    assert af.dotenv_get(real, "API_SERVER_KEY") == "abc"
    assert af.dotenv_get(tmp_path / "missing.env", "X") is None


def test_dump_yaml_writes_no_aliases_and_reads_back():
    shared = {"k": [1, 2]}
    data = {"a": shared, "b": shared, "z": 1, "c": 2}
    text = af.dump_yaml(data)
    assert "&" not in text and "*" not in text
    assert list(af.load_yaml(text)) == ["a", "b", "z", "c"]
    assert af.load_yaml(text) == data


def test_dotenv_refuses_a_value_with_a_control_character_but_allows_tab():
    env = af.parse_dotenv("A=ok\nA=bad\x00x\nB=tab\tok\nC=esc\x1b\nD=del\x7f\nE=fine\n")
    assert env == {"B": "tab\tok", "E": "fine"}
    assert af.has_control_char("x\x00") and not af.has_control_char("a\tb")
