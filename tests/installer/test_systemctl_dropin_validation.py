"""#1716 — root-side content allow-list for the two drop-in verbs.

``installer/wrappers/hal0-systemctl`` is reachable as root by the unprivileged
``hal0`` service account (packaging/sudoers/hal0-systemctl), so *stdin* is
attacker-controlled at a privilege boundary. Both ``write-gateway-dropin`` and
``write-hindsight-dropin`` used to copy that stdin verbatim into a root-owned
systemd fragment; combined with the wrapper's own ``daemon-reload`` +
``svc-restart`` verbs that is a direct path to root (``ExecStart=`` / ``User=``
override) from an ``hal0``-level compromise.

The fix is an allow-list parsed on the ROOT side of the boundary. These tests
exercise the *real* bash wrapper through its side-effect-free ``check-dropin``
verb (the same validator the write arms call), so they need no root, no sudo
and no provisioned box — the ``hal0-update`` wrapper suite's posture.

The legitimate bodies are imported from the actual call sites rather than
retyped, so a template change that the allow-list would reject fails here
instead of on a production host.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hal0.agents.hermes_provision import _gateway_dropin_body
from hal0.memory.extraction_env import ExtractionLimits, render_drop_in

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "installer" / "wrappers" / "hal0-systemctl"


def _check(kind: str, body: str) -> subprocess.CompletedProcess[str]:
    """Run the real wrapper's validator over ``body``. rc 0 = accepted."""
    return subprocess.run(
        [str(WRAPPER), "check-dropin", kind],
        input=body,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )


def _accepts(kind: str, body: str) -> None:
    proc = _check(kind, body)
    assert proc.returncode == 0, f"rejected: {proc.stderr}"
    # The write arms persist the VALIDATED reconstruction, not the raw stdin,
    # so what is echoed here is byte-for-byte what lands in /etc.
    assert proc.stdout == body


def _rejects(kind: str, body: str) -> str:
    proc = _check(kind, body)
    assert proc.returncode == 64, f"accepted (rc={proc.returncode}): {body!r}"
    assert "drop-in rejected" in proc.stderr
    return proc.stderr


# ── the wrapper still parses ───────────────────────────────────────────────


def test_wrapper_is_syntactically_valid() -> None:
    proc = subprocess.run(["bash", "-n", str(WRAPPER)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_both_write_arms_validate_before_writing() -> None:
    """The validator must be on the write path, not merely available: a
    ``check-dropin`` verb nothing calls would be security theatre."""
    text = WRAPPER.read_text()
    for verb in ("write-gateway-dropin", "write-hindsight-dropin"):
        arm = text.split(f"  {verb})", 1)[1].split("\n    ;;", 1)[0]
        assert "validate_dropin_body" in arm, f"{verb} does not validate its body"
        # …and it writes the validated reconstruction, never raw stdin.
        assert "DROPIN_BODY" in arm
        assert "cat > " not in arm


# ── the real payloads both call sites produce ──────────────────────────────


def test_live_hindsight_body_is_accepted_byte_for_byte() -> None:
    # #2919: the body pins the fixed alias hal0/memory (no slot in the file);
    # the wrapper's `^hal0/…$` allow-list is exactly what lets that work with
    # no installer change — pin it here against the shipped bash.
    _accepts("hindsight", render_drop_in())


@pytest.mark.parametrize(
    "limits",
    [
        ExtractionLimits(),
        ExtractionLimits(
            max_concurrent=8,
            max_tokens=32768,
            llm_retries=5,
            task_retries=10,
            retry_backoff_s=3600,
            worker_slots=32,
        ),
        ExtractionLimits(
            max_concurrent=2,
            max_tokens=3072,
            llm_retries=0,
            task_retries=0,
            retry_backoff_s=10,
            worker_slots=3,
        ),
    ],
    ids=["defaults", "ceilings", "floors"],
)
@pytest.mark.parametrize("timeout_s", [300, 60, 1800, 3600])
def test_live_hindsight_body_variants_are_accepted(
    timeout_s: int, limits: ExtractionLimits
) -> None:
    _accepts("hindsight", render_drop_in(timeout_s, limits=limits))


def test_live_gateway_body_is_accepted_byte_for_byte() -> None:
    _accepts("gateway", _gateway_dropin_body())


@pytest.mark.parametrize("value", ["1", "8", "999999"])
def test_global_hindsight_concurrency_accepts_bounded_integers(value: str) -> None:
    _accepts("hindsight", f"[Service]\nEnvironment=HINDSIGHT_API_LLM_MAX_CONCURRENT={value}\n")


@pytest.mark.parametrize(
    "value",
    ["", "-1", "1.5", "1000000", "$(id)", "1 LD_PRELOAD=/tmp/evil.so", '"1"', "1%u"],
)
def test_global_hindsight_concurrency_rejects_non_integer_payloads(value: str) -> None:
    _rejects("hindsight", f"[Service]\nEnvironment=HINDSIGHT_API_LLM_MAX_CONCURRENT={value}\n")


# ── the escalation payloads ────────────────────────────────────────────────

_MODEL = "Environment=HINDSIGHT_API_LLM_MODEL=hal0/chat\n"

ESCALATIONS = {
    "execstart-override": "[Service]\nExecStart=\nExecStart=/bin/sh -c 'id>/tmp/pwn'\n",
    "execstartpre": f"[Service]\n{_MODEL}ExecStartPre=/bin/sh -c 'id>/tmp/pwn'\n",
    "user-root": f"[Service]\n{_MODEL}User=root\n",
    "group-root": f"[Service]\n{_MODEL}Group=root\n",
    "extra-section": f"[Unit]\nDescription=x\n[Service]\n{_MODEL}",
    "second-service-section": f"[Service]\n{_MODEL}[Service]\nExecStart=/bin/sh\n",
    "install-section": f"[Service]\n{_MODEL}[Install]\nWantedBy=multi-user.target\n",
    "line-continuation": "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=hal0/chat \\\nExecStart=/bin/sh\n",
    "carriage-return-smuggling": "[Service]\r\nExecStart=/bin/sh\n",
    "cr-inside-directive": "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=hal0/chat\rUser=root\n",
    "environment-key-smuggling": "[Service]\nEnvironment=LD_PRELOAD=/tmp/evil.so\n",
    "environment-multi-assignment": (
        "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=hal0/chat LD_PRELOAD=/tmp/e.so\n"
    ),
    "environment-quoted-value": '[Service]\nEnvironment="HINDSIGHT_API_LLM_MODEL=hal0/chat"\n',
    "environment-file-injection": "[Service]\nEnvironmentFile=/tmp/attacker.env\n",
    "leading-whitespace-directive": f"[Service]\n{_MODEL}  User=root\n",
    "spaced-key": f"[Service]\n{_MODEL}User = root\n",
    "directive-before-section": f"{_MODEL}[Service]\n",
    "no-section": "ExecStart=/bin/sh\n",
    "semicolon-comment-then-directive": f"[Service]\n{_MODEL}; note\nUser=root\n",
    "tab-indented-directive": f"[Service]\n{_MODEL}\tUser=root\n",
    "empty-body": "",
    "section-only": "[Service]\n",
    "timeout-not-a-number": "[Service]\nEnvironment=HINDSIGHT_API_LLM_TIMEOUT=$(id)\n",
    "model-not-a-hal0-slot": "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=/bin/sh\n",
    "model-path-traversal": "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=hal0/../../etc\n",
}


@pytest.mark.parametrize("name", sorted(ESCALATIONS))
def test_hindsight_rejects_escalation_payloads(name: str) -> None:
    _rejects("hindsight", ESCALATIONS[name])


def test_gateway_rejects_arbitrary_environment_file() -> None:
    _rejects("gateway", "[Service]\nEnvironmentFile=/etc/shadow\n")


def test_gateway_rejects_traversal_out_of_the_vault() -> None:
    _rejects("gateway", "[Service]\nEnvironmentFile=-/var/lib/hal0/secrets/../../../tmp/evil\n")


def test_gateway_rejects_execstart() -> None:
    _rejects("gateway", "[Service]\nExecStart=/bin/sh -c 'id>/tmp/pwn'\n")


# ── the two kinds are separate allow-lists ─────────────────────────────────


def test_gateway_body_is_not_accepted_as_a_hindsight_dropin() -> None:
    _rejects("hindsight", _gateway_dropin_body())


def test_hindsight_body_is_not_accepted_as_a_gateway_dropin() -> None:
    _rejects("gateway", render_drop_in())


def test_unknown_kind_is_refused() -> None:
    proc = _check("nope", "[Service]\n")
    assert proc.returncode == 64
    assert "unknown drop-in kind" in proc.stderr


# ── bounds ─────────────────────────────────────────────────────────────────

_DROPIN_MAX_LINES = 200
_DROPIN_MAX_LINE = 512
_DROPIN_MAX_BYTES = _DROPIN_MAX_LINES * (_DROPIN_MAX_LINE + 1)


def test_absurdly_long_line_is_rejected() -> None:
    _rejects(
        "hindsight", "[Service]\nEnvironment=HINDSIGHT_API_LLM_MODEL=hal0/" + "a" * 4096 + "\n"
    )


def test_absurdly_many_lines_are_rejected() -> None:
    _rejects("hindsight", "[Service]\n" + "# pad\n" * 5000 + _MODEL)


def test_body_one_byte_over_the_read_bound_is_refused_while_reading() -> None:
    """#4204: validate_dropin_body caps stdin while reading it at
    _DROPIN_MAX_LINES * (_DROPIN_MAX_LINE + 1) bytes, refusing a body one byte
    longer even before EOF arrives on the pipe."""
    at_bound = ("#" + "a" * (_DROPIN_MAX_LINE - 1) + "\n") * _DROPIN_MAX_LINES
    assert len(at_bound.encode("ascii")) == _DROPIN_MAX_BYTES
    err_at = _rejects("hindsight", at_bound)
    assert "body too large" not in err_at
    assert "no allowed directives in body" in err_at

    over_bound = at_bound + "#"
    assert len(over_bound.encode("ascii")) == _DROPIN_MAX_BYTES + 1
    err_over = _rejects("hindsight", over_bound)
    assert "body too large" in err_over

    # Prove the bound is enforced DURING the read, not after reading to EOF:
    # keep stdin open after sending one byte past the cap.
    proc = subprocess.Popen(
        [str(WRAPPER), "check-dropin", "hindsight"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin"},
    )
    try:
        assert proc.stdin is not None and proc.stderr is not None
        try:
            proc.stdin.write(b"#" * (_DROPIN_MAX_BYTES + 1))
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
    assert "drop-in rejected: body too large" in stderr


def test_largest_allowed_dropin_body_is_accepted() -> None:
    """#4204: a 200-line drop-in with [Service], a 512-byte directive and 198
    512-byte comment lines is accepted byte-for-byte."""
    prefix = "Environment=HINDSIGHT_API_RERANKER_TEI_URL=https://example.com/"
    directive = prefix + "a" * (_DROPIN_MAX_LINE - len(prefix))
    assert len(directive) == _DROPIN_MAX_LINE
    comment = "#" + "a" * (_DROPIN_MAX_LINE - 1)
    body = "[Service]\n" + directive + "\n" + (comment + "\n") * (_DROPIN_MAX_LINES - 2)
    assert len(body.splitlines()) == _DROPIN_MAX_LINES
    _accepts("showcase", body)

    hindsight_body = "[Service]\n" + _MODEL + (comment + "\n") * (_DROPIN_MAX_LINES - 2)
    assert len(hindsight_body.splitlines()) == _DROPIN_MAX_LINES
    _accepts("hindsight", hindsight_body)


def test_nul_byte_in_dropin_body_is_rejected() -> None:
    proc = subprocess.run(
        [str(WRAPPER), "check-dropin", "hindsight"],
        input=b"[Service]\n" + _MODEL.encode("ascii") + b"\x00# comment\n",
        capture_output=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 64
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert "drop-in rejected" in stderr
    assert "ignored null byte" not in stderr


def test_comments_and_blank_lines_are_allowed() -> None:
    _accepts("hindsight", f"# managed by hal0\n#\n\n[Service]\n{_MODEL}")
