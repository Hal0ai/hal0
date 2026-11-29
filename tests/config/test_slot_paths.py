"""Every path built from a slot name stays inside its slots directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.config import paths
from hal0.errors import Hal0Error


@pytest.mark.parametrize("name", ["chat", "a" * 32, "Not Valid", "fresh\n", "dot.name"])
def test_a_single_path_component_stays_inside(tmp_hal0_home: str, name: str) -> None:
    """Names that break the rule but stay inside still resolve: slots stored under
    them before the rule was enforced must still list and delete."""
    config = paths.slot_config_file(name)
    data = paths.slot_data_dir(name)
    assert config.parent == paths.slots_config_dir()
    assert config.name == f"{name}.toml"
    assert data.parent == Path(tmp_hal0_home) / "var-lib" / "hal0" / "slots"
    assert data.name == name


@pytest.mark.parametrize(
    "name", ["", ".", "..", "../outside", "sub/dir", "/abs", "a/../b", "a\x00b"]
)
def test_anything_that_could_leave_the_directory_is_refused(tmp_hal0_home: str, name: str) -> None:
    with pytest.raises(Hal0Error) as cfg:
        paths.slot_config_file(name)
    assert cfg.value.code == "slot.invalid_name"
    with pytest.raises(Hal0Error) as data:
        paths.slot_data_dir(name)
    assert data.value.code == "slot.invalid_name"


def test_an_id_keyed_slot_stem_resolves(tmp_hal0_home: str) -> None:
    assert paths.slot_config_file(143).name == "143.toml"
    assert paths.slot_data_dir(143).name == "143"
