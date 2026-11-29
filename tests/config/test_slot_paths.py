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


def test_a_symlink_planted_in_the_slots_directory_is_not_followed(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The final path is resolved and compared, so a link inside the directory
    that points elsewhere is refused for a read or a write."""
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "target.toml").write_text("x = 1\n", encoding="utf-8")
    paths.slots_config_dir().mkdir(parents=True, exist_ok=True)
    (paths.slots_config_dir() / "planted.toml").symlink_to(outside / "target.toml")
    data_root = Path(tmp_hal0_home) / "var-lib" / "hal0" / "slots"
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "planted").symlink_to(outside)

    with pytest.raises(Hal0Error) as cfg:
        paths.slot_config_file("planted")
    assert cfg.value.code == "slot.path_outside"
    with pytest.raises(Hal0Error) as data:
        paths.slot_data_dir("planted")
    assert data.value.code == "slot.path_outside"


def test_the_layout_builders_check_the_same_way(tmp_hal0_home: str, tmp_path: Path) -> None:
    from hal0.slots.layout import slot_state_path, slot_toml_path

    base = tmp_path / "slots"
    base.mkdir()
    (base / "linked.toml").symlink_to(tmp_path / "nowhere.toml")
    with pytest.raises(Hal0Error) as exc:
        slot_toml_path(base, "linked")
    assert exc.value.code == "slot.path_outside"
    with pytest.raises(Hal0Error):
        slot_toml_path(base, "../x")
    with pytest.raises(Hal0Error):
        slot_state_path(base, "a/b")
    assert slot_toml_path(base, "ok") == base / "ok.toml"
    assert slot_state_path(base, 9) == base / "9" / "state.json"


def test_a_state_file_link_planted_in_a_slot_directory_is_not_followed(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.slots.layout import slot_state_path

    data_root = Path(tmp_hal0_home) / "var-lib" / "hal0" / "slots"
    (data_root / "s").mkdir(parents=True)
    (data_root / "s" / "state.json").symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(Hal0Error) as exc:
        paths.slot_state_file("s")
    assert exc.value.code == "slot.path_outside"
    with pytest.raises(Hal0Error):
        slot_state_path(data_root, "s")
    assert paths.slot_state_file("plain") == data_root / "plain" / "state.json"
