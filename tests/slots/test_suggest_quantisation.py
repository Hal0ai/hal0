"""The quantisation suggestion (#4562): size against the memory pool."""

from __future__ import annotations

import pytest

from hal0.slots.capacity import (
    SUGGEST_Q6_MAX_SHARE,
    SUGGEST_Q8_MAX_SHARE,
    suggest_quantisation,
)

GIB = 1024**3
MIB = 1024**2


def _opts(q8: float, q6: float, q5: float, q4: float) -> list[tuple[str, int]]:
    """Option list from sizes in GiB."""
    return [
        ("Q8_0", int(q8 * GIB)),
        ("Q6_K", int(q6 * GIB)),
        ("Q5_K_M", int(q5 * GIB)),
        ("Q4_K_M", int(q4 * GIB)),
    ]


SMALL = _opts(1.0, 0.8, 0.7, 0.6)
MID = _opts(9.0, 7.0, 6.2, 5.2)
LARGE = _opts(70.0, 54.0, 48.0, 40.0)


def _pool(gib: float, free_share: float = 1.0) -> dict[str, float]:
    return {"gtt_total_mb": gib * 1024, "gtt_free_mb": gib * 1024 * free_share}


@pytest.mark.parametrize(
    ("opts", "pool_gib", "want"),
    [
        (SMALL, 16, "Q8_0"),
        (SMALL, 96, "Q8_0"),
        (MID, 96, "Q6_K"),  # 9 GiB plus KV is over 8% of 96 GiB
        (MID, 128, "Q8_0"),
        (MID, 48, "Q6_K"),
        (MID, 32, "Q5_K_M"),
        (MID, 24, "Q4_K_M"),
        (LARGE, 128, "Q4_K_M"),
        (LARGE, 96, "Q4_K_M"),
    ],
)
def test_ladder_by_pool_size(opts: list[tuple[str, int]], pool_gib: float, want: str) -> None:
    got = suggest_quantisation(opts, **_pool(pool_gib))
    assert got["quant"] == want, got
    assert got["fits_now"] is True
    assert got["reason"]


def test_cutoffs_are_the_starting_values() -> None:
    assert SUGGEST_Q8_MAX_SHARE == 0.08
    assert SUGGEST_Q6_MAX_SHARE == 0.20


def test_q5_is_taken_when_q6_missing() -> None:
    opts = [("Q8_0", 9 * GIB), ("Q5_K_M", 6 * GIB), ("Q4_K_M", 5 * GIB)]
    got = suggest_quantisation(opts, **_pool(48))
    assert got["quant"] == "Q5_K_M"


def test_always_fits_now_when_something_does() -> None:
    # Plenty of pool but little free: the ladder's pick must still fit what is free.
    got = suggest_quantisation(MID, gtt_total_mb=96 * 1024, gtt_free_mb=5.6 * 1024)
    assert got["fits_now"] is True
    assert got["needed_mb"] <= 5.6 * 1024
    assert got["quant"] == "Q4_K_M"


def test_largest_fitting_when_ladder_names_nothing() -> None:
    opts = [("IQ4_XS", 4 * GIB), ("Q3_K_M", 3 * GIB)]
    got = suggest_quantisation(opts, **_pool(64))
    assert got["quant"] == "IQ4_XS"
    assert got["fits_now"] is True


def test_nothing_fits_returns_smallest_and_says_so() -> None:
    got = suggest_quantisation(LARGE, **_pool(16))
    assert got["quant"] == "Q4_K_M"
    assert got["fits_now"] is False
    assert "nothing fits" in got["reason"]


def test_memory_unreadable_gives_no_fit_claim() -> None:
    got = suggest_quantisation(MID, gtt_total_mb=None, gtt_free_mb=None)
    assert got["quant"] == "Q4_K_M"
    assert got["fits_now"] is None


def test_empty_and_junk_options() -> None:
    assert suggest_quantisation([], **_pool(16))["quant"] is None
    assert suggest_quantisation([("", 5), ("Q8_0", 0)], **_pool(16))["quant"] is None


def test_names_are_case_insensitive() -> None:
    got = suggest_quantisation([("q8_0", 1 * GIB)], **_pool(32))
    assert got["quant"] == "Q8_0"
