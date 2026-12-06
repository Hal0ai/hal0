"""MoonshineProvider — CPU STT inference backend (moonshine-onnx).

The STT sibling of :class:`~hal0.providers.kokoro.KokoroProvider`: a
``type=transcription`` slot on ``device=cpu`` runs this engine, while the
same slot on ``device=npu`` runs whisper through the FLM trio — the
device-keyed engine switch, same shape as the tts kokoro⇄qwen3tts pair.

Image API surface (ghcr.io/hal0ai/hal0-runner-moonshine; server source in the
hal0-runner-images repo, runners/moonshine):
  ENTRYPOINT: the FastAPI server — ``container_spec.command`` carries flags
  only (no binary path or subcommand prefix).
  Flags: ``--model_path <dir> --model_arch <arch> --port N --host H``.
  Endpoints:
    GET  /health                  -> {status, model_loaded, model_arch, model_id}
    GET  /v1/models               -> {data: [{id: "moonshine-<arch>-en"}]}
    POST /v1/audio/transcriptions -> OpenAI-compat multipart upload
    WS   /v1/audio/stream         -> live PCM16 @ 16kHz mono (in-container
                                     only — NOT routed by the dispatcher)

Weights:
  Moonshine ships a multi-file ONNX bundle (encoder/decoder ``.ort``/``.onnx``
  + tokenizer JSON) that the single-file curated pull schema can't express,
  so the weights are operator-staged under the model store and the provider
  is in ``SELF_MANAGED_PROVIDERS``. The store is bind-mounted identical-path
  read-only so the profile-baked ``--model_path`` resolves in-container.
  :meth:`MoonshineProvider.container_spec` preflights that path and raises a
  typed error NAMING the missing directory — a container that starts and
  500s on first request is not an acceptable failure mode.

No devices / group_add:
  The upstream moonshine wheel ships only the ONNX CPU execution provider
  (see ``_RUNTIME_TO_HOST_BACKENDS`` in capabilities/catalog.py), so no GPU
  passthrough is emitted.
"""

from __future__ import annotations

import logging
import os
import shlex
from pathlib import Path
from typing import Any

import httpx

from hal0.config import store as model_store_module
from hal0.config.paths import model_store_root
from hal0.errors import Hal0Error
from hal0.http_client import async_client
from hal0.providers._model_path import resolve_model_path
from hal0.providers.base import Mount, Provider, RuntimeLaunchPlan
from hal0.registry.detect import (
    MOONSHINE_ENCODER_FILES,
    unsupported_moonshine_layout,
    unsupported_moonshine_layout_message,
)

log = logging.getLogger(__name__)


# Default profile name if the slot TOML omits one.
_DEFAULT_PROFILE = "moonshine"

# Default slot port (slot TOML normally pins this; matches the server's own
# argparse default so a profile-less dev run lands on the same port).
_DEFAULT_PORT = 8089

# moonshine_server.py only accepts these arch tokens.
_VALID_ARCHS = {"tiny", "tiny_streaming", "base", "small", "small_streaming"}

# Non-streaming: the streaming layout is rejected (#2556), so the fallback arch
# must be one the loadable ``encoder_model.ort`` bundle matches.
_DEFAULT_MODEL_ARCH = "base"

# Health/infer timeouts. Transcription of a long upload is slow on CPU —
# give the read leg headroom.
_HEALTH_TIMEOUT = httpx.Timeout(5.0)
_INFER_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0)


class MoonshineHealthError(Hal0Error):
    """Moonshine health probe failed."""

    code = "slot.not_ready"
    status = 503


class MoonshineInferError(Hal0Error):
    """Moonshine inference call failed."""

    code = "dispatch.upstream_failed"
    status = 502


class MoonshineWeightsMissingError(Hal0Error):
    """The operator-staged Moonshine ONNX bundle is absent.

    Raised at container-spec time (spawn preflight) so the failure names the
    artifact instead of surfacing as a container that starts and 500s.
    """

    code = "slot.weights_missing"
    status = 409


def _derive_arch_from_variant(variant: str) -> str:
    """Map a registry ``metadata.variant`` to a moonshine_server arch.

    Variants look like ``base-en`` / ``small-streaming-en``. The arch enum
    drops the ``-en`` suffix and uses underscores for the streaming flag
    (``small-streaming-en`` → ``small_streaming``). Returns "" when the
    variant doesn't map cleanly so callers fall back to the default.
    """
    if not variant:
        return ""
    norm = variant.strip().lower().removesuffix("-en").replace("-", "_")
    return norm if norm in _VALID_ARCHS else ""


#: The encoder file the in-container loader resolves. ``moonshine_server``'s
#: ``_detect_local_format`` looks for exactly ``encoder_model.{ort,onnx}`` in
#: the directory it is handed (MoonshineOnnxModel builds
#: ``f"{models_dir}/encoder_model.{fmt}"``), so THIS is the marker that makes
#: a directory a usable bundle — not "contains some .ort file".
#:
#: Live gotcha (lxc105, 2026-08-03): the operator-staged tree carries both
#: layouts. ``base-en/quantized/base-en/`` holds ``encoder_model.ort`` and is
#: loadable; the *streaming* variants hold ``encoder.ort`` / ``frontend.ort``
#: — a different, streaming-SDK file set this server cannot consume. Matching
#: on any ``*.ort`` accepted those and produced a container that started and
#: then failed every transcription.
_ENCODER_STEMS: tuple[str, ...] = MOONSHINE_ENCODER_FILES


def _is_loadable_bundle(directory: Path) -> bool:
    """True iff ``directory`` holds the encoder file the loader resolves."""
    return any((directory / name).is_file() for name in _ENCODER_STEMS)


def _find_loadable_bundle(root: Path) -> Path | None:
    """Search ``root`` for the directory holding ``encoder_model.{ort,onnx}``.

    Returns the first match, preferring the shallowest (``root`` itself, then
    its ``quantized`` layouts). ``None`` when the tree holds no bundle this
    server can load.
    """
    if _is_loadable_bundle(root):
        return root
    for name in _ENCODER_STEMS:
        matches = sorted(root.rglob(name), key=lambda p: len(p.parts))
        if matches:
            return matches[0].parent
    return None


def _reject_streaming_variant(root: str, variant: str) -> None:
    """Refuse a variant whose own directory is a streaming-only bundle.

    Without this, ``_resolve_model_leaf`` falls back to the first loadable
    sibling (e.g. ``base-en``) while the arch still comes from the variant, so
    the operator silently gets a different model than the one they chose.
    """
    base = Path(root)
    if not variant or not base.is_dir():
        return
    for d in base.rglob(variant):
        if d.is_dir() and not _is_loadable_bundle(d) and unsupported_moonshine_layout(d):
            raise MoonshineWeightsMissingError(
                unsupported_moonshine_layout_message(str(d)),
                details={"model_path": str(d), "layout": "streaming", "variant": variant},
            )


def _resolve_model_leaf(model_path: str, variant: str) -> str:
    """Pick the directory the moonshine ONNX loader actually wants.

    Staged trees nest the weights under ``<root>/quantized/…`` — sometimes
    ``quantized/<variant>/``, sometimes ``quantized/`` directly. A
    ``--model_path`` pointing at ``<root>`` makes the in-container loader
    fall back to downloading from HuggingFace, so resolve to the leaf that
    actually holds ``encoder_model.{ort,onnx}``. The ``variant`` hint is
    tried first (cheap, exact); otherwise we search the tree. Returns the
    input unchanged when nothing loadable is found — the preflight below is
    what turns that into a named error.
    """
    if not model_path:
        return ""
    candidate = Path(model_path)
    if not candidate.is_dir():
        return model_path
    if _is_loadable_bundle(candidate):
        return str(candidate)
    if variant:
        hinted = candidate / "quantized" / variant
        if hinted.is_dir() and _is_loadable_bundle(hinted):
            return str(hinted)
    found = _find_loadable_bundle(candidate)
    return str(found) if found is not None else model_path


def check_moonshine_weights(model_path: str) -> None:
    """Preflight the operator-staged bundle; raise a typed, named error.

    Shared by :meth:`MoonshineProvider.container_spec` (spawn preflight) and
    the ``hal0 doctor`` voice check so both fail with the same message. An
    EMPTY path is allowed — the server then auto-downloads from HuggingFace,
    which is a legitimate (if slow) first-run path.
    """
    if not model_path:
        return
    root = Path(model_path)
    if not root.is_dir():
        raise MoonshineWeightsMissingError(
            f"moonshine weights directory not found: {model_path} — stage the "
            "multi-file ONNX bundle (encoder/decoder + tokenizer) there, or "
            "clear --model_path from the moonshine profile to allow the "
            "in-container HuggingFace fallback",
            details={"model_path": model_path},
        )
    if _find_loadable_bundle(root) is None:
        if unsupported_moonshine_layout(root):
            raise MoonshineWeightsMissingError(
                unsupported_moonshine_layout_message(model_path),
                details={"model_path": model_path, "layout": "streaming"},
            )
        raise MoonshineWeightsMissingError(
            f"moonshine weights directory {model_path} holds no loadable bundle "
            "— the server resolves encoder_model.ort / encoder_model.onnx, and "
            "no directory under this root has one. A streaming-SDK bundle "
            "(encoder.ort / frontend.ort) is NOT loadable by this image; stage "
            "a non-streaming variant such as base-en/quantized/base-en/",
            details={"model_path": model_path},
        )


def _extra_weight_mounts(model_path: str, store_root: str | Path) -> list[Mount]:
    """Identical-path read-only mounts for weights staged outside the store.

    The slot mounts ``model_store_root()``, but an operator-staged bundle can
    legitimately live elsewhere — and does: on a box whose ``[models].roots``
    is ``/var/lib/hal0/models``, a bundle under ``/mnt/ai-models`` is simply
    not inside the mount, so the container sees nothing and the loader
    silently falls back to a HuggingFace download.

    Mount the resolved path (and its realpath, so a symlink into a separate
    tree resolves in-container too) at the same absolute path, skipping
    anything already covered by the store mount. This restores the behaviour
    of the pre-#620 provider, which mounted the model dir plus its realpath
    parent for exactly this reason.
    """
    if not model_path:
        return []
    root = str(store_root).rstrip("/")

    def _covered(path: str) -> bool:
        return path == root or path.startswith(root + "/")

    out: list[Mount] = []
    seen: set[str] = set()
    for candidate in (model_path, os.path.realpath(model_path)):
        if not candidate.startswith("/") or _covered(candidate) or candidate in seen:
            continue
        seen.add(candidate)
        out.append(Mount(candidate, candidate, read_only=True, selinux="z"))
    return out


def _flag_value(tokens: list[str], flag: str) -> str:
    """Return the value following ``flag`` in an argv token list, or ""."""
    for i, tok in enumerate(tokens[:-1]):
        if tok == flag:
            return tokens[i + 1]
    return ""


class MoonshineProvider(Provider):
    """Provider for the Moonshine ONNX STT backend.

    CPU-only: no GPU devices, no group_add. Weights are operator-staged
    under the model store (``SELF_MANAGED_PROVIDERS``). The container image
    wraps ``moonshine_server.py`` which implements OpenAI-compat
    ``POST /v1/audio/transcriptions``, ``GET /v1/models``, and ``GET /health``.

    Primary deployment path is ``container_spec`` → ``_render_quadlet_from_plan``
    (same pattern as KokoroProvider / Qwen3TTSProvider). ``build_env`` /
    ``start_cmd`` are informational stubs kept for ABC compliance.
    """

    name = "moonshine"

    # ── Provider ABC stubs ─────────────────────────────────────────────────────

    def build_env(
        self,
        slot_cfg: dict[str, Any],
        model_info: dict[str, Any],
    ) -> dict[str, str]:
        """Informational env block (container is self-contained)."""
        return {
            "HAL0_SLOT": str(slot_cfg.get("name", "")),
            "HAL0_RUNTIME": "container",
            "HAL0_PROFILE": str(slot_cfg.get("profile") or _DEFAULT_PROFILE),
        }

    def start_cmd(self, env: dict[str, str]) -> list[str]:
        """Not applicable — systemd starts the container."""
        raise NotImplementedError("MoonshineProvider uses systemd; start_cmd() is unused")

    # ── Image / container spec ─────────────────────────────────────────────────

    def image_ref(self, slot_cfg: dict[str, Any]) -> str:
        """Return the Moonshine toolbox image reference.

        Resolution (#2234 — the same tier order as
        :func:`hal0.providers.container._resolve_image_ref`, shared via
        :func:`hal0.providers._image.resolve_family_image`):
        ``slot_cfg["image_pin"]`` (top-level or ``[slot]``-nested, honored
        verbatim) → ``[slots].default_images["moonshine"]`` (operator family
        default) → the runner registry (``HAL0_RUNNER_IMAGE_MOONSHINE`` env
        override → the ``manifest.json`` pin) — see
        :func:`hal0.runners.resolve_runner_image`.
        """
        from hal0.providers._image import resolve_family_image

        return resolve_family_image(slot_cfg, "moonshine")

    def container_spec(
        self,
        slot_cfg: dict[str, Any],
        model_info: dict[str, Any],
    ) -> RuntimeLaunchPlan:
        """Build a RuntimeLaunchPlan for the Moonshine STT slot.

        The toolbox image ENTRYPOINT is the FastAPI server, so ``command``
        carries only flags. Flags come from the resolved profile
        (``moonshine`` by default), which bakes ``--model_path`` +
        ``--model_arch``. ``--host`` and ``--port`` are always appended
        (argparse last-wins, so the slot's --port beats any --port baked
        into profile flags).

        A registry-bound model (``model_info["path"]``) beats the
        profile-baked --model_path, with the ``quantized/<variant>`` leaf
        resolved so the in-container loader doesn't fall back to a network
        download. The effective path is preflighted via
        :func:`check_moonshine_weights` — missing weights fail HERE, loudly
        and by name, not as a 500 on first request.

        No devices or group_add are emitted — Moonshine is CPU-only.
        Security opts (apparmor/seccomp=unconfined) are required for
        Proxmox LXC deployments (same rationale as the other providers).
        """
        from hal0.providers.container import resolve_named_profile

        port = int(slot_cfg.get("port") or _DEFAULT_PORT)
        profile_name: str = str(slot_cfg.get("profile") or _DEFAULT_PROFILE)
        profile = resolve_named_profile(slot_cfg, profile_name)
        flag_tokens = shlex.split(profile.resolved_flags) if profile.resolved_flags.strip() else []
        store_root = model_store_root()

        # A registry-bound model path beats the profile-baked --model_path,
        # but ONLY when it resolves to a bundle this engine can actually
        # load. Moonshine is a SELF_MANAGED_PROVIDER: the slot needs no
        # model_id, so whatever the manager resolved for a transcription
        # slot may be an unrelated ASR artifact. Live case (lxc105): the
        # lookup handed back a VibeVoice `.gguf`, which would have replaced
        # a perfectly good staged ONNX bundle with a path this server can
        # never load. Falling back to the profile keeps the engine's own
        # operator-staged weights authoritative.
        metadata = model_info.get("metadata") or {}
        variant = str(metadata.get("variant", ""))
        registry_path = str(model_info.get("path") or "")
        if registry_path and _find_loadable_bundle(Path(registry_path)) is None:
            if unsupported_moonshine_layout(registry_path):
                raise MoonshineWeightsMissingError(
                    unsupported_moonshine_layout_message(registry_path),
                    details={"model_path": registry_path, "layout": "streaming"},
                )
            log.info(
                "moonshine.registry_path_ignored path=%s reason=not_a_loadable_bundle",
                registry_path,
            )
            registry_path = ""
        if registry_path:
            _reject_streaming_variant(registry_path, variant)
            model_path = _resolve_model_leaf(registry_path, variant)
            arch = (
                str(model_info.get("model_arch") or "")
                or _derive_arch_from_variant(variant)
                or _flag_value(flag_tokens, "--model_arch")
                or _DEFAULT_MODEL_ARCH
            )
            # Strip the profile's --model_path/--model_arch pair; the
            # registry-resolved values are appended below (argparse
            # last-wins would also work, but a single occurrence keeps the
            # rendered Quadlet legible).
            cleaned: list[str] = []
            skip = False
            for tok in flag_tokens:
                if skip:
                    skip = False
                    continue
                if tok in ("--model_path", "--model_arch"):
                    skip = True
                    continue
                cleaned.append(tok)
            flag_tokens = [*cleaned, "--model_path", model_path, "--model_arch", arch]
        else:
            # The profile-baked path needs the SAME leaf resolution as a
            # registry-bound one: operators stage the tree root (the natural
            # thing to write in a profile), while the loader wants the
            # directory that actually holds encoder_model.{ort,onnx}. Without
            # this the container silently falls back to a HuggingFace
            # download despite the weights sitting right there on disk.
            raw_path = _flag_value(flag_tokens, "--model_path")
            raw_path = resolve_model_path(raw_path, store_root)
            model_path = _resolve_model_leaf(raw_path, _flag_value(flag_tokens, "--model_arch"))
            if model_path != raw_path:
                flag_tokens = [
                    model_path if (i and flag_tokens[i - 1] == "--model_path") else tok
                    for i, tok in enumerate(flag_tokens)
                ]

        # Spawn preflight: fail by artifact name, not by first-request 500.
        check_moonshine_weights(model_path)

        command: list[str] = [
            *flag_tokens,
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
        ]

        mounts = [model_store_module.mount_for(store_root, read_only=True)]
        mounts.extend(_extra_weight_mounts(model_path, store_root))

        return RuntimeLaunchPlan(
            image=self.image_ref(slot_cfg),
            command=command,
            env={},
            # Model store mounted read-only via the shared `mount_for`
            # factory (ML-3) — identical-path so --model_path resolves
            # in-container without translation. Weights staged OUTSIDE the
            # store root get their own identical-path mount (see
            # :func:`_extra_weight_mounts`).
            mounts=mounts,
            # CPU-only: no GPU devices or supplementary groups required.
            devices=[],
            cap_add=[],
            # Required for Proxmox LXC container deployments.
            security_opt=["apparmor=unconfined", "seccomp=unconfined"],
            group_add=[],
            port=port,
            # Port-mapped (not host networking) so it can coexist with the
            # other CPU slots; the Quadlet renderer derives
            # --publish=127.0.0.1:<port>:<port> from spec.port.
            network_mode="",
        )

    # ── Health / infer ─────────────────────────────────────────────────────────

    async def health(self, port: int) -> dict[str, Any]:
        """Probe GET /health on the moonshine-server port.

        NOTE: dead code in the container deployment path — slot health
        checks go through :meth:`ContainerProvider.health`, whose generic
        ``model_loaded`` gating already covers this server's body shape.
        Kept because ``health`` is abstract on the Provider ABC.
        """
        url = f"http://127.0.0.1:{port}/health"
        try:
            async with async_client(timeout=_HEALTH_TIMEOUT) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    body = resp.json()
                    loaded = bool(body.get("model_loaded"))
                    return {
                        "ok": loaded,
                        "status": "ready" if loaded else "loading",
                    }
                return {"ok": False, "status": f"http_{resp.status_code}"}
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            return {"ok": False, "status": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": "exception", "detail": str(exc)}

    async def infer(self, port: int, body: dict[str, Any]) -> dict[str, Any]:
        """Unary transcription passthrough for smoke tests.

        ``body`` carries ``{"file": (filename, bytes, content_type), ...}``
        pre-shaped for a multipart POST; the dispatcher's streaming WS path
        does NOT go through here (in-container only, unrouted).
        """
        url = f"http://127.0.0.1:{port}/v1/audio/transcriptions"
        file_part = body.get("file")
        if file_part is None:
            raise MoonshineInferError(
                "transcription body carries no 'file' part",
                details={"port": port},
            )
        data = {k: v for k, v in body.items() if k != "file" and v is not None}
        try:
            async with async_client(timeout=_INFER_TIMEOUT) as client:
                resp = await client.post(url, files={"file": file_part}, data=data)
                resp.raise_for_status()
                return resp.json()  # type: ignore[no-any-return]
        except httpx.HTTPStatusError as exc:
            raise MoonshineInferError(
                f"Moonshine returned HTTP {exc.response.status_code}",
                details={"port": port, "status_code": exc.response.status_code},
            ) from exc
        except httpx.HTTPError as exc:
            raise MoonshineInferError(
                f"Moonshine transport error: {exc}",
                details={"port": port},
            ) from exc
