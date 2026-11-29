"""A slot's ``[server].env`` must be a set of plain environment assignments.

Each key must be an environment variable name, matched in full, and no value
may hold a line break or a NUL: the env is rendered into the slot's unit, one
assignment per line. Refused with 400 ``slot.env_invalid`` on every write path
and again when a launch is resolved (a hand-edited slot file included). The
error names the offending keys and never echoes a value.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hal0.config.schema import ServerConfig
from hal0.errors import BadRequest
from hal0.slots.argv import deny_bad_env, env_shape_offenders

GOOD = {"HSA_OVERRIDE_GFX_VERSION": "11.0.0", "_PRIVATE": "a b", "X1": ""}

BAD_KEYS = ["FOO\n", "FOO\r\n", "\nFOO", "FO\nO", "FOO BAR", "1FOO", "FOO=BAR", "FOO-BAR", ""]
BAD_VALUES = ["a\nb", "a\r\nb", "a\rb", "ab\n", "a\x00b"]


def test_plain_env_passes() -> None:
    assert env_shape_offenders(GOOD) == []
    deny_bad_env(GOOD, segment="slot [server].env")
    deny_bad_env(None, segment="slot [server].env")


@pytest.mark.parametrize("key", BAD_KEYS)
def test_a_key_that_is_not_a_variable_name_is_refused(key: str) -> None:
    with pytest.raises(BadRequest) as exc:
        deny_bad_env({key: "x", "OK": "y"}, segment="slot [server].env")
    assert exc.value.code == "slot.env_invalid"
    assert exc.value.details["keys"] == [key]


@pytest.mark.parametrize("value", BAD_VALUES)
def test_a_value_with_a_line_break_or_nul_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(BadRequest) as exc:
        deny_bad_env({"SECRETISH": value}, segment="slot [server].env")
    assert exc.value.code == "slot.env_invalid"
    assert exc.value.details["keys"] == ["SECRETISH"]
    assert value not in exc.value.message
    assert value not in repr(exc.value.details)


@pytest.mark.parametrize("key", ["FOO\n", "FOO BAR", "1FOO"])
def test_the_schema_refuses_the_same_keys(key: str) -> None:
    with pytest.raises(ValidationError):
        ServerConfig(env={key: "x"})


def _payload(env: dict[str, str]) -> dict[str, Any]:
    return {"device": "gpu-rocm", "server": {"env": env}}


@pytest.mark.parametrize("env", [{"FOO\n": "x"}, {"FOO": "a\nb"}])
def test_every_write_guard_refuses_it(env: dict[str, str]) -> None:
    from hal0.slot_config import reject_slot_llama_env, reject_slot_tuning_keys
    from hal0.slots.config_write import guard_slot_write_payload, reconcile_slot_updates

    for check in (
        reject_slot_llama_env,
        reject_slot_tuning_keys,
        guard_slot_write_payload,
        lambda p: reconcile_slot_updates({"name": "s", "port": 8081}, p),
    ):
        with pytest.raises(BadRequest) as exc:
            check(_payload(env))
        assert exc.value.code == "slot.env_invalid"


def _cfg(env: dict[str, str] | None = None) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "name": "chat",
        "port": 18081,
        "type": "llm",
        "device": "gpu-rocm",
        "profile": "chat",
        "model": {"default": "m"},
    }
    if env is not None:
        cfg["server"] = {"env": env}
    return cfg


async def test_slot_manager_create_refuses_it(tmp_hal0_home: str) -> None:
    from hal0.config import paths
    from hal0.slots.manager import SlotManager

    with pytest.raises(BadRequest) as exc:
        await SlotManager().create("chat", _cfg(env={"FOO\n": "x"}))
    assert exc.value.code == "slot.env_invalid"
    assert not (paths.slots_config_dir() / "chat.toml").exists()


async def test_slot_manager_update_config_refuses_it(tmp_hal0_home: str) -> None:
    from hal0.slots.manager import SlotManager

    sm = SlotManager()
    await sm.create("chat", _cfg(env=GOOD))
    with pytest.raises(BadRequest) as exc:
        await sm.update_config("chat", {"server": {"env": {"FOO": "a\nb"}}})
    assert exc.value.code == "slot.env_invalid"
    assert (await sm.get_config("chat"))["server"]["env"] == GOOD


def test_the_launch_refuses_a_hand_edited_env(tmp_hal0_home: str) -> None:
    from hal0.providers.container import _resolve_llama_scalars, resolve_slot_profile

    cfg = _cfg(env={"FOO\n": "x"})
    with pytest.raises(BadRequest) as exc:
        _resolve_llama_scalars(cfg, {"path": "/models/m.gguf"}, resolve_slot_profile(cfg))
    assert exc.value.code == "slot.env_invalid"


def test_the_launch_keeps_plain_env(tmp_hal0_home: str) -> None:
    from hal0.providers.container import _resolve_llama_scalars, resolve_slot_profile

    cfg = _cfg(env=GOOD)
    scalars = _resolve_llama_scalars(cfg, {"path": "/models/m.gguf"}, resolve_slot_profile(cfg))
    assert scalars["server_env"] == GOOD
