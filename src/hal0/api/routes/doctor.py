"""``GET /api/doctor`` — the doctor verdict feed (D6 diagnostics panel).

Composes the same live health seams ``hal0 doctor verify --json`` reports
(API, DNS, runners, capability slots, memory engine, Hermes)
into the ``Diagnosis[]`` shape the dashboard's DiagnosisPanel already
renders (``ui/src/api/hooks/useDiagnoses.ts``) — so once this route lands,
the panel's ``doctorFeedPending`` flips false and its rows drop straight
into the existing generic renderer, unchanged.

In-process callables (``request.app.state`` / sibling route handlers),
never HTTP self-calls — same convention as ``services_health.py``. The
classification itself (``build_checks`` / ``overall_status`` /
``to_diagnosis``) lives in :mod:`hal0.health_report`, the single owner
shared with ``hal0 doctor verify --json`` (this route cannot import
``hal0.cli`` — see that module's docstring for the layering direction).

Mounted at ``/api`` in ``create_app()`` (this file already declares the
full ``/doctor`` path, same pattern as ``power.py``/``throughput.py``).
Classified ADMIN in :mod:`hal0.security.exposure`: the feed surfaces
details from ADMIN-only subsystems (capability slots, memory engine,
services) even though the route itself is a GET.

``POST /api/doctor/bundle`` builds the ``hal0 doctor bundle`` support bundle and
answers it as one ZIP. The API layer does not import ``hal0.cli``, so the route
runs the command as a child process, with an environment built from a short list
plus the box key it needs to ask this API. Logs are
left out unless the caller asks for them. ADMIN, and a POST because one call
runs about a dozen probes.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import shutil
import signal
import tempfile
import zipfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from hal0.api.deps import get_capability_orchestrator
from hal0.api.routes.config import get_urls
from hal0.api.routes.health import health, health_system
from hal0.api.routes.memory_admin import engine_status
from hal0.api.routes.services_health import services_health
from hal0.diagnostics import Diagnosis
from hal0.errors import Hal0Error
from hal0.health_report import build_checks, overall_status, to_diagnosis
from hal0.service_identity import service_key
from hal0.system.seam import hal0_service_home, running_hal0_bin

log = structlog.get_logger(__name__)

router = APIRouter()


class EvidenceOut(BaseModel):
    kind: str
    summary: str
    data: dict[str, Any] = {}


class NextStepOut(BaseModel):
    kind: str
    label: str
    target: str


class DiagnosisOut(BaseModel):
    id: str
    severity: str
    confidence: str
    summary: str
    detail: str = ""
    fixable: bool = False
    evidence: list[EvidenceOut] = []
    next_steps: list[NextStepOut] = []

    @classmethod
    def from_diagnosis(cls, d: Diagnosis) -> DiagnosisOut:
        return cls(**d.to_dict())


class DoctorResponse(BaseModel):
    verdict: str
    diagnoses: list[DiagnosisOut]


async def _safe[T](awaitable: Awaitable[T]) -> T | None:
    """Await ``awaitable``, swallowing any exception to ``None``.

    Mirrors ``doctor_verify._safe_get``'s tolerance (a down subsystem
    yields ``None``, the classifier turns that into a warn/fail row) —
    but for in-process calls instead of HTTP.
    """
    try:
        return await awaitable
    except Exception:
        return None


@router.get("/doctor", response_model=DoctorResponse)
async def get_doctor(request: Request) -> DoctorResponse:
    """The same report card ``hal0 doctor verify --json`` prints, over HTTP."""
    health_payload = await _safe(health())
    urls_payload = await _safe(get_urls(request))
    system_payload = await _safe(health_system(request))
    memory_payload = await _safe(engine_status(request))
    services_payload = await _safe(services_health(request))

    capabilities_payload: dict[str, Any] | None
    try:
        orchestrator = get_capability_orchestrator(request)
    except RuntimeError:
        capabilities_payload = None
    else:
        capabilities_payload = await _safe(orchestrator.get_state())

    checks = build_checks(
        health=health_payload,
        urls=urls_payload,
        system=system_payload,
        capabilities=capabilities_payload,
        memory=memory_payload,
        services=services_payload,
    )
    verdict = overall_status(checks)
    diagnoses = [DiagnosisOut.from_diagnosis(to_diagnosis(c)) for c in checks]
    return DoctorResponse(verdict=verdict, diagnoses=diagnoses)


# ── the support bundle ───────────────────────────────────────────────────────

#: The whole command: each probe has its own 10 s limit, and a box with no GPU
#: tools or a slow journal can spend several of them.
_BUNDLE_TIMEOUT_S: Final[float] = 120.0

#: What the child gets from this process, besides the box key. Never the daemon's own
#: environment: it holds provider keys and tokens the command does not need.
_BUNDLE_ENV: Final[tuple[str, ...]] = ("PATH", "LANG", "TZ", "HAL0_HOME")

#: One build at a time: a second click would only run the same probes again.
_bundle_lock = asyncio.Lock()

# Test seam, a module attribute on purpose.
_spawn: Callable[..., Any] = asyncio.create_subprocess_exec


class BundleBusy(Hal0Error):
    """A diagnostics bundle is already being built."""

    code = "doctor.bundle_busy"
    status = 409


class BundleFailed(Hal0Error):
    """The diagnostics bundle could not be built."""

    code = "doctor.bundle_failed"
    status = 500


class BundleRequest(BaseModel):
    logs: bool = False


async def _answers(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=2)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def _bundle_env(request: Request) -> dict[str, str]:
    env = {k: os.environ[k] for k in _BUNDLE_ENV if k in os.environ}
    env["HOME"] = str(hal0_service_home())
    server = request.scope.get("server")
    if server and server[1]:
        host, port = "127.0.0.1", int(server[1])
        # A box bound to ``::1`` or to one LAN address does not listen on
        # 127.0.0.1; the address this request arrived on does answer.
        if not await _answers(host, port):
            host = str(server[0])
        env["HAL0_API_URL"] = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        if key := service_key(prefer="admin"):
            # The one secret the command needs, and only to ask this same API. It
            # cannot always find it itself: the key may live only in this process's
            # environment, and one found on disk is sent to loopback only.
            env["HAL0_ADMIN_KEY"] = key
    return env


def _zip_dir(root: Path) -> bytes:
    """``root`` as a ZIP whose entries all sit under ``root``'s own name."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                z.write(path, path.relative_to(root.parent))
    return buf.getvalue()


async def _run_bundle(argv: list[str], env: dict[str, str]) -> int:
    """Run the command to its end and return its exit code; never leave it running."""
    proc = await _spawn(
        *argv,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return await asyncio.wait_for(proc.wait(), timeout=_BUNDLE_TIMEOUT_S)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


@router.post("/doctor/bundle", response_class=Response)
async def post_doctor_bundle(request: Request, body: BundleRequest) -> Response:
    """Build the support bundle and answer it as a ZIP. Nothing is kept on the box."""
    if _bundle_lock.locked():
        raise BundleBusy("a diagnostics bundle is already being built; try again in a moment")
    async with _bundle_lock:
        name = f"hal0-diagnostics-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
        tmp = Path(tempfile.mkdtemp(prefix="hal0-diagnostics-"))
        try:
            out = tmp / name
            logs = "yes" if body.logs else "no"
            argv = [
                *(running_hal0_bin(), "doctor", "bundle"),
                *("--out", str(out), "--include-logs", logs),
            ]
            try:
                code = await _run_bundle(argv, await _bundle_env(request))
            except TimeoutError as exc:
                raise BundleFailed("the diagnostics bundle took too long to build") from exc
            except OSError as exc:
                raise BundleFailed("the hal0 command could not be started") from exc
            # 1 means some probes had nothing to report, which the bundle records.
            if code not in (0, 1) or not (out / "manifest.json").is_file():
                log.warning("doctor.bundle_failed", exit_code=code)
                raise BundleFailed(f"hal0 doctor bundle failed (exit code {code})")
            blob = await asyncio.to_thread(_zip_dir, out)
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, True)
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}.zip"',
            "Cache-Control": "no-store",
        },
    )


__all__ = ["router"]
