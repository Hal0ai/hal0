"""StackApplyEngine — translate a StackConfig into an atomic slot-config change.

Phase A of the Stacks apply flow (spec §5): reconcile each stack slot entry
onto its ``slots/<slot>.toml`` and assemble ONE ``hal0.slot_config.ChangeSet``
spanning every touched file, then commit it through the verified
``SlotConfigStore`` (atomic write + per-file rollback). Compute-only ``plan()``
backs the dashboard's dry-run diff preview.

Out of scope here (PR-2b): slot lifecycle convergence (load/swap/unload) and
capability-child (embed/stt/tts/rerank) routing through the
CapabilityOrchestrator.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.config.schema import StackConfig, StackSlotEntry
from hal0.errors import BadRequest
from hal0.model_meta import canonical_device
from hal0.slot_config import ChangeSet, FileState, SlotConfigStore
from hal0.slots.layout import resolve_slot_stem, slot_toml_path
from hal0.slots.manager import reconcile_and_guard_slot_config
from hal0.slots.state import (
    DISPATCHABLE_STATES,
    NpuExclusivityViolation,
    SlotConfigError,
    SlotNpuConflict,
    SlotState,
)
from hal0.stacks.state import (
    StacksStateUnreadable,
    StackStateRecord,
    read_stack_state,
    stack_content_hash,
    write_stack_state_atomic,
)

log = logging.getLogger(__name__)


def _read_toml_or_none(path: Path) -> dict[str, Any] | None:
    """Read a TOML file as a raw dict; ``None`` when it doesn't exist.

    Local mirror of ``hal0.slot_config._read_toml_or_none`` (kept local to
    avoid importing a sibling module's private; the body is trivial I/O).
    """
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class StackChangePlan:
    """The compute-only result of planning a stack apply.

    ``change_set`` is consumed by :meth:`StackApplyEngine.apply_config` (commit)
    and by the drift hasher; ``summary`` is human-readable diff lines for the
    dry-run preview. ``errors`` carries per-slot guard violations
    (``(slot, message)``) from the shared write pipeline — an entry that
    would persist an incoherent device/profile pair (or break the NPU /
    default-uniqueness invariants) is kept at ``after == before`` and
    reported here instead of aborting the whole plan; the rejection also
    appears as a ``summary`` line so dry-run and apply responses surface it.
    """

    stack_slug: str
    change_set: ChangeSet
    summary: list[str]
    errors: list[tuple[str, str]] = field(default_factory=list)
    # Display names, positionally parallel to ``change_set.before/after``
    # (#1510). The ChangeSet addresses files by STEM, which on an id-keyed box
    # is a digit ("1"), not the slot's name ("agent"). Anything that labels a
    # row for a human, or keys a projection a StackConfig will later be
    # compared against, must use THIS list — never ``FileState.path.stem``.
    slot_names: tuple[str, ...] = ()


# Slot states by convergence intent.
# _DISPATCHABLE aliases the canonical ready-set (DR-8) — single source of truth.
_DISPATCHABLE = DISPATCHABLE_STATES
_TRANSITIONAL = frozenset(
    {SlotState.PULLING, SlotState.STARTING, SlotState.WARMING, SlotState.UNLOADING}
)

# Capability child → orchestrator group, and → underlying system slot name.
# Hardcoded reverse of hal0.capabilities.orchestrator._CHILD_TO_SLOT (keyed
# (group, child) → slot_name). Hardcoded, NOT imported, to keep this module
# clear of the capabilities import cycle that hal0.slot_config also avoids —
# KEEP IN SYNC with the orchestrator.
_CHILD_TO_GROUP: dict[str, str] = {
    "embed": "embed",
    "rerank": "embed",
    "stt": "voice",
    "tts": "voice",
    "img": "img",
}
#: Capability children retired from the slot-lane surface entirely — rows in
#: saved stacks that predate the retirement are skipped, not errored.
_RETIRED_CHILDREN: frozenset[str] = frozenset({"vision"})

_CHILD_TO_SLOT_NAME: dict[str, str] = {
    "embed": "embed",
    "rerank": "rerank",
    "stt": "stt",
    "tts": "tts",
    "img": "img",
}


def _stack_touched_slots(stack: StackConfig) -> set[str]:
    """Slot names converge keeps running for ``stack`` (passes 1-2 of converge).

    Primary entries carrying a model, plus the system slot of every enabled,
    known capability row. Retired/unknown children map to no slot. This is the
    set the unload sweep spares; the dry-run preview uses it too (#1511), so
    KEEP IN SYNC with ``_converge_primary`` / ``_converge_capabilities``.
    """
    touched = {entry.slot for entry in stack.slots if entry.model}
    for entry in stack.slots:
        for row in entry.capabilities:
            if not row.enabled:
                continue
            if _CHILD_TO_GROUP.get(row.child) is None:
                continue
            slot_name = _CHILD_TO_SLOT_NAME.get(row.child)
            if slot_name is not None:
                touched.add(slot_name)
    return touched


def _unload_targets(snapshots: dict[str, Any], touched: set[str]) -> list[str]:
    """Dispatchable slots in a pre-converge snapshot that the sweep will unload."""
    return [
        name
        for name, snap in snapshots.items()
        if name not in touched and snap.state in _DISPATCHABLE
    ]


@dataclass
class ConvergeReport:
    """What converge() did, per slot. Failures are recorded, not raised."""

    loaded: list[str]
    swapped: list[str]
    skipped: list[str]
    unloaded: list[str]
    capabilities_applied: list[str]
    errors: list[tuple[str, str]]
    #: Slots restarted because their config changed while the model didn't
    #: (profile/flags-only edits — the running server had stale args).
    reloaded: list[str] = field(default_factory=list)
    #: Running slots the stack does not name that the sweep left loaded
    #: because they are pinned, or their pin could not be read (#3984).
    kept_pinned: list[str] = field(default_factory=list)


class StackApplyEngine:
    """Reconcile a StackConfig onto slot TOMLs as one ChangeSet."""

    def __init__(
        self,
        *,
        slots_dir: Path | None = None,
        store: SlotConfigStore | None = None,
        slot_manager: Any = None,
        orchestrator: Any = None,
    ) -> None:
        self._slots_dir = Path(slots_dir) if slots_dir else None
        self._store = store or SlotConfigStore(slots_dir=slots_dir)
        # Runtime deps for converge() (PR-2b). Duck-typed: slot_manager needs
        # async list()/load()/swap()/unload(); orchestrator needs async
        # apply(slot, child, partial). Injected real in production (PR-4),
        # recording fakes in tests. None until converge() is called.
        self._slot_manager = slot_manager
        self._orchestrator = orchestrator

    def _slots_base(self) -> Path:
        return self._slots_dir or paths.slots_config_dir()

    def _slot_stem(self, slot_name: str) -> str:
        """The on-disk stem for a stack entry's slot (#1510).

        A stack entry addresses a slot by its *display name* — that is the
        portable identity, and it is what ``SlotManager.load/swap/unload`` and
        ``capabilities.toml`` already speak. The on-disk stem is this box's
        storage detail: the same name on an id-keyed box lives at ``1.toml``.
        Resolving through the layout seam is what makes snapshot→apply
        round-trip instead of manufacturing a duplicate slot.

        Falls back to the name itself when nothing resolves, so a slot the
        stack names but the box doesn't have yet still gets the name-keyed
        creation path the create-on-apply flow expects.
        """
        return resolve_slot_stem(self._slots_base(), slot_name) or slot_name

    def _slot_path(self, slot_name: str) -> Path:
        return slot_toml_path(self._slots_base(), self._slot_stem(slot_name))

    # ── plan (compute-only) ──────────────────────────────────────────────────

    def plan(self, slug: str, stack: StackConfig) -> StackChangePlan:
        """Compute the post-state for ``stack``. Writes NOTHING.

        Only entries that carry a primary ``model`` and whose slot TOML already
        exists are reconciled (slot creation is SlotManager's job, out of 2a
        scope). For every other entry ``after == before``.

        Guard violations from the shared write pipeline (incoherent
        device+profile pair, NPU exclusivity, default uniqueness, and the
        ``BadRequest``-flavoured slot/model key partition + freeform-flag
        screen) never abort the plan: the offending entry keeps
        ``after == before`` and the violation is recorded per-slot in
        ``plan.errors`` (mirrored into ``summary``), matching the engine's
        report-don't-raise philosophy. One malformed stack row therefore
        degrades to "that slot was skipped, here's why" instead of 400ing an
        otherwise-valid multi-slot apply.
        """
        befores: list[FileState] = []
        afters: list[FileState] = []
        slot_names: list[str] = []
        summary: list[str] = []
        errors: list[tuple[str, str]] = []

        for entry in stack.slots:
            if not entry.model:
                continue
            stem = self._slot_stem(entry.slot)
            path = slot_toml_path(self._slots_base(), stem)
            before = _read_toml_or_none(path)
            try:
                after = self._reconciled_stack_slot(before, entry, stem)
            # SlotNpuConflict is a SlotError, not a SlotConfigError: the
            # write-time autoload guard (#3666) raises it from the same pipeline.
            except (SlotConfigError, NpuExclusivityViolation, SlotNpuConflict, BadRequest) as exc:
                errors.append((entry.slot, str(exc)))
                summary.append(f"{entry.slot}: rejected — {exc}")
                after = before
            befores.append(FileState(path=path, data=before))
            afters.append(FileState(path=path, data=after))
            slot_names.append(entry.slot)
            if before != after:
                summary.append(self._summarize(entry.slot, before, after))

        return StackChangePlan(
            stack_slug=slug,
            change_set=ChangeSet(before=tuple(befores), after=tuple(afters)),
            summary=summary,
            errors=errors,
            slot_names=tuple(slot_names),
        )

    def validate(
        self,
        stack: StackConfig,
        known_profiles: set[str],
        known_models: set[str],
    ) -> list[str]:
        """Pre-apply sanity check: flag entries whose profile/model won't resolve.

        Import-light on purpose — the caller passes the known profile-name and
        model-id sets (already loaded at the route layer). Returns one
        human-readable warning per unresolved reference so the dry-run preview
        and a real apply can flag that runtime will silently diverge from the
        stack (e.g. a slot pinned to a profile absent from the local catalog, or
        a model id not in the registry). Advisory only: apply still proceeds and
        converge records its own per-slot lifecycle errors separately.
        """
        warnings: list[str] = []
        for entry in stack.slots:
            if entry.profile and entry.profile not in known_profiles:
                warnings.append(f"{entry.slot}: profile {entry.profile!r} not found")
            if entry.model and entry.model not in known_models:
                warnings.append(f"{entry.slot}: model {entry.model!r} not in registry")
        return warnings

    def _reconciled_stack_slot(
        self, before: dict[str, Any] | None, entry: StackSlotEntry, stem: str | None = None
    ) -> dict[str, Any] | None:
        """Project a stack slot entry onto the existing slot TOML dict.

        Builds the placement update set (model, device, provider, profile)
        and routes it through the shared guarded pipeline
        :func:`hal0.slots.manager.reconcile_and_guard_slot_config`: the
        slot key-space partition, the copy-safe one-level ``[model]``/
        ``[server]`` merge, device↔profile backend coherence, and the
        NPU-exclusivity / default-uniqueness guards. A stack row carries
        placement only (ADR-0029); every tune lives on the profile it names.
        A stack can therefore not persist what ``update_config`` would
        refuse (e.g. a vulkan device under a rocm profile) — guard
        violations raise and :meth:`plan` records them per-slot. Returns
        ``before`` unchanged when the slot file is absent (creation is out
        of 2a scope).

        ``stem`` is the slot's ON-DISK stem (#1510). The cross-slot guards
        exclude the slot's own file from its peer set by comparing against
        ``path.stem``, so passing the display name on an id-keyed box made a
        slot conflict with ITSELF (its ``1.toml`` never matched ``"agent"``)
        and rejected its own plan. Defaults to ``entry.slot`` for the
        name-keyed case, where the two are the same string.
        """
        if before is None:
            return None
        updates: dict[str, Any] = {}

        if entry.model:
            updates["model"] = {"default": entry.model}
        if entry.device:
            device = canonical_device(entry.device)
            if device:
                updates["device"] = device
        if entry.provider:
            updates["provider"] = entry.provider
        if entry.profile is not None:
            updates["profile"] = entry.profile
        if entry.tune is not None:
            # Through reconcile_and_guard_slot_config like every other key, so the
            # tune guard (llm/non-NPU slot, thinking pin) applies to a stack too.
            updates["tune"] = entry.tune.model_dump(exclude_none=True)

        return reconcile_and_guard_slot_config(
            stem or entry.slot, before, updates, slots_dir=self._slots_dir
        )

    @staticmethod
    def _summarize(slot: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
        b_model = (before or {}).get("model", {}).get("default") if before else None
        a_model = (after or {}).get("model", {}).get("default") if after else None
        if b_model != a_model:
            return f"{slot}: model {b_model or '∅'} → {a_model or '∅'}"
        return f"{slot}: config updated"

    # ── apply (commit) ───────────────────────────────────────────────────────

    def apply_config(self, plan: StackChangePlan) -> None:
        """Commit ``plan.change_set`` to disk atomically.

        Delegates to ``SlotConfigStore.commit``: each file is written
        tmpfile+fsync+rename; a mid-set failure restores every already-written
        file to its ``before`` snapshot and re-raises — disk is never left
        half-reconciled. A no-op ChangeSet (nothing changed) writes nothing.

        SC-10: the commit runs under the store's shared advisory lock so a
        stack apply and a concurrent capability apply (which reconcile the same
        ``slots/*.toml`` surface) serialize rather than interleaving their
        writes.
        """
        with self._store.transaction():
            self._store.commit(plan.change_set)

    # ── drift / active pointer ───────────────────────────────────────────────

    def _projection_from_plan(self, plan: StackChangePlan) -> dict[str, Any]:
        """The slot→after-dict projection a plan would write, keyed by DISPLAY NAME.

        Must use ``plan.slot_names`` and not ``fs.path.stem`` (#1510): the
        counterpart :meth:`_projection_live` keys by ``entry.slot``, so on an
        id-keyed box a stem-keyed fingerprint (``{"1": ...}``) could never
        match the name-keyed projection it is compared against (``{"agent":
        ...}``) and every applied stack reported ``modified`` immediately.

        No migration is needed for already-recorded fingerprints: on a
        name-keyed box the stem IS the display name, so the key space is
        byte-identical; on an id-keyed box the old fingerprint never matched
        anything anyway.
        """
        after = plan.change_set.after
        if len(plan.slot_names) == len(after):
            return dict(zip(plan.slot_names, (fs.data for fs in after), strict=True))
        # Defensive: a hand-built plan with no slot_names (older callers/tests)
        # keeps the plain stem keying rather than silently mis-pairing.
        return {fs.path.stem: fs.data for fs in after}

    def _projection_live(self, stack: StackConfig) -> dict[str, Any]:
        """The slot→current-disk-dict projection for a stack's primary slots."""
        out: dict[str, Any] = {}
        for entry in stack.slots:
            if not entry.model:
                continue
            out[entry.slot] = _read_toml_or_none(self._slot_path(entry.slot))
        return out

    def record_active(
        self, plan: StackChangePlan, *, applied_at: float, converge_ok: bool = True
    ) -> None:
        """Record ``plan``'s stack as active, fingerprinting what it wrote.

        Call AFTER ``apply_config`` succeeds. The hash is taken over the
        after-state projection, which equals live disk immediately post-commit
        (so ``drift_status`` reports ``clean`` until something hand-edits a slot).

        ``converge_ok`` carries the Phase-B outcome (PS-5 part 2): pass ``False``
        when converge recorded per-slot lifecycle errors, so ``drift_status``
        reports ``degraded`` instead of ``clean`` even though disk still matches
        the fingerprint. Defaults to ``True`` (no converge attempted / clean).
        """
        record = StackStateRecord(
            active_slug=plan.stack_slug,
            content_hash=stack_content_hash(self._projection_from_plan(plan)),
            applied_at=applied_at,
            converge_ok=converge_ok,
        )
        write_stack_state_atomic(paths.stacks_state_path(), record)

    def drift_status(self, catalog: Any) -> dict[str, Any]:
        """Report the active stack and whether live config has drifted from it.

        ``none`` — no stack applied. ``clean`` — live slot config matches the
        applied fingerprint AND converge brought runtime up cleanly. ``degraded``
        — disk matches but converge recorded per-slot lifecycle errors (PS-5
        part 2): the config is honest but the runtime never fully came up.
        ``modified`` — a slot was hand-edited since apply.  ``catalog`` is a
        ``StacksCatalog`` (duck-typed: needs ``.resolve(slug)``).
        """
        try:
            record = read_stack_state(paths.stacks_state_path())
        except StacksStateUnreadable as exc:
            # A cosmetic status read must never raise (module philosophy).
            # Degrade to the no-record shape; loud operator visibility is
            # preserved by the stacks list path, where load_stacks_config
            # still raises the typed error.
            log.warning(
                "stacks.state_unreadable_for_drift path=%s: %s", exc.details.get("path"), exc
            )
            return {"active": None, "status": "none"}
        if record is None:
            return {"active": None, "status": "none"}
        try:
            resolved = catalog.resolve(record.active_slug)
        except Exception:
            # Active stack was deleted out from under the pointer.
            return {"active": record.active_slug, "status": "modified"}
        live = self._projection_live(StackConfig(slots=list(resolved.slots)))
        if stack_content_hash(live) != record.content_hash:
            status = "modified"
        elif not record.converge_ok:
            status = "degraded"
        else:
            status = "clean"
        return {"active": record.active_slug, "status": status}

    # ── converge (Phase B — runtime lifecycle) ───────────────────────────────

    async def converge(
        self,
        stack: StackConfig,
        changed_slots: set[str] | frozenset[str] = frozenset(),
        *,
        unload_pinned: bool = False,
    ) -> ConvergeReport:
        """Drive SlotManager/orchestrator so live runtime matches ``stack``.

        Three passes over one ``SlotManager.list()`` snapshot: load/swap the
        stack's primary slots, route enabled capability rows through the
        orchestrator, and unload dispatchable slots not in the stack
        (declarative replace). Per-slot failures are recorded in the report,
        never raised — a committed config (PR-2a) is never unwound by a
        lifecycle hiccup.

        ``changed_slots`` names the slots whose config Phase A rewrote. A
        dispatchable slot already on the stack's model but listed here is
        restarted so the running server picks up the new config (a profile-only
        change would otherwise leave it serving with stale args).
        """
        if self._slot_manager is None or self._orchestrator is None:
            raise RuntimeError("converge() requires slot_manager and orchestrator")

        report = ConvergeReport([], [], [], [], [], [])
        snapshots = {s.name: s for s in await self._slot_manager.list()}
        touched: set[str] = set()

        # Pass 1 — primary slots (entries carrying a model).
        for entry in stack.slots:
            if not entry.model:
                continue
            touched.add(entry.slot)
            await self._converge_primary(entry, snapshots.get(entry.slot), report, changed_slots)

        # Pass 2 — capability children (enabled rows only).
        await self._converge_capabilities(stack, touched, report)

        # Pass 3 — unload dispatchable slots the stack doesn't touch (pinned
        # ones only with ``unload_pinned``, #3984).
        await self._converge_unload(snapshots, touched, report, unload_pinned=unload_pinned)

        return report

    async def planned_sweep(self, stack: StackConfig) -> tuple[list[str], list[str]]:
        """``(unpinned, pinned)``: the running slots a commit of ``stack`` would sweep (#1511, #3984).

        Stack apply is a declarative replace: converge's pass 3 unloads every
        dispatchable slot the stack does not touch, except pinned ones unless
        the request asks with ``unload_pinned``. The dry-run preview reports
        both lists so the confirm dialog can disclose the teardown, and the
        choice, before the operator commits. Reads one ``SlotManager.list()``
        snapshot and changes nothing; returns ``([], [])`` when no slot manager
        is wired (degraded), since converge does not run then either.
        """
        if self._slot_manager is None:
            return [], []
        snapshots = {s.name: s for s in await self._slot_manager.list()}
        return await self._split_pinned(_unload_targets(snapshots, _stack_touched_slots(stack)))

    async def planned_unloads(
        self, stack: StackConfig, *, unload_pinned: bool = False
    ) -> list[str]:
        """Running slots a commit of ``stack`` would unload right now (#1511).

        Pinned ones are among them only with ``unload_pinned`` (#3984).
        """
        unpinned, pinned = await self.planned_sweep(stack)
        return [*unpinned, *pinned] if unload_pinned else unpinned

    async def _converge_primary(
        self,
        entry: StackSlotEntry,
        snap: Any,
        report: ConvergeReport,
        changed_slots: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """Load / swap / reload / skip one primary slot to match ``entry``."""
        try:
            if snap is not None and snap.state in _TRANSITIONAL:
                report.skipped.append(entry.slot)
                return
            if snap is None or snap.state not in _DISPATCHABLE:
                # Stack apply is operator intent — clear the crash-loop
                # breaker (issue i4) so a parked slot gets a real attempt.
                reset = getattr(self._slot_manager, "reset_load_failures", None)
                if reset is not None:
                    reset(entry.slot)
                await self._slot_manager.load(entry.slot, model_id=entry.model)
                report.loaded.append(entry.slot)
            elif snap.model_id != entry.model:
                await self._slot_manager.swap(entry.slot, entry.model)
                report.swapped.append(entry.slot)
            elif entry.slot in changed_slots:
                # Same model, new config (profile/flags edit): restart so the
                # server relaunches with the rewritten slot file instead of
                # serving on stale args.
                await self._slot_manager.restart(entry.slot)
                report.reloaded.append(entry.slot)
            else:
                report.skipped.append(entry.slot)
        except Exception as exc:  # per-slot failures are reported, not raised
            report.errors.append((entry.slot, str(exc)))

    async def _converge_capabilities(
        self, stack: StackConfig, touched: set[str], report: ConvergeReport
    ) -> None:
        """Route each enabled capability row through ``orchestrator.apply``.

        A stack lists the children it wants ON; disabled rows are skipped here
        and turned off by the unload sweep. Each row's underlying slot name is
        added to ``touched`` so the sweep won't unload it.
        """
        for entry in stack.slots:
            for row in entry.capabilities:
                if not row.enabled:
                    continue
                group = _CHILD_TO_GROUP.get(row.child)
                slot_name = _CHILD_TO_SLOT_NAME.get(row.child)
                if group is None or slot_name is None:
                    if row.child in _RETIRED_CHILDREN:
                        # A stack saved before the lane was retired — skip
                        # quietly rather than failing the whole convergence
                        # (vision is a model property now, not a slot lane).
                        log.info("stack.retired_capability_child_skipped child=%s", row.child)
                        continue
                    report.errors.append((f"capability:{row.child}", "unknown capability child"))
                    continue
                touched.add(slot_name)
                try:
                    await self._orchestrator.apply(
                        group,
                        row.child,
                        {
                            "device": row.device,
                            "provider": row.provider,
                            "model": row.model,
                            "enabled": True,
                        },
                    )
                    report.capabilities_applied.append(f"{slot_name}/{row.child}")
                except Exception as exc:  # recorded, not raised
                    report.errors.append((f"{slot_name}/{row.child}", str(exc)))

    async def _split_pinned(self, names: list[str]) -> tuple[list[str], list[str]]:
        """``(unload, keep)``: the sweep's targets, without the pinned ones (#3984).

        A pinned slot is never unloaded without ``force`` on its own unload
        route, so a stack's declarative replace must not unload it either. A
        slot whose pin cannot be read is kept too: guessing "not pinned" could
        take the memory engine's slot offline. A slot manager with no pin check
        (a test double) sweeps as before.
        """
        is_pinned = getattr(self._slot_manager, "is_pinned", None)
        if not callable(is_pinned):
            return list(names), []
        unload: list[str] = []
        keep: list[str] = []
        for name in names:
            try:
                pinned = bool(await is_pinned(name))
            except Exception:  # unreadable pin: keep the slot (see above)
                pinned = True
            (keep if pinned else unload).append(name)
        return unload, keep

    async def _converge_unload(
        self,
        snapshots: dict[str, Any],
        touched: set[str],
        report: ConvergeReport,
        *,
        unload_pinned: bool = False,
    ) -> None:
        """Unload every dispatchable slot not touched by this stack, except pinned ones.

        Declarative replace: the snapshot is the PRE-converge state, so slots
        loaded/swapped in passes 1-2 are in ``touched`` and never swept.
        Offline/transitional slots are left alone, and pinned slots are kept
        and listed in ``report.kept_pinned`` (#3984) unless ``unload_pinned``
        asks for the whole line-up to go, as ``force`` does on a single unload.
        """
        unload, keep = await self._split_pinned(_unload_targets(snapshots, touched))
        if unload_pinned:
            unload, keep = [*unload, *keep], []
        report.kept_pinned.extend(keep)
        for name in unload:
            try:
                await self._slot_manager.unload(name)
                report.unloaded.append(name)
            except Exception as exc:  # recorded, not raised
                report.errors.append((name, str(exc)))
