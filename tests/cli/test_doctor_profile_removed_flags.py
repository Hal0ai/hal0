"""``hal0 doctor all`` row for stored profiles carrying a removed llama-server flag (#4064).

A profile save refuses these flags (#4063), but one stored earlier or edited on
disk still carries them and its slots exit at start. The row reports each one
with the replacement from :data:`hal0.slots.argv.REMOVED_FLAGS`, never rewrites
the file, and never passes on a file or entry it could not read.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.cli import doctor_all as da
from hal0.config import paths
from hal0.slots.argv import REMOVED_FLAGS


def _profiles(tmp_hal0_home: str, body: str) -> Path:
    target = paths.profiles_toml()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return target


def _slot(tmp_hal0_home: str, name: str, profile: str) -> None:
    root = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{name}.toml").write_text(
        f'[slot]\nname = "{name}"\nport = 8081\nprofile = "{profile}"\n', encoding="utf-8"
    )


def test_no_profiles_file_passes(tmp_hal0_home: str) -> None:
    # Seeds alone: a fresh install.
    row = da.check_profile_removed_flags()
    assert row.status == "pass", row.detail


def test_clean_custom_profile_passes(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, '[profile.fast]\nflags = "-lm none -b 512"\n')
    assert da.check_profile_removed_flags().status == "pass"


@pytest.mark.parametrize("flag", sorted(REMOVED_FLAGS))
def test_each_removed_flag_is_named_with_its_replacement(tmp_hal0_home: str, flag: str) -> None:
    _profiles(tmp_hal0_home, f'[profile.old]\nflags = "-b 512 {flag}"\n')
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "'old'" in row.detail
    assert repr(flag) in row.detail
    assert REMOVED_FLAGS[flag] in row.detail


def test_row_names_the_slots_on_the_profile(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, '[profile.old]\nflags = "--no-mmap"\n')
    _slot(tmp_hal0_home, "chat", "old")
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "used by slot chat" in row.detail


def test_row_never_rewrites_the_file(tmp_hal0_home: str) -> None:
    body = '[profile.old]\nflags = "--mlock --no-mmap"\n'
    target = _profiles(tmp_hal0_home, body)
    da.check_profile_removed_flags()
    assert target.read_text(encoding="utf-8") == body


def test_joined_and_underscore_spellings_are_caught(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, '[profile.old]\nflags = "--no_mmap"\n')
    assert da.check_profile_removed_flags().status == "warn"


def test_non_llama_profiles_are_not_held_to_the_table(tmp_hal0_home: str) -> None:
    # As on save: the table says nothing about what FLM or halogen accept.
    _profiles(
        tmp_hal0_home,
        '[profile.npu-old]\nrunner = "flm"\nflags = "--mlock"\n',
    )
    assert da.check_profile_removed_flags().status == "pass"


def test_unparsable_profiles_file_warns_and_never_passes(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, '[profile.old\nflags = "--no-mmap"\n')
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "no profile was checked" in row.detail


def test_profile_key_not_a_table_warns(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, 'profile = "nope"\n')
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "no profile was checked" in row.detail


def test_quarantined_entry_is_named_as_not_checked(tmp_hal0_home: str) -> None:
    _profiles(
        tmp_hal0_home,
        '[profile.good]\nflags = "-b 512"\n[profile.broken]\nctx_size = "big"\n',
    )
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "'broken' (set aside as invalid)" in row.detail


def test_flags_that_are_not_shell_text_are_named_as_not_checked(tmp_hal0_home: str) -> None:
    _profiles(tmp_hal0_home, '[profile.quote]\nflags = "--temp \'0.7"\n')
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "'quote' (flags are not valid shell text)" in row.detail


def test_unreadable_profiles_file_warns_with_the_sudo_hint(tmp_hal0_home: str) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads any file; the not-readable state needs another account")
    target = _profiles(tmp_hal0_home, '[profile.old]\nflags = "--no-mmap"\n')
    target.chmod(0)
    try:
        row = da.check_profile_removed_flags()
    finally:
        target.chmod(0o644)
    assert row.status == "warn"
    assert "sudo hal0 doctor all" in row.detail


def test_findings_and_unchecked_entries_share_one_row(tmp_hal0_home: str) -> None:
    _profiles(
        tmp_hal0_home,
        '[profile.old]\nflags = "--no-mmap"\n[profile.broken]\nctx_size = "big"\n',
    )
    row = da.check_profile_removed_flags()
    assert row.status == "warn"
    assert "'old'" in row.detail and "'broken' (set aside as invalid)" in row.detail
