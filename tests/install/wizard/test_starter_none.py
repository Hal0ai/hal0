"""The starter chat model has one rung; below it, or unread, no chat model is installed."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from hal0.install.wizard.catalog import Catalog, ModelRow, load_catalog
from hal0.install.wizard.document import Override, effective
from hal0.install.wizard.facts import Disk, Facts, FactsError, load_facts
from hal0.install.wizard.flow import Row, Screen, State, chosen, press, start, view
from hal0.install.wizard.flow_model import gpu_memory_phrase, model_requirement
from hal0.install.wizard.render import render, strip_ansi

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
PLAIN = "GPU memory"
SHARED = "memory the GPU shares with the system"
COMMAND = "hal0 model pull qwen3.8-27b && hal0 slot load agent --model qwen3.8-27b"
CASES = ("fits", "too_small", "unread")
_POOL: dict[str, float | None] = {"fits": 32.0, "too_small": 8.0, "unread": None}


def run(state: State, *keys: str) -> State:
    for k in keys:
        state = press(state, k)
    return state


@pytest.fixture
def qwen_catalog(catalog_path: Path, tmp_path: Path) -> Catalog:
    path = tmp_path / "setup-models.json"
    path.write_text(json.dumps({"version": 1, "model_ladder": [STARTER]}))
    return load_catalog(catalog_path, path)


def facts_for(base: Facts, case: str, memory: str | None) -> Facts:
    return replace(base, gpu_pool_gb=_POOL[case], gpu_memory=memory, ram_gb=None)


def review(catalog: Catalog, facts: Facts) -> tuple[Row, ...]:
    return view(run(start(catalog, facts), "ENTER", "ENTER")).rows


def by_id(rows: tuple[Row, ...]) -> dict[str, Row]:
    return {r.id: r for r in rows}


def model_text(case: str, phrase: str) -> str:
    return {
        "fits": f"Qwen3.8 27B, needs 25 GB of {phrase}",
        "too_small": f"none: this box has less than the 25 GB of {phrase} it needs",
        "unread": "none: hal0 could not read how much GPU memory this box has",
    }[case]


# ----------------------------------------------------------------- the fact


def write(tmp_path: Path, gpu: object) -> Path:
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"version": 1, "gpu": gpu}))
    return path


@pytest.mark.parametrize(
    ("value", "expected"),
    [("shared", "shared"), ("dedicated", "dedicated"), ("odd", None), ("", None), (None, None)],
)
def test_gpu_memory_keeps_the_two_words_and_drops_any_other_string(
    tmp_path: Path, value: object, expected: str | None
) -> None:
    f = load_facts(write(tmp_path, {"memory": value}), disks=[], ram_gb=None)
    assert f.gpu_memory == expected


def test_gpu_memory_absent_is_none(tmp_path: Path) -> None:
    assert load_facts(write(tmp_path, {}), disks=[], ram_gb=None).gpu_memory is None
    assert load_facts(None, disks=[], ram_gb=None).gpu_memory is None


@pytest.mark.parametrize("value", [3, True, ["shared"], {"a": 1}])
def test_a_gpu_memory_that_is_not_text_is_a_bad_facts_file(tmp_path: Path, value: object) -> None:
    with pytest.raises(FactsError, match=r"facts: gpu\.memory has the wrong type"):
        load_facts(write(tmp_path, {"memory": value}), disks=[], ram_gb=None)


# ---------------------------------------------------------------- the phrase


@pytest.mark.parametrize(
    ("memory", "phrase"),
    [("shared", SHARED), ("dedicated", PLAIN), (None, PLAIN)],
)
def test_the_memory_phrase(usable_facts: Facts, memory: str | None, phrase: str) -> None:
    assert gpu_memory_phrase(replace(usable_facts, gpu_memory=memory)) == phrase


# ------------------------------------------------------------ the review


@pytest.mark.parametrize("memory", [None, "dedicated", "shared"])
@pytest.mark.parametrize("case", CASES)
def test_the_review_chat_model_text(
    qwen_catalog: Catalog, usable_facts: Facts, case: str, memory: str | None
) -> None:
    rows = by_id(review(qwen_catalog, facts_for(usable_facts, case, memory)))
    assert rows["model"].detail == model_text(case, SHARED if memory == "shared" else PLAIN)
    ids = [r.id for r in rows.values()]
    assert ids.index("folder") + 1 == ids.index("model")


@pytest.mark.parametrize("case", CASES)
def test_the_add_it_later_row_is_there_only_when_the_figure_is_unread(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    rows = review(qwen_catalog, facts_for(usable_facts, case, None))
    ids = [r.id for r in rows]
    if case != "unread":
        assert "model_later" not in ids
        return
    later = by_id(rows)["model_later"]
    assert (later.label, later.detail) == ("Add it later", COMMAND)
    assert ids.index("model_later") == ids.index("model") + 1


@pytest.mark.parametrize("case", ["too_small", "unread"])
def test_downloads_and_total_leave_the_chat_model_out(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    rows = by_id(review(qwen_catalog, facts_for(usable_facts, case, None)))
    assert rows["downloads"].detail == "no chat model to download"
    assert "total" not in rows


@pytest.mark.parametrize("case", ["too_small", "unread"])
def test_the_other_downloads_stay_when_no_chat_model_comes(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    sized = tuple(
        replace(c, download_gb=3.0) if c.id == "openwebui" else c for c in qwen_catalog.components
    )
    catalog = replace(qwen_catalog, components=sized)
    rows = by_id(review(catalog, facts_for(usable_facts, case, None)))
    assert rows["downloads"].detail == "Chat in your browser (Open WebUI) (3 GB)"
    assert rows["total"].detail.startswith("3 GB")


def test_a_named_model_is_unaffected_by_an_unread_figure(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    given: dict[str, object] = {"models": {"starter": "qwen3.8-27b"}}
    s = start(qwen_catalog, facts_for(usable_facts, "unread", None), given=given)
    rows = by_id(view(run(s, "ENTER", "ENTER")).rows)
    assert rows["model"].detail == "Qwen3.8 27B"
    assert rows["downloads"].detail == "Qwen3.8 27B (18 GB)"
    assert "model_later" not in rows


# --------------------------------------------------------- Customize screen


def models(catalog: Catalog, facts: Facts) -> State:
    return run(start(catalog, facts), "DOWN", "DOWN", "ENTER", "ENTER")


@pytest.mark.parametrize("memory", [None, "shared"])
@pytest.mark.parametrize("case", CASES)
def test_the_picked_for_this_box_row(
    qwen_catalog: Catalog, usable_facts: Facts, case: str, memory: str | None
) -> None:
    v = view(models(qwen_catalog, facts_for(usable_facts, case, memory)))
    assert v.screen is Screen.MODELS
    phrase = SHARED if memory == "shared" else PLAIN
    expected = "Qwen3.8 27B (18 GB)" if case == "fits" else model_text(case, phrase)
    assert by_id(v.rows)["auto"].detail == expected


def test_a_starter_row_is_unavailable_when_the_figure_is_unread(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    v = view(models(qwen_catalog, facts_for(usable_facts, "unread", None)))
    row = by_id(v.rows)["qwen3.8-27b"]
    assert row.state == "unavailable"
    assert row.note == "needs 25 GB of GPU memory; hal0 could not read how much this box has"


def test_the_too_small_reason_uses_the_shared_phrase(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    v = view(models(qwen_catalog, facts_for(usable_facts, "too_small", "shared")))
    row = by_id(v.rows)["qwen3.8-27b"]
    assert row.note == f"needs 25 GB of {SHARED}; this box has 8"


def test_a_ram_requirement_that_cannot_be_checked_stays_open(usable_facts: Facts) -> None:
    row = ModelRow("image", "m", "M", "cpu", 5.0, None, 16.0, False)
    facts = replace(usable_facts, ram_gb=None)
    assert model_requirement(row, facts) == (
        "open",
        "needs 16 GB of memory; could not be checked on this box",
    )


# ------------------------------------------------------- no old wording left


@pytest.mark.parametrize("memory", [None, "shared"])
@pytest.mark.parametrize("case", CASES)
def test_no_screen_says_small_assistant_model(
    qwen_catalog: Catalog, usable_facts: Facts, case: str, memory: str | None
) -> None:
    facts = facts_for(usable_facts, case, memory)
    for rows in (review(qwen_catalog, facts), view(models(qwen_catalog, facts)).rows):
        text = " ".join(f"{r.label} {r.detail} {r.note}" for r in rows)
        assert "small assistant model" not in text
        assert "once hal0 has checked it" not in text
        assert "its size is shown before it downloads" not in text


# ------------------------------------------------- warning, document, fit


def test_the_low_free_space_warning_still_appears(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    facts = replace(facts_for(usable_facts, "fits", None), disks=(Disk("/", 5.0, 500.0),))
    rows = review(qwen_catalog, facts)
    warnings = [r.detail for r in rows if r.id == "warning"]
    assert warnings == ["The model folder has less than the 18 GB this setup downloads."]


def test_the_written_document_does_not_depend_on_the_figure(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    docs = []
    for case in CASES:
        s = run(start(qwen_catalog, facts_for(usable_facts, case, "shared")), "ENTER", "ENTER")
        docs.append(
            effective(
                qwen_catalog,
                chosen=chosen(s),
                saved=None,
                given=None,
                over=[],
                hal0_version="v",
                now="t",
            )
        )
    assert docs[0] == docs[1] == docs[2]


@pytest.mark.parametrize("case", ["fits", "unread"])
def test_the_recommended_review_fits_80_by_24_with_the_longest_texts(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    # A box with an NPU adds rows and does not fit (26 lines); measured in the task report.
    facts = facts_for(usable_facts, case, "shared")
    over = [Override("apps.hermes.terminal_tool", True, "--terminal-tool")]
    v = view(run(start(qwen_catalog, facts, over=over), "ENTER", "ENTER"))
    assert v.screen is Screen.REVIEW
    for plain in (False, True):
        lines = render(v, width=80, plain=plain, color=False)
        assert len(lines) <= 24, (case, plain, len(lines))
        assert all(len(strip_ansi(x)) <= 80 for x in lines)
        if case == "unread":
            assert any("Add it later" in strip_ansi(x) for x in lines)


# ------------------------------------------------------------- the admin key

KEY_CREATED = "created; shown once when the install ends"
KEY_LATER = "not created at install; to add one: sudo hal0 auth reset-key"
KEY_NONE = "not created, as you chose; to add one: sudo hal0 auth reset-key"


def key_row(catalog: Catalog, facts: Facts, **kw: object) -> Row:
    s = run(start(catalog, facts, **kw), "ENTER", "ENTER")  # type: ignore[arg-type]
    return by_id(view(s).rows)["admin_key"]


def write_access(tmp_path: Path, value: object) -> Path:
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"version": 1, "access": {"admin_key_at_install": value}}))
    return path


@pytest.mark.parametrize("value", [True, False, None])
def test_admin_key_at_install_is_read_as_a_boolean(tmp_path: Path, value: bool | None) -> None:
    f = load_facts(write_access(tmp_path, value), disks=[], ram_gb=None)
    assert f.admin_key_at_install is value


def test_admin_key_at_install_absent_is_none(tmp_path: Path) -> None:
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"version": 1}))
    assert load_facts(path, disks=[], ram_gb=None).admin_key_at_install is None
    assert load_facts(None, disks=[], ram_gb=None).admin_key_at_install is None


@pytest.mark.parametrize("value", ["yes", 1, [True]])
def test_a_non_boolean_admin_key_at_install_is_a_bad_facts_file(
    tmp_path: Path, value: object
) -> None:
    with pytest.raises(FactsError, match=r"facts: access\.admin_key_at_install has the wrong type"):
        load_facts(write_access(tmp_path, value), disks=[], ram_gb=None)


def test_the_admin_key_row_says_created_only_when_the_installer_will_create_it(
    catalog: Catalog, usable_facts: Facts
) -> None:
    assert key_row(catalog, replace(usable_facts, admin_key_at_install=True)).detail == KEY_CREATED


@pytest.mark.parametrize("fact", [False, None])
def test_the_admin_key_row_says_how_to_create_one_later_otherwise(
    catalog: Catalog, usable_facts: Facts, fact: bool | None
) -> None:
    row = key_row(catalog, replace(usable_facts, admin_key_at_install=fact))
    assert row.detail == KEY_LATER


@pytest.mark.parametrize("fact", [True, False, None])
def test_the_admin_key_row_for_none_is_not_created(
    catalog: Catalog, usable_facts: Facts, fact: bool | None
) -> None:
    over = [Override("access.admin_key", "none", "--no-admin-key")]
    row = key_row(catalog, replace(usable_facts, admin_key_at_install=fact), over=over)
    assert row.detail == KEY_NONE


@pytest.mark.parametrize("fact", [True, False, None])
def test_the_admin_key_row_on_an_upgrade_is_unchanged(
    catalog: Catalog, usable_facts: Facts, fact: bool | None
) -> None:
    facts = replace(
        usable_facts,
        admin_key_at_install=fact,
        install_state="upgrade",
        install_version="1.9.0",
    )
    saved: dict[str, object] = {"network": {"port": 9000}}
    assert key_row(catalog, facts, saved=saved).detail == "unchanged"


def test_the_written_document_does_not_depend_on_the_admin_key_fact(
    catalog: Catalog, usable_facts: Facts
) -> None:
    docs = []
    for fact in (True, False, None):
        facts = replace(usable_facts, admin_key_at_install=fact)
        s = run(start(catalog, facts), "ENTER", "ENTER")
        docs.append(
            effective(
                catalog,
                chosen=chosen(s),
                saved=None,
                given=None,
                over=[],
                hal0_version="v",
                now="t",
            )
        )
    assert docs[0] == docs[1] == docs[2]


@pytest.mark.parametrize("case", ["fits", "unread"])
def test_the_review_with_the_longer_admin_key_text_fits_80_by_24(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    facts = replace(facts_for(usable_facts, case, "shared"), admin_key_at_install=False)
    v = view(run(start(qwen_catalog, facts), "ENTER", "ENTER"))
    assert by_id(v.rows)["admin_key"].detail == KEY_LATER
    for plain in (False, True):
        lines = render(v, width=80, plain=plain, color=False)
        assert len(lines) <= 24, (case, plain, len(lines))


def test_an_unread_figure_never_uses_the_shared_phrase(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    facts = facts_for(usable_facts, "unread", "shared")
    v = view(models(qwen_catalog, facts))
    assert by_id(v.rows)["qwen3.8-27b"].note == (
        "needs 25 GB of GPU memory; hal0 could not read how much this box has"
    )
    assert (
        by_id(v.rows)["auto"].detail == "none: hal0 could not read how much GPU memory this box has"
    )
    rows = by_id(review(qwen_catalog, facts))
    assert rows["model"].detail == "none: hal0 could not read how much GPU memory this box has"


FIT_CASES = ("fits", "too_small", "unread")


@pytest.mark.parametrize("memory", [None, "shared"])
@pytest.mark.parametrize("key", ["generate", "later", "none"])
@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("case", FIT_CASES)
def test_the_review_fits_80_by_24_on_an_npu_box(
    qwen_catalog: Catalog,
    usable_facts: Facts,
    case: str,
    terminal: bool,
    key: str,
    memory: str | None,
) -> None:
    facts = replace(
        facts_for(usable_facts, case, memory),
        npu_device=True,
        npu_flm_build=True,
        admin_key_at_install=key == "generate",
    )
    over = [Override("apps.hermes.terminal_tool", True, "--terminal-tool")] if terminal else []
    if key == "none":
        over.append(Override("access.admin_key", "none", "--no-admin-key"))
    v = view(run(start(qwen_catalog, facts, over=over), "ENTER", "ENTER"))
    assert v.screen is Screen.REVIEW
    ids = [r.id for r in v.rows]
    assert "npu" not in ids
    assert ("model_later" in ids) is (case == "unread")
    for plain in (False, True):
        lines = render(v, width=80, plain=plain, color=False)
        assert len(lines) <= 24, (case, terminal, key, memory, plain, len(lines))
        coloured = render(v, width=80, plain=plain, color=True)
        assert len(coloured) <= 24
