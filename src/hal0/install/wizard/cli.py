"""Command line entry for the setup wizard.

Order of work: read the arguments and input files, decide between the headless
path and the screens, run one of them, write the answers document. Nothing but
error messages goes to standard error and nothing to standard output except
``--help`` and ``--version``. A typed secret goes only to ``--secret-out``.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

from . import flow
from .catalog import CatalogError, load_catalog
from .document import (
    Document,
    DocumentError,
    effective,
    get,
    is_gone_starter,
    load_document,
    overrides,
    provision_mode,
    write_document,
    write_private_text,
)
from .facts import FactsError, load_facts
from .flow_basic import GPU_REASON_OTHER
from .flow_model import Outcome, State, resolve_starter
from .session import Inputs, Interrupted, run_screens
from .term import can_open

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_QUIT = 10
EXIT_STOPPED = 11
EXIT_INTERNAL = 70
EXIT_INTERRUPTED = 130

VERSION_TEXT = "hal0 setup wizard 1"
_CPU_CONSENT_LINE = "set HAL0_ALLOW_CPU_ONLY=1 to continue without a GPU"
_NO_TOKEN_PLACE = "no place to keep the token; add it later"
_FOLDER_EXISTS = "--chosen-folder-out must name a path that does not exist"
_SHOWN_EXISTS = "--screens-shown-out must name a path that does not exist"
_SHOWN_SAME = "--screens-shown-out must not name the same path as another output file"
_SHOWN_TAKEN = "cannot be created, something is already there"
_SHOWN_TEXT = "shown\n"
_FOLDER_NOT_RECORDED = "could not record the chosen folder"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class _Usage(Exception):
    """Bad arguments or an unusable input; the message is one line."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _Usage(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="hal0-setup-wizard")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    parser.add_argument("--catalog", type=Path, help="the setup catalog (required)")
    parser.add_argument("--out", type=Path, help="where to write the answers (required)")
    parser.add_argument("--models", type=Path, help="the generated model rows")
    parser.add_argument("--facts", type=Path, help="facts about this box")
    parser.add_argument("--saved", type=Path, help="answers saved by an earlier install")
    parser.add_argument("--answers", type=Path, help="an answers document given by the operator")
    parser.add_argument("--secret-out", type=Path, help="where to keep a typed token")
    parser.add_argument(
        "--chosen-folder-out", type=Path, help="where to record a model folder chosen on screen"
    )
    parser.add_argument(
        "--screens-shown-out",
        type=Path,
        help="write a one-line file when the screens were shown and confirmed (for the installer)",
    )
    parser.add_argument("--tty", default="/dev/tty", help="the terminal device to use")
    parser.add_argument("--hal0-version", default="unknown", help="the version being installed")
    parser.add_argument("--headless", action="store_true", help="never ask anything")
    parser.add_argument("--reconfigure", action="store_true", help="ask again on an upgrade")
    parser.add_argument("flags", nargs="*", help="installer flags, after --")
    return parser


def _load[T](path: Path | None, reader: Callable[[Path], T]) -> T | None:
    """Read one input file. Anything unexpected still ends as one line, never a traceback."""
    if path is None:
        return None
    try:
        return reader(path)
    except (CatalogError, FactsError, DocumentError):
        raise
    except Exception as exc:
        raise _Usage(f"cannot read {path}: {type(exc).__name__}") from None


def _read_inputs(args: argparse.Namespace, environ: Mapping[str, str]) -> Inputs:
    try:
        catalog = _load(args.catalog, lambda p: load_catalog(p, args.models))
        facts = load_facts(None) if args.facts is None else _load(args.facts, load_facts)
        saved = _load(args.saved, load_document)
        given = _load(args.answers, load_document)
        over = overrides(args.flags, environ)
    except (CatalogError, FactsError, DocumentError) as exc:
        raise _Usage(str(exc)) from None
    assert catalog is not None and facts is not None
    mode = provision_mode(args.flags)
    return Inputs(
        catalog, facts, saved, given, over, args.hal0_version, args.facts is not None, mode
    )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _document(inp: Inputs, chosen: Mapping[str, object]) -> Document:
    return effective(
        inp.catalog,
        chosen=chosen,
        saved=inp.saved,
        given=inp.given,
        over=inp.over,
        hal0_version=inp.hal0_version,
        now=_now(),
        install_state=inp.facts.install_state,
        mode=inp.mode,
        assistant_stopped=inp.facts.hermes_stopped_by_setup is True,
    )


# -------------------------------------------------------------- headless


def _gpu_reason(inp: Inputs) -> str:
    """The wording the GPU screen would show, taken from the screen itself."""
    shown = flow.view(flow.start(inp.catalog, inp.facts, saved=inp.saved, given=inp.given))
    return shown.intro[0] if shown.intro else GPU_REASON_OTHER


def _headless_stop(inp: Inputs, doc: Document) -> str | None:
    """The message to stop with, or None when a headless run may go on.

    Consent to run without a GPU counts from the effective document: a flag or
    variable, a given answers file or the saved answers of an earlier install.
    """
    outcome = inp.facts.gpu_outcome
    if outcome == "stop":
        return _gpu_reason(inp)
    question = inp.catalog.questions.get("cpu_only")
    consent = question is not None and get(doc, question.answer_key) is True
    if outcome == "cpu_only_needs_consent" and not consent:
        return f"{_gpu_reason(inp)}\n{_CPU_CONSENT_LINE}"
    return None


def _gone_saved_folder(inp: Inputs, doc: Document) -> str | None:
    """The saved model folder, when it is the one in use and neither it nor its parent exists."""
    question = inp.catalog.questions.get("model_store")
    if question is None or inp.saved is None:
        return None
    key = question.answer_key
    path = get(doc, key)
    named_elsewhere = get(inp.given or {}, key) is not None or any(o.key == key for o in inp.over)
    if not isinstance(path, str) or named_elsewhere or get(inp.saved, key) != path:
        return None
    if os.path.exists(path) or os.path.exists(os.path.dirname(path)):
        return None
    return path


def _leave_out_unseen_starter(inp: Inputs, doc: Document) -> None:
    """Take the chat model out of a document that nobody saw it in.

    A run with no screens must not start the large download on the preset's say
    alone: the key stays only when a flag or variable, the given answers or the
    saved answers (unless the list no longer offers that model) name it, or when
    the preset's value is ``none``.
    """
    question = inp.catalog.questions.get("starter_model")
    if question is None:
        return
    key = question.answer_key
    saved = get(inp.saved or {}, key)
    named = (
        any(o.key == key for o in inp.over)
        or get(inp.given or {}, key) is not None
        or (saved is not None and not is_gone_starter(inp.catalog, saved))
    )
    parent_key, _, name = key.rpartition(".")
    parent = get(doc, parent_key) if parent_key else doc
    if named or get(doc, key) in (None, "none") or not isinstance(parent, dict):
        return
    parent.pop(name, None)


def _run_headless(inp: Inputs, out: Path) -> int:
    doc = _document(inp, {})
    _leave_out_unseen_starter(inp, doc)
    stop = _headless_stop(inp, doc)
    if stop is not None:
        print(f"hal0 setup: {stop}", file=sys.stderr)
        return EXIT_STOPPED
    gone = _gone_saved_folder(inp, doc)
    if gone is not None:
        raise _Usage(f"the model folder {gone} from the saved answers no longer exists")
    write_document(doc, out)
    return EXIT_OK


# ---------------------------------------------------------------- output


def _keep_token(inp: Inputs, doc: Document, token: str, secret_out: Path | None) -> None:
    question = inp.catalog.questions.get("hf_token")
    name = get(doc, question.answer_key) if question is not None else None
    if secret_out is None or not isinstance(name, str) or not _ENV_NAME.match(name):
        print(f"hal0 setup: {_NO_TOKEN_PLACE}", file=sys.stderr)
        return
    try:
        write_private_text(f"{name}={token}\n", secret_out)
    except DocumentError as exc:
        print(f"hal0 setup: {exc}; add the token later", file=sys.stderr)


def _refresh_copy(state: State, doc: Document) -> None:
    """Write the saved copy again so it never holds answers the person later changed."""
    path = flow.chosen(state).get(flow.SAVE_COPY_KEY)
    if path is None:
        return
    try:
        write_document(doc, Path(str(path)))
    except DocumentError as exc:
        print(f"hal0 setup: {exc}", file=sys.stderr)


def _chosen_folder(inp: Inputs, state: State, doc: Document) -> str | None:
    """The model folder the person changed at the terminal in this run, else None.

    It attests to live input only: the folder must be in the chosen answers (never
    one a flag or variable fixes), equal what the document says, and differ from
    what the screens were pre-filled with. Pressing Enter on the pre-filled row
    earns nothing, whichever layer it came from. Anything doubtful is None, because
    this grants something to the installer.
    """
    question = inp.catalog.questions.get("model_store")
    if question is None:
        return None
    key = question.answer_key
    picked = flow.chosen(state).get(key)
    if not isinstance(picked, str) or not picked or picked != get(doc, key):
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in picked):
        return None
    return None if picked == get(_document(inp, {}), key) else picked


def _record_folder(folder: str, path: Path) -> None:
    """Write the chosen folder; a failure leaves no file and the installer stays strict."""
    try:
        if os.path.lexists(path):
            raise DocumentError(_FOLDER_NOT_RECORDED)
        write_private_text(f"{folder}\n", path)
    except DocumentError:
        print(f"hal0 setup: {_FOLDER_NOT_RECORDED}", file=sys.stderr)


def _write_marker(state: State, path: Path) -> None:
    """Create the marker as a new file; it is never put in place of anything."""
    copy = flow.chosen(state).get(flow.SAVE_COPY_KEY)
    if os.path.lexists(path) or (copy is not None and _same(str(copy), path)):
        raise DocumentError(f"{path}: {_SHOWN_TAKEN}")
    # An exclusive create of the final path: whatever appeared after the check above
    # is never replaced, and a symlink there is not followed. The file is six bytes,
    # so it is written in place rather than through a temporary file and a rename.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise DocumentError(f"{path}: {_SHOWN_TAKEN}") from None
    except OSError as exc:
        raise DocumentError(f"{path}: cannot be written ({exc.strerror or 'error'})") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(_SHOWN_TEXT.encode())
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise DocumentError(f"{path}: cannot be written ({exc.strerror or 'error'})") from None


def _same(a: str | Path, b: str | Path) -> bool:
    return os.path.abspath(a) == os.path.abspath(b)


def _finish(
    inp: Inputs,
    state: State,
    out: Path,
    secret_out: Path | None,
    folder_out: Path | None = None,
    shown_out: Path | None = None,
) -> int:
    status = flow.outcome(state)
    if status is Outcome.QUIT:
        return EXIT_QUIT
    if status is Outcome.STOPPED:
        return EXIT_STOPPED
    doc = _document(inp, flow.chosen(state))
    resolve_starter(state, doc)
    if shown_out is not None:
        # First of all the files: a failure here (a DocumentError, exit 2) leaves the
        # answers, token and folder files unwritten.
        _write_marker(state, shown_out)
    write_document(doc, out)
    _refresh_copy(state, doc)
    token = flow.secret(state)
    if token:
        _keep_token(inp, doc, token, secret_out)
    folder = None if folder_out is None else _chosen_folder(inp, state, doc)
    if folder is not None and folder_out is not None:
        _record_folder(folder, folder_out)
    return EXIT_OK


def _require_absent(path: Path | None, message: str) -> None:
    """Refuse a path that exists, is a symlink (even a dangling one) or cannot be checked."""
    if path is None:
        return
    try:
        os.lstat(path)
    except FileNotFoundError:
        pass
    except OSError:
        raise _Usage(message) from None
    else:
        raise _Usage(message)


def _run(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    _require_absent(args.chosen_folder_out, _FOLDER_EXISTS)
    _require_absent(args.screens_shown_out, _SHOWN_EXISTS)
    others = (args.out, args.secret_out, args.chosen_folder_out)
    if args.screens_shown_out is not None and any(
        o is not None and _same(o, args.screens_shown_out) for o in others
    ):
        raise _Usage(_SHOWN_SAME)
    if args.catalog is None or args.out is None:
        raise _Usage("--catalog and --out are required")
    inp = _read_inputs(args, environ)
    reuse = (
        inp.facts.install_state in ("upgrade", "unfinished")
        and inp.saved is not None
        and not args.reconfigure
    )
    given = args.answers is not None  # a given answers file means no screens
    quiet = args.headless or environ.get("HAL0_NONINTERACTIVE") == "1" or reuse or given
    if not quiet and can_open(args.tty):
        state = run_screens(inp, args.tty, environ, lambda chosen: _document(inp, chosen))
        if state is not None:
            return _finish(
                inp,
                state,
                args.out,
                args.secret_out,
                args.chosen_folder_out,
                args.screens_shown_out,
            )
    return _run_headless(inp, args.out)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Run the wizard and return its exit code."""
    env = os.environ if environ is None else environ
    parser = _build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
        if args.version:
            print(VERSION_TEXT)
            return EXIT_OK
        return _run(args, env)
    except _Usage as exc:
        print(f"hal0 setup: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except DocumentError as exc:
        print(f"hal0 setup: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (Interrupted, KeyboardInterrupt):
        return EXIT_INTERRUPTED
    except SystemExit as exc:
        # argparse exits for --help (code 0); every usage error is raised as _Usage.
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    except Exception as exc:
        # Last resort: a bug reaches the person as one line, never a traceback. The
        # terminal is already put back: the screens' context manager has closed.
        print(f"hal0 setup: internal error ({type(exc).__name__})", file=sys.stderr)
        return EXIT_INTERNAL
