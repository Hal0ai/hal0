"""The gateway control client: a fake unix-socket gateway, no restart anywhere."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

from hal0.agents import hermes_gateway_control as ctl


class FakeGateway:
    def __init__(self, home: Path, answers: dict[str, dict]) -> None:
        self.verbs: list[dict] = []
        self.answers = answers
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(home / "gateway.sock"))
        self.sock.listen(4)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                req = json.loads(conn.makefile("rb").readline())
                self.verbs.append(req)
                ans = self.answers.get(req["verb"])
                body = {"ok": ans is not None, "result": ans}
                conn.sendall(json.dumps(body).encode() + b"\n")

    def close(self) -> None:
        self.sock.close()


def test_no_gateway_means_false_and_no_error(tmp_path: Path) -> None:
    assert ctl.serve_new_profile(tmp_path, tmp_path / "profiles" / "p") is False


def test_rescan_then_reload_for_the_profile_home(tmp_path: Path) -> None:
    home = tmp_path
    gw = FakeGateway(
        home, {"rescan-profiles": {"added": ["p"]}, "reload-plugins": {"reloaded": True}}
    )
    try:
        assert ctl.serve_new_profile(home, home / "profiles" / "p") is True
    finally:
        gw.close()
    assert [v["verb"] for v in gw.verbs] == ["rescan-profiles", "reload-plugins"]
    assert gw.verbs[1]["params"] == {"home": str(home / "profiles" / "p")}


def test_a_refusal_is_false(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path, {"rescan-profiles": {}, "reload-plugins": {"reloaded": False}})
    try:
        assert ctl.serve_new_profile(tmp_path, tmp_path / "profiles" / "p") is False
    finally:
        gw.close()


def test_this_module_never_restarts_a_gateway() -> None:
    src = Path(ctl.__file__).read_text()
    assert "systemctl" not in src and "subprocess" not in src


def test_a_linked_socket_or_pointer_is_never_followed(tmp_path: Path) -> None:
    """HERMES_HOME is the agent's to write: a link or a pointer file must not steer hal0."""
    elsewhere = tmp_path / "e"
    elsewhere.mkdir()
    gw = FakeGateway(elsewhere, {"rescan-profiles": {}, "reload-plugins": {"reloaded": True}})
    home = tmp_path / "h"
    home.mkdir()
    try:
        (home / "gateway.sock").symlink_to(elsewhere / "gateway.sock")
        assert ctl.query(home, "rescan-profiles") is None
        (home / "gateway.sock").unlink()
        (home / "gateway.sock.path").write_text(str(elsewhere / "gateway.sock"))
        assert ctl.query(home, "rescan-profiles") is None
        assert ctl.serve_new_profile(home, home / "profiles" / "x") is False
    finally:
        gw.close()
    assert gw.verbs == []
