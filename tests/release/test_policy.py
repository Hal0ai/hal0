"""Unit tests for hal0.release.policy — tag-based release policy derivation.

See task-1-brief.md for the exact parametrize matrix and expected values.
"""

from __future__ import annotations

from dataclasses import asdict

import pytest

from hal0.release.policy import ReleasePolicy, ReleaseTagError


@pytest.mark.parametrize(
    ("tag", "kind", "stage", "targets", "prerelease", "latest", "pypi", "python_version"),
    [
        ("v1.0.0-alpha.0", "preview", "alpha", ("preview",), True, False, False, "1.0.0a0"),
        ("v1.0.0-beta.2", "preview", "beta", ("preview",), True, False, False, "1.0.0b2"),
        ("v1.0.0-rc.1", "preview", "rc", ("preview",), True, False, False, "1.0.0rc1"),
        ("v1.0.0", "stable", None, ("stable", "preview"), False, True, True, "1.0.0"),
        (
            "v1.0.1-nightly.20260721060000",
            "nightly",
            None,
            ("nightly",),
            True,
            False,
            False,
            None,
        ),
    ],
)
def test_policy_matrix(
    tag: str,
    kind: str,
    stage: str | None,
    targets: tuple[str, ...],
    prerelease: bool,
    latest: bool,
    pypi: bool,
    python_version: str | None,
) -> None:
    policy = ReleasePolicy.from_tag(tag)
    assert policy.kind == kind
    assert policy.prerelease_stage == stage
    assert policy.manifest_targets == targets
    assert policy.github_prerelease is prerelease
    assert policy.github_latest is latest
    assert policy.publish_pypi is pypi
    assert policy.python_version == python_version


@pytest.mark.parametrize(
    "tag",
    [
        "1.0.0-alpha.1",
        "v1.0.0-alpha1",
        "v1.0.0-rc1",
        "v1.0.0-preview.1",
        "v1.0",
        "v1.0.0-alpha.-1",
        "v1.0.0-nightly.20260721",
    ],
)
def test_invalid_tags_fail_closed(tag: str) -> None:
    with pytest.raises(ReleaseTagError):
        ReleasePolicy.from_tag(tag)


def test_github_outputs_are_strings() -> None:
    outputs = ReleasePolicy.from_tag("v1.0.0-alpha.1").to_github_outputs()
    assert outputs == {
        "tag": "v1.0.0-alpha.1",
        "version": "1.0.0-alpha.1",
        "python_version": "1.0.0a1",
        "base_version": "1.0.0",
        "kind": "preview",
        "prerelease_stage": "alpha",
        "manifest_targets": "preview",
        "github_prerelease": "true",
        "github_latest": "false",
        "publish_pypi": "false",
        "retain": "true",
    }


# ── older-line patches (#4224) ───────────────────────────────────────────────


def test_older_line_final_moves_no_pointer() -> None:
    policy = ReleasePolicy.from_tag("v1.8.5", newest_final="1.9.0")
    assert policy.manifest_targets == ()
    assert policy.github_latest is False
    assert policy.github_prerelease is False
    assert policy.publish_pypi is True
    assert policy.kind == "stable"
    assert policy.retain is True


@pytest.mark.parametrize(
    ("tag", "newest"),
    [("v1.9.1", "1.9.0"), ("v1.9.0", "1.9.0"), ("v1.10.0", "1.9.3"), ("v1.9.0", "v1.9.0")],
)
def test_final_at_or_above_newest_behaves_as_today(tag: str, newest: str) -> None:
    policy = ReleasePolicy.from_tag(tag, newest_final=newest)
    assert policy == ReleasePolicy.from_tag(tag)
    assert policy.manifest_targets == ("stable", "preview")
    assert policy.github_latest is True


def test_version_comparison_is_numeric_not_textual() -> None:
    assert ReleasePolicy.from_tag("v1.9.4", newest_final="1.10.0").manifest_targets == ()
    assert ReleasePolicy.from_tag("v1.10.0", newest_final="1.9.3").github_latest is True


def test_newest_final_none_is_identical_to_not_passing_it() -> None:
    assert asdict(ReleasePolicy.from_tag("v1.0.0", newest_final=None)) == asdict(
        ReleasePolicy.from_tag("v1.0.0")
    )


@pytest.mark.parametrize("tag", ["v1.0.0-rc.1", "v1.0.0-alpha.0", "v1.0.1-nightly.20260721060000"])
def test_previews_and_nightlies_ignore_newest_final(tag: str) -> None:
    assert asdict(ReleasePolicy.from_tag(tag, newest_final="9.9.9")) == asdict(
        ReleasePolicy.from_tag(tag)
    )


@pytest.mark.parametrize("bad", ["", "1.9", "v1.9.0-rc.1", "latest", "1.9.0.1", "vv1.9.0"])
def test_malformed_newest_final_is_rejected(bad: str) -> None:
    with pytest.raises(ReleaseTagError):
        ReleasePolicy.from_tag("v1.9.0", newest_final=bad)


def test_cli_newest_final_older_line(capsys: pytest.CaptureFixture[str]) -> None:
    from hal0.release import policy as mod

    argv = ["policy", "v1.8.5", "--format", "github", "--newest-final", "1.9.0"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sys.argv", argv)
        mod._main()
    lines = capsys.readouterr().out.splitlines()
    assert "manifest_targets=" in lines
    assert "github_latest=false" in lines
    assert "publish_pypi=true" in lines


def test_newest_final_from_picks_highest_final() -> None:
    from hal0.release.policy import newest_final_from

    tags = ["v1.9.0", "v1.10.0", "v1.10.1-rc.1", "v2.0.0-nightly.20260721060000", "junk", "v1.9.9"]
    assert newest_final_from(tags) == "1.10.0"
    assert newest_final_from(["v1.0.0-rc.1", "x"]) is None
    assert newest_final_from([]) is None
