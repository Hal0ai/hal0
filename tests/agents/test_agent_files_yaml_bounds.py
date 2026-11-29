"""``agent_files.load_yaml``: anchors and aliases load, within a bound (#4179).

The document may hold at most ``YAML_NODE_BUDGET`` nodes counted with
multiplicity and nest at most ``YAML_MAX_DEPTH`` deep; past either, or for a
recursive alias, it raises ``UntrustedYAMLError``. ``dump_yaml`` writes no
anchors or aliases.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from io import StringIO
from pathlib import Path

import pytest
import yaml

from hal0.agents import agent_files as af

# Written by the pinned Hermes (caafe5389ae585ef77387a962aee05b1bcf17029) after
# `hermes config set`: hermes_cli/config.py save_config -> the file backend's
# ruamel round-trip emitter (hermes_yaml.roundtrip_yaml: typ="rt", YAML 1.1
# resolver, indent mapping=2 sequence=4 offset=2, unbounded width). It keeps an
# anchor from the source and emits ``&id001`` for an object it reaches twice.
HERMES_PIN_WRITTEN = """\
model:
  default: hal0/agent
  base_url: http://127.0.0.1:8080/v1
custom_providers: &providers
  - name: hal0
    base_url: http://127.0.0.1:8080/v1
fallback_providers: *providers
agent:
  max_turns: 60
delegation: &id001
  provider: custom
  model: hal0/agent
auxiliary:
  vision: *id001
"""

HAND_EDITED = """\
# my own defaults
defaults: &defaults
  provider: custom
  model: hal0/agent
delegation:
  <<: *defaults
  max_iterations: 20
auxiliary:
  vision:
    <<: *defaults
"""


def _lol(levels: int, fan: int = 9) -> str:
    lines = [f"a0: &a0 [{', '.join(['x'] * fan)}]"]
    for i in range(1, levels + 1):
        lines.append(f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * fan)}]")
    return "\n".join(lines) + "\n"


def test_a_config_written_by_an_older_hal0_loads() -> None:
    shared = {"provider": "custom", "model": "hal0/agent", "args": ["--x", "1"]}
    text = yaml.safe_dump({"delegation": shared, "auxiliary": {"vision": shared}})
    assert "&id001" in text and "*id001" in text
    assert af.load_yaml(text) == {"delegation": shared, "auxiliary": {"vision": shared}}


def test_a_config_written_by_the_pinned_hermes_loads() -> None:
    data = af.load_yaml(HERMES_PIN_WRITTEN)
    assert data["fallback_providers"] == data["custom_providers"]
    assert data["auxiliary"]["vision"] == {"provider": "custom", "model": "hal0/agent"}


def test_the_pinned_hermes_emitter_round_trip_loads() -> None:
    ruamel = pytest.importorskip("ruamel.yaml")
    from ruamel.yaml.resolver import VersionedResolver

    class _Yaml11(VersionedResolver):
        @property
        def processing_version(self) -> tuple[int, int]:
            return (1, 1)

    def roundtrip() -> object:
        y = ruamel.YAML(typ="rt")
        y.width = 2**31 - 1
        y.Resolver = _Yaml11
        y.preserve_quotes = True
        y.allow_unicode = True
        y.default_flow_style = False
        y.indent(mapping=2, sequence=4, offset=2)
        return y

    data = roundtrip().load(HERMES_PIN_WRITTEN)
    data["agent"]["max_turns"] = 90  # `hermes config set agent.max_turns 90`
    out = StringIO()
    roundtrip().dump(data, out)
    assert "*providers" in out.getvalue()
    assert af.load_yaml(out.getvalue())["agent"]["max_turns"] == 90


def test_a_hand_edited_file_with_ordinary_anchors_loads_as_before() -> None:
    assert af.load_yaml(HAND_EDITED) == yaml.safe_load(HAND_EDITED)
    assert af.load_yaml(HAND_EDITED)["delegation"]["max_iterations"] == 20


def test_dump_yaml_writes_no_aliases_and_reads_back() -> None:
    shared = {"a": [1, 2]}
    out = af.dump_yaml({"x": shared, "y": shared})
    assert "&" not in out and "*" not in out
    assert af.load_yaml(out) == {"x": shared, "y": shared}


def test_billion_laughs_is_refused_quickly_in_bounded_memory(tmp_path: Path) -> None:
    script = tmp_path / "lol.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import resource, sys, time
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
            from hal0.agents import agent_files as af
            text = {_lol(9)!r}
            t = time.monotonic()
            try:
                af.load_yaml(text)
            except af.UntrustedYAMLError as exc:
                print("refused", exc, round(time.monotonic() - t, 3))
                sys.exit(0)
            sys.exit(1)
            """
        )
    )
    assert len(_lol(9)) < 1024
    out = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=30, check=False
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith(f"refused more than {af.YAML_NODE_BUDGET} nodes")
    assert float(out.stdout.split()[-1]) < 2.0


def test_an_alias_fan_out_just_over_the_budget_is_refused() -> None:
    # 10 levels of 4 aliases: 4**9 * 4 + ... > 100k nodes, from a tiny file.
    with pytest.raises(af.UntrustedYAMLError, match="nodes"):
        af.load_yaml(_lol(8, fan=5))
    # The same shape under the budget loads.
    assert isinstance(af.load_yaml(_lol(3, fan=5)), dict)


def test_a_deeply_nested_document_is_refused_not_a_recursion_error() -> None:
    limit = sys.getrecursionlimit()
    for depth in (af.YAML_MAX_DEPTH + 1, 50_000):
        text = "[" * depth + "]" * depth
        with pytest.raises(af.UntrustedYAMLError, match="deeper"):
            af.load_yaml(text)
    assert sys.getrecursionlimit() == limit
    ok = "[" * (af.YAML_MAX_DEPTH - 1) + "]" * (af.YAML_MAX_DEPTH - 1)
    assert af.load_yaml(ok) is not None


def test_depth_through_aliases_counts() -> None:
    half = af.YAML_MAX_DEPTH // 2 + 2
    text = "a: &a " + "[" * half + "]" * half + "\nb: " + "[" * half + "*a" + "]" * half + "\n"
    with pytest.raises(af.UntrustedYAMLError, match="deeper"):
        af.load_yaml(text)


def test_a_recursive_alias_is_refused() -> None:
    with pytest.raises(af.UntrustedYAMLError, match="recursive"):
        af.load_yaml("a: &a [1, *a]\n")


def test_the_error_is_a_yaml_error() -> None:
    assert issubclass(af.UntrustedYAMLError, yaml.YAMLError)
    assert af.UntrustedYAMLError in af.REFUSED_ERRORS


def test_overrides_merge_and_approvals_reader_agree_on_anchors(tmp_path: Path) -> None:
    from hal0.agents import hermes_command_approvals as hca
    from hal0.agents import hermes_provision as hp

    overrides = tmp_path / "overrides.yaml"
    overrides.write_text("mode: &m manual\napprovals:\n  mode: *m\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text("agent:\n  max_turns: 60\n", encoding="utf-8")
    hp._merge_config_yaml_layers(config, list_keys={}, overrides_path=overrides)
    merged = af.load_yaml(config.read_text(encoding="utf-8"))
    assert merged["approvals"]["mode"] == "manual"
    assert hca.read_override(overrides) == "manual"
    # Over the budget, both refuse it the same way.
    overrides.write_text(_lol(9), encoding="utf-8")
    assert hca.read_override(overrides) is None
    with pytest.raises(af.UntrustedYAMLError):
        hp._merge_config_yaml_layers(config, list_keys={}, overrides_path=overrides)


# ── expanded size: load and dump ────────────────────────────────────────────


def _big_scalar_aliased(scalar_bytes: int, aliases: int) -> str:
    return f"a: &big {'x' * scalar_bytes}\nrefs: [{', '.join(['*big'] * aliases)}]\n"


def test_one_big_anchored_scalar_aliased_many_times_is_refused_at_load_quickly() -> None:
    text = _big_scalar_aliased(60_000, 1_000)  # the measured shape, about 66 KB
    assert len(text) < af.CONFIG_CAP
    t = time.monotonic()
    with pytest.raises(af.UntrustedYAMLError, match="bytes of values once aliases are expanded"):
        af.load_yaml(text)
    assert time.monotonic() - t < 0.5


def test_an_honest_aliased_file_whose_dump_would_pass_the_cap_is_not_written(
    tmp_path: Path,
) -> None:
    from hal0.agents import hermes_provision as hp

    # Few values, many small nodes: within both load budgets, but written out
    # expanded with indentation and keys it is larger than the cap.
    block = "{" + ", ".join(f"key_{i:04d}: v" for i in range(400)) + "}"
    text = f"base: &b {block}\n" + "".join(f"copy{i}: *b\n" for i in range(60))
    data = af.load_yaml(text)
    with pytest.raises(af.OversizedYAMLError):
        af.dump_yaml(data)
    config = tmp_path / "config.yaml"
    config.write_text(text, encoding="utf-8")
    with pytest.raises(af.OversizedYAMLError):
        hp._merge_config_yaml_layers(config, list_keys={}, overrides_path=tmp_path / "x.yaml")
    assert config.read_text(encoding="utf-8") == text

    from hal0.cli import doctor_all

    check = doctor_all.check_hermes_config_files(hermes_home=tmp_path)
    assert check.status == doctor_all._WARN
    assert f"larger than {af.CONFIG_CAP} bytes" in check.detail


def test_a_file_that_dumps_under_the_cap_round_trips() -> None:
    text = "base: &b {k: 1, l: [1, 2]}\nx: *b\ny: *b\n"
    out = af.dump_yaml(af.load_yaml(text))
    assert af.load_yaml(out) == yaml.safe_load(text)
    assert "*" not in out


def test_the_dump_stops_early() -> None:
    # Few nodes, far over the cap once written: the sink stops the dump early.
    data = {f"r{i}": "x" * 4096 for i in range(500)}  # about 2 MB written out
    t = time.process_time()
    with pytest.raises(af.OversizedYAMLError):
        af.dump_yaml(data)
    assert time.process_time() - t < 2.0


def test_non_ascii_text_near_the_cap_round_trips_under_the_cap() -> None:
    # CJK is 3 bytes a character in UTF-8; escaped (\uXXXX) it would be 6.
    line = "説明" * 40  # 240 bytes
    text = "notes:\n" + "".join(f"  k{i:04d}: {line}\n" for i in range(1030))
    assert af.CONFIG_CAP - 20_000 < len(text.encode("utf-8")) <= af.CONFIG_CAP
    data = af.load_yaml(text)
    out = af.dump_yaml(data)
    assert len(out.encode("utf-8")) <= af.CONFIG_CAP
    assert "\\u" not in out and line in out
    assert af.load_yaml(out) == data


# ── text that is not valid, and characters that do not read back ────────────


def test_a_lone_surrogate_is_refused_at_load_as_not_valid_text() -> None:
    with pytest.raises(af.UntrustedYAMLError, match="not valid text"):
        af.load_yaml('k: "\\ud800"\n')
    assert af.UntrustedYAMLError in af.REFUSED_ERRORS


def test_a_lone_surrogate_in_hal0_built_data_is_refused_at_dump() -> None:
    with pytest.raises(af.UntrustedYAMLError, match="not valid text"):
        af.dump_yaml({"k": "\ud800"})
    with pytest.raises(af.UntrustedYAMLError, match="not valid text"):
        af.dump_yaml({"\udfff": 1})


@pytest.mark.parametrize(
    "data",
    [{"k": "a\x85b"}, {"k": "a\x85  b"}, {"a\x85b": 1}, {"nested": {"x\x85": ["y\x85z"]}}],
    ids=["value", "value with spaces", "key", "nested"],
)
def test_u0085_round_trips_exactly(data: dict) -> None:
    out = af.dump_yaml(data)
    assert af.load_yaml(out) == data
    assert "\x85" not in out  # written escaped, since raw it reads back folded


# ── the loader's one error type ─────────────────────────────────────────────

_UNBUILDABLE = [
    "created: 2024-13-45\n",
    "k: !!bool maybe\n",
    "k: !!int +_\n",
    'k: !!timestamp "x"\n',
    'k: "\\U00110000"\n',
    "k: " + "9" * 4400 + "\n",
    "k: 0x" + "f" * 4400 + "\n",
    "k: 0000-01-01\n",
    "k: 2024-02-30\n",
    "k: 2024-01-01 25:00:00\n",
    "k: 2024-01-01T10:00:00+99:99\n",
    'k: !!int "abc"\n',
    'k: !!float "abc"\n',
    "k: 0x_\n",
    "k: !!int 0b\n",
    "k: !!int 0x\n",
    "k: !!float _\n",
]


@pytest.mark.parametrize("text", _UNBUILDABLE, ids=[t[:28] for t in _UNBUILDABLE])
def test_only_untrusted_yaml_error_comes_out_of_load_and_dump(text: str) -> None:
    try:
        data = af.load_yaml(text)
    except Exception as exc:
        assert type(exc) is af.UntrustedYAMLError, type(exc)
        assert text.strip() not in str(exc)  # never the file's text
        return
    # A value that loads (a long hex int) must not escape as another type when
    # hal0 writes it back either.
    try:
        af.dump_yaml(data)
    except Exception as exc:
        assert isinstance(exc, af.UntrustedYAMLError), type(exc)


@pytest.mark.parametrize(
    "data",
    [{"k": (1, 2)}, "k: !!omap [{a: 1}]\n", "k: !!pairs [{a: 1}]\n"],
    ids=["tuple", "omap", "pairs"],
)
def test_tuples_omap_and_pairs_are_refused_at_dump(data: object) -> None:
    if isinstance(data, str):
        data = af.load_yaml(data)
    with pytest.raises(af.UntrustedYAMLError):
        af.dump_yaml(data)


def test_plain_data_skips_the_read_back_and_mixed_data_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    real = af._reads_back
    monkeypatch.setattr(af, "_reads_back", lambda out, d: calls.append(1) or real(out, d))
    plain = {"a": [1, 2.5, True, None, "text: with # signs"], "b": {"yes": "no"}}
    assert af.load_yaml(af.dump_yaml(plain)) == plain
    assert calls == []
    mixed = {**plain, "c": "a\x85b"}
    out = af.dump_yaml(mixed)
    assert calls and af.load_yaml(out) == mixed
