import json

import pytest

from hal0.memory.hooks_setup import copy_paste_command, hook_config


def test_hook_config_points_at_routes_and_holds_no_secret() -> None:
    cfg = hook_config("claude-code", "http://box:8080/")
    h = cfg["harnesses"]["claude-code"]
    assert h["apiUrl"] == "http://box:8080"
    assert h["sessionPath"] == "/api/memory2/session"
    assert "h0k_" not in json.dumps(cfg)


def test_unknown_kind_refused() -> None:
    with pytest.raises(ValueError):
        hook_config("nope", "http://x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        copy_paste_command("nope")  # type: ignore[arg-type]
