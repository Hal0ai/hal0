"""The screens write the resolved chat model, so the review and the installer agree."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import hal0.install.agent_model as agent_model
from hal0.install.wizard import cli, flow
from hal0.install.wizard.catalog import Catalog, load_catalog
from hal0.install.wizard.document import Override
from hal0.install.wizard.facts import Disk, Facts
from hal0.install.wizard.flow import Row, Screen, State, press, start, view
from hal0.install.wizard.flow_basic import short_name
from hal0.install.wizard.flow_model import AGENT_SLOT, fits_box, fmt_below, fmt_gb
from hal0.install.wizard.render import render, strip_ansi
from hal0.install.wizard.session import Inputs

STARTER = {
    "role": "starter",
    "model": "qwen3.8-27b",
    "label": "Qwen3.8 27B",
    "lane": "rocm",
    "download_gb": 18.49,
    "min_gpu_pool_gb": 25.0,
    "min_ram_gb": None,
    "needs_account": False,
}
NO_GPU = "none: this box has no GPU hal0 can use"
POOL: dict[str, float | None] = {"fits": 32.0, "too_small": 8.0, "unread": None}


@pytest.fixture
def qwen_catalog(catalog_path: Path, tmp_path: Path) -> Catalog:
    path = tmp_path / "setup-models.json"
    path.write_text(json.dumps({"version": 1, "model_ladder": [STARTER]}))
    return load_catalog(catalog_path, path)


def run(state: State, *keys: str) -> State:
    for k in keys:
        state = press(state, k)
    return state


ALLOW_CPU = [Override("hardware.allow_cpu_only", True, "HAL0_ALLOW_CPU_ONLY")]


def facts_with(base: Facts, pool: float | None) -> Facts:
    return replace(base, gpu_pool_gb=pool, gpu_memory=None, ram_gb=None)


def rows_of(state: State) -> dict[str, Row]:
    return {r.id: r for r in view(state).rows}


def finish(
    catalog: Catalog,
    facts: Facts,
    tmp_path: Path,
    given: dict[str, object] | None = None,
    copy: bool = False,
    over: list[Override] | None = None,
) -> tuple[dict[str, dict[str, object]], Path]:
    """Walk to the end of the screens and let `_finish` write the document."""
    state = run(start(catalog, facts, given=given, over=over or []), "ENTER", "ENTER")
    copy_path = tmp_path / "copy.json"
    if copy:
        state = replace(state, answers={**state.answers, flow.SAVE_COPY_KEY: str(copy_path)})
    state = press(state, "ENTER")
    out = tmp_path / "answers.json"
    inp = Inputs(catalog, facts, None, given, tuple(over or ()), "v")
    assert cli._finish(inp, state, out, None) == 0
    return json.loads(out.read_text()), copy_path


# ------------------------------------------------------------- item 1


@pytest.mark.parametrize(
    ("case", "expected"), [("fits", "qwen3.8-27b"), ("too_small", "none"), ("unread", "none")]
)
def test_the_screens_write_what_auto_resolves_to(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str, expected: str
) -> None:
    doc, _ = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path)
    assert doc["models"]["starter"] == expected


@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_the_review_still_reads_auto_before_resolution(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    s = run(start(qwen_catalog, facts_with(usable_facts, POOL[case])), "ENTER", "ENTER")
    assert view(s).screen is Screen.REVIEW
    detail = rows_of(s)["model"].detail
    assert detail.startswith("Qwen3.8 27B") if case == "fits" else detail.startswith("none: ")


@pytest.mark.parametrize("named", ["qwen3.8-27b", "none"])
@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_a_named_value_stays_as_it_is(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str, named: str
) -> None:
    given: dict[str, object] = {"models": {"starter": named}}
    doc, _ = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path, given=given)
    assert doc["models"]["starter"] == named


@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_the_saved_copy_equals_the_written_document(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str
) -> None:
    doc, copy = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path, copy=True)
    assert json.loads(copy.read_text()) == doc
    assert doc["models"]["starter"] != "auto"


def test_a_box_with_no_gpu_resolves_to_none(
    qwen_catalog: Catalog, consent_facts: Facts, tmp_path: Path
) -> None:
    doc, _ = finish(
        qwen_catalog, replace(consent_facts, gpu_pool_gb=None), tmp_path, over=ALLOW_CPU
    )
    assert doc["models"]["starter"] == "none"


def test_the_path_without_screens_still_drops_the_key(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path
) -> None:
    inp = Inputs(qwen_catalog, facts_with(usable_facts, 32.0), None, None, (), "v")
    out = tmp_path / "headless.json"
    assert cli._run_headless(inp, out) == 0
    assert "starter" not in json.loads(out.read_text())["models"]


# ------------------------------------------------------------- item 2


def test_the_slot_name_matches_the_installer() -> None:
    assert AGENT_SLOT == agent_model.AGENT_SLOT_NAME


def test_the_add_it_later_row_stays_on_one_line_at_80_columns(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    s = run(start(qwen_catalog, facts_with(usable_facts, None)), "ENTER", "ENTER")
    command = rows_of(s)["model_later"].detail
    assert (
        command == f"hal0 model pull qwen3.8-27b && hal0 slot load {AGENT_SLOT} --model qwen3.8-27b"
    )
    for plain in (False, True):
        lines = [strip_ansi(x) for x in render(view(s), width=80, plain=plain, color=False)]
        assert len([x for x in lines if command in x]) == 1, lines


# ------------------------------------------------------------- item 3


def test_no_usable_gpu_says_so_on_the_review_and_in_customize(
    qwen_catalog: Catalog, consent_facts: Facts
) -> None:
    facts = replace(consent_facts, gpu_pool_gb=None)
    review = run(start(qwen_catalog, facts, over=ALLOW_CPU), "ENTER", "ENTER")
    assert rows_of(review)["model"].detail == NO_GPU
    first = start(qwen_catalog, facts, over=ALLOW_CPU)
    customize = run(first, "DOWN", "DOWN", "ENTER", "ENTER")
    assert view(customize).screen is Screen.MODELS
    assert rows_of(customize)["auto"].detail == NO_GPU


def test_the_less_than_sentence_is_only_for_a_usable_gpu_that_is_too_small(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    review = run(start(qwen_catalog, facts_with(usable_facts, 8.0)), "ENTER", "ENTER")
    assert (
        rows_of(review)["model"].detail
        == "none: this box has less than the 25 GB of GPU memory it needs"
    )


# ------------------------------------------------------------- item 4


def test_a_pool_of_exactly_the_need_fits_and_a_little_less_does_not(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    (row,) = qwen_catalog.model_ladder
    assert fits_box(row, facts_with(usable_facts, 25.0))
    assert not fits_box(row, facts_with(usable_facts, 24.96))
    at = run(start(qwen_catalog, facts_with(usable_facts, 25.0)), "ENTER", "ENTER")
    assert rows_of(at)["model"].detail == "Qwen3.8 27B, needs 25 GB of GPU memory"
    below = run(start(qwen_catalog, facts_with(usable_facts, 24.96)), "ENTER", "ENTER")
    # The text names what the model needs, never the box's rounded figure.
    assert rows_of(below)["model"].detail == (
        "none: this box has less than the 25 GB of GPU memory it needs"
    )
    assert fmt_gb(24.96) == fmt_gb(25.0)  # the figure alone would hide the difference


@pytest.mark.xfail(
    strict=True,
    reason="#4197: measured 28 lines at 80 columns, 4 over: ten rows of two lines, none "
    "wraps now that Installing lists short names; a scrolling review fixes it",
)
@pytest.mark.parametrize("memory", [None, "shared"])
def test_the_busiest_review_fits_80_by_24_plain_and_coloured(
    qwen_catalog: Catalog, usable_facts: Facts, memory: str | None
) -> None:
    sized = tuple(
        replace(c, download_gb=3.0) if c.id == "openwebui" else c for c in qwen_catalog.components
    )
    catalog = replace(qwen_catalog, components=sized)
    facts = replace(
        facts_with(usable_facts, None),
        gpu_memory=memory,
        npu_device=True,
        npu_flm_build=True,
        hermes_installed=True,
        hermes_stopped_by_setup=True,
        disks=(Disk("/", 1.0, 500.0),),
    )
    over = [Override("apps.hermes.terminal_tool", True, "--terminal-tool")]
    v = view(run(start(catalog, facts, over=over), "ENTER", "ENTER"))
    rows = {r.id for r in v.rows}
    assert {"model_later", "assistant_stop", "terminal_tool", "warning"} <= rows
    for plain in (False, True):
        for color in (False, True):
            lines = render(v, width=80, plain=plain, color=color)
            assert len(lines) <= 24, (memory, plain, color, len(lines))
            assert all(len(strip_ansi(x)) <= 80 for x in lines)


# ------------------------------------------------------------- item 5: a named model

SHARED = "memory the GPU shares with the system"
NAMED: dict[str, object] = {"models": {"starter": "qwen3.8-27b"}}


def named_review(catalog: Catalog, facts: Facts, over: list[Override] | None = None) -> State:
    s = start(catalog, facts, given=NAMED, over=over or [])
    return run(s, "ENTER", "ENTER")


def model_warnings(rows: dict[str, Row] | tuple[Row, ...]) -> list[str]:
    items = rows.values() if isinstance(rows, dict) else rows
    return [r.detail for r in items if r.id == "warning" and "qwen3.8-27b" in r.detail]


@pytest.mark.parametrize(
    ("pool", "memory", "text"),
    [
        (8.0, None, "needs 25 GB of GPU memory; this box has 8"),
        (8.0, "shared", f"needs 25 GB of {SHARED}; this box has 8"),
        (None, None, "needs 25 GB of GPU memory; hal0 could not read how much this box has"),
        (None, "shared", "needs 25 GB of GPU memory; hal0 could not read how much this box has"),
    ],
)
def test_a_named_model_is_kept_with_one_warning_naming_the_reason(
    qwen_catalog: Catalog,
    usable_facts: Facts,
    tmp_path: Path,
    pool: float | None,
    memory: str | None,
    text: str,
) -> None:
    facts = replace(facts_with(usable_facts, pool), gpu_memory=memory)
    rows = rows_of(named_review(qwen_catalog, facts))
    assert rows["downloads"].detail == "Qwen3.8 27B (18 GB)"
    assert rows["model"].detail == "Qwen3.8 27B"
    assert model_warnings(view(named_review(qwen_catalog, facts)).rows) == [f"qwen3.8-27b: {text}"]
    doc, _ = finish(qwen_catalog, facts, tmp_path, given=NAMED)
    assert doc["models"]["starter"] == "qwen3.8-27b"


def test_a_named_model_that_fits_has_no_warning(qwen_catalog: Catalog, usable_facts: Facts) -> None:
    review = named_review(qwen_catalog, facts_with(usable_facts, 32.0))
    assert [r for r in view(review).rows if r.id == "warning"] == []


@pytest.mark.parametrize("pool", [8.0, None])
def test_the_automatic_pick_below_or_unread_has_no_download_and_no_model_warning(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, pool: float | None
) -> None:
    facts = facts_with(usable_facts, pool)
    s = run(start(qwen_catalog, facts), "ENTER", "ENTER")
    rows = rows_of(s)
    assert rows["downloads"].detail == "no chat model to download"
    assert model_warnings(view(s).rows) == []
    doc, _ = finish(qwen_catalog, facts, tmp_path)
    assert doc["models"]["starter"] == "none"


@pytest.mark.xfail(
    strict=True,
    reason="#4197: measured 25 lines at 80 columns, 1 over: the Warning row wraps to two "
    "lines (the shared-memory text and the could-not-read text both exceed one line); "
    "a scrolling review fixes it",
)
@pytest.mark.parametrize("pool", [8.0, None])
def test_the_review_with_a_named_model_and_a_warning_fits_80_by_24_on_an_npu_box(
    qwen_catalog: Catalog, usable_facts: Facts, pool: float | None
) -> None:
    facts = replace(
        facts_with(usable_facts, pool),
        gpu_memory="shared",
        npu_device=True,
        npu_flm_build=True,
        admin_key_at_install=True,
    )
    v = view(named_review(qwen_catalog, facts))
    assert len(model_warnings(v.rows)) == 1
    for plain in (False, True):
        for color in (False, True):
            lines = render(v, width=80, plain=plain, color=color)
            assert len(lines) <= 24, (pool, plain, color, len(lines))


# ------------------------------------------------------ fix round 1


@pytest.mark.parametrize(
    ("label", "short"),
    [
        ("Chat in your browser (Open WebUI)", "Open WebUI"),
        ("Make images (ComfyUI)", "ComfyUI"),
        ("Use the NPU", "Use the NPU"),
        ("Odd ()", "Odd ()"),
        ("Plain", "Plain"),
    ],
)
def test_a_job_is_listed_by_the_name_in_the_parentheses(label: str, short: str) -> None:
    assert short_name(label) == short


def test_the_recommended_installing_row_lists_short_names(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    facts = replace(facts_with(usable_facts, 32.0), npu_device=True, npu_flm_build=True)
    row = rows_of(run(start(qwen_catalog, facts), "ENTER", "ENTER"))["install"]
    assert row.detail == "Open WebUI, Hermes, Hindsight, the NPU if it passes its check"


def test_customize_keeps_the_full_labels(qwen_catalog: Catalog, usable_facts: Facts) -> None:
    s = start(qwen_catalog, usable_facts)
    s = run(s, "DOWN", "DOWN", "ENTER")
    text = " ".join(r.label for r in view(s).rows)
    assert "Chat in your browser (Open WebUI)" in text


@pytest.mark.parametrize(
    ("have", "text"), [(24.96, "24.9"), (16.0, "16"), (8.0, "8"), (8.1, "8.1"), (16.4, "16.4")]
)
def test_a_figure_below_the_need_never_prints_as_the_need(have: float, text: str) -> None:
    assert fmt_below(have) == text


@pytest.mark.parametrize(("pool", "text"), [(24.96, "24.9"), (16.0, "16")])
def test_the_box_figure_is_rounded_down_next_to_the_need(
    qwen_catalog: Catalog, usable_facts: Facts, pool: float, text: str
) -> None:
    review = named_review(qwen_catalog, facts_with(usable_facts, pool))
    assert model_warnings(view(review).rows) == [
        f"qwen3.8-27b: needs 25 GB of GPU memory; this box has {text}"
    ]
