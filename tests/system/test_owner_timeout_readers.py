"""#4312 review: a stopped owner run is an error the operator sees at every
reader built on ``owner_fs.as_owner``, never "the file is absent"."""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.system import owner_fs


def _stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled(tree, path, fn, *, check=None, timeout=owner_fs.OWNER_WORK_TIMEOUT_S):  # type: ignore[no-untyped-def]
        raise owner_fs.OwnerWorkTimeout(f"work on {path} in {tree} as its owner stopped")

    monkeypatch.setattr(owner_fs, "as_owner", stalled)


def test_read_client_config_raises_instead_of_reading_absent(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.memory.compat_client import read_client_config

    path = tmp_path / ".hindsight" / "coding-agent.json"
    path.parent.mkdir()
    path.write_text("{}")
    _stalls(monkeypatch)
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        read_client_config(path, tmp_path)


def test_mint_and_share_does_not_report_the_section_absent(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.bridge import managed_mint

    def stalled(harness, name):  # type: ignore[no-untyped-def]
        raise owner_fs.OwnerWorkTimeout("stopped")

    monkeypatch.setattr(managed_mint, "_hal0_section", stalled)
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        managed_mint.mint_and_share(
            "codex", "hal0", rotate=False, candidates=[], harness="codex", api_url="http://x"
        )


def test_the_manager_keeps_the_record_when_an_uninstall_stalls(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.agents import manager as mgr_mod

    class _Stalling:
        name = "widget"

        def install(self, *, bearer_token=None) -> None:  # type: ignore[no-untyped-def]
            pass

        def uninstall(self) -> None:
            raise owner_fs.OwnerWorkTimeout("stopped")

        def status(self) -> str:
            return "installed"

    monkeypatch.setattr(mgr_mod, "BUNDLED_AGENTS", (*mgr_mod.BUNDLED_AGENTS, "widget"))
    monkeypatch.setattr(mgr_mod, "_driver_for", lambda name: _Stalling())
    mgr = mgr_mod.AgentManager(
        etc_root=tmp_path / "etc", var_root=tmp_path / "var", state_root=tmp_path / "state"
    )
    rec = mgr.install("widget")
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        mgr.uninstall("widget")
    assert Path(rec.config_path).exists()
