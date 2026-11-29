"""The migration step's ``hal0.toml`` read does not trust its directory (#3780).

``install.sh`` runs the config migrations as root while the config directory
is writable by the ``hal0`` account. Every path here is under ``tmp_path``;
the FIFO is opened non-blocking and never written, so a wrong implementation
fails instead of hanging only because the test reads with a bound.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.config.loader import ConfigNotFound, ConfigParseError
from hal0.security import nofollow
from hal0.updater import updater as up


def test_reads_a_regular_file(tmp_path: Path) -> None:
    f = tmp_path / "hal0.toml"
    f.write_text("[meta]\nschema_version = 3\n")
    assert up._read_hal0_toml_no_follow(f) == {"meta": {"schema_version": 3}}


def test_a_planted_link_is_refused_and_its_target_never_read(tmp_path: Path) -> None:
    secret = tmp_path / "outside" / "not-for-hal0.toml"
    secret.parent.mkdir()
    secret.write_text('stolen = "yes"\n')
    link = tmp_path / "etc" / "hal0.toml"
    link.parent.mkdir()
    link.symlink_to(secret)
    with pytest.raises(nofollow.UnsafePathError, match="symlink"):
        up._read_hal0_toml_no_follow(link)


def test_a_fifo_does_not_block_the_update(tmp_path: Path) -> None:
    fifo = tmp_path / "hal0.toml"
    os.mkfifo(fifo)
    with pytest.raises(nofollow.UnsafePathError, match="not a regular file"):
        up._read_hal0_toml_no_follow(fifo)


def test_an_oversized_file_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(up, "_MAX_HAL0_TOML_BYTES", 64)
    f = tmp_path / "hal0.toml"
    f.write_text("# " + "x" * 100 + "\n")
    with pytest.raises(nofollow.UnsafePathError, match="larger than 64"):
        up._read_hal0_toml_no_follow(f)


def test_missing_and_unparsable_keep_the_loaders_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigNotFound):
        up._read_hal0_toml_no_follow(tmp_path / "missing.toml")
    with pytest.raises(ConfigNotFound):
        up._read_hal0_toml_no_follow(tmp_path / "no-dir" / "hal0.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [toml\n")
    with pytest.raises(ConfigParseError):
        up._read_hal0_toml_no_follow(bad)


def test_the_migration_step_uses_it(tmp_path: Path, monkeypatch) -> None:
    """The one caller changed: the config-migration body reads through it."""
    seen: list[Path] = []

    def spy(path: Path):
        seen.append(path)
        return {"meta": {"schema_version": 10**6}}

    monkeypatch.setattr(up, "_read_hal0_toml_no_follow", spy)
    f = tmp_path / "hal0.toml"
    f.write_text("")
    up._run_config_migrations_locked(f, 1)
    assert seen == [f]
