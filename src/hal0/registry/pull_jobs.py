"""HuggingFace/FLM pull-job orchestration (extracted from routes/models.py).

This is the request→service seam for the model-pull surface. The raw download
mechanics (``run_pull``/``run_flm_pull``/``make_job``/``persist_pull_job``/
``list_persisted_jobs``) live one layer down in :mod:`hal0.registry.pull`; this
module holds the *orchestration* that used to be inlined in the route handlers:
HF source/capability resolution, registry seeding from an add-by-HF body, the
detached-task scheduler, the progress-event fan-out wrapper, terminal footer
emission, and the persisted-snapshot disk-fallback + reconcile.

Interface contract (the only names route handlers / callers should use):

    load_persisted(model_id, registry=None) -> dict | None
        Read a persisted pull-job snapshot from disk (reconciled), or None.
    reconcile_persisted(persisted, registry=None) -> dict
        Repair a non-terminal snapshot whose worker is gone.
    resolve_pull_source(request, model_id) -> (hf_repo, hf_file)
        Registry row → curated catalogue; raises PullInvalidSource (422).
    resolve_pull_capability(request, model_id, body) -> capability | None
        body → registry → curated; None for ad-hoc → flat layout.
    resolve_pull_source_with_body(request, model_id, body)
        -> PullSource(repo, file, mmproj_file, from_body, draft_file, draft_repo)
    seed_registry_from_body(request, model_id, hf_repo, hf_file, labels, chat_template=None)
        Idempotent upsert of a registry row from body-supplied HF coords.
    schedule_pull_task(app_state, model_id, coro) -> asyncio.Task
        Detached, shutdown-tracked task (NOT a Starlette BackgroundTask).
    run_pull_with_events(job, *, hf_repo, hf_file, registry, hf_token, event_bus, ...)
        run_pull wrapped with decile progress + terminal footer events.
    emit_terminal_pull_event(event_bus, job)
        Shared success/failure/cancellation footer emitter (HF + FLM).
    start_flm_pull(model_id, request, jobs) -> dict
        FLM/NPU background pull sharing the PullJob/SSE plumbing.
    speed_bps(job) / eta_s(job, speed)
        Rolling-rate helpers used by the progress payload.

Route-facing orchestration (the whole start/track/update/cancel surface — the
handlers in ``routes/models.py`` are now request→call→envelope shells over these):

    enqueue(request, *, model_id, run_wrapper=run_pull_with_events) -> dict
        The ``POST /{id}/pull`` flow: in-flight dedup, FLM dispatch, image-model
        refusal (``model.image_asset``), source / capability resolution,
        registry seeding, job creation + queued-snapshot persist,
        ``pull.queued`` emit, detached scheduling. ``run_wrapper`` is
        injected so the route can pass its module-level ``_run_pull_with_events``
        binding — preserving the monkeypatch seam.
    enqueue_update(request, *, model_id, hf_repo, hf_file, dest,
                   run_wrapper=run_pull_with_events) -> dict
        The ``POST /{id}/update`` flow (in-place re-pull over pinned ``dest``);
        the route keeps the 404/422 validation guards (they raise API-layer
        envelopes) and passes the resolved coords in.
    list_all(jobs, registry) -> list[dict]
        The ``GET /pulls`` flow: in-memory plus persisted-terminal, deduped
        (in-memory wins), enriched, active-first sorted.
    status(model_id, jobs, registry) -> dict
        The ``GET /{id}/pull/status`` flow with disk-fallback.
    cancel(model_id, jobs) -> dict
        The ``POST /{id}/pull/cancel`` flow (set the cancel flag; idempotent).
    delete(model_id, jobs) -> None
        The ``DELETE /pulls/{id}`` flow (409 on active, else drop mem + disk).
    build_stream_response(model_id, request) -> StreamingResponse
        The ``GET /{id}/pull/stream`` SSE flow with disk-fallback + shutdown
        short-circuit.

Every function is pure of module state except for the ``request.app.state``
side effects (``model_pull_jobs``, ``model_pull_tasks``, ``events``) they were
already performing in the route layer — see the §3.1 Protocol seams in
``spec-p3-routers.final.md`` for the intended fake-able surface.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, NamedTuple

from fastapi import Request
from fastapi.responses import StreamingResponse

from hal0.registry.curated import get_curated
from hal0.registry.model_store import refuse_during_store_change
from hal0.registry.pull import (
    PullInvalidSource,
    PullJob,
    PullJobNotFound,
    ensure_not_deleting,
    list_persisted_jobs,
    make_job,
    persist_pull_job,
    pull_job_file,
    refuse_image_asset,
    run_flm_pull,
    run_pull,
    worker_process_is_alive,
)
from hal0.upstreams.huggingface import hf_token_from_env


def load_persisted(model_id: str, registry: Any | None = None) -> dict[str, Any] | None:
    """Read a persisted pull-job snapshot from disk, or None if absent/unreadable.

    ``registry`` (when supplied) is forwarded to the reconcile step so a stale
    non-terminal snapshot can be cross-checked against ground truth — an
    install that actually landed is reported ``completed``, not ``failed``.
    """
    path = pull_job_file(model_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    return reconcile_persisted(loaded, registry)


def reconcile_persisted(persisted: dict[str, Any], registry: Any | None = None) -> dict[str, Any]:
    """Repair a persisted snapshot that was left in a non-terminal state.

    An active snapshot is retained only when its exact writing process (PID and
    Linux process-start token) is still alive. This permits install-time pulls
    in a sibling process to remain visible while stale snapshots converge to a
    terminal state after a crash or restart.

    Before declaring it failed, cross-check ground truth (#MR-2): the terminal
    on-disk write is fail-soft, so a pull that actually completed can be left
    with a stale ``running`` snapshot. When ``registry`` knows the id and its
    model file exists on disk, the install landed — surface ``completed``
    (backfilling ``path``/``size_bytes`` from the registry) rather than a
    spurious ``failed``. Only a snapshot with no matching installed file falls
    through to the failed-rewrite. Terminal snapshots (completed/failed/
    cancelled) are returned unchanged.
    """
    if persisted.get("state") in ("queued", "running"):
        if worker_process_is_alive(persisted):
            return persisted
        model_id = persisted.get("model_id")
        if registry is not None and model_id:
            try:
                if registry.has(model_id):
                    model = registry.get(model_id)
                    p = getattr(model, "path", None)
                    if p and Path(p).exists():
                        persisted = dict(persisted)
                        persisted["state"] = "completed"
                        if not persisted.get("path"):
                            persisted["path"] = str(p)
                        size = getattr(model, "size_bytes", None)
                        if size:
                            persisted.setdefault("size_bytes", size)
                        sha = getattr(model, "sha256", None)
                        if sha:
                            persisted.setdefault("sha256", sha)
                        return persisted
            except Exception:
                # A registry hiccup must never raise inside a status poll —
                # degrade to the failed-rewrite below.
                pass
        persisted = dict(persisted)
        persisted["state"] = "failed"
        # A persisted snapshot carries ``error: null`` for a job that never
        # failed, so ``setdefault`` would keep the None (#2723): fill on falsy.
        if not persisted.get("error"):
            persisted["error"] = "pull interrupted by hal0-api restart; re-run the pull"
        if not persisted.get("error_code"):
            persisted["error_code"] = "pull.interrupted"
    return persisted


def resolve_pull_source(request: Request, model_id: str) -> tuple[str, str]:
    """Resolve the (hf_repo, hf_file) tuple for a pull.

    Priority:
      1. The registry entry's ``hf_repo`` + ``hf_filename`` (set by
         ``pick-default`` when the curated catalogue is the source).
      2. The curated catalogue entry for ``model_id``.

    Raises ``PullInvalidSource`` (422) when neither path yields a repo
    + filename — typically because the caller hand-registered a model
    and never set its HF coordinates, or the curated entry is a stub with
    empty coordinates (``qwen3-4b-npu``).
    """
    registry = request.app.state.model_registry
    stored: tuple[str, str] | None = None
    try:
        existing = registry.get(model_id)
        repo = (existing.hf_repo or "").strip()
        filename = (existing.hf_filename or "").strip()
        if repo and filename:
            stored = (repo, filename)
    except Exception:
        pass
    if stored is not None:
        # A stored file name is held to the same rule as one sent with the
        # request (:func:`check_body_hf_coordinates`): it is joined under the
        # models tree, so it must be a relative path inside the repo.
        check_body_hf_coordinates(hf_file=stored[1])
        return stored
    curated = get_curated(model_id)
    # A curated stub without HF coordinates (qwen3-4b-npu) is not pullable;
    # refuse it like an unknown id rather than queue a job that cannot run (#2723).
    if curated is not None and curated.hf_repo.strip() and curated.hf_file.strip():
        check_body_hf_coordinates(hf_file=curated.hf_file.strip())
        return curated.hf_repo.strip(), curated.hf_file.strip()
    raise PullInvalidSource(
        f"no hugging face source for model {model_id!r} — set hf_repo + hf_filename"
        " on the registry entry or pick a curated model id",
        details={"model_id": model_id},
    )


def resolve_pull_capability(
    request: Request,
    model_id: str,
    body: dict[str, Any] | None,
) -> str | None:
    """Resolve the capability for a pull (P3 grouped layout).

    Priority: explicit ``body.capability`` → the registry row's first
    capability → the curated entry's capability. Returns ``None`` for an
    unknown ad-hoc model so :func:`run_pull` falls back to the flat layout.
    """
    if isinstance(body, dict):
        cap_raw = body.get("capability")
        if isinstance(cap_raw, str) and cap_raw.strip():
            return cap_raw.strip()

    try:
        existing = request.app.state.model_registry.get(model_id)
        caps = getattr(existing, "capabilities", None) or []
        if caps:
            return str(caps[0])
    except Exception:
        pass

    curated = get_curated(model_id)
    return (curated.capability or None) if curated is not None else None


def seed_registry_from_body(
    request: Request,
    model_id: str,
    hf_repo: str,
    hf_file: str,
    labels: list[str] | None,
    chat_template: str | None = None,
) -> None:
    """Upsert a registry row for ``model_id`` from body-supplied HF coords.

    The AddByHfModal flow inspects a HF repo, picks a variant, and POSTs
    the pull with the chosen ``hf_repo`` + ``hf_filename`` in the body
    against a brand-new id (e.g. ``user.Qwen3.6-27B-MTP``). Seeding the
    registry here gives ``resolve_pull_source`` something to look up on
    retries / reattach, and lets the dashboard's Models view surface the
    in-flight pull against a real row instead of a phantom id.

    Idempotent: if the row already exists, refresh its HF coordinates
    so a retry with a different variant against the same id stays
    intentional (rather than silently re-pulling the old variant).
    """
    from hal0.config import paths
    from hal0.registry.model import Model
    from hal0.registry.pull import _sanitise_id
    from hal0.registry.store import ModelAlreadyExists

    # Direct callers bypass resolve_pull_source_with_body, so check here too.
    check_body_hf_coordinates(hf_repo=hf_repo, hf_file=hf_file)
    registry = request.app.state.model_registry
    # The id is a directory name here, so sanitise it the way run_pull does
    # for the real destination: a ``..`` id must not lift the row out (#2775).
    provisional_path = str(paths.models_dir() / _sanitise_id(model_id) / hf_file)
    caps = [str(c).strip() for c in (labels or []) if str(c).strip()] or ["chat"]
    # A pinned chat template is a launcher default that only matters at load
    # time (long after the pull finishes), so seed it now while the row is
    # created — the modal closes on pull start and can't sequence a later PUT.
    # The "auto" sentinel means "use the GGUF-embedded template" → no override.
    ct = (chat_template or "").strip()
    pinned_template = ct if ct and ct != "auto" else None
    try:
        existing = registry.get(model_id)
    except Exception:
        existing = None
    if existing is not None:
        # Refresh HF coords so a retry with a different variant lands, and
        # carry a freshly-picked chat template onto the existing row.
        patch: dict[str, Any] = {"hf_repo": hf_repo, "hf_filename": hf_file}
        if pinned_template is not None:
            patch["chat_template"] = pinned_template
        with contextlib.suppress(Exception):
            registry.update(model_id, patch)
        return
    entry = Model(
        id=model_id,
        name=model_id,
        path=provisional_path,
        size_bytes=0,
        capabilities=caps,
        hf_repo=hf_repo,
        hf_filename=hf_file,
        tags=["user-added"],
        metadata={"source": "add-by-hf"},
        chat_template=pinned_template,
    )
    # Race with another caller — the existing row already has coords.
    with contextlib.suppress(ModelAlreadyExists):
        registry.add(entry)


class PullSource(NamedTuple):
    """Where a pull reads from: the model, its optional projector and drafter."""

    repo: str
    file: str
    mmproj_file: str | None
    from_body: bool
    draft_file: str | None = None
    draft_repo: str | None = None


def check_body_hf_coordinates(
    *,
    hf_repo: str | None = None,
    hf_file: str | None = None,
    mmproj_file: str | None = None,
    draft_file: str | None = None,
    draft_repo: str | None = None,
) -> None:
    """Refuse request-supplied HF coordinates that are not safe to use (#2775).

    Repos must be ``org/name``; filenames must be relative paths inside the
    repo (no absolute path, no ``..`` segment). Raises ``PullInvalidSource``
    (422 ``model.invalid_source``) naming the offending field. ``None`` means
    the field was not supplied and is skipped.
    """
    from hal0.upstreams.huggingface import is_safe_repo_filename, is_valid_repo_slug

    for field, repo in (("hf_repo", hf_repo), ("draft_repo", draft_repo)):
        if repo is not None and not is_valid_repo_slug(repo):
            raise PullInvalidSource(
                f"{field} {repo!r} is not a valid org/name HF repo coordinate",
                details={"field": field, "value": repo},
            )
    for field, name in (
        ("hf_filename", hf_file),
        ("mmproj_filename", mmproj_file),
        ("draft_filename", draft_file),
    ):
        if name is not None and not is_safe_repo_filename(name):
            raise PullInvalidSource(
                f"{field} {name!r} must be a relative path inside the repo "
                "(no leading '/', no '..' segment)",
                details={"field": field, "value": name},
            )


def resolve_pull_source_with_body(
    request: Request,
    model_id: str,
    body: dict[str, Any] | None,
) -> PullSource:
    """Resolve the pull's source coordinates with an optional body override.

    Returns a :class:`PullSource` where ``from_body=True`` means the caller
    supplied both coordinate fields in the request payload — the pull route
    uses that flag to decide whether to seed a registry row.

    ``mmproj_file`` (WS-11) resolves body-first (the Add-by-HF modal sends
    ``mmproj_filename`` for vision models), then the curated entry's
    ``mmproj_file``; ``None`` means single-file pull.

    ``draft_file``/``draft_repo`` (ADR-0031 §4) resolve the same way from the
    body's ``draft_filename``/``draft_repo`` and the curated entry's
    ``draft_file``/``draft_repo``; the repo defaults to the model's own.
    ``None`` means no drafter.

    A partial body (only one of the two coordinate fields) is ignored to
    avoid silently mixing a body coord with a stale registry coord; the
    fallback path raises 422 with the existing message so the caller
    gets the same hint they would on an empty body.
    """

    def _text(value: Any) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    mmproj: str | None = None
    draft: str | None = None
    draft_repo: str | None = None
    if isinstance(body, dict):
        mmproj = _text(body.get("mmproj_filename") or body.get("mmproj_file"))
        draft = _text(body.get("draft_filename"))
        draft_repo = _text(body.get("draft_repo"))
        # #2775: every body-supplied coordinate is checked here, before the
        # route seeds a row or schedules a download from it.
        check_body_hf_coordinates(mmproj_file=mmproj, draft_file=draft, draft_repo=draft_repo)
        repo_raw = body.get("hf_repo")
        file_raw = body.get("hf_filename") or body.get("hf_file")
        if isinstance(repo_raw, str) and isinstance(file_raw, str):
            repo = repo_raw.strip()
            file = file_raw.strip()
            if repo and file:
                check_body_hf_coordinates(hf_repo=repo, hf_file=file)
                return PullSource(
                    repo, file, mmproj, True, draft, (draft_repo or repo) if draft else None
                )
    repo, file = resolve_pull_source(request, model_id)
    curated = get_curated(model_id)
    if curated is not None:
        if mmproj is None:
            # Curated vision picks carry their mmproj alongside the main GGUF.
            mmproj = (getattr(curated, "mmproj_file", "") or "").strip() or None
        if draft is None:
            draft = (getattr(curated, "draft_file", "") or "").strip() or None
            if draft:
                draft_repo = (
                    draft_repo or (getattr(curated, "draft_repo", "") or "").strip() or None
                )
        # Companion names from the catalogue get the request's rule too.
        check_body_hf_coordinates(mmproj_file=mmproj, draft_file=draft, draft_repo=draft_repo)
    return PullSource(repo, file, mmproj, False, draft, (draft_repo or repo) if draft else None)


def schedule_pull_task(
    app_state: Any,
    model_id: str,
    coro: Coroutine[Any, Any, None],
) -> asyncio.Task[None]:
    """Launch a pull body as a detached ``asyncio.Task``, tracked for shutdown.

    Deliberately NOT a Starlette ``BackgroundTasks`` entry (issue #1225):
    those run to completion inside the same ASGI call that sent the
    response, which keeps the HTTP connection "in flight" for the whole
    download — uvicorn won't dispatch the ASGI ``lifespan.shutdown`` event
    until every connection (including that one) closes, so a live multi-GB
    pull blocks `systemctl restart hal0-api` until systemd's own stop
    timeout SIGKILLs the process mid-write. Scheduling a detached task lets
    the request return immediately (closing its connection) while the
    download keeps running independently; ``app_state.model_pull_tasks``
    gives the lifespan shutdown path (hal0.api._shutdown_pull_jobs) a
    handle to find and cancel it with a bounded wait.
    """
    task = asyncio.create_task(coro)
    tasks: dict[str, asyncio.Task[None]] = app_state.model_pull_tasks
    tasks[model_id] = task

    def _untrack(t: asyncio.Task[None], _model_id: str = model_id) -> None:
        if tasks.get(_model_id) is t:
            tasks.pop(_model_id, None)

    task.add_done_callback(_untrack)
    return task


async def run_pull_with_events(
    job: PullJob,
    *,
    hf_repo: str,
    hf_file: str,
    registry: Any,
    hf_token: str | None,
    event_bus: Any | None,
    capability: str | None = None,
    mmproj_file: str | None = None,
    draft_file: str | None = None,
    draft_repo: str | None = None,
    dest_override: str | None = None,
) -> None:
    """Wrap ``run_pull`` so footer-visible progress events fan out.

    Emits ``pull.progress`` at each 10% decile (computed lazily — we
    snapshot the deciles already reached on the job's ``_last_decile``
    attr) plus terminal events on success / failure / cancellation. The
    HF download itself is untouched; we listen to the same progress
    signal SSE listens to so the byte counts stay authoritative.

    ``capability`` (P3) routes the download into the capability-grouped store
    layout; it defaults to None → flat layout.
    """
    if event_bus is None:
        try:
            await run_pull(
                job,
                hf_repo=hf_repo,
                hf_file=hf_file,
                registry=registry,
                hf_token=hf_token,
                capability=capability,
                mmproj_file=mmproj_file,
                draft_file=draft_file,
                draft_repo=draft_repo,
                dest_override=dest_override,
            )
        finally:
            # Persist terminal state so a restart-surviving status poll resolves
            # (#626) — in a finally so a re-raised cancellation is still recorded.
            persist_pull_job(job)
        return

    async def _emit_progress() -> None:
        last_decile: int = getattr(job, "_last_pull_decile", -1)
        while job.state in ("queued", "running"):
            event = job.progress_event
            try:
                await asyncio.wait_for(event.wait(), timeout=2.0)
            except TimeoutError:
                continue
            if job.bytes_total > 0:
                pct = int((job.bytes_downloaded / job.bytes_total) * 100)
                decile = pct // 10
                if decile > last_decile and decile >= 1:
                    last_decile = decile
                    job._last_pull_decile = last_decile
                    speed = speed_bps(job)
                    eta = eta_s(job, speed)
                    await event_bus.emit(
                        "pull.progress",
                        "info",
                        f"pull:{job.model_id}",
                        f"{job.model_id}: {decile * 10}%",
                        data={
                            "model_id": job.model_id,
                            "downloaded": job.bytes_downloaded,
                            "total": job.bytes_total,
                            "pct": decile * 10,
                            "speed_bps": speed,
                            "eta_s": eta,
                        },
                    )

    progress_task = asyncio.create_task(_emit_progress())
    task_cancelled = False
    try:
        await run_pull(
            job,
            hf_repo=hf_repo,
            hf_file=hf_file,
            registry=registry,
            hf_token=hf_token,
            capability=capability,
            mmproj_file=mmproj_file,
            draft_file=draft_file,
            draft_repo=draft_repo,
            dest_override=dest_override,
        )
    except asyncio.CancelledError:
        # The TASK was cancelled (issue #1225: hal0-api's lifespan shutdown
        # does this to every in-flight pull). run_pull already recorded
        # job.state = "cancelled" before re-raising, but the terminal
        # footer event below sits AFTER this try/finally, which a
        # propagating CancelledError would otherwise skip — the operator
        # would never see a "pull cancelled" toast. Emit it from here
        # instead, then let the cancellation continue propagating.
        task_cancelled = True
        raise
    finally:
        progress_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await progress_task
        # Persist terminal state so a restart-surviving status poll resolves (#626).
        persist_pull_job(job)
        if task_cancelled:
            with contextlib.suppress(Exception):
                await emit_terminal_pull_event(event_bus, job)

    await emit_terminal_pull_event(event_bus, job)


async def emit_terminal_pull_event(event_bus: Any, job: PullJob) -> None:
    """Emit the success/failure/cancellation footer event for a pull.

    Shared between the HF pull wrapper and the FLM pull background task
    so both surfaces produce the same dashboard footer events.
    """
    if event_bus is None:
        return
    if job.state == "completed":
        await event_bus.emit(
            "pull.completed",
            "info",
            f"pull:{job.model_id}",
            f"{job.model_id}: download complete",
            data={
                "model_id": job.model_id,
                "downloaded": job.bytes_downloaded,
                "total": job.bytes_total,
                "sha256": job.sha256,
                "path": job.path,
            },
        )
    elif job.state == "failed":
        await event_bus.emit(
            "pull.failed",
            "error",
            f"pull:{job.model_id}",
            f"{job.model_id}: {job.error or 'pull failed'}",
            data={
                "model_id": job.model_id,
                "downloaded": job.bytes_downloaded,
                "total": job.bytes_total,
                "error": job.error,
                "error_code": job.error_code,
            },
        )
    elif job.state == "cancelled":
        await event_bus.emit(
            "pull.cancelled",
            "warn",
            f"pull:{job.model_id}",
            f"{job.model_id}: pull cancelled",
            data={
                "model_id": job.model_id,
                "downloaded": job.bytes_downloaded,
                "total": job.bytes_total,
            },
        )


def speed_bps(job: PullJob) -> float:
    """Approximate average bytes/s since the job started."""
    elapsed = max(time.time() - (job.started_at or time.time()), 0.001)
    return job.bytes_downloaded / elapsed


def eta_s(job: PullJob, speed: float) -> float | None:
    """Estimate seconds-to-completion from current rolling speed."""
    if speed <= 0 or job.bytes_total <= 0:
        return None
    remaining = max(job.bytes_total - job.bytes_downloaded, 0)
    return remaining / speed


async def start_flm_pull(
    model_id: str,
    request: Request,
    jobs: dict[str, PullJob],
) -> dict[str, object]:
    """Spawn a background ``flm pull`` job and return the job handle.

    Shares the PullJob/SSE plumbing with the HF pull path so the
    dashboard's pull progress UI works unchanged. The HF-specific
    progress decile + speed/ETA wrapper (:func:`run_pull_with_events`)
    isn't reused here because its progress event payload assumes byte
    deltas from a single HTTP stream — FLM's container emits multiple
    files with its own progress lines and we don't want to misreport
    rate. Footer events are emitted directly around the run.
    """
    job = make_job(model_id)
    ensure_not_deleting(model_id)  # atomic with the insert below (ADR-0026)
    # A download that lands during a store move ends up in the old store (#3987).
    refuse_during_store_change("start the download")
    jobs[model_id] = job
    # Persist the queued snapshot before returning so a status poll resolves
    # even if the daemon restarts before the background task runs (#626).
    persist_pull_job(job)
    registry = request.app.state.model_registry
    event_bus = getattr(request.app.state, "events", None)

    if event_bus is not None:
        await event_bus.emit(
            "pull.queued",
            "info",
            f"pull:{model_id}",
            f"{model_id}: queued (FLM/NPU)",
            data={"model_id": model_id, "source": "flm"},
        )

    async def _run_flm_with_events() -> None:
        try:
            await run_flm_pull(job, tag=model_id, registry=registry)
        finally:
            # Persist terminal state so a restart-surviving status poll resolves (#626).
            persist_pull_job(job)
            if event_bus is not None:
                await emit_terminal_pull_event(event_bus, job)

    schedule_pull_task(request.app.state, model_id, _run_flm_with_events())
    return {
        "id": job.job_id,
        "model_id": model_id,
        "state": job.state,
        "source": "flm",
    }


# ── route-facing orchestration (start / track / update / cancel) ──────────────


async def enqueue(
    request: Request,
    *,
    model_id: str,
    run_wrapper: Any = run_pull_with_events,
) -> dict[str, object]:
    """Start a background HuggingFace (or FLM) pull and return a job handle.

    Idempotent-ish: an in-flight (``queued``/``running``) job for ``model_id``
    is returned rather than duplicated. ``run_wrapper`` is injected so the route
    can pass its module-level ``_run_pull_with_events`` binding, preserving the
    monkeypatch seam; it defaults to the real wrapper for direct callers.
    """
    jobs: dict[str, PullJob] = request.app.state.model_pull_jobs

    # Don't double-pull. A user spamming the wizard's Download button
    # shouldn't kick off two streams against the same HF URL.
    existing = jobs.get(model_id)
    if existing is not None and existing.state in ("queued", "running"):
        return {
            "id": existing.job_id,
            "model_id": model_id,
            "state": existing.state,
            "resumed": True,
        }

    # FLM/NPU tags route through the toolbox container instead of HF.
    # The ``model:tag`` shape is the dispatch signal (HF ids never use
    # colons), validated against the FLM probe so a stray ``foo:bar``
    # falls through to the HF resolver and gets a clean 422.
    from hal0.providers.flm import flm_served_models_async, is_flm_tag

    if ":" in model_id:
        # is_flm_tag reads the FLM catalog; warm a cold cache off the event
        # loop first (#2334). Ids without a colon never read it.
        await flm_served_models_async()
    if is_flm_tag(model_id):
        return await start_flm_pull(model_id, request, jobs)

    # Body is optional — an empty / non-JSON request is the legacy
    # "pull by id" path used by the wizard's Pull-against-curated row.
    body: dict[str, Any] | None = None
    try:
        if int(request.headers.get("content-length") or 0) > 0:
            body = await request.json()
            if not isinstance(body, dict):
                body = None
    except Exception:
        body = None

    # An image model is the ComfyUI catalog's, not the registry's: refuse before a
    # row is seeded, a job exists or a byte moves. Stack imports pull through here.
    body_capability = body.get("capability") if body else None
    refuse_image_asset(model_id, body_capability if isinstance(body_capability, str) else None)

    source = resolve_pull_source_with_body(request, model_id, body)
    hf_repo, hf_file, mmproj_file, from_body = (
        source.repo,
        source.file,
        source.mmproj_file,
        source.from_body,
    )
    draft_file, draft_repo = source.draft_file, source.draft_repo
    # Fork-only quants (ROCmFPX family, IU4, ActiveFPX) have no runner to load
    # them (ADR-0028): refuse before seeding a row or downloading a byte. The
    # selected file name decides, never the registry id: the operator picks
    # that id freely (the Add-from-HF modal suggests one from the repo name,
    # which can name a fork family while the chosen file is plain).
    from hal0.services.models_service import refuse_unsupported_quant

    refuse_unsupported_quant(model_id, None, hf_file)
    # A split GGUF is pulled by its first part; refuse a later one up front
    # (422) rather than failing inside the background task.
    from hal0.registry.pull import _shard_set

    _shard_set(hf_file)
    if draft_file and isinstance(body, dict) and body.get("draft_filename"):
        # ADR-0031 §4: a drafter the operator picked is checked against this
        # target from the two Hub headers BEFORE a row is seeded or a byte
        # downloaded. A curated ``draft_file`` is trusted like ``mmproj_file``;
        # the post-download classification still fills the facts.
        from hal0.errors import UnprocessableEntity
        from hal0.services.models_service import inspect_draft

        verdict = await inspect_draft(
            {
                "hf_repo": hf_repo,
                "hf_filename": hf_file,
                "draft_repo": draft_repo or hf_repo,
                "draft_filename": draft_file,
            }
        )
        if not verdict["fit"]["ok"]:
            raise UnprocessableEntity(
                f"drafter {draft_file} does not fit {hf_file}",
                code="model.draft_mismatch",
                details={"reasons": verdict["fit"]["reasons"]},
            )
    # A download that lands during a store move ends up in the old store
    # (#3987). Checked after the last await and before the registry stub is
    # written, so nothing is written for a refused download and no change can
    # start between this check and the insert below.
    refuse_during_store_change("start the download")
    if from_body:
        labels = body.get("labels") if isinstance(body, dict) else None
        if not isinstance(labels, list):
            labels = None
        chat_template = body.get("chat_template") if isinstance(body, dict) else None
        if not isinstance(chat_template, str):
            chat_template = None
        # #1394: the Add-by-HF modal writes its registry row HERE, not through
        # POST /api/models, so the model-write screen never sees it — a ticked
        # ``vision`` label with no mmproj file picked would seed exactly the
        # projector-less vision row #1393 closed on the other door. Screen the
        # label set against the sidecar this pull will install, BEFORE seeding
        # or scheduling anything. ``require_on_disk=False``: ``mmproj_file`` is
        # an HF filename inside the repo, not a host path — it is downloaded by
        # the job we are about to schedule.
        from hal0.services.models_service import screen_vision_mmproj

        screen_vision_mmproj(labels, mmproj_file, require_on_disk=False)
        seed_registry_from_body(request, model_id, hf_repo, hf_file, labels, chat_template)
    job = make_job(model_id)
    ensure_not_deleting(model_id)  # atomic with the insert below (ADR-0026)
    jobs[model_id] = job
    # Persist the queued snapshot before returning so a status poll resolves
    # even if the daemon restarts before the background task runs (#626).
    persist_pull_job(job)

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "pull.queued",
            "info",
            f"pull:{model_id}",
            f"{model_id}: queued ({hf_repo}/{hf_file})",
            data={"model_id": model_id, "hf_repo": hf_repo, "hf_file": hf_file},
        )

    hf_token = hf_token_from_env()
    registry = request.app.state.model_registry
    # P3: route the download into the capability-grouped store layout when the
    # capability is resolvable (body → registry → curated); None → flat fallback.
    capability = resolve_pull_capability(request, model_id, body)
    schedule_pull_task(
        request.app.state,
        model_id,
        run_wrapper(
            job,
            hf_repo=hf_repo,
            hf_file=hf_file,
            registry=registry,
            hf_token=hf_token,
            event_bus=event_bus,
            capability=capability,
            mmproj_file=mmproj_file,
            draft_file=draft_file,
            draft_repo=draft_repo,
        ),
    )
    out: dict[str, object] = {
        "id": job.job_id,
        "model_id": model_id,
        "state": job.state,
        "hf_repo": hf_repo,
        "hf_file": hf_file,
    }
    if mmproj_file:
        out["mmproj_file"] = mmproj_file
    if draft_file:
        out["draft_file"] = draft_file
    return out


async def enqueue_update(
    request: Request,
    *,
    model_id: str,
    hf_repo: str,
    hf_file: str,
    dest: str,
    run_wrapper: Any = run_pull_with_events,
) -> dict[str, object]:
    """Re-pull a model's HF file over its installed bytes (in place).

    The caller (route) has already validated that the model exists, carries HF
    coordinates, and has a single-file ``dest`` to replace. Idempotent-ish: an
    in-flight job for the id is returned rather than duplicated. ``run_wrapper``
    is injected to preserve the ``_run_pull_with_events`` monkeypatch seam.
    """
    jobs: dict[str, PullJob] = request.app.state.model_pull_jobs
    in_flight = jobs.get(model_id)
    if in_flight is not None and in_flight.state in ("queued", "running"):
        return {
            "id": in_flight.job_id,
            "model_id": model_id,
            "state": in_flight.state,
            "resumed": True,
        }

    job = make_job(model_id)
    ensure_not_deleting(model_id)  # atomic with the insert below (ADR-0026)
    # A download that lands during a store move ends up in the old store (#3987).
    refuse_during_store_change("start the download")
    jobs[model_id] = job
    persist_pull_job(job)

    registry = request.app.state.model_registry
    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "pull.queued",
            "info",
            f"pull:{model_id}",
            f"{model_id}: update queued ({hf_repo}/{hf_file})",
            data={"model_id": model_id, "hf_repo": hf_repo, "hf_file": hf_file, "update": True},
        )

    hf_token = hf_token_from_env()
    schedule_pull_task(
        request.app.state,
        model_id,
        run_wrapper(
            job,
            hf_repo=hf_repo,
            hf_file=hf_file,
            registry=registry,
            hf_token=hf_token,
            event_bus=event_bus,
            dest_override=dest,
        ),
    )
    return {
        "id": job.job_id,
        "model_id": model_id,
        "state": job.state,
        "hf_repo": hf_repo,
        "hf_file": hf_file,
        "dest_path": dest,
        "update": True,
    }


def list_all(jobs: dict[str, PullJob], registry: Any) -> list[dict[str, Any]]:
    """Return all pull jobs (active persisted + in-memory + terminal snapshots).

    Dedup: in-memory jobs win over persisted snapshots for the same model_id.
    Entries are enriched via :func:`hal0.services.models_service.pull_entry` and
    sorted active-first, then by ``started_at`` descending.
    """
    from hal0.services.models_service import pull_entry

    # Persisted active jobs may belong to an external process, such as the
    # install-time brain pull. Reconcile each through the process-identity and
    # installed-file checks shared with the per-model status route.
    persisted = list_persisted_jobs()
    by_model: dict[str, dict[str, Any]] = {}
    for p in persisted:
        mid = p.get("model_id")
        if isinstance(mid, str) and mid:
            by_model[mid] = reconcile_persisted(p, registry)

    # Overlay in-memory jobs (they win — reflect live state)
    for mid, job in jobs.items():
        by_model[mid] = job.as_dict()

    result: list[dict[str, Any]] = [
        pull_entry(data, mid, registry) for mid, data in by_model.items()
    ]
    result.sort(
        key=lambda e: (
            0 if e.get("state") in ("queued", "running") else 1,
            -(e.get("started_at") or 0),
        )
    )
    return result


def status(model_id: str, jobs: dict[str, PullJob], registry: Any) -> dict[str, object]:
    """Return the current pull job for ``model_id``, with on-disk fallback.

    Falls back to the persisted store (#626) so a status poll still resolves
    after an ``hal0-api`` restart wiped the process-local dict.
    """
    job = jobs.get(model_id)
    if job is None:
        persisted = load_persisted(model_id, registry)
        if persisted is not None:
            return persisted
        raise PullJobNotFound(
            f"no pull job for model {model_id!r}",
            details={"model_id": model_id},
        )
    return job.as_dict()


def cancel(model_id: str, jobs: dict[str, PullJob]) -> dict[str, object]:
    """Request cancellation of an in-flight pull (idempotent).

    Sets the job's cancel flag; a download stops at once, even mid-read
    (#3986). Cancelling a terminal job is a no-op.
    """
    job = jobs.get(model_id)
    if job is None:
        raise PullJobNotFound(
            f"no pull job for model {model_id!r}",
            details={"model_id": model_id},
        )
    if job.state in ("queued", "running"):
        job.cancel_requested = True
    return job.as_dict()


def delete(model_id: str, jobs: dict[str, PullJob]) -> None:
    """Clear a terminal pull job from memory + disk.

    Raises ``Conflict`` (409) if the job is still active (queued/running), and
    ``PullJobNotFound`` (404) if nothing was present in memory or on disk.
    """
    # Check in-memory first — active jobs must not be cleared
    job = jobs.get(model_id)
    if job is not None and job.state in ("queued", "running"):
        from hal0.errors import Conflict

        raise Conflict(
            f"pull job for {model_id!r} is still active (state={job.state})",
            code="pull.active",
            details={"model_id": model_id, "state": job.state},
        )

    # Remove from in-memory dict
    deleted_mem = jobs.pop(model_id, None) is not None

    # Remove persisted file
    deleted_disk = False
    with contextlib.suppress(OSError):
        p = pull_job_file(model_id)
        if p.exists():
            p.unlink()
            deleted_disk = True

    if not deleted_mem and not deleted_disk:
        raise PullJobNotFound(
            f"no pull job for model {model_id!r}",
            details={"model_id": model_id},
        )


def build_stream_response(model_id: str, request: Request) -> StreamingResponse:
    """SSE stream of pull progress, with on-disk fallback + shutdown short-circuit.

    Emits one ``data:`` frame at start, then one per progress signal (or a 5s
    keep-alive), and a final terminal frame. When the in-memory job is absent
    (e.g. after an ``hal0-api`` restart) it serves one terminal frame from the
    persisted snapshot (#626) and closes.
    """
    jobs: dict[str, PullJob] = request.app.state.model_pull_jobs
    job = jobs.get(model_id)
    if job is None:
        persisted = load_persisted(model_id, request.app.state.model_registry)
        if persisted is not None:
            # Serve one terminal frame from the persisted snapshot so the
            # client's SSE consumer sees the final state and can close.
            async def _gen_persisted() -> Any:
                yield f"data: {json.dumps(persisted)}\n\n"

            return StreamingResponse(
                _gen_persisted(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        raise PullJobNotFound(
            f"no pull job for model {model_id!r}",
            details={"model_id": model_id},
        )

    shutting_down: asyncio.Event | None = getattr(request.app.state, "shutting_down", None)

    async def _gen() -> Any:
        # Emit an immediate snapshot so SSE clients don't sit at zero
        # while waiting for the first progress signal.
        yield f"data: {json.dumps(job.as_dict())}\n\n"
        while job.state in ("queued", "running"):
            # hal0-api shutdown (issue #1225): don't leave this generator
            # dangling open — bound the wait on the shutdown flag so uvicorn's
            # graceful-shutdown connection drain isn't blocked by a live pull.
            if shutting_down is not None and shutting_down.is_set():
                break
            event = job.progress_event
            try:
                await asyncio.wait_for(event.wait(), timeout=5.0)
            except TimeoutError:
                if shutting_down is not None and shutting_down.is_set():
                    break
                # Keep-alive — surfaces stuck downloads without closing
                # the stream.
                yield f"data: {json.dumps(job.as_dict())}\n\n"
                continue
            yield f"data: {json.dumps(job.as_dict())}\n\n"
        # One terminal frame so the UI sees the final state and can close.
        yield f"data: {json.dumps(job.as_dict())}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
