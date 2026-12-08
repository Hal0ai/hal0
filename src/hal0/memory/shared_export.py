"""``hal0 memory export-shared`` — the shared bank in one archive, for the move to 2.0 (#4489).

A 1.x box writes its shared memory bank to one zip, with the engine's own
per-bank export (:meth:`EngineMaintenance._export_bank`), so that hal0 2.0 has
only an import to do. The archive lands in ``<state>/carry-over/`` with a small
record beside it (:data:`RECORD_NAME`).

This is the one maintenance command that changes nothing in the store. An
export is a read: the engine keeps running at its normal address, memory
writes stay open, the layout record is not touched. What the run takes it
gives back on every exit, Ctrl-C included:

* the run lock (an ``flock``, dropped by the kernel with the process), and
* a staging directory inside ``carry-over/``, removed in a ``finally``.

The archive is checked with :func:`hal0.memory.fold_in.shared_archive_problems`
before it is kept. Anything private in it means no archive is left, and the
message says how many of what kind: counts only, never the memory text.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import shutil
import uuid
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from hal0 import __version__
from hal0.config.loader import ConfigError
from hal0.config.paths import var_lib
from hal0.install import perms
from hal0.memory import bank_layout, write_gate
from hal0.memory import embedder_switch as embedder_switch_mod
from hal0.memory import engine_maintenance as em
from hal0.memory import fold_in as fold_in_mod
from hal0.security import nofollow

#: What the command is called, on disk and in what it says. The export only
#: uses the lock; the rest names what the shared base class asks for.
NAMES = em.MaintenanceNames(
    command="hal0 memory export-shared",
    actor="the export",
    journal="memory-shared-export.json",
    lock="memory-shared-export.lock",
    archive_prefix="memory-shared-export-",
    drop_in="zzzz-hal0-shared-export.conf",
    mirror="shared-export-journal.json",
    gate_reason="shared_export",
    log_event="hal0.memory.shared_export",
)

#: ``<state>/carry-over/``: where the 2.0 installer looks for the archive.
CARRY_OVER_DIR = "carry-over"
ARCHIVE_NAME = "shared-memory.zip"
RECORD_NAME = "shared-memory.json"
RECORD_SCHEMA = "hal0.shared-memory-export/1"

_FOLD_IN = "hal0 memory migrate fold-in"
_PROBLEM_KINDS = (
    ("mental model", "mental models"),
    ("observation", "observations"),
    ("document", "documents"),
    ("fact", "facts"),
)


class SharedExportError(em.MaintenanceError):
    """The export failed; the message says why and what to do."""


class SharedExportRefused(SharedExportError):
    """The export did not start, or was refused, with nothing left on disk."""


def carry_over_dir() -> Path:
    """``/var/lib/hal0/state/carry-over`` (sandboxed under ``HAL0_HOME``)."""
    return var_lib() / "state" / CARRY_OVER_DIR


@dataclass
class _Run:
    """What :meth:`EngineMaintenance._export_bank` reads of a journal."""

    archive_dir: str
    run_id: str = "export"


@dataclass
class _Entry:
    """What it reads of a bank entry."""

    bank: str
    archive: str | None = None


def problem_counts(problems: list[str]) -> dict[str, int]:
    """``shared_archive_problems`` lines as counts by kind. No line is kept: they name ids."""
    counts: Counter[str] = Counter()
    for line in problems:
        for prefix, label in _PROBLEM_KINDS:
            if line.startswith(prefix):
                counts[label] += 1
                break
        else:
            counts["other items"] += 1
    return dict(counts)


#: Archive members ``shared_archive_problems`` has already read.
_CHECKED_MEMBERS = ("documents/", "observations.json", "mental_models.json")


def _has_private_tag(value: Any) -> bool:
    """True when ``value``, or anything nested in it, carries a private tag."""
    if isinstance(value, dict):
        if any(fold_in_mod._is_private_tag(t) for t in value.get("tags") or ()):
            return True
        return any(_has_private_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_private_tag(v) for v in value)
    return False


def _other_private_counts(data: bytes) -> dict[str, int]:
    """Private rows in the rest of an archive, as counts by member kind.

    ``shared_archive_problems`` reads what a merge-import takes. This command
    keeps the whole archive, which also carries directives, knowledge pages,
    invalidated facts and model history, so every other JSON member is read
    here and any row with a private tag counts.
    """
    counts: Counter[str] = Counter()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if not name.endswith(".json") or name == "manifest.json":
                continue
            if name.startswith(_CHECKED_MEMBERS):
                continue
            rows = json.loads(zf.read(name))
            label = Path(name).stem.replace("_", " ")
            for row in rows if isinstance(rows, list) else [rows]:
                if _has_private_tag(row):
                    counts[label] += 1
    return dict(counts)


def _say_counts(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{n} {label}" for label, n in sorted(counts.items()))


class SharedExport(em.EngineMaintenance):
    """One export of the shared bank. ``run()`` returns the result dict."""

    _error_type = SharedExportError

    def __init__(
        self,
        client: Any,
        *,
        memory_config: Any = None,
        layout: Any = None,
        **kwargs: Any,
    ) -> None:
        def no_restart(_embedder: Any) -> dict[str, Any]:
            raise SharedExportError("an export never restarts the engine")

        kwargs.setdefault("apply_dropin", no_restart)
        super().__init__(client, names=NAMES, **kwargs)
        self._memory_config = memory_config
        self._layout = layout

    def _refusal(self, message: str) -> em.MaintenanceError:
        return SharedExportRefused(message)

    # ── before anything is touched ────────────────────────────────────────

    def _shared_bank(self) -> str:
        try:
            cfg = self._memory_config() if self._memory_config else _default_memory_config()
        except ConfigError as exc:
            raise SharedExportRefused(
                f"hal0's configuration could not be read ({exc.message}); fix it, then run "
                f"`{NAMES.command}` again"
            ) from exc
        try:
            layout = self._layout() if self._layout else bank_layout.current_layout(cfg)
        except bank_layout.LayoutUndecided as exc:
            raise SharedExportRefused(
                f"the memory bank layout is not settled: {exc}. See the memory_layout row of "
                "`hal0 doctor`."
            ) from exc
        if not layout.two_bank:
            raise SharedExportRefused(
                "this box is still on the old bank layout, which has no shared bank to export. "
                f"Run `{_FOLD_IN}` first, then run `{NAMES.command}` again."
            )
        return str(layout.provider_kwargs(cfg)["bank"])

    @contextlib.contextmanager
    def _hold_others_out(self) -> Iterator[None]:
        """Hold the fold-in's and the embedder switch's run locks for the export.

        Both restart the engine. Probing their locks once would let one start
        while the archive is still being written, so the export holds them: a
        run started meanwhile is told the box is busy, by its own lock.
        """
        with contextlib.ExitStack() as held:
            for other in (fold_in_mod.NAMES, embedder_switch_mod.NAMES):
                path = em.lock_path(other)
                fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
                held.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SharedExportRefused(
                        f"`{other.command}` is running on this box; wait for it to finish, "
                        f"then run `{NAMES.command}` again"
                    ) from None
                # As the run lock does: a file this run created as root must
                # stay usable by the service account's next run.
                owner = em.perms.state_root_owner()
                if owner is not None:
                    with contextlib.suppress(OSError):
                        os.fchown(fd, *owner)
            yield

    def _refuse_if_busy(self) -> None:
        gate = write_gate.read_gate()
        if gate is not None:
            raise SharedExportRefused(
                f"memory writes are paused (reason {gate.get('reason')!r}) by a maintenance run "
                f"that has not finished; finish or clear it, then run `{NAMES.command}` again"
            )

    async def _engine_ready(self) -> None:
        if not await self._healthy():
            raise SharedExportRefused(
                "the memory engine is not answering. Start it (`systemctl start hindsight-api`), "
                f"then run `{NAMES.command}` again"
            )
        try:
            version = await self._client.request_json("GET", "/version", timeout_s=10.0)
        except (httpx.HTTPError, ValueError) as exc:
            raise SharedExportRefused(
                f"the engine answers /health but not /version ({type(exc).__name__}), so it is "
                "not confirmed to be the memory engine"
            ) from exc
        version = version if isinstance(version, dict) else {}
        features = version.get("features") if isinstance(version.get("features"), dict) else {}
        if not features.get("document_export_api"):
            raise SharedExportRefused(
                "the engine has no export API (features on /version); update hal0 first"
            )
        self._api_version = str(version.get("api_version") or "") or None

    # ── the run ───────────────────────────────────────────────────────────

    async def run(self) -> dict[str, Any]:
        bank = self._shared_bank()
        try:
            with self._lock(), self._hold_others_out():
                self._refuse_if_busy()
                await self._engine_ready()
                return await self._export(bank)
        except OSError as exc:
            # A full disk under the download, or a state folder that cannot be
            # written: say so, as every other failure of this command does.
            raise SharedExportError(
                f"the export could not write to disk ({type(exc).__name__}: "
                f"{exc.strerror or exc}); free space or fix the folder, then run "
                f"`{NAMES.command}` again"
            ) from exc

    async def _export(self, bank: str) -> dict[str, Any]:
        dest = carry_over_dir()
        owner = perms.state_root_owner()
        staging = dest / f".export-{uuid.uuid4().hex[:12]}"
        try:
            try:
                nofollow.ensure_dir(dest, mode=0o700, owner=owner, create=True)
                nofollow.ensure_dir(staging, mode=0o700, owner=owner, create=True)
            except OSError as exc:
                raise SharedExportRefused(
                    f"cannot write to {dest} ({type(exc).__name__}: {exc.strerror or exc}); "
                    "make it writable by the account running this command, then run "
                    f"`{NAMES.command}` again"
                ) from exc
            self._say(f"exporting bank {bank}")
            entry = _Entry(bank=bank)
            counts = await self._export_bank(_Run(archive_dir=str(staging)), entry, 0)
            staged = staging / str(entry.archive)
            self._refuse_if_private(staged)
            return self._keep(dest, staged, bank, counts, owner)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _refuse_if_private(self, staged: Path) -> None:
        try:
            data = staged.read_bytes()
            problems = fold_in_mod.shared_archive_problems(data)
            others = _other_private_counts(data)
        except (OSError, ValueError, KeyError) as exc:
            raise SharedExportError(
                f"the exported archive could not be read back ({type(exc).__name__})"
            ) from exc
        if problems or others:
            counts = {**problem_counts(problems), **others}
            raise SharedExportRefused(
                f"the shared bank holds {sum(counts.values())} private item(s) "
                f"({_say_counts(counts)}), so this run kept no archive. Private memory must not "
                "travel in a shared archive; remove those items or move them to private "
                f"memory, then run `{NAMES.command}` again",
                details={"private_items": counts},
            )

    def _keep(
        self,
        dest: Path,
        staged: Path,
        bank: str,
        counts: dict[str, int],
        owner: tuple[int, int] | None,
    ) -> dict[str, Any]:
        record = {
            "schema": RECORD_SCHEMA,
            "hal0_version": __version__,
            "engine_version": self._api_version,
            "bank": bank,
            "exported_at": self._now().isoformat(),
            "archive": ARCHIVE_NAME,
            "counts": counts,
        }
        final = dest / ARCHIVE_NAME
        record_path = dest / RECORD_NAME
        # The old record goes first, so a run that stops between the steps leaves an
        # archive with no record, never a record that describes another archive.
        try:
            record_path.unlink(missing_ok=True)
            os.replace(staged, final)
            nofollow.write_file(
                record_path,
                json.dumps(record, indent=2, sort_keys=True) + "\n",
                mode=0o600,
                owner=owner,
            )
        except OSError as exc:
            raise SharedExportError(
                f"keeping the archive in {dest} failed ({type(exc).__name__}: {exc.strerror or exc})"
            ) from exc
        return {"status": "exported", "path": str(final), "record": str(record_path), **record}


def _default_memory_config() -> Any:
    from hal0.config.loader import load_hal0_config

    return load_hal0_config().memory


__all__ = [
    "ARCHIVE_NAME",
    "NAMES",
    "RECORD_NAME",
    "RECORD_SCHEMA",
    "SharedExport",
    "SharedExportError",
    "SharedExportRefused",
    "carry_over_dir",
    "problem_counts",
]
