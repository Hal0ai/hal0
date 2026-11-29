"""Planted examples for the HERMES_HOME path-IO scan (#4179).

Each example is either CAUGHT, with the exact ``(function, op)`` hits the scan
reports, or a documented KNOWN MISS, with the reason the scan cannot see it.
This file is the list of what the scan catches and what it does not.
"""

from __future__ import annotations

import textwrap

import pytest

from ._home_io_scan import scan_source


def _hits(src: str) -> list[tuple[str, str]]:
    return [(fn, op) for fn, _line, op in scan_source(textwrap.dedent(src))]


CAUGHT: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "Path.read_text on a path built from hermes_home",
        """
        def f(hermes_home):
            cfg = hermes_home / "config.yaml"
            return cfg.read_text()
        """,
        [("f", "read_text")],
    ),
    (
        "open() on a path with the .hermes literal",
        """
        def f():
            with open("/var/lib/hal0/.hermes/.env") as fh:
                return fh.read()
        """,
        [("f", "open")],
    ),
    (
        "HERMES_HOME literal",
        """
        import os
        def f():
            return os.environ["HERMES_HOME"] + "/x"
        def g():
            p = os.environ["HERMES_HOME"]
            return os.listdir(p)
        """,
        [("g", "os.listdir")],
    ),
    *[
        (
            f"Path.{op}",
            f"""
            def f(hermes_home):
                p = hermes_home / "x"
                return p.{op}({arg})
            """,
            [("f", op)],
        )
        for op, arg in [
            ("exists", ""),
            ("is_file", ""),
            ("stat", ""),
            ("glob", '"*.yaml"'),
            ("iterdir", ""),
            ("unlink", ""),
            ("mkdir", ""),
            ("rename", '"y"'),
            ("replace", '"y"'),
            ("touch", ""),
            ("write_text", '"x"'),
            ("write_bytes", 'b"x"'),
            ("read_bytes", ""),
            ("open", ""),
        ]
    ],
    *[
        (
            f"os.{fn}",
            f"""
            import os
            def f(hermes_home):
                return os.{fn}(hermes_home / "x"{extra})
            """,
            [("f", f"os.{fn}")],
        )
        for fn, extra in [
            ("open", ", os.O_RDONLY"),
            ("stat", ""),
            ("lstat", ""),
            ("listdir", ""),
            ("scandir", ""),
            ("remove", ""),
            ("unlink", ""),
            ("rename", ', "y"'),
            ("replace", ', "y"'),
            ("mkdir", ""),
            ("makedirs", ""),
            ("rmdir", ""),
            ("chmod", ", 0o600"),
            ("chown", ", 0, 0"),
            ("symlink", ', "y"'),
            ("readlink", ""),
            ("walk", ""),
        ]
    ],
    *[
        (
            f"os.path.{fn}",
            f"""
            import os
            def f(hermes_home):
                return os.path.{fn}(hermes_home / "x")
            """,
            [("f", f"os.path.{fn}")],
        )
        for fn in ("exists", "lexists", "isfile", "isdir", "islink", "getsize", "realpath")
    ],
    *[
        (
            f"shutil.{fn}",
            f"""
            import shutil
            def f(hermes_home):
                return shutil.{fn}(hermes_home / "x"{extra})
            """,
            [("f", f"shutil.{fn}")],
        )
        for fn, extra in [
            ("copy", ', "y"'),
            ("copy2", ', "y"'),
            ("copyfile", ', "y"'),
            ("copytree", ', "y"'),
            ("rmtree", ""),
            ("move", ', "y"'),
        ]
    ],
    (
        "a destination under the home: shutil.copy2(src, home_path)",
        """
        import shutil
        def f(src, hermes_home):
            shutil.copy2(src, hermes_home / "config.yaml")
        """,
        [("f", "shutil.copy2")],
    ),
    (
        "parameter named home",
        """
        def f(home):
            return (home / "config.yaml").read_text()
        """,
        [("f", "read_text")],
    ),
    (
        "parameter named *_home",
        """
        def f(agent_home):
            return (agent_home / ".env").exists()
        """,
        [("f", "exists")],
    ),
    (
        "parameter named config_path",
        """
        def f(config_path):
            return config_path.is_file()
        """,
        [("f", "is_file")],
    ),
    (
        "a *_path built from a home parameter",
        """
        def f(home):
            env_path = home / ".env"
            return env_path.read_text()
        """,
        [("f", "read_text")],
    ),
    (
        "taint through for, with and walrus",
        """
        def f(hermes_home):
            for p in [hermes_home / "a"]:
                p.unlink()
            with open(hermes_home / "b") as fh:
                fh.read()
            if (q := hermes_home / "c"):
                q.touch()
        """,
        [("f", "unlink"), ("f", "open"), ("f", "touch")],
    ),
    (
        "one level of calls into a local helper",
        """
        def _read(path):
            return path.read_text()
        def f(hermes_home):
            return _read(hermes_home / "config.yaml")
        """,
        [("f", "via _read()")],
    ),
    (
        "self.home and self.agent_home attributes",
        """
        class A:
            def f(self):
                return (self.home / "config.yaml").read_text()
            def g(self):
                return (self.agent_home / ".env").exists()
        """,
        [("f", "read_text"), ("g", "exists")],
    ),
    (
        "parameters named agent_dir and profile_dir",
        """
        def f(agent_dir):
            return (agent_dir / "x").read_text()
        def g(profile_dir):
            return (profile_dir / "config.yaml").is_file()
        """,
        [("f", "read_text"), ("g", "is_file")],
    ),
    (
        "glob.glob and glob.iglob",
        """
        import glob
        def f(hermes_home):
            return glob.glob(str(hermes_home / "*.yaml")) + list(glob.iglob(str(hermes_home)))
        """,
        [("f", "glob.glob"), ("f", "glob.iglob")],
    ),
    (
        "os.access",
        """
        import os
        def f(hermes_home):
            return os.access(hermes_home, os.R_OK)
        """,
        [("f", "os.access")],
    ),
    *[
        (
            f"Path.{op}",
            f"""
            def f(hermes_home):
                return (hermes_home / "x").{op}()
            """,
            [("f", op)],
        )
        for op in ("is_symlink", "resolve", "readlink", "rmdir")
    ],
    (
        "module-level code",
        """
        from pathlib import Path
        HOME = Path("/var/lib/hal0/.hermes")
        DATA = (HOME / "config.yaml").read_text()
        """,
        [("<module>", "read_text")],
    ),
]

#: Calls the scan does not report on purpose: the safe forms.
NOT_REPORTED: list[tuple[str, str]] = [
    (
        "descriptor-relative (dir_fd=)",
        """
        import os
        def f(hermes_home, dfd):
            return os.stat(hermes_home.name, dir_fd=dfd, follow_symlinks=False)
        """,
    ),
    (
        "a descriptor argument",
        """
        import os
        def f(hermes_home):
            root_fd = os.open(hermes_home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            return os.listdir(root_fd)
        """,
    ),
    (
        "str.replace with two arguments",
        """
        def f(hermes_home):
            return str(hermes_home).replace("a", "b")
        """,
    ),
    (
        "the agent_files and nofollow helpers",
        """
        from hal0.agents import agent_files
        from hal0.security import nofollow
        def f(hermes_home):
            agent_files.read_untrusted_text(hermes_home / "config.yaml")
            agent_files.lexists(hermes_home / "x")
            nofollow.write_file(hermes_home / "y", "z")
        """,
    ),
    (
        "a path with no taint",
        """
        def f(path):
            return path.read_text()
        """,
    ),
]

#: What the scan cannot see. Each one runs and reports nothing.
KNOWN_MISSES: list[tuple[str, str]] = [
    (
        "two levels of helpers: only one level is followed",
        """
        def _inner(path):
            return path.read_text()
        def _outer(path):
            return _inner(path)
        def f(hermes_home):
            return _outer(hermes_home / "x")
        """,
    ),
    (
        "a helper in another module",
        """
        from hal0.somewhere import read_it
        def f(hermes_home):
            return read_it(hermes_home / "x")
        """,
    ),
    (
        "a method on another object (not self)",
        """
        def f(hermes_home, store):
            return store.load(hermes_home / "x")
        """,
    ),
    (
        "a home path that comes back from a call",
        """
        from hal0.agents import hermes_api
        def f():
            p = hermes_api.agent_dir() / "config.yaml"
            return p.read_text()
        """,
    ),
    (
        "a home path kept in an attribute or a container",
        """
        def f(state):
            cfg = state.paths["config"]
            return cfg.read_text()
        """,
    ),
    (
        "a lambda's parameter",
        """
        def f(hermes_home):
            read = lambda p: p.read_text()
            return read(hermes_home / "x")
        """,
    ),
    (
        "libraries that open files by path (sqlite3, json.load on open's result elsewhere)",
        """
        import sqlite3
        def f(hermes_home):
            return sqlite3.connect(str(hermes_home / "kanban.db"))
        """,
    ),
    (
        "Path methods outside the listed set (is_dir, rglob, lstat, chmod, symlink_to)",
        """
        def f(hermes_home):
            p = hermes_home / "x"
            p.is_dir(); p.rglob("*"); p.lstat(); p.chmod(0o600); p.symlink_to("y")
        """,
    ),
    (
        "os.open with an O_NOFOLLOW flag: intermediate components are still followed",
        """
        import os
        def f(hermes_home):
            return os.open(hermes_home / "a" / "config.yaml", os.O_RDONLY | os.O_NOFOLLOW)
        """,
    ),
    (
        "a subprocess that reads the file",
        """
        import subprocess
        def f(hermes_home):
            subprocess.run(["cat", str(hermes_home / "config.yaml")])
        """,
    ),
]


@pytest.mark.parametrize(("label", "src", "expected"), CAUGHT, ids=[c[0] for c in CAUGHT])
def test_caught(label: str, src: str, expected: list[tuple[str, str]]) -> None:
    assert sorted(_hits(src)) == sorted(expected)


@pytest.mark.parametrize(("label", "src"), NOT_REPORTED, ids=[c[0] for c in NOT_REPORTED])
def test_not_reported(label: str, src: str) -> None:
    assert _hits(src) == []


@pytest.mark.parametrize(("label", "src"), KNOWN_MISSES, ids=[c[0] for c in KNOWN_MISSES])
def test_known_miss(label: str, src: str) -> None:
    assert _hits(src) == [], f"the scan now catches {label!r}: move it to CAUGHT"
