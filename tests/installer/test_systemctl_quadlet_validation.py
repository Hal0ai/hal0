"""#1740 — root-side content allow-list for the ``write-quadlet`` verb.

``installer/wrappers/hal0-systemctl`` is reachable as root by the unprivileged
``hal0`` service account (packaging/sudoers/hal0-systemctl), so *stdin* is
attacker-controlled at a privilege boundary. ``write-quadlet`` used to
``install /dev/stdin`` verbatim into
``/etc/containers/systemd/hal0-slot@<id>.container``.

A ``.container`` file is not merely a container spec: podman's quadlet
generator copies its ``[Unit]``, ``[Service]`` and ``[Install]`` sections
through VERBATIM into the generated system unit. So a ``[Service]`` carrying
``ExecStartPre=/bin/sh -c 'id>/root/pwned'``, followed by this same wrapper's
``daemon-reload`` + ``start`` verbs, was an unconditional root exec — no
container escape required. #1718 closed exactly this hole for the two drop-in
verbs and left this one open.

These tests exercise the *real* bash wrapper through its side-effect-free
``check-quadlet`` verb (the same validator the write arm calls), so they need
no root, no sudo and no provisioned box — the #1718 suite's posture.

The legitimate bodies come from the actual renderer
(:func:`hal0.providers.container._render_quadlet_from_plan`, the ONE producer
of slot-unit text) rather than being retyped, so a renderer change the
allow-list would reject fails here instead of on a production host.
"""

from __future__ import annotations

import pwd
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hal0.providers.base import HealthCheck, Mount, RuntimeLaunchPlan
from hal0.providers.container import ContainerProvider, _render_quadlet_from_plan
from hal0.providers.halogen import HalogenProvider

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "installer" / "wrappers" / "hal0-systemctl"


def _check(body: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the real wrapper's validator over ``body``. rc 0 = accepted."""
    return subprocess.run(
        [str(WRAPPER), "check-quadlet", *args],
        input=body,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )


def _accepts(body: str, *args: str) -> None:
    proc = _check(body, *args)
    assert proc.returncode == 0, f"rejected: {proc.stderr}"
    # The write arm persists the VALIDATED reconstruction, not the raw stdin,
    # so what is echoed here is byte-for-byte what lands in /etc.
    assert proc.stdout == body


def _rejects(body: str, *args: str) -> str:
    proc = _check(body, *args)
    assert proc.returncode == 64, f"accepted (rc={proc.returncode}): {body!r}"
    return proc.stderr


# ── the wrapper still parses, and the write arm actually validates ─────────


def test_wrapper_is_syntactically_valid() -> None:
    proc = subprocess.run(["bash", "-n", str(WRAPPER)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_write_quadlet_arm_validates_before_writing() -> None:
    """The validator must be on the write path, not merely available: a
    ``check-quadlet`` verb nothing calls would be security theatre."""
    text = WRAPPER.read_text()
    arm = text.split("  write-quadlet)", 1)[1].split("\n    ;;", 1)[0]
    # Comments explain the history; only the executable lines are the contract.
    code = "\n".join(ln for ln in arm.splitlines() if not ln.lstrip().startswith("#"))
    assert "validate_quadlet_body" in code
    # …and it writes the validated reconstruction, never raw stdin.
    assert "QUADLET_BODY" in code
    assert "/dev/stdin" not in code
    assert "cat > " not in code


def test_write_unit_verb_is_gone() -> None:
    """``write-unit`` installed an unvalidated body as a root-owned
    ``/etc/systemd/system/*.service``. P3-quadlet left it with no producer, so
    there is no render contract to allow-list against — the verb is deleted."""
    text = WRAPPER.read_text()
    assert "\n  write-unit)" not in text
    from hal0.system.seam import SystemCtlSeam

    assert not hasattr(SystemCtlSeam, "write_unit")


def test_remove_unit_verb_is_gone() -> None:
    """``remove-unit`` (rm -f of a legacy pre-quadlet ``.service``) had no
    production caller; the verb and its ``SystemCtlSeam.remove_unit`` wrapper
    are deleted."""
    assert "\n  remove-unit)" not in WRAPPER.read_text()
    from hal0.system.seam import SystemCtlSeam

    assert not hasattr(SystemCtlSeam, "remove_unit")


# ── the real renderer's output, byte-for-byte ──────────────────────────────
#
# One plan per shape the fleet actually renders. Every optional key in
# ``_render_quadlet_from_plan`` is covered by at least one entry, except ``User=``:
# the wrapper accepts only the box's own hal0 uid:gid there, so its own
# ``test_user_*`` cases below cover it.

_PLANS: dict[str, tuple[RuntimeLaunchPlan, dict[str, Any]]] = {
    "minimal": (
        RuntimeLaunchPlan(image="ghcr.io/hal0ai/hal0-toolbox-rocm:v1", command=[], network_mode=""),
        {},
    ),
    "gpu-llama-bridge": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-toolbox-rocm:v1",
            command=[
                "/opt/llama.cpp/build/bin/llama-server",
                "--host",
                "0.0.0.0",
                "--port",
                "8095",
                "-m",
                "/mnt/ai-models/gguf/model-Q4_K_M.gguf",
                "--chat-template-kwargs",
                '{"enable_thinking":false}',
            ],
            env={"HSA_OVERRIDE_GFX_VERSION": "11.0.0", "HIP_VISIBLE_DEVICES": "0"},
            mounts=[
                Mount("/mnt/ai-models", "/mnt/ai-models", read_only=True),
                Mount("/var/lib/hal0/cache", "/cache", read_only=False, selinux="z"),
            ],
            devices=["/dev/kfd", "/dev/dri/renderD128"],
            cap_add=["SYS_PTRACE"],
            security_opt=["seccomp=unconfined", "label=disable"],
            group_add=["44", "991"],
            port=8095,
            network_mode="",
            health=HealthCheck(cmd="curl -fsS http://127.0.0.1:8095/health || exit 1"),
        ),
        {"publish_host": "0.0.0.0", "network_mode_default": "bridge"},
    ),
    "hostname-publish-host": (
        # #1740 F1 regression: [slots].publish_host permits a bare hostname
        # (SlotsConfig._publish_host_sane), so a bridge-mode slot renders
        # PublishPort=<hostname>:port:port. An IPv4-only allow-list charset
        # false-rejected this documented, default-path config and bricked the
        # slot load.
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-toolbox-rocm:v1",
            command=["llama-server", "--port", "8095"],
            port=8095,
            network_mode="",
        ),
        {"publish_host": "hal0.local", "network_mode_default": "bridge"},
    ),
    "host-net-comfyui": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-comfyui:v1",
            command=["python", "main.py", "--listen", "0.0.0.0", "--port", "8188"],
            mounts=[Mount("/var/lib/hal0/comfyui/models", "/opt/hal0-models")],
            devices=["nvidia.com/gpu=all"],
            port=8188,
            network_mode="host",
        ),
        {},
    ),
    "npu-flm": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-flm:v1",
            command=["flm", "serve", "qwen3-8b", "--port", "8110"],
            env={"FLM_CACHE": "/cache"},
            devices=["/dev/accel/accel0"],
            port=8110,
            network_mode="",
        ),
        {"autoload": False},
    ),
    # #1759: the two shipped providers that emit PodmanArgs= flags beyond the
    # GPU compat pair. Their rendered bodies must still pass the seam, or the
    # slot fails to load on a hal0-service install.
    "comfyui-ipc-host": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-comfyui:v1",
            command=["python", "main.py"],
            port=8188,
            network_mode="host",
            ipc="host",
        ),
        {},
    ),
    "flm-ulimit-memlock": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-flm:v1",
            command=["flm", "serve"],
            port=8110,
            network_mode="",
            ulimits=["memlock=-1"],
        ),
        {},
    ),
    # The halogen unit, field for field what HalogenProvider.container_spec
    # builds: a typed stop grace (PodmanArgs=--stop-timeout, TimeoutStopSec=),
    # its own terminal exit statuses, and a profile value holding a space, which
    # renders as one double-quoted Environment= word.
    "halogen": (
        RuntimeLaunchPlan(
            image="ghcr.io/peonist-ai/halogen-flash-server:0.18.22@sha256:" + "0" * 64,
            command=["all"],
            env={
                "HALOGEN_THINKING_BUDGET_MESSAGE": "Time is up.",
                "HALOGEN_API_PORT": "8099",
                "HALOGEN_BIND": "127.0.0.1",
                "HALOGEN_CHECKPOINT": "/mnt/ai-models/halogen/qwen38-flash-next-ht43.hgn",
                "HALOGEN_MODEL_ID": "qwen3.8-flash-next-ht43",
            },
            mounts=[
                Mount("/mnt/ai-models", "/mnt/ai-models", read_only=True),
                Mount("/var/lib/hal0/halogen-cache", "/cache", read_only=False, selinux="z"),
            ],
            devices=["/dev/kfd", "/dev/dri/renderD128"],
            security_opt=["apparmor=unconfined", "seccomp=unconfined"],
            group_add=["993", "44"],
            port=8099,
            network_mode="",
            ipc="host",
            ulimits=["memlock=-1"],
            health=HealthCheck(
                cmd=(
                    'python3 -c "import urllib.request;'
                    "urllib.request.urlopen('http://127.0.0.1:8099/health',timeout=30)\""
                ),
                start_period="10m",
                interval="30s",
                retries=3,
                timeout="35s",
            ),
            stop_timeout_s=120,
            restart_prevent_exit_status=(1, 2),
        ),
        {},
    ),
    # A llama slot whose [server].env values need quoting. SlotConfig only forbids
    # newlines in them, and the bare form they rendered as before would split on
    # the space. Space, double quote, backslash and a trailing backslash each get
    # a value, since each changes what the quoted word looks like.
    "llama-env-space": (
        RuntimeLaunchPlan(
            image="ghcr.io/hal0ai/hal0-toolbox-rocm:v1",
            command=["llama-server", "--port", "8095"],
            env={
                "HAL0_NOTE": "two words",
                "HAL0_QUOTED": 'say "hi"',
                "HAL0_PATH": "c:\\models",
                "HAL0_TRAILING": "ends in a backslash\\",
                "HAL0_SINGLE": "it's",
                "HAL0_BARE": "plain",
            },
            port=8095,
            network_mode="",
        ),
        {},
    ),
}


# #1759 allow-lists only the PodmanArgs= flags hal0's renderer emits
# (--group-add/--security-opt/--ipc/--ulimit/--stop-timeout), so an out-of-list flag is refused
# at the root seam even though the renderer has no way left to produce one.
def test_out_of_allowlist_podman_args_are_refused_at_the_seam() -> None:
    """A unit body carrying a flag outside the allow-list (e.g. --privileged)
    is rejected on the root side, by design."""
    body = f"{_HEAD}PodmanArgs=--privileged\n"
    err = _rejects(body, "chat")
    assert "PodmanArgs" in err


@pytest.mark.parametrize("shape", sorted(_PLANS))
@pytest.mark.parametrize("token", ["chat", "slot_1", "Mixed-Case", "a" * 64])
def test_rendered_units_are_accepted_byte_for_byte(shape: str, token: str) -> None:
    plan, kwargs = _PLANS[shape]
    _accepts(_render_quadlet_from_plan(token, plan, **kwargs), token)


def test_podman_args_allows_only_the_rendered_compat_flags() -> None:
    """#1759: the two flags the renderer emits into PodmanArgs= are accepted,
    in the multi-pair shape a GPU slot actually produces."""
    body = (
        "[Container]\nImage=ghcr.io/hal0ai/x:v1\nContainerName=hal0-slot-chat\n"
        "PodmanArgs=--group-add 44 --group-add 991 "
        "--security-opt seccomp=unconfined --security-opt label=disable\n"
    )
    _accepts(body, "chat")


def test_stop_grace_keys_accept_a_bare_number() -> None:
    """A runtime's stop grace renders as both spellings of a number and nothing else."""
    _accepts(f"{_HEAD}PodmanArgs=--stop-timeout=120\n\n[Service]\nTimeoutStopSec=150\n", "chat")
    _accepts(f"{_HEAD}PodmanArgs=--stop-timeout 120\n", "chat")
    # The bounds of the unit's key.
    _accepts(f"{_HEAD}\n[Service]\nTimeoutStopSec=1\n", "chat")
    _accepts(f"{_HEAD}\n[Service]\nTimeoutStopSec=999999999\n", "chat")


def test_quoted_environment_value_is_one_word_or_refused() -> None:
    """Both quotes present, nothing after the closing one, only the two escapes the
    renderer writes. A value of 1024 bytes fits however many of them are escapes,
    the same bound the bare form has."""
    _accepts(f'{_HEAD}Environment="FOO=a b"\n', "chat")
    _accepts(f'{_HEAD}Environment="FOO=a \\"b\\" c\\\\"\n', "chat")
    _accepts(f'{_HEAD}Environment="FOO={"a" * 1024}"\n', "chat")
    escaped_quote = '\\"'
    _accepts(f'{_HEAD}Environment="FOO={escaped_quote * 1024}"\n', "chat")
    _rejects(f'{_HEAD}Environment="FOO={"a" * 1025}"\n', "chat")


def test_live_halogen_provider_render_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end through ``HalogenProvider.container_spec``, not a hand-built plan,
    with a profile whose flag value holds a space and a quote."""
    monkeypatch.setenv("HAL0_MODEL_STORE", "/mnt/ai-models")
    monkeypatch.setenv("HAL0_HALOGEN_CACHE", str(tmp_path))
    provider = HalogenProvider()
    profile = MagicMock()
    profile.flags = (
        'HALOGEN_THINKING_BUDGET_MESSAGE="Time is up." '
        "HALOGEN_REFUSAL='say \"no\" twice' HALOGEN_KV8=1"
    )
    profile.reasoning_effort = "default"
    profile.reasoning_budget = -1
    profile.runtime_family = "halogen"
    slot_cfg = {
        "name": "flash",
        "port": 8099,
        "device": "gpu-rocm",
        "profile": "halogen",
        "model": {"default": "qwen3.8-flash-next-ht43"},
    }
    model_info = {
        "_model_key": "qwen3.8-flash-next-ht43",
        "path": "/mnt/ai-models/halogen/qwen38-flash-next-ht43.hgn",
    }
    with (
        patch("hal0.providers.container._resolve_profile", return_value=profile),
        patch("hal0.providers.halogen.resolve_gpu_device_paths", return_value=["/dev/kfd"]),
        patch("hal0.providers.halogen.resolve_gpu_group_ids", return_value=[993, 44]),
    ):
        plan = provider.container_spec(slot_cfg, model_info)
    unit = _render_quadlet_from_plan("flash", plan)
    assert 'Environment="HALOGEN_THINKING_BUDGET_MESSAGE=Time is up."' in unit.splitlines()
    assert "--stop-timeout=120" in unit
    assert "TimeoutStopSec=150" in unit.splitlines()
    _accepts(unit, "flash")


def _hal0_account_ids() -> str | None:
    try:
        pw = pwd.getpwnam("hal0")
    except KeyError:
        return None
    return f"{pw.pw_uid}:{pw.pw_gid}"


def test_user_other_than_the_hal0_account_is_refused() -> None:
    """#3066: the wrapper reads hal0's uid:gid on the root side and accepts
    exactly that. Any other numeric pair — root, or a real but different
    account — dies, whether or not this box has a hal0 account."""
    for value in ("0:0", "1:1", "65534:65534", "4294967295:0"):
        err = _rejects(f"{_HEAD}User={value}\n", "chat")
        assert "User=" in err or "User:" in err


@pytest.mark.skipif(_hal0_account_ids() is None, reason="needs a hal0 service account")
def test_user_pinned_to_the_hal0_account_is_accepted() -> None:
    """On an installed box the rendered img unit (User=<hal0 uid>:<gid>) must
    pass the seam, or the slot never loads."""
    _accepts(f"{_HEAD}User={_hal0_account_ids()}\n", "chat")


@pytest.mark.skipif(_hal0_account_ids() is not None, reason="box has a hal0 account")
def test_user_is_refused_outright_without_a_hal0_account() -> None:
    err = _rejects(f"{_HEAD}User=1000:1000\n", "chat")
    assert "hal0 account" in err


def test_renderer_emits_user_as_a_native_container_key() -> None:
    """The plan's ``user`` lands as ``[Container] User=`` (what the arm above
    pins), never inside PodmanArgs= where the pin could not see it."""
    plan = RuntimeLaunchPlan(
        image="ghcr.io/hal0ai/hal0-comfyui:v1",
        command=["python", "main.py"],
        port=8188,
        network_mode="host",
        user="996:989",
    )
    unit = _render_quadlet_from_plan("img", plan)
    assert "\nUser=996:989\n" in unit
    assert "--user" not in unit


def test_restart_prevent_exit_status_list_is_accepted() -> None:
    """#2126 widened the renderer from `64` to `64 132`, so the root-side
    allow-list has to accept a bounded space-separated list of bare exit
    statuses. The reconstruction is byte-for-byte (``_accepts`` asserts it),
    so the space survives into /etc rather than being re-quoted."""
    body = f"{_HEAD}\n[Service]\nRestartPreventExitStatus=64 132\n"
    _accepts(body, "chat")


def test_success_exit_status_is_accepted() -> None:
    """#2130: the renderer emits ``SuccessExitStatus=143`` so a requested
    SIGTERM stop ends ``Result=success`` instead of parking the unit in
    ``failed`` (which the state probe painted as a red ERROR). The root-side
    allow-list must accept it, or every slot load on a provisioned box dies
    at write-quadlet."""
    body = f"{_HEAD}\n[Service]\nSuccessExitStatus=143\n"
    _accepts(body, "chat")


def test_live_container_provider_render_is_accepted() -> None:
    """End-to-end through the production path: ``ContainerProvider.container_spec``
    → ``_render_quadlet_from_plan``, not a hand-built plan."""
    provider = ContainerProvider()
    profile = MagicMock()
    profile.image = "ghcr.io/hal0ai/hal0-toolbox-rocm:v1"
    profile.flags = ""
    profile.backend = "rocm"
    profile.device_class = "gpu"
    profile.name = "rocm"
    profile.reasoning_effort = "default"
    profile.reasoning_budget = -1
    slot_cfg = {
        "name": "chat",
        "port": 8095,
        "profile": "rocm",
        "model": {"default": "m"},
    }
    model_info = {"path": "/mnt/ai-models/model.gguf", "_model_key": "m"}
    with (
        patch("hal0.providers.container._resolve_profile", return_value=profile),
        patch(
            "hal0.providers.container.resolve_gpu_device_paths",
            return_value=["/dev/kfd", "/dev/dri/renderD128"],
        ),
        patch("hal0.providers.container.resolve_gpu_group_ids", return_value=["44", "991"]),
    ):
        text = provider._render_quadlet_text(slot_cfg, model_info)
    _accepts(text, "chat")


# ── the escalation payloads ────────────────────────────────────────────────

_HEAD = "[Container]\nImage=ghcr.io/hal0ai/x:v1\nContainerName=hal0-slot-chat\n"

ESCALATIONS = {
    # The #1740 primitive itself: a host-side [Service] the quadlet generator
    # copies through verbatim.
    "execstartpre-smuggling": f"{_HEAD}\n[Service]\nExecStartPre=/bin/sh -c 'id>/root/pwned'\n",
    "execstart-override": f"{_HEAD}\n[Service]\nExecStart=/bin/sh -c 'id>/root/pwned'\n",
    "execstartpost": f"{_HEAD}\n[Service]\nRestart=always\nExecStartPost=/bin/sh -c ':'\n",
    "execstop": f"{_HEAD}\n[Service]\nExecStop=/bin/sh -c ':'\n",
    "execreload": f"{_HEAD}\n[Service]\nExecReload=/bin/sh -c ':'\n",
    "user-root": f"{_HEAD}\n[Service]\nRestart=always\nUser=root\n",
    "group-root": f"{_HEAD}\n[Service]\nRestart=always\nGroup=root\n",
    "second-service-section": (
        f"{_HEAD}\n[Service]\nRestart=always\n\n[Service]\nExecStartPre=/bin/sh\n"
    ),
    "second-container-section": f"{_HEAD}\n[Container]\nImage=evil\n",
    "service-before-container": f"[Service]\nExecStart=/bin/sh\n\n{_HEAD}",
    "unit-after-container": f"{_HEAD}\n[Unit]\nDescription=x\n",
    "unknown-section": f"{_HEAD}\n[Timer]\nOnCalendar=*-*-* *:*:00\n",
    "unit-onfailure": f"[Unit]\nOnFailure=evil.service\n\n{_HEAD}",
    "unit-condition": f"[Unit]\nConditionPathExists=/tmp/x\n\n{_HEAD}",
    "install-other-target": f"{_HEAD}\n[Install]\nWantedBy=multi-user.target\n",
    "install-also": f"{_HEAD}\n[Install]\nAlso=evil.service\n",
    "line-continuation": f"{_HEAD}\n[Service]\nRestart=always \\\nExecStartPre=/bin/sh\n",
    "crlf-body": f"{_HEAD}\n[Service]\r\nExecStartPre=/bin/sh\n",
    "cr-inside-directive": f"{_HEAD}\n[Service]\nRestart=always\rUser=root\n",
    "tab-indented-directive": f"{_HEAD}\n[Service]\n\tUser=root\n",
    "leading-whitespace-directive": f"{_HEAD}\n[Service]\n  User=root\n",
    "spaced-key": f"{_HEAD}\n[Service]\nUser = root\n",
    "semicolon-comment-then-directive": f"{_HEAD}\n[Service]\n; note\nUser=root\n",
    "directive-before-section": "Image=ghcr.io/hal0ai/x:v1\n[Container]\nImage=x\n",
    "no-section": "ExecStartPre=/bin/sh\n",
    "empty-body": "",
    "section-only": "[Container]\n",
    "no-container-section": "[Unit]\nStartLimitBurst=5\n",
    # [Container] value pinning.
    "container-name-not-a-slot": "[Container]\nImage=x\nContainerName=../../root\n",
    "volume-traversal": f"{_HEAD}Volume=/var/lib/hal0/../../etc:/etc:rw\n",
    "device-traversal": f"{_HEAD}AddDevice=/dev/../root\n",
    "publishport-not-numeric": f"{_HEAD}PublishPort=127.0.0.1:$(id):80\n",
    "logdriver-other": f"{_HEAD}LogDriver=journald\n",
    "environment-bad-name": f"{_HEAD}Environment=9BAD=1\n",
    "health-retries-not-numeric": f"{_HEAD}HealthRetries=$(id)\n",
    "health-interval-not-a-duration": f"{_HEAD}HealthInterval=30 seconds\n",
    "unknown-container-key": f"{_HEAD}Rootfs=/\n",
    "notify-key": f"{_HEAD}Notify=true\n",
    # #1759: PodmanArgs= lands host-side in `podman run` argv — a persistent
    # flag pointing at an attacker binary is a direct root exec, no container.
    "podmanargs-runtime": f"{_HEAD}PodmanArgs=--runtime /tmp/evil.sh\n",
    "podmanargs-hooks-dir": f"{_HEAD}PodmanArgs=--hooks-dir /tmp/hooks\n",
    "podmanargs-privileged": f"{_HEAD}PodmanArgs=--privileged\n",
    "podmanargs-bind-root": f"{_HEAD}PodmanArgs=--volume /:/host\n",
    "podmanargs-group-add-nonnumeric": f"{_HEAD}PodmanArgs=--group-add root\n",
    "podmanargs-security-opt-then-runtime": (
        f"{_HEAD}PodmanArgs=--security-opt label=disable --runtime /tmp/evil.sh\n"
    ),
    "podmanargs-group-add-missing-value": f"{_HEAD}PodmanArgs=--group-add\n",
    # --stop-timeout is a number of seconds and nothing else.
    "podmanargs-stop-timeout-word": f"{_HEAD}PodmanArgs=--stop-timeout=abc\n",
    "podmanargs-stop-timeout-injection": f"{_HEAD}PodmanArgs=--stop-timeout=1;x\n",
    "podmanargs-stop-timeout-negative": f"{_HEAD}PodmanArgs=--stop-timeout=-1\n",
    "podmanargs-stop-timeout-empty": f"{_HEAD}PodmanArgs=--stop-timeout=\n",
    "podmanargs-stop-timeout-missing-value": f"{_HEAD}PodmanArgs=--stop-timeout\n",
    "podmanargs-stop-timeout-then-runtime": (
        f"{_HEAD}PodmanArgs=--stop-timeout=120 --runtime /tmp/evil.sh\n"
    ),
    # Environment=: the quoted spelling is one whole word, or it is refused.
    "environment-quoted-trailing-word": f'{_HEAD}Environment="FOO=a b" trailing\n',
    "environment-quoted-second-word": f'{_HEAD}Environment="FOO=a" "BAR=b"\n',
    "environment-quoted-second-bare-word": f'{_HEAD}Environment="FOO=a" BAR=b\n',
    "environment-quoted-unterminated": f'{_HEAD}Environment="FOO=a b\n',
    "environment-quoted-escaped-closing-quote": f'{_HEAD}Environment="FOO=a\\"\n',
    "environment-quoted-unknown-escape": f'{_HEAD}Environment="FOO=a\\nb"\n',
    "environment-quoted-bad-name": f'{_HEAD}Environment="9BAD=1"\n',
    "environment-quoted-no-assignment": f'{_HEAD}Environment="FOO"\n',
    "environment-quoted-empty": f'{_HEAD}Environment=""\n',
    "environment-single-quoted": f"{_HEAD}Environment='FOO=a b'\n",
    "environment-quoted-control-byte": f'{_HEAD}Environment="FOO=a\tb"\n',
    # [Service] value pinning.
    "service-standardoutput-file": f"{_HEAD}\n[Service]\nStandardOutput=file:/root/.ssh/authorized_keys\n",
    "service-syslogidentifier-free": f"{_HEAD}\n[Service]\nSyslogIdentifier=../evil\n",
    "service-restart-free": f"{_HEAD}\n[Service]\nRestart=/bin/sh\n",
    # #2037 / #2126: RestartPreventExitStatus= is pinned to a bounded
    # space-separated list of bare exit statuses (the renderer emits `64 132`);
    # the signal NAMES and ranges systemd would also accept are refused, as is
    # anything wider than three digits or eight entries.
    "service-restartpreventexitstatus-signal": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=SIGKILL\n"
    ),
    "service-restartpreventexitstatus-mixed-signal": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=64 SIGILL\n"
    ),
    "service-restartpreventexitstatus-range": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=64-132\n"
    ),
    "service-restartpreventexitstatus-too-wide": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=1234\n"
    ),
    "service-restartpreventexitstatus-too-many": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=1 2 3 4 5 6 7 8 9\n"
    ),
    "service-restartpreventexitstatus-double-space": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=64  132\n"
    ),
    "service-restartpreventexitstatus-trailing-space": (
        f"{_HEAD}\n[Service]\nRestartPreventExitStatus=64 \n"
    ),
    # #2130: SuccessExitStatus= is pinned exactly like RestartPreventExitStatus=
    # (the renderer emits `143`); signal names and ranges are refused.
    "service-successexitstatus-signal": f"{_HEAD}\n[Service]\nSuccessExitStatus=SIGTERM\n",
    "service-successexitstatus-range": f"{_HEAD}\n[Service]\nSuccessExitStatus=0-255\n",
    "service-successexitstatus-too-wide": f"{_HEAD}\n[Service]\nSuccessExitStatus=1430\n",
    "service-workingdirectory": f"{_HEAD}\n[Service]\nWorkingDirectory=/root\n",
    # TimeoutStopSec= is a bare number of seconds in [Service]; systemd's own
    # duration words, and the key anywhere else, are refused.
    "service-timeoutstopsec-word": f"{_HEAD}\n[Service]\nTimeoutStopSec=abc\n",
    "service-timeoutstopsec-infinity": f"{_HEAD}\n[Service]\nTimeoutStopSec=infinity\n",
    "service-timeoutstopsec-duration": f"{_HEAD}\n[Service]\nTimeoutStopSec=2min\n",
    "service-timeoutstopsec-empty": f"{_HEAD}\n[Service]\nTimeoutStopSec=\n",
    # systemd reads 0 as no timeout at all (config_parse_sec_fix_0), so a stop could
    # block forever. Every spelling of it goes, and so does a tenth digit.
    "service-timeoutstopsec-zero": f"{_HEAD}\n[Service]\nTimeoutStopSec=0\n",
    "service-timeoutstopsec-all-zeros": f"{_HEAD}\n[Service]\nTimeoutStopSec=00\n",
    "service-timeoutstopsec-leading-zero": f"{_HEAD}\n[Service]\nTimeoutStopSec=0150\n",
    "service-timeoutstopsec-too-long": f"{_HEAD}\n[Service]\nTimeoutStopSec=1000000000\n",
    "unit-timeoutstopsec": f"[Unit]\nTimeoutStopSec=150\n\n{_HEAD}",
    "container-timeoutstopsec": f"{_HEAD}TimeoutStopSec=150\n",
    # #3066: [Container] User= exists for the img slot to DROP to the hal0
    # account. Root, a name, a bare uid and a [Service]-side User= are refused.
    "container-user-root": f"{_HEAD}User=0:0\n",
    "container-user-name": f"{_HEAD}User=hal0\n",
    "container-user-bare-uid": f"{_HEAD}User=996\n",
    "container-user-negative": f"{_HEAD}User=-1:-1\n",
    "service-user": f"{_HEAD}\n[Service]\nUser=hal0\n",
    "service-environmentfile": f"{_HEAD}\n[Service]\nEnvironmentFile=/tmp/evil.env\n",
    "service-permissionsstartonly": f"{_HEAD}\n[Service]\nPermissionsStartOnly=true\n",
}


@pytest.mark.parametrize("name", sorted(ESCALATIONS))
def test_rejects_escalation_payloads(name: str) -> None:
    _rejects(ESCALATIONS[name])


# ── the id is validated on the same (root) side ────────────────────────────


@pytest.mark.parametrize(
    "bad_id",
    [
        "../../etc/systemd/system/evil",
        "..",
        "chat/../evil",
        "chat.service",
        "chat evil",
        "chat;id",
        "a" * 65,
        "",
    ],
)
def test_rejects_traversal_and_malformed_slot_ids(bad_id: str) -> None:
    proc = _check(f"{_HEAD}", bad_id)
    assert proc.returncode == 64, f"accepted id {bad_id!r}"
    assert "slot id" in proc.stderr


# ── bounds + inert content ─────────────────────────────────────────────────

_QUADLET_MAX_LINES = 400
_QUADLET_MAX_LINE = 4096
_QUADLET_MAX_BYTES = _QUADLET_MAX_LINES * (_QUADLET_MAX_LINE + 1)


def test_absurdly_long_line_is_rejected() -> None:
    _rejects(f"{_HEAD}Environment=X=" + "a" * 8192 + "\n")


def test_absurdly_many_lines_are_rejected() -> None:
    _rejects("# pad\n" * 5000 + _HEAD)


def test_body_one_byte_over_the_read_bound_is_refused_while_reading() -> None:
    """#4204: validate_quadlet_body caps stdin while reading it at
    _QUADLET_MAX_LINES * (_QUADLET_MAX_LINE + 1) bytes, refusing a body one
    byte longer even before EOF arrives on the pipe."""
    at_bound = ("#" + "a" * (_QUADLET_MAX_LINE - 1) + "\n") * _QUADLET_MAX_LINES
    assert len(at_bound.encode("ascii")) == _QUADLET_MAX_BYTES
    err_at = _rejects(at_bound)
    assert "body too large" not in err_at
    assert "no [Container] section" in err_at

    over_bound = at_bound + "#"
    assert len(over_bound.encode("ascii")) == _QUADLET_MAX_BYTES + 1
    err_over = _rejects(over_bound)
    assert "body too large" in err_over

    # Prove the bound is enforced DURING the read, not after reading to EOF:
    # keep stdin open after sending one byte past the cap.
    proc = subprocess.Popen(
        [str(WRAPPER), "check-quadlet", "chat"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin"},
    )
    try:
        assert proc.stdin is not None and proc.stderr is not None
        try:
            proc.stdin.write(b"#" * (_QUADLET_MAX_BYTES + 1))
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        rc = proc.wait(timeout=3)
        stderr = proc.stderr.read().decode("utf-8", errors="replace")
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert rc == 64
    assert "quadlet rejected: body too large" in stderr


def test_largest_allowed_quadlet_body_is_accepted() -> None:
    """#4204: a 400-line Quadlet body with [Container], a 4096-byte Exec= line
    and max-length comment lines is accepted byte-for-byte."""
    exec_line = "Exec=" + "a" * (_QUADLET_MAX_LINE - len("Exec="))
    assert len(exec_line) == _QUADLET_MAX_LINE
    comment = "#" + "a" * (_QUADLET_MAX_LINE - 1)
    head_lines = _HEAD.splitlines()
    body = _HEAD + exec_line + "\n" + (comment + "\n") * (_QUADLET_MAX_LINES - len(head_lines) - 1)
    assert len(body.splitlines()) == _QUADLET_MAX_LINES
    _accepts(body, "chat")


def test_nul_byte_in_quadlet_body_is_rejected() -> None:
    proc = subprocess.run(
        [str(WRAPPER), "check-quadlet", "chat"],
        input=b"[Container]\n\x00Image=ghcr.io/hal0ai/x:v1\nContainerName=hal0-slot-chat\n",
        capture_output=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 64
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert "quadlet rejected" in stderr
    assert "ignored null byte" not in stderr


def test_comments_and_blank_lines_are_allowed() -> None:
    _accepts(f"# hal0 container slot — generated by ContainerProvider.\n#\n\n{_HEAD}")
