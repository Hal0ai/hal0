import pytest

from hal0.errors import BadRequest
from hal0.providers._model_path import resolve_model_path


def test_relative_path_resolves_under_store(tmp_path) -> None:
    assert resolve_model_path("local/model", tmp_path) == str(tmp_path / "local/model")


def test_absolute_path_is_preserved(tmp_path) -> None:
    absolute = "/srv/models/custom"
    assert resolve_model_path(absolute, tmp_path) == absolute


def test_empty_path_is_preserved(tmp_path) -> None:
    assert resolve_model_path("", tmp_path) == ""


def test_symlink_cannot_escape_store(tmp_path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (store / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(BadRequest) as exc_info:
        resolve_model_path("escape/model", store)
    assert exc_info.value.code == "slot.model_path_outside_store"
