"""``uninstall.sh --purge`` removes the runner images the release pins, and only hal0's.

``remove_hal0_images`` removes a tagged image when its repository is under
``ghcr.io/hal0ai/`` (only hal0 publishes there), or when a hal0 container
recorded in this run ran it. These lift that function out of the script and run
it in bash against each pinned ref with a stub ``podman`` on PATH that only logs,
so a runner added to ``manifest.json`` is checked against the rule: hal0's own
image goes, another project's image (the external ``cuda`` and ``halogen``
runners) goes only when a hal0 container ran it, and a person's copy stays.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from hal0.runners.pins import load_runner_pins

_IS_ROOT = os.geteuid() == 0  # read at import: the suite's fixtures fake geteuid later
pytestmark = pytest.mark.skipif(_IS_ROOT, reason="a wrong path could reach the real system as root")

_REPO = Path(__file__).resolve().parents[2]
_UNINSTALL = _REPO / "installer" / "uninstall.sh"
_PINS = load_runner_pins(_REPO / "manifest.json")
_ID = "0123456789ab"


def _function(name: str) -> str:
    text = _UNINSTALL.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    return text[start : text.index("\n}\n", start) + 3]


def _removed(tmp_path: Path, image: str, *, recorded: bool = False) -> list[str]:
    """The `podman rmi` calls for one `images` line ``<image> <id>``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    listing = tmp_path / "images"
    listing.write_text(f"{image} {_ID}\n", encoding="utf-8")
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/bin/bash\n"
        f'echo "podman $*" >> "{calls}"\n'
        f'case "$1" in images) cat "{listing}" ;; esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    podman.chmod(podman.stat().st_mode | stat.S_IEXEC)
    record = (
        f'HAL0_CONTAINER_IMAGE_IDS=("podman:{_ID}")' if recorded else "HAL0_CONTAINER_IMAGE_IDS=()"
    )
    script = tmp_path / "drive.sh"
    script.write_text(
        "#!/bin/bash\nset -uo pipefail\nSOFT_FAILURES=0\n"
        "info() { :; }\nwarn() { :; }\nsoft_fail() { SOFT_FAILURES=$((SOFT_FAILURES + 1)); }\n"
        f"{record}\n"
        f"{_function('is_recorded_hal0_image')}\n{_function('remove_hal0_images')}\n"
        "remove_hal0_images podman\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return [c for c in calls.read_text(encoding="utf-8").splitlines() if c.startswith("podman rmi")]


def _published(key: str) -> str:
    pin = _PINS[key]
    if not pin.tag:
        pytest.skip("unpublished pin")
    return f"{pin.image}:{pin.tag}"  # podman images --format '{{.Repository}}:{{.Tag}}'


@pytest.mark.parametrize(
    "key", sorted(k for k, p in _PINS.items() if p.image.startswith("ghcr.io/hal0ai/"))
)
def test_every_pinned_hal0_runner_image_is_purged(tmp_path: Path, key: str) -> None:
    ref = _published(key)
    assert _removed(tmp_path, ref) == [f"podman rmi {ref}"]


@pytest.mark.parametrize(
    "key", sorted(k for k, p in _PINS.items() if not p.image.startswith("ghcr.io/hal0ai/"))
)
def test_another_projects_pinned_image_goes_only_when_a_hal0_container_ran_it(
    tmp_path: Path, key: str
) -> None:
    ref = _published(key)
    assert _removed(tmp_path / "a", ref) == []
    assert _removed(tmp_path / "b", ref, recorded=True) == [f"podman rmi {ref}"]


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/ggml-org/llama.cpp:server-vulkan",
        "ghcr.io/ggml-org/llama.cpp:server-cuda",
        "ghcr.io/open-webui/open-webui:main",
        "docker.io/library/alpine:latest",
        "ghcr.io/peonist-ai/halogen-flash-server:0.18.22",
        "ghcr.io/hal0ai-fork/hal0-runner-standard:1",
        "docker.io/someone/hal0-toolbox-vulkan:1",
    ],
)
def test_an_operators_own_image_is_kept(tmp_path: Path, image: str) -> None:
    assert _removed(tmp_path, image) == []


def test_the_removal_is_never_forced(tmp_path: Path) -> None:
    calls = _removed(tmp_path, "ghcr.io/open-webui/open-webui:<none>", recorded=True)
    assert calls == [f"podman rmi {_ID}"]  # a digest pull goes by id
    assert 'rmi -f "' not in _UNINSTALL.read_text(encoding="utf-8")
