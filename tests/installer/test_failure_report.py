"""installer/lib/failure-report.sh — redacted install-failure reports.

Same technique as test_seam_verification.py: source the file and invoke a
function directly, no root/sudo/provisioned box needed.

The bash redaction key-name pattern mirrors hal0.api._redact._SENSITIVE_RE
(SECRET|TOKEN|PASSWORD|PASS|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|
ENCRYPTION[_-]?KEY|SALT|_KEY$|^KEY$) — test_redaction_matches_the_python_pattern
pins both against the same fixture set so a drift is caught in CI.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FAILURE_REPORT = REPO / "installer" / "lib" / "failure-report.sh"


def _is_sensitive(key: str) -> bool:
    proc = subprocess.run(
        ["bash", "-c", f'source "{FAILURE_REPORT}"; _hal0_report_key_is_sensitive "{key}"'],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO),
    )
    return proc.returncode == 0


class TestKeySensitivity:
    @pytest.mark.parametrize(
        "key",
        [
            "HF_TOKEN",
            "HUGGING_FACE_HUB_TOKEN",
            "HAL0_ADMIN_KEY",
            "HAL0_CLIENT_KEY",
            "DB_PASSWORD",
            "API_SECRET",
            "ENCRYPTION_KEY",
            "SALT",
            "PRIVATE_KEY",
        ],
    )
    def test_known_secret_shaped_keys_are_flagged(self, key: str) -> None:
        assert _is_sensitive(key) is True

    @pytest.mark.parametrize(
        "key",
        ["HAL0_PORT", "HAL0_PREFIX", "MODELS_DIR", "PATH", "KEY_ROTATION_DAYS", "KEYBOARD_LAYOUT"],
    )
    def test_ordinary_keys_are_not_flagged(self, key: str) -> None:
        assert _is_sensitive(key) is False

    def test_redaction_matches_the_python_pattern(self) -> None:
        """Fixture-parity check against hal0.api._redact.is_sensitive_key —
        catches the two regexes drifting apart."""
        from hal0.api._redact import is_sensitive_key

        fixtures = [
            "HF_TOKEN",
            "HAL0_ADMIN_KEY",
            "HAL0_CLIENT_KEY",
            "DB_PASSWORD",
            "API_SECRET",
            "ENCRYPTION_KEY",
            "SALT",
            "PRIVATE_KEY",
            "HAL0_PORT",
            "MODELS_DIR",
            "PATH",
            "KEY_ROTATION_DAYS",
            "KEYBOARD_LAYOUT",
            # #2384: run-together and camelCase names, and their lookalikes.
            "apikey",
            "apiKey",
            "api-key",
            "accessKey",
            "access_key",
            "accessToken",
            "privateKey",
            "encryptionKey",
            "keyboard",
            "monkey",
            "hotkey",
            "max_tokens",
            "tokenizer",
            "token_count",
            "api_key_env",
        ]
        for key in fixtures:
            assert _is_sensitive(key) == is_sensitive_key(key), key


class TestRedactEnvStream:
    def test_sensitive_values_are_masked_key_preserved(self) -> None:
        script = f"""
source "{FAILURE_REPORT}"
printf 'HAL0_PORT=8080\\nHF_TOKEN=hf_abcdef123456\\nMODELS_DIR=/data\\n' | _hal0_report_redact_env_stream
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        lines = proc.stdout.splitlines()
        assert "HAL0_PORT=8080" in lines
        assert "MODELS_DIR=/data" in lines
        assert "HF_TOKEN=***REDACTED***" in lines
        assert "hf_abcdef123456" not in proc.stdout


class TestWriteFailureReport:
    def test_report_is_written_with_expected_sections_and_no_secret_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_log = tmp_path / "install-test.log"
        fake_log.write_text("some install log content\n")
        script = f"""
source "{FAILURE_REPORT}"
export HAL0_INSTALL_LOG="{fake_log}"
export HF_TOKEN="hf_super_secret_value"
export HAL0_PORT="8080"
report="$(hal0_write_failure_report "Python environment")"
echo "report=$report"
cat "$report"
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        report_line = next(line for line in proc.stdout.splitlines() if line.startswith("report="))
        report_path = Path(report_line.removeprefix("report="))
        assert report_path.is_file(), proc.stdout

        body = report_path.read_text()
        assert "Phase: Python environment" in body
        assert "Environment (redacted)" in body
        assert "Port owners" in body
        assert "hal0 systemd units" in body
        assert "Hardware probe" in body
        assert "Install log tail" in body
        assert "some install log content" in body
        assert "hf_super_secret_value" not in body
        assert "HF_TOKEN=***REDACTED***" in body

    def test_falls_back_to_tmp_when_no_install_log_dir_is_known(self, tmp_path: Path) -> None:
        script = f"""
source "{FAILURE_REPORT}"
id() {{ echo 1000; }}
unset HAL0_INSTALL_LOG
report="$(hal0_write_failure_report "unknown")"
echo "report=$report"
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        report_line = next(line for line in proc.stdout.splitlines() if line.startswith("report="))
        report_path = Path(report_line.removeprefix("report="))
        assert report_path.is_file()
        assert str(report_path).startswith("/tmp/hal0-install-report-")
        report_path.unlink(missing_ok=True)


# ── #2307: second redaction pass, bounded diagnostics, fail-closed ──────────
#
# Every probe the report runs (systemctl, ss, podman, journalctl) is shadowed
# by a stub on PATH so the tests never depend on — or hang on — the host's
# real binaries. Secret values below are realistic SHAPES, not real keys.

_HF = "hf_QyT3vR8mWk2LpZx9NcBd7FgHs4JaUe6Yio"
_CLIENT = "h0c_9fK2mQ7xW4rT8vB3nL6pZ1sD5gH0jY2u"
_UPSTREAM = "Zq8vR2kLm4Nx7Pw1Ty5Bc3Hd9Js6Fg0Ae2Uo"  # no known prefix: literal pass only
_TOML_SECRET = "tomlS3cr3tV4lu3Kq9Wz2Xc7Rv5Bn"
_BEARER = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJoYWwwIn0.c2lnbmF0dXJlMTIzNDU2"
_URL_PW = "p4ssW0rdInUrl99"
_FLAG_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
_BRIDGE = "Rk4mQ8zX2wN6pL1vT9bC5hJ3fD7sA0gE2yU8iO4kM6n"  # a bare hal0bk_<client>.<token>

_ALL_SECRETS = (_HF, _CLIENT, _UPSTREAM, _TOML_SECRET, _BEARER, _URL_PW, _FLAG_TOKEN, _BRIDGE)


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


def _make_box(tmp_path: Path) -> dict[str, Path]:
    """A fake /etc/hal0 + install log + stub probes carrying secrets in every
    shape the second pass has to catch."""
    etc = tmp_path / "etc-hal0"
    etc.mkdir()
    (etc / "api.env").write_text(
        f"HAL0_PORT=8080\nHF_TOKEN={_HF}\nHAL0_CLIENT_KEY='{_CLIENT}'\n"
        f'export UPSTREAM_SECRET="{_UPSTREAM}"\n'
    )
    (etc / "hal0.toml").write_text(
        f'[models]\nstore = "/var/lib/hal0/models"\n\n[upstream.openai]\napi_key = "{_TOML_SECRET}"\n'
    )
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    log = log_dir / "install-20261008-000000.log"
    log.write_text(
        "==> Step 3/16: Python environment\n"
        f"pip: fetching https://example.invalid/simple?q={_UPSTREAM}\n"
        f"curl -H 'Authorization: Bearer {_BEARER}' https://example.invalid/\n"
        f"git clone https://operator:{_URL_PW}@git.example.invalid/hal0.git\n"
        f"hf download --token {_FLAG_TOKEN} some/model\n"
        f"export HAL0_CLIENT_KEY={_CLIENT}\n"
        f"echo api_key={_TOML_SECRET}\n"
        "benign line HAL0_PORT=8080 kept\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "systemctl", 'echo "systemctl $*"; echo "hal0-api.service failed"')
    _stub(
        bin_dir, "ss", 'echo "LISTEN 0 4096 0.0.0.0:8080 0.0.0.0:* users:((\\"python\\",pid=42))"'
    )
    _stub(bin_dir, "podman", 'echo "podman $* ok"')
    _stub(
        bin_dir,
        "journalctl",
        f'echo "journal: hal0-api started with HF_TOKEN {_HF}"; '
        f'echo "journal: bridge key hal0bk_ci.{_BRIDGE} admitted"; echo "journalctl $*"',
    )
    return {"etc": etc, "log": log, "bin": bin_dir}


def _run_report(
    box: dict[str, Path], *, extra: str = "", env: dict[str, str] | None = None, timeout: int = 60
) -> tuple[subprocess.CompletedProcess[str], Path | None]:
    import os

    script = f"""
set -euo pipefail
source "{FAILURE_REPORT}"
export HAL0_INSTALL_LOG="{box["log"]}"
ETC_DIR="{box["etc"]}"
export HF_TOKEN="{_HF}"
{extra}
report="$(hal0_write_failure_report "Python environment")"
echo "report=$report"
"""
    run_env = dict(os.environ)
    run_env["PATH"] = f"{box['bin']}:{run_env['PATH']}"
    run_env.pop("HF_TOKEN", None)
    if env:
        run_env.update(env)
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO),
        env=run_env,
        timeout=timeout,
    )
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("report=")), None)
    path = Path(line.removeprefix("report=")) if line and line != "report=" else None
    return proc, path


class TestSecondRedactionPass:
    def test_no_secret_literal_survives_anywhere_in_the_report(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in _ALL_SECRETS:
            assert secret not in body, secret
        # The redaction leaves evidence a secret WAS there.
        assert "***REDACTED***" in body
        assert "Bearer ***REDACTED***" in body
        assert "operator:***REDACTED***@git.example.invalid" in body
        # Non-secret context survives so the report is still useful.
        assert "benign line HAL0_PORT=8080 kept" in body
        assert "Step 3/16: Python environment" in body

    def test_new_diagnostic_sections_are_present(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        _proc, report = _run_report(box)
        assert report is not None
        body = report.read_text()
        for heading in (
            "systemctl --failed",
            "podman info",
            "podman images",
            "api.env (redacted)",
            "hal0.toml (redacted)",
            "journalctl -u hal0-api -n 100",
        ):
            assert heading in body, heading
        assert "podman info ok" in body
        assert "journalctl -u hal0-api -n 100 --no-pager" in body
        # Key-name pass on the structured config sections.
        assert "HF_TOKEN=***REDACTED***" in body
        assert "HAL0_PORT=8080" in body
        assert 'store = "/var/lib/hal0/models"' in body

    def test_log_tail_is_the_last_160_lines(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text("".join(f"logline-{i:04d}\n" for i in range(1, 301)))
        _proc, report = _run_report(box)
        assert report is not None
        body = report.read_text()
        assert "logline-0141" in body
        assert "logline-0300" in body
        assert "logline-0140" not in body

    def test_no_temp_files_left_and_report_is_owner_only(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        _proc, report = _run_report(box)
        assert report is not None
        leftovers = sorted(
            p.name for p in report.parent.iterdir() if p != report and p != box["log"]
        )
        assert leftovers == []
        assert report.stat().st_mode & 0o777 == 0o600


class TestBoundedDiagnostics:
    def test_a_hung_podman_is_timed_out_and_recorded(self, tmp_path: Path) -> None:
        import time

        box = _make_box(tmp_path)
        # Ignores SIGTERM too, like a wedged podman stuck on its lock.
        _stub(box["bin"], "podman", "trap '' TERM; sleep 120")
        t0 = time.monotonic()
        proc, report = _run_report(box, env={"HAL0_REPORT_PROBE_TIMEOUT": "1"}, timeout=60)
        elapsed = time.monotonic() - t0
        assert report is not None and report.is_file(), proc.stderr
        assert elapsed < 30, elapsed
        body = report.read_text()
        assert "timed out after 1s: podman info" in body
        assert "timed out after 1s: podman images" in body

    def test_probes_are_skipped_not_run_unbounded_without_timeout(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        _proc, report = _run_report(box, extra="_hal0_report_have_timeout() { return 1; }")
        assert report is not None
        body = report.read_text()
        assert "podman info ok" not in body
        assert "timeout(1) unavailable" in body


class TestFailClosed:
    @pytest.mark.parametrize("tool", ["awk", "sed"])
    def test_a_failing_redactor_discards_the_body(self, tmp_path: Path, tool: str) -> None:
        box = _make_box(tmp_path)
        _stub(box["bin"], tool, "exit 2")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in _ALL_SECRETS:
            assert secret not in body, secret
        assert "redaction could not run" in body
        assert "Step 3/16" not in body  # the log tail was NOT copied
        assert "Phase: Python environment" in body
        leftovers = sorted(
            p.name for p in report.parent.iterdir() if p != report and p != box["log"]
        )
        assert leftovers == []

    def test_a_literal_surviving_the_pass_discards_the_body(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        # A literal pass that silently does nothing must not ship the secret.
        proc, report = _run_report(box, extra="_hal0_report_mask_literals() { cat; }")
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in _ALL_SECRETS:
            assert secret not in body, secret
        assert "redaction could not run" in body


_REAL_TOKEN = "Zq8vR2mW9xK4tL7pQ3"


class TestHarvestOnlyPlausibleSecrets:
    """The report-text harvest masks a NAME=value's value everywhere it later
    appears, so a value that is not a plausible secret must not be harvested:
    it would erase unrelated numbers, words and variable names (#2307)."""

    def _report(self, tmp_path: Path, log_lines: str) -> str:
        box = _make_box(tmp_path)
        box["log"].write_text(log_lines)
        proc, report = _run_report(box, extra='export OPENAI_API_KEY="sk-not-shown-here"')
        assert report is not None and report.is_file(), proc.stderr
        return report.read_text()

    def test_a_numeric_value_is_not_masked_elsewhere(self, tmp_path: Path) -> None:
        body = self._report(
            tmp_path,
            f"llama: max_tokens=4096 UPSTREAM_TOKEN={_REAL_TOKEN}\n"
            "memory 4096 MiB; port 14096\n"
            f"retry https://example.invalid/hook?t={_REAL_TOKEN}\n",
        )
        assert "memory 4096 MiB; port 14096" in body
        # The real token next to it is still harvested and masked everywhere.
        assert _REAL_TOKEN not in body
        assert "hook?t=***REDACTED***" in body

    def test_a_variable_name_value_is_not_masked_elsewhere(self, tmp_path: Path) -> None:
        body = self._report(
            tmp_path,
            "provider.credential_written key=OPENAI_API_KEY upstream=openai\n"
            "migrate.model_caps.divergent key=vision model=qwen\n"
            "token_env=HF_TOKEN_FILE\n"
            f"auth: api_token={_REAL_TOKEN}\n"
            "set OPENAI_API_KEY before enabling vision support\n"
            "HF_TOKEN_FILE not readable\n"
            f"echo {_REAL_TOKEN}\n",
        )
        assert "set OPENAI_API_KEY before enabling vision support" in body
        # The env section still redacts by name, not the name itself.
        assert "OPENAI_API_KEY=***REDACTED***" in body
        assert "HF_TOKEN_FILE not readable" in body
        assert _REAL_TOKEN not in body
        assert "echo ***REDACTED***" in body


class TestStructuredHarvestSkipsNonSecrets:
    """The env, TOML and shell-variable harvests feed the same everywhere
    mask as the report-text harvest, so they need its filter too (#2439):
    `[memory.graph] extraction_max_tokens = 4096` used to make every `4096`
    in the report (an `ss` Send-Q column, `context_size = 4096` in the log
    tail) read `***REDACTED***`."""

    def test_a_token_count_in_hal0_toml_is_not_masked_elsewhere(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        toml = box["etc"] / "hal0.toml"
        toml.write_text(
            toml.read_text() + "\n[memory.graph]\nextraction_max_tokens = 4096\n"
            "token_ttl_seconds = 86400\n"
        )
        box["log"].write_text(box["log"].read_text() + "llama: context_size = 4096\nttl 86400\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert "LISTEN 0 4096 0.0.0.0:8080" in body
        assert "context_size = 4096" in body
        assert "ttl 86400" in body
        # The real secrets are still masked everywhere.
        for secret in _ALL_SECRETS:
            assert secret not in body, secret

    def test_numeric_values_are_not_harvested(self, tmp_path: Path) -> None:
        env = tmp_path / "api.env"
        env.write_text(
            "HAL0_MAX_TOKENS=4096\nSALT_ROUNDS='12345'\nTOKEN_TTL=\"86400\"\n"
            f"HF_TOKEN={_REAL_TOKEN}\n"
        )
        toml = tmp_path / "hal0.toml"
        toml.write_text(
            '[memory.graph]\nextraction_max_tokens = 4096\ntoken_ttl = "86400"\n'
            f'api_tokens = ["12345", "{_REAL_TOKEN}"]\n'
        )
        env_out = _bash(f'_hal0_report_harvest_env_file "{env}"')
        toml_out = _bash(f'_hal0_report_harvest_toml_file "{toml}"')
        shell_out = _bash(
            f"HAL0_MAX_TOKENS=4096; SALT_ROUNDS=12345; DB_PASSWORD={_REAL_TOKEN}\n"
            "_hal0_report_harvest_shell_vars"
        )
        for out in (env_out, toml_out, shell_out):
            assert out.returncode == 0, out.stderr
            harvested = out.stdout.splitlines()
            # A real secret under a `*_tokens` / `*_TOKEN` name is still harvested.
            assert _REAL_TOKEN in harvested
            for number in ("4096", "12345", "86400"):
                assert number not in harvested, number
            # Nor in a quoted form (`'12345'`, `"86400"`) from the raw env value.
            assert not any(h.strip("'\"").isdigit() for h in harvested), harvested

    def test_the_key_line_itself_is_still_redacted_by_name(self, tmp_path: Path) -> None:
        """Only the everywhere harvest is narrowed: the key-name pass still
        mirrors hal0.api._redact on the key's own line."""
        redacted, _ = _toml_redact_and_harvest(tmp_path, "api_token = 12345678\n")
        assert redacted == 'api_token = "***REDACTED***"\n'


# ── #2466: plural `tokens` is a benign count only with a count qualifier ──


class TestPluralTokenNames:
    _VALUE = "Plural_Tok3n_99xyzw"

    @pytest.mark.parametrize(
        "name",
        [
            "api_tokens",
            "auth_tokens",
            "tokens_by_host",
            "tokens",
            "login_tokens",
            "API_TOKENS_PER_SERVICE",
            "API_TOKENS_PER_KEY",
            "GITHUB_TOKENS_PER_SITE",
            "HF_TOKENS_PER_SPACE",
            "github_new_tokens",
            "oauth_cached_tokens",
            "mcp_tool_tokens",
            "api_tokens_per_token",
            "apiTokenSCount",
            # One strip pass, as in Python: `TOKENS_COUNT` exposed by
            # removing `_PROMPT_TOKENS` is not stripped again.
            "TOKENS_PROMPT_TOKENS_COUNT",
            # A camelCase location suffix does not make a name a location.
            "secretEnv",
            "tokenEnv",
            "passwordFile",
            # #2488: draft/content/thinking/generation are weak qualifiers.
            "cms_draft_tokens",
            "api_content_tokens",
            "api_thinking_tokens",
            "mixed_content_tool_tokens",
        ],
    )
    def test_an_unqualified_tokens_name_is_harvested(self, name: str) -> None:
        out = _bash(f'_hal0_report_text_value_is_secret "{name}" "{self._VALUE}"')
        assert out.returncode == 0, (name, out.stderr)

    @pytest.mark.parametrize(
        "name",
        [
            "max_tokens",
            "extraction_max_tokens",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "n_prompt_tokens",
            "max_new_tokens",
            "tokens_per_sec",
            "tokens_count",
            "tokens_out",
            "tool_call_tokens",
            "cached_tokens",
            "new_tokens",
            "prompt_cached_tokens",
            "tokens_predicted",
            "accepted_prediction_tokens",
            "HAL0_MAX_TOKENS",
            "OUTPUT_TOKENS_PER_SECOND",
            "MaxTokens",
            "extractionMaxTokens",
            "outputTokensPerSecond",
            "max-tokens",
            "--max-tokens",
            "tokenizer",
            "token_count",
            "api_key_env",
            # #2488: `-` counts as `_` for the location suffix, as in Python.
            "token-env",
        ],
    )
    def test_a_count_qualified_tokens_name_is_not_harvested(self, name: str) -> None:
        out = _bash(f'_hal0_report_text_value_is_secret "{name}" "{self._VALUE}" || echo rc=$?')
        assert out.stdout.strip() == "rc=1", (name, out.stdout, out.stderr)

    @pytest.mark.parametrize(
        "name",
        [
            "max_tokens_secret",
            "tokens_in_vault",
            "api_tokens_in",
            "authTokens",
            "api_tokens_per_host",
        ],
    )
    def test_a_qualifier_does_not_hide_another_secret_word(self, name: str) -> None:
        out = _bash(f'_hal0_report_text_value_is_secret "{name}" "{self._VALUE}"')
        assert out.returncode == 0, (name, out.stderr)

    def test_the_report_masks_an_api_tokens_value_where_it_reappears(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            f"upstream api_tokens={self._VALUE} max_tokens=40960000\n"
            f"later bare: {self._VALUE} end; budget 40960000\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert self._VALUE not in body
        assert "later bare: ***REDACTED*** end; budget 40960000" in body

    def test_hyphenated_and_camel_count_values_are_not_masked_elsewhere(
        self, tmp_path: Path
    ) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            "llama: max-tokens=not_available extractionMaxTokens=unlimited_budget\n"
            "elsewhere: not_available; unlimited_budget\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        assert "elsewhere: not_available; unlimited_budget" in report.read_text()

    def test_a_huge_camel_case_name_is_judged_quickly(self, tmp_path: Path) -> None:
        """The camelCase split is quadratic in bash, so it is skipped for
        names longer than any real one; such a name is judged as written."""
        name = "aB" * 8000 + "Token"
        log = tmp_path / "huge.log"
        log.write_text(f"{name}={self._VALUE}\n")
        start = time.monotonic()
        out = _bash(f'_hal0_report_harvest_report_text "{log}"')
        elapsed = time.monotonic() - start
        assert out.returncode == 0, out.stderr
        assert self._VALUE in out.stdout.splitlines()
        assert elapsed < 5, elapsed


# ── #2488: a secret name that continues with a hyphen ──────────────────────

# Masked by hal0.redaction and harvested by the installer.
_HYPHEN_SECRET_NAMES = [
    "api-token-prod",
    "github-token-ci",
    "auth-tokens-per-user",
    "x-api-key-v2",
    "HF-TOKEN-READ",
    "db-password-primary",
    "client-secret-staging",
    "cms_draft_tokens",
    "api_content_tokens",
    "api_thinking_tokens",
]
# Left alone by hal0.redaction and not harvested by the installer.
_HYPHEN_BENIGN_NAMES = [
    "max-tokens",
    "api-token-file",
    "api-token-path",
    "hf-token-env",
    "client-secret-dir",
    "max-completion-tokens",
    "tokens-per-sec",
    "draft_tokens",
    "max_thinking_tokens",
    "max-thinking-tokens",
    "maxThinkingTokens",
]
# Every token-count name hal0 itself writes into a log, a metric row, an API
# body or a config file: none may be masked, or redaction erases real values.
_HAL0_COUNT_NAMES = [
    "max_tokens",
    "completion_tokens",
    "prompt_tokens",
    "total_tokens",
    "output_tokens",
    "tokens_per_sec",
    "tokens_in",
    "tokens_out",
    "tokens_completed",
    "tokens_count",
    "output_tokens_per_second",
    "prompt_tokens_per_second",
    "prompt_tokens_total",
    "n_prompt_tokens",
    "n_prompt_tokens_total",
    "extraction_max_tokens",
    "max_affordable_context_tokens",
    "requested_tokens",
    "budget_tokens",
    "floor_tokens",
    "cache_tokens",
    "cached_tokens",
    "max_new_tokens",
    "default_max_tokens",
    "ctx_tokens",
    "n_tokens",
    "max-tokens",
    "maxTokens",
    "totalTokens",
    "HAL0_MAX_TOKENS",
    "SANITY_CHAT_MAX_TOKENS",
    "EXTRACTION_MIN_CONTEXT_TOKENS",
    "EXPECTED_TOKENS",
    "token_count",
    "tokenizer",
]
# Names whose verdict once differed between Python and bash, or easily could.
_PARITY_EXTRA_NAMES = [
    "a_max_tokensx_max_tokens",
    "max_tokensx_max_tokens",
    "TOKENS_PROMPT_TOKENS_COUNT",
    "max_tokens_prompt_tokens",
    "api_tokens",
    "tokens",
    "tokens_by_host",
    "github_new_tokens",
    "oauth_cached_tokens",
    "max_tokens_secret",
    "api_tokens_in",
    "API_TOKENS_PER_KEY",
    "apiTokenSCount",
    "token-env",
    "tokenEnv",
    "secretEnv",
    "api_key_env",
    "my-key",
    "content_tokens",
    "thinking_tokens",
    "generation_tokens",
    "n_generation_tokens",
    "mixed_content_tool_tokens",
    "auth-tokens-per-sec",
    "max_tokens_" * 20,
    "api-token-" * 20,
]
_PARITY_NAMES = list(
    dict.fromkeys(
        _HYPHEN_SECRET_NAMES + _HYPHEN_BENIGN_NAMES + _HAL0_COUNT_NAMES + _PARITY_EXTRA_NAMES
    )
)


class TestHyphenatedSecretNames:
    _VALUE = "Zq8vR2mW9xK4tL7pQ3"

    @pytest.mark.parametrize("name", _HYPHEN_SECRET_NAMES)
    def test_a_hyphenated_or_weakly_qualified_secret_name_is_masked(
        self, tmp_path: Path, name: str
    ) -> None:
        from hal0.redaction import redact_log_line, redact_shareable_text

        line = f"{name}={self._VALUE}"
        for redact in (redact_shareable_text, redact_log_line):
            assert self._VALUE not in redact(line), (redact.__name__, name)
        log = tmp_path / "hit.log"
        log.write_text(f"{line}\n")
        harvested = _bash(f'_hal0_report_harvest_report_text "{log}"')
        assert harvested.returncode == 0, harvested.stderr
        assert harvested.stdout.splitlines() == [self._VALUE], name
        masked = _bash(f'_hal0_report_mask_patterns <"{log}"')
        assert masked.stdout == f"{name}=***REDACTED***\n", masked.stdout

    @pytest.mark.parametrize("name", _HYPHEN_BENIGN_NAMES + _HAL0_COUNT_NAMES)
    def test_a_count_or_location_name_is_not_masked(self, tmp_path: Path, name: str) -> None:
        from hal0.redaction import redact_log_line, redact_shareable_text

        line = f"{name}={self._VALUE}"
        for redact in (redact_shareable_text, redact_log_line):
            assert redact(line) == line, (redact.__name__, name)
        out = _bash(f'_hal0_report_text_value_is_secret "{name}" "{self._VALUE}" || echo rc=$?')
        assert out.stdout.strip() == "rc=1", (name, out.stdout, out.stderr)

    def test_the_report_masks_a_hyphenated_value_where_it_reappears(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            f"deploy: api-token-prod={self._VALUE} max-tokens=40960000\n"
            f"later bare: {self._VALUE} end; budget 40960000\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert self._VALUE not in body
        assert "later bare: ***REDACTED*** end; budget 40960000" in body

    def test_the_strip_cuts_at_the_match_not_an_earlier_copy(self) -> None:
        """`_max_tokens` matches only at the end (`max_tokensx` is no count
        word), so the earlier copy stays and `tokensx` is a secret word."""
        out = _bash(f'_hal0_report_text_value_is_secret "a_max_tokensx_max_tokens" "{self._VALUE}"')
        assert out.returncode == 0, out.stderr

    def test_a_huge_snake_case_name_is_judged_quickly_and_as_written(self, tmp_path: Path) -> None:
        """Past 128 characters the name is judged as written, with no count
        part removed: an 80 KB name of `max_tokens_` parts took seconds to
        strip. Judged whole, it still carries a secret word and is masked."""
        name = "max_tokens_" * 7300 + "api"
        log = tmp_path / "huge.log"
        log.write_text(f"{name}={self._VALUE}\n")
        start = time.monotonic()
        out = _bash(f'_hal0_report_harvest_report_text "{log}"')
        elapsed = time.monotonic() - start
        assert out.returncode == 0, out.stderr
        assert self._VALUE in out.stdout.splitlines()
        # Milliseconds when capped; the uncapped strip took several seconds.
        assert elapsed < 3, elapsed

    def test_python_and_the_installer_agree_on_every_name(self, tmp_path: Path) -> None:
        """One harvest verdict per name, from hal0.redaction and from the
        installer's free-text harvest over the same text."""
        from hal0.redaction import _harvest_secret_literals

        values = {name: f"ParityValue{i:03d}xyz" for i, name in enumerate(_PARITY_NAMES)}
        text = "".join(f"{name}={value}\n" for name, value in values.items())
        log = tmp_path / "parity.log"
        log.write_text(text)
        out = _bash(f'_hal0_report_harvest_report_text "{log}"')
        assert out.returncode == 0, out.stderr
        bash_hits = set(out.stdout.split())
        py_hits = set(_harvest_secret_literals(text))
        mismatched = {
            name: ("python" if value in py_hits else "-", "bash" if value in bash_hits else "-")
            for name, value in values.items()
            if (value in py_hits) != (value in bash_hits)
        }
        assert not mismatched, mismatched


# ── #2385: TOML multi-line strings under a sensitive key ────────────────────


def _bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail\nsource "{FAILURE_REPORT}"\n{script}'],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO),
    )


def _toml_redact_and_harvest(tmp_path: Path, toml: str) -> tuple[str, list[str]]:
    path = tmp_path / "hal0.toml"
    path.write_text(toml)
    redacted = _bash(f'_hal0_report_redact_toml_stream <"{path}"')
    harvested = _bash(f'_hal0_report_harvest_toml_file "{path}"')
    assert redacted.returncode == 0, redacted.stderr
    assert harvested.returncode == 0, harvested.stderr
    return redacted.stdout, harvested.stdout.splitlines()


_ML_A = "mlBodySecretAlpha7Kq2Wz9"
_ML_B = "mlBodySecretBravo3Xc8Rv1"


class TestTomlMultilineStrings:
    @pytest.mark.parametrize("quote", ['"""', "'''"])
    def test_a_sensitive_multiline_body_is_masked_and_harvested(
        self, tmp_path: Path, quote: str
    ) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path,
            f'[upstream.x]\napi_key = {quote}\n{_ML_A}\n  {_ML_B}\n{quote}\nurl = "http://x"\n',
        )
        assert _ML_A not in out
        assert _ML_B not in out
        assert 'api_key = "***REDACTED***"' in out
        # The string's end is found: the next key is read as a key again.
        assert 'url = "http://x"' in out
        assert _ML_A in harvested
        assert _ML_B in harvested  # indentation stripped so it matches bare

    @pytest.mark.parametrize("quote", ['"""', "'''"])
    def test_a_closing_delimiter_on_a_content_line(self, tmp_path: Path, quote: str) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path,
            f'client_secret = {quote}{_ML_A}\n{_ML_B}{quote}\npassword_hint = "x"\nport = 8080\n',
        )
        assert _ML_A not in out
        assert _ML_B not in out
        assert "port = 8080" in out
        assert _ML_A in harvested
        assert _ML_B in harvested

    def test_a_one_line_triple_quoted_value_is_harvested(self, tmp_path: Path) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path, f'api_key = """{_ML_A}"""\nport = 8080\n'
        )
        assert _ML_A not in out
        assert "port = 8080" in out
        assert _ML_A in harvested

    def test_an_escaped_quote_run_does_not_close_a_basic_string(self, tmp_path: Path) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path, f'api_key = """\nfirst \\""" still body\n{_ML_A}\n"""\nport = 8080\n'
        )
        assert _ML_A not in out
        assert "still body" not in out
        assert "port = 8080" in out
        assert _ML_A in harvested

    def test_a_non_sensitive_multiline_value_is_left_intact(self, tmp_path: Path) -> None:
        toml = (
            'system_prompt = """\nYou are a helpful assistant.\nAnswer briefly.\n"""\n'
            f"notes = '''\nraw text\n'''\napi_key = \"{_ML_A}\"\n"
        )
        out, harvested = _toml_redact_and_harvest(tmp_path, toml)
        assert 'system_prompt = """\nYou are a helpful assistant.\nAnswer briefly.\n"""\n' in out
        assert "notes = '''\nraw text\n'''\n" in out
        # The state closed again: the key after the strings is still masked.
        assert _ML_A not in out
        assert harvested == [_ML_A]

    def test_the_report_masks_a_multiline_secret_everywhere(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        (box["etc"] / "hal0.toml").write_text(
            f'[models]\nstore = "/srv"\n\n[upstream.openai]\napi_key = """\n{_ML_A}\n"""\n'
        )
        box["log"].write_text(f"upstream replied for {_ML_A}\nbenign line kept\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert _ML_A not in body
        assert "benign line kept" in body
        assert "upstream replied for ***REDACTED***" in body
        assert 'store = "/srv"' in body


# ── #2384: run-together / camelCase secret names in free text ──────────────


def _mask_patterns(text: str) -> str:
    proc = _bash(f"_hal0_report_mask_patterns <<'__EOF__'\n{text}\n__EOF__")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class TestCamelCaseSecretNames:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            (
                "GET https://x.invalid/v1?apikey=abcd1234efgh&q=1",
                "GET https://x.invalid/v1?apikey=***REDACTED***&q=1",
            ),
            ('{"apiKey": "abcd1234efgh"}', '{"apiKey": "***REDACTED***"}'),
            ('{"accessKey": "abcd1234efgh"}', '{"accessKey": "***REDACTED***"}'),
            ('{"accessToken": "abcd1234efgh"}', '{"accessToken": "***REDACTED***"}'),
            ("privateKey=abcd1234efgh", "privateKey=***REDACTED***"),
            ("APIKEY=abcd1234efgh", "APIKEY=***REDACTED***"),
        ],
    )
    def test_the_pattern_pass_masks_run_together_names(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    @pytest.mark.parametrize(
        "line",
        [
            "layout keyboard=us-intl-altgr",
            "zoo monkey=bananaphone99",
            "bind hotkey=ctrl-alt-del",
        ],
    )
    def test_the_pattern_pass_leaves_key_lookalikes_alone(self, line: str) -> None:
        assert _mask_patterns(line).strip() == line

    def test_a_camelcase_secret_is_masked_everywhere(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            f"GET https://x.invalid/v1?apikey={_REAL_TOKEN}\nupstream echo {_REAL_TOKEN}\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert _REAL_TOKEN not in body
        assert "upstream echo ***REDACTED***" in body

    def test_lookalike_values_are_not_masked_elsewhere(self, tmp_path: Path) -> None:
        """Values next to count/tokenizer/env-name fields, or under a KEY
        lookalike, are not harvested: masking them as substrings would
        erase unrelated report text."""
        box = _make_box(tmp_path)
        box["log"].write_text(
            "llama: max_tokens=40960000 token_count=123456789\n"
            "load tokenizer=Qwen/Qwen2.5-7B-Instruct\n"
            "provider.credential_written key=OPENAI_API_KEY\n"
            "api_key_env=HF_TOKEN_FILE\n"
            "layout keyboard=us-intl-altgr monkey=bananaphone99\n"
            "--- elsewhere ---\n"
            "budget 40960000 / 123456789\n"
            "model Qwen/Qwen2.5-7B-Instruct ready\n"
            "set OPENAI_API_KEY first; HF_TOKEN_FILE missing\n"
            "kbd us-intl-altgr; pet bananaphone99\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert "budget 40960000 / 123456789" in body
        assert "model Qwen/Qwen2.5-7B-Instruct ready" in body
        assert "set OPENAI_API_KEY first; HF_TOKEN_FILE missing" in body
        assert "kbd us-intl-altgr; pet bananaphone99" in body
        assert "layout keyboard=us-intl-altgr monkey=bananaphone99" in body


# ── #2400: harvest NAME: value (JSON / YAML / header) as well as NAME=value ──


class TestColonFormsAreHarvested:
    @pytest.mark.parametrize(
        ("first", "secret"),
        [
            ('{"token": "JsonTok_88bbccdd"} then', "JsonTok_88bbccdd"),
            ("registry login password: Colon_Secret_77aa", "Colon_Secret_77aa"),
            ("curl -H 'x-api-key: HdrK3y_55eeff00'", "HdrK3y_55eeff00"),
        ],
    )
    def test_a_colon_secret_is_masked_where_it_reappears_bare(
        self, tmp_path: Path, first: str, secret: str
    ) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(f"{first}\nlater reused bare: {secret} end\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert secret not in body
        assert "later reused bare: ***REDACTED*** end" in body

    def test_colon_lookalikes_are_still_not_harvested(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            '{"max_tokens": 40960000, "tokenizer": "Qwen/Qwen2.5-7B-Instruct"}\n'
            "key: OPENAI_API_KEY\n"
            "max_tokens: 4096\n"
            "keyboard: us-intl-altgr\n"
            "budget 40960000; model Qwen/Qwen2.5-7B-Instruct; set OPENAI_API_KEY\n"
            "port 14096; kbd us-intl-altgr\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert "budget 40960000; model Qwen/Qwen2.5-7B-Instruct; set OPENAI_API_KEY" in body
        assert "port 14096; kbd us-intl-altgr" in body
        assert "keyboard: us-intl-altgr" in body


# ── #2410: a scheme-less Authorization header value ────────────────────────


class TestSchemelessAuthorization:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("Authorization: rawauth_Pl34Ok56Ij78", "Authorization: ***REDACTED***"),
            (
                "curl -H 'Authorization: rawauth_Pl34Ok56Ij78' https://x.invalid/",
                "curl -H 'Authorization: ***REDACTED***' https://x.invalid/",
            ),
            ('{"Authorization": "rawauth_Pl34Ok56Ij78"}', '{"Authorization": "***REDACTED***"}'),
            ("Authorization: Bearer abcdef123456", "Authorization: Bearer ***REDACTED***"),
            ("Authorization: Basic dXNlcjpwYXNz", "Authorization: Basic ***REDACTED***"),
            ("authorization: denied", "authorization: denied"),
            ("Authorization: ApiKey ak_live_Zx81Qw45", "Authorization: ApiKey ***REDACTED***"),
            ("Authorization: Bot MTk4NjIyNDgzNDcx", "Authorization: Bot ***REDACTED***"),
            ("Authorization: SSWS 00aBcD1234efGh", "Authorization: SSWS ***REDACTED***"),
            ("Authorization: Negotiate YIIC4wYGKwYB", "Authorization: Negotiate ***REDACTED***"),
            ("authorization: denied for bob", "authorization: denied for bob"),
            ("Authorization: abcdefghijklmnop qrstuvwxyz", "Authorization: ***REDACTED***"),
            ("authorization: required for user", "authorization: ***REDACTED***"),
        ],
    )
    def test_the_pattern_pass_masks_a_raw_header_value(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_the_report_does_not_carry_a_raw_header_value(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text("Authorization: rawauth_Pl34Ok56Ij78\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        assert "rawauth_Pl34Ok56Ij78" not in report.read_text()


# ── #2529: a second secret packed after ``;`` or ``,`` ──────────────────────

_PACKED_LINES = [
    ("X_KEY=abc;Bearer pk_second_2", "X_KEY=***REDACTED***;Bearer ***REDACTED***"),
    (
        "HAL0_BEARER_TOKEN=x,HF_TOKEN= pk_second_2",
        "HAL0_BEARER_TOKEN=***REDACTED***,HF_TOKEN= ***REDACTED***",
    ),
    ("token=pk_first_1;HF_TOKEN= pk_second_2", "token=***REDACTED***;HF_TOKEN= ***REDACTED***"),
    ("X_KEY=pk_first_1;password: pk_second_2", "X_KEY=***REDACTED***;password: ***REDACTED***"),
    (
        "Authorization: Basic pk_first_1;HF_TOKEN= pk_second_2",
        "Authorization: Basic ***REDACTED***;HF_TOKEN= ***REDACTED***",
    ),
    (
        "--token=pk_first_1;--password pk_second_2",
        "--token=***REDACTED***;--password ***REDACTED***",
    ),
    (
        'X_KEY=pk_first_1;"HF_TOKEN": "pk second 2"',
        'X_KEY=***REDACTED***;"HF_TOKEN": "***REDACTED***"',
    ),
    # Nothing secret starts after the ``;``: it stays in the masked value.
    ("X_KEY=pk;first;1", "X_KEY=***REDACTED***"),
]


class TestPackedSecrets:
    """#2529, the installer's copy of the fix in hal0.redaction: a value ends
    before a ``;`` or ``,`` that starts another secret, so the second one
    keeps its name and its value is masked."""

    @pytest.mark.parametrize(("line", "expected"), _PACKED_LINES)
    def test_the_pattern_pass_masks_each_packed_secret(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_a_stray_marker_byte_is_dropped(self) -> None:
        assert _mask_patterns("a\x01b X_KEY=c\x01;d").strip() == "ab X_KEY=***REDACTED***"

    def test_the_report_carries_no_packed_secret(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            "X_KEY=abcdefgh12;Bearer pk_bearer_Zz12\n"
            "HAL0_BEARER_TOKEN=x,HF_TOKEN= pk_hf_Yy34\n"
            "max_tokens=5;HF_TOKEN= pk_hf_Xx56\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("abcdefgh12", "pk_bearer_Zz12", "pk_hf_Yy34", "pk_hf_Xx56"):
            assert secret not in body, body


# ── #2594: an empty value before a second secret ────────────────────────────

_MASK = "***REDACTED***"


class TestEmptyValueBeforeASecret:
    """#2594, the installer's copy of the fix in hal0.redaction: ``NAME=`` with
    an empty value, then whitespace, took the next secret's name as its value
    and left that secret's value visible. Every NAME value is masked first,
    so it no longer is."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("KEY=  X_KEY= pk_second_2", f"KEY=  {_MASK} {_MASK}"),
            ("HF_TOKEN=  password: pk_second_2", f"HF_TOKEN=  {_MASK} {_MASK}"),
            ("A_KEY= B_KEY= C_KEY= pk_third_3", f"A_KEY= {_MASK} {_MASK} {_MASK}"),
            # A keyword's secret is masked by its own rule, which keeps the keyword.
            ("token= Bearer pk_second_2", f"token= Bearer {_MASK}"),
            ("tokenizer=  --password pk_second_2", f"tokenizer=  --password {_MASK}"),
        ],
    )
    def test_the_pattern_pass_masks_the_second_secret(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_a_stray_marker_byte_is_dropped(self) -> None:
        assert _mask_patterns("a\x02b\x04c X_KEY=d\x02").strip() == f"abc X_KEY={_MASK}"

    def test_the_report_carries_no_value_after_an_empty_one(self, tmp_path: Path) -> None:
        """The harvest takes no value that ends in a secret name and its
        separator (``api_key=`` below): masked where it appears, it would hide
        that name, and a short value after it would be left in clear."""
        box = _make_box(tmp_path)
        box["log"].write_text("KEY=  X_KEY= pk_hf_Yy34\nY_KEY=   api_key= \nlater api_key= sh0rt\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("pk_hf_Yy34", "sh0rt"):
            assert secret not in body, body


# ── #2595: secrets glued together with no separator ─────────────────────────


class TestGluedSecrets:
    """#2595, the installer's copy of the fix in hal0.redaction: with no
    whitespace, ``;`` or ``,`` between two secrets, the first value ran on over
    the second one's name and left its value visible."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            (
                "Bearer pk_first_1.Authorization: Token pk_second_2",
                f"Bearer {_MASK}Authorization: Token {_MASK}",
            ),
            (
                "Authorization: Bearer pk_first_1X-Api-Key: pk_second_2",
                f"Authorization: Bearer {_MASK} {_MASK}",
            ),
            ("token=pk_first_1.HF_TOKEN= pk_second_2", f"token={_MASK} {_MASK}"),
            ("token=pk_first_1--password pk_second_2", f"token={_MASK}--password {_MASK}"),
            (
                "Authorization: Basic pk_first_1Bearer pk_second_2",
                f"Authorization: Basic {_MASK}Bearer {_MASK}",
            ),
            # A raw header is masked even beside one with a known scheme.
            (
                "Authorization: Basic pk_first_1, Proxy-Authorization: pk_second_2_raw",
                f"Authorization: Basic {_MASK} Proxy-Authorization: {_MASK}",
            ),
            # A second secret all inside the first value is masked with it.
            ("X_KEY=pk_first_1.HF_TOKEN=pk_second_2 c", f"X_KEY={_MASK} c"),
        ],
    )
    def test_the_pattern_pass_masks_the_glued_secret(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_a_stray_marker_byte_is_dropped(self) -> None:
        assert _mask_patterns("a\x03b X_KEY=c\x03d").strip() == f"ab X_KEY={_MASK}"

    def test_the_report_carries_no_glued_secret(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            "Bearer pk_bearer_Zz12.Authorization: Token pk_tok_Yy34\n"
            "HF_TOKEN=x-api-key=--token=pk_flag_Xx56\n"
            "later --token pk_later_Ww78 x-api-key= pk_api_Vv90\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("pk_bearer_Zz12", "pk_tok_Yy34", "pk_flag_Xx56", "pk_later_Ww78"):
            assert secret not in body, body
        assert "pk_api_Vv90" not in body, body


# ── #2593: a quote that does not close where it should ──────────────────────


class TestUnclosedQuotes:
    """#2593, the installer's copy of the fix in hal0.redaction: a quoted value
    ran to the next quote, which could be a later secret's, and a quote that
    never closed left the whole value visible."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ('--api-key="pk_first_1, db-password": pk_second_2', f"--api-key={_MASK} {_MASK}"),
            ('password="pk_first_1 HF_TOKEN="pk_second_2" more', f'password="{_MASK}'),
            ('password="pk_first_1 pk_second_2', f'password="{_MASK}'),
            ('{"token": "pk_first_1', f'{{"token": "{_MASK}'),
            # Quotes that close where they should are read as before.
            (
                '{"password": "pk_first_1", "user": "bob"}',
                f'{{"password": "{_MASK}", "user": "bob"}}',
            ),
            ('X_KEY=a;"HF_TOKEN": "pk second 2"', f'X_KEY={_MASK};"HF_TOKEN": "{_MASK}"'),
        ],
    )
    def test_the_pattern_pass_masks_past_the_quote(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_the_report_carries_no_value_past_a_quote(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            '--api-key="pk_api_Zz12, db-password": pk_db_Yy34\n'
            'password="pk_pw_Xx56 HF_TOKEN="pk_hf_Ww78"\n'
            '{"token": "pk_cut_Vv90\n'
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("pk_api_Zz12", "pk_db_Yy34", "pk_pw_Xx56", "pk_hf_Ww78", "pk_cut_Vv90"):
            assert secret not in body, body


class TestQuotedKeyValueWithSpaces:
    """#2598: ``redact_log_line`` masked a quoted ``*_KEY=`` value only up to its
    first space. This pass has no such separate rule (the name rule reads the
    quote), so these pin that it already masks the whole value, as the
    redaction fixture's cases require of ``redact_log_line``."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("api_key='pk_a pk_b'", f"api_key='{_MASK}'"),
            ('api_key="pk_a pk_b"', f'api_key="{_MASK}"'),
            ('api_key="pk_a   pk_b   pk_c" next', f'api_key="{_MASK}" next'),
            ("api_key='pk_a pk_b", f"api_key='{_MASK}"),
            ('HAL0_ADMIN_KEY="pk_a pk_b', f'HAL0_ADMIN_KEY="{_MASK}'),
        ],
    )
    def test_the_whole_quoted_value_is_masked(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_an_unclosed_quote_ends_at_its_own_line(self) -> None:
        """The pass is line by line, so a quote left open pairs with none on the
        next line (the same as ``redact_log_line``, #2598)."""
        text = 'api_key="pk_a\nmessage="hello"\npassword="pk_b pk_c"'
        assert _mask_patterns(text).splitlines() == [
            f'api_key="{_MASK}',
            'message="hello"',
            f'password="{_MASK}"',
        ]


class TestBackslashEscapedQuotes:
    """#2604, the installer's copy of the fix in hal0.redaction: a quote that a
    backslash escapes does not end a quoted value, in either kind of quote."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            (r'api_key="\"pk_a pk_b\"" z', f'api_key="{_MASK}" z'),
            (r"api_key='it\'s pk_a pk_b' z", f"api_key='{_MASK}' z"),
            (r'password="pk_a \"pk_b\" pk_c" tail', f'password="{_MASK}" tail'),
            (r'{"token": "pk_a \"pk_b\" c", "x": 1}', f'{{"token": "{_MASK}", "x": 1}}'),
            # An escaped backslash does not escape the quote after it.
            (r'password="pk_a\\" next=1', f'password="{_MASK}" next=1'),
            (r'password="pk_a\\\"pk_b" next=1', f'password="{_MASK}" next=1'),
            # A quote that only an escape would close stays open to the line's end.
            (r'password="pk_a \"pk_b', f'password="{_MASK}'),
            ('password="pk_a pk_b\\', f'password="{_MASK}'),
        ],
    )
    def test_the_pattern_pass_masks_the_whole_value(self, line: str, expected: str) -> None:
        assert _mask_patterns(line).strip() == expected

    def test_a_toml_basic_string_is_harvested_whole(self, tmp_path: Path) -> None:
        toml = tmp_path / "c.toml"
        toml.write_text('api_token = "pk_a\\"pk_b pk_c"\n')
        out = _bash(f'_hal0_report_harvest_toml_file "{toml}"')
        assert out.stdout.splitlines() == ['pk_a\\"pk_b pk_c'], out.stderr

    def test_an_unterminated_toml_string_is_harvested_without_its_opening_quote(
        self, tmp_path: Path
    ) -> None:
        """A quote that never closes (a malformed file) is no part of the secret,
        so the bare copy of it elsewhere in the report still matches."""
        toml = tmp_path / "c.toml"
        toml.write_text('api_token = "pk_alpha\\"pk_beta\nother_token = "pk_gamma nope\n')
        out = _bash(f'_hal0_report_harvest_toml_file "{toml}"')
        assert out.stdout.splitlines() == ['pk_alpha\\"pk_beta', "pk_gamma"], out.stderr

    def test_the_report_carries_no_value_past_an_escaped_quote(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            'api_key="\\"pk_api_Zz12 pk_api_Yy34\\"" z\n'
            "password='it\\'s pk_pw_Xx56 pk_pw_Ww78' z\n"
            '{"token": "pk_tok_Vv90 \\"pk_tok_Uu12\\" end", "x": 1}\n'
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("pk_api_Zz12", "pk_api_Yy34", "pk_pw_Xx56", "pk_pw_Ww78", "pk_tok_Vv90"):
            assert secret not in body, body
        assert "pk_tok_Uu12" not in body, body


class TestQuotedAuthorizationValue:
    """#2605, the installer's copy of the fix in hal0.redaction: an
    ``Authorization`` value that opens with a quote, after a known scheme, is
    the credential whole, spaces and all; its quotes are kept."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ('Authorization: Bearer "pk_a pk_b"', f'Authorization: Bearer "{_MASK}"'),
            ("Authorization: Bearer 'pk_a pk_b' z", f"Authorization: Bearer '{_MASK}' z"),
            ('Authorization: Basic "pk_a pk_b"', f'Authorization: Basic "{_MASK}"'),
            ('Proxy-Authorization: Token "pk_a pk_b" z', f'Proxy-Authorization: Token "{_MASK}" z'),
            ('Authorization: Digest "pk_a pk_b"', f'Authorization: Digest "{_MASK}"'),
            ('Authorization: Bearer ""', f'Authorization: Bearer "{_MASK}"'),
            # An escaped quote does not close the value (#2604).
            (r'Authorization: Bearer "pk_a\"pk_b c" z', f'Authorization: Bearer "{_MASK}" z'),
            # A quote that never closes, or that a later NAME would straddle,
            # masks to the end of the line.
            ('Authorization: Bearer "pk_a pk_b', f'Authorization: Bearer "{_MASK}'),
            ('Authorization: Basic "pk_a HF_TOKEN="pk_b" end', f'Authorization: Basic "{_MASK}'),
            # A value that swallows another Authorization header, whose own quote
            # straddles it, masks to the end of the line.
            (
                'Authorization: Basic "pk_a,Authorization: Basic "pk_b pk_c"',
                f'Authorization: Basic "{_MASK}',
            ),
            # One packed after another secret keeps its separator, as an unquoted one does.
            (
                'X_KEY=pk_a;Authorization: Basic "pk_b pk_c"',
                f'X_KEY={_MASK};Authorization: Basic "{_MASK}"',
            ),
            # A secret after the closing quote is masked on its own.
            (
                'Authorization: Basic "pk_a pk_b" HF_TOKEN=pk_c',
                f'Authorization: Basic "{_MASK}" HF_TOKEN={_MASK}',
            ),
        ],
    )
    def test_the_whole_quoted_value_is_masked(self, line: str, expected: str) -> None:
        out = _mask_patterns(line).strip()
        assert out == expected
        assert _mask_patterns(out).strip() == expected  # idempotent

    def test_an_unclosed_quote_ends_at_its_own_line(self) -> None:
        text = 'Authorization: Bearer "pk_a\nmessage="hello"\nAuthorization: Basic "pk_b pk_c" x'
        assert _mask_patterns(text).splitlines() == [
            f'Authorization: Bearer "{_MASK}',
            'message="hello"',
            f'Authorization: Basic "{_MASK}" x',
        ]

    def test_a_header_that_ends_a_line_takes_nothing_from_the_next(self) -> None:
        text = 'Authorization: Basic\n"hello world" next\nAuthorization:\nBasic "hello" x'
        assert _mask_patterns(text).splitlines() == [
            "Authorization: Basic",
            '"hello world" next',
            "Authorization:",
            'Basic "hello" x',
        ]

    def test_the_report_carries_no_quoted_credential(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            'curl -H Authorization: Bearer "pk_bear_Zz12 pk_bear_Yy34"\n'
            "Authorization: Basic 'pk_basic_Xx56 pk_basic_Ww78' z\n"
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in ("pk_bear_Zz12", "pk_bear_Yy34", "pk_basic_Xx56", "pk_basic_Ww78"):
            assert secret not in body, body


class TestEscapedOpeningQuote:
    """#2616, the installer's copy of the fix in hal0.redaction: a value that
    opens with a backslash-escaped quote is masked whole, closed by the same
    delimiter, with its delimiters dropped (as this pass masks any bare value)."""

    _HEADS = (
        "password=",
        "api_key=",
        "HAL0_BEARER_TOKEN=",
        "--token ",
        "--token=",
        "--api-key ",
        "Authorization: Basic ",
        "Authorization: Bearer ",
        "Proxy-Authorization: Token ",
    )

    @pytest.mark.parametrize("head", _HEADS)
    @pytest.mark.parametrize("k", [1, 2, 3, 7])
    @pytest.mark.parametrize("quote", ['"', "'"])
    def test_the_value_is_masked_whole(self, head: str, k: int, quote: str) -> None:
        delim = "\\" * k + quote
        out = _mask_patterns(f"{head}{delim}pk_a pk_b{delim} z").strip()
        assert out == f"{head}{_MASK} z"

    @pytest.mark.parametrize("head", _HEADS)
    @pytest.mark.parametrize("k", [9, 10, 40])
    def test_a_delimiter_past_the_generated_range_masks_to_the_end_of_the_line(
        self, head: str, k: int
    ) -> None:
        """The expressions are generated up to 8 backslashes; a longer opener is
        not left to the bare-value rules, which stop at the first space."""
        delim = "\\" * k + '"'
        out = _mask_patterns(f"{head}{delim}pk_a pk_b{delim} z\nnext").splitlines()
        assert out == [f"{head}{_MASK}", "next"]

    @pytest.mark.parametrize("head", _HEADS)
    def test_an_unclosed_value_masks_to_the_end_of_its_line(self, head: str) -> None:
        out = _mask_patterns(f'{head}\\"pk_a pk_b\nnext \\"q\\" x')
        assert out.splitlines() == [f"{head}{_MASK}", 'next \\"q\\" x']

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            # JSON in a JSON string, the realistic source.
            (r"{\"password\": \"pk_a pk_b\", \"x\": 1}", rf'{{\"password": {_MASK}, \"x\": 1}}'),
            (r"x {\"token\":\"pk_a pk_b\"} y", rf'x {{\"token":{_MASK}}} y'),
            (r"{\"Authorization\": \"Basic pk_a\"}", rf'{{\"Authorization": "Basic {_MASK}"}}'),
            # A bare value after a name whose quote is escaped.
            (r"{\"password\": 12345678}", rf'{{\"password": {_MASK}}}'),
            # A longer run inside the value does not close it.
            (r"password=\"pk_a \\\"pk_b\\\" pk_c\" z", f"password={_MASK} z"),
            # An escaped backslash and a quote is its own delimiter.
            (r'password=\\"pk_a pk_b\\" z', f"password={_MASK} z"),
            # Not an opener: a backslash that is no part of an escaped quote.
            (r"password=\pk_a pk_b", f"password={_MASK} pk_b"),
            # A plain quoted value after a flag and a space runs to its quote.
            ('--token "pk_a pk_b" z', f"--token {_MASK} z"),
            ("--password 'pk_a pk_b' z", f"--password {_MASK} z"),
        ],
    )
    def test_the_json_forms_and_the_rest(self, line: str, expected: str) -> None:
        out = _mask_patterns(line).strip()
        assert out == expected
        assert _mask_patterns(out).strip() == expected  # idempotent

    def test_the_report_carries_no_escaped_quoted_secret(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        box["log"].write_text(
            'msg: {\\"password\\": \\"pk_pw_Xx56 pk_pw_Ww78\\", \\"x\\": 1}\n'
            'cmd: curl --token \\"pk_tok_Vv90 pk_tok_Uu12\\" url\n'
            'hdr: Authorization: Basic \\"pk_auth_Tt34 pk_auth_Ss56\\"\n'
        )
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        for secret in (
            "pk_pw_Xx56",
            "pk_pw_Ww78",
            "pk_tok_Vv90",
            "pk_tok_Uu12",
            "pk_auth_Tt34",
            "pk_auth_Ss56",
        ):
            assert secret not in body, body


# ── #2402: multi-line TOML arrays under a sensitive key ─────────────────────

_ARR_A = "arrSecretAlpha1Kq2Wz9Xc"  # no known prefix: literal pass only
_ARR_B = "arrSecretBravo]3Xc8Rv1"  # a `]` inside a string does not close the array


class TestTomlMultilineArrays:
    def test_every_element_line_is_masked_and_harvested(self, tmp_path: Path) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path,
            f"api_keys = [\n  \"{_ARR_A}\",  # first\n  '{_ARR_B}',\n]\nport = 8080\n",
        )
        assert _ARR_A not in out
        assert "arrSecretBravo" not in out
        assert 'api_keys = "***REDACTED***"' in out
        assert "port = 8080" in out  # the array's end is found
        assert _ARR_A in harvested
        assert _ARR_B in harvested

    def test_nested_and_one_line_arrays(self, tmp_path: Path) -> None:
        out, harvested = _toml_redact_and_harvest(
            tmp_path,
            f'tokens_by_host = [\n  ["h1", "{_ARR_A}"],\n  ["h2", "{_ML_A}"],\n]\n'
            f'api_tokens = ["{_ML_B}", "{_ARR_B}"]\nport = 8080\n',
        )
        for secret in (_ARR_A, _ML_A, _ML_B):
            assert secret not in out
            assert secret in harvested
        assert _ARR_B in harvested
        assert "port = 8080" in out

    def test_a_non_sensitive_array_is_left_intact(self, tmp_path: Path) -> None:
        toml = f'models = [\n  "qwen",\n  "llama",\n]\napi_key = "{_ARR_A}"\n'
        out, harvested = _toml_redact_and_harvest(tmp_path, toml)
        assert 'models = [\n  "qwen",\n  "llama",\n]\n' in out
        assert _ARR_A not in out
        assert harvested == [_ARR_A]

    def test_the_report_masks_an_array_element_everywhere(self, tmp_path: Path) -> None:
        box = _make_box(tmp_path)
        (box["etc"] / "hal0.toml").write_text(
            f'[upstream.openai]\napi_keys = [\n  "{_ARR_A}",\n]\nstore = "/srv"\n'
        )
        box["log"].write_text(f"retrying with {_ARR_A}\n")
        proc, report = _run_report(box)
        assert report is not None and report.is_file(), proc.stderr
        body = report.read_text()
        assert _ARR_A not in body
        assert "retrying with ***REDACTED***" in body
        assert 'store = "/srv"' in body


class TestReportOnExit:
    """#2438: die()/`exit 1` bypass the ERR trap; the EXIT trap covers them."""

    @staticmethod
    def _run(tmp_path: Path, body: str) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
        log = tmp_path / "install.log"
        log.write_text("log\n")
        script = f"""
set -euo pipefail
source "{FAILURE_REPORT}"
export HAL0_INSTALL_LOG="{log}"
trap 'hal0_report_on_exit "$?"' EXIT
{body}
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        return proc, sorted(tmp_path.glob("hal0-install-report-*.txt"))

    def test_explicit_exit_1_writes_a_report(self, tmp_path: Path) -> None:
        proc, reports = self._run(tmp_path, "CURRENT_STEP='Pre-flight checks'; exit 1")
        assert proc.returncode == 1
        assert len(reports) == 1, proc.stderr
        assert "Phase: Pre-flight checks" in reports[0].read_text()
        assert "Failure report saved" in proc.stderr

    def test_success_writes_nothing(self, tmp_path: Path) -> None:
        proc, reports = self._run(tmp_path, "exit 0")
        assert proc.returncode == 0
        assert reports == []

    def test_already_written_report_is_not_duplicated(self, tmp_path: Path) -> None:
        proc, reports = self._run(tmp_path, "_HAL0_REPORT_WRITTEN=1; exit 1")
        assert proc.returncode == 1
        assert reports == []

    def test_install_sh_wires_exit_trap_and_err_trap_marks_written(self) -> None:
        src = (REPO / "installer" / "install.sh").read_text()
        # The same EXIT trap also runs hal0_tmp_cleanup (#2407); the report
        # hook stays first so it still sees the install's own exit status.
        assert "trap 'hal0_report_on_exit \"$?\"; hal0_tmp_cleanup' EXIT" in src
        assert "_HAL0_REPORT_WRITTEN=1" in src
        # The EXIT trap must precede the first release-gate die().
        assert src.index("hal0_report_on_exit") < src.index(
            "Refusing to install from an unverified"
        )


class TestReportNameIsUnpredictable:
    """#2407: the report sits next to the install log, which is /tmp when the
    log fell back there. A timestamped ``hal0-install-report-<ts>.txt``
    written with a plain ``>`` follows a symlink a local user planted at that
    name. The report is now created with O_EXCL under a random name and only
    ever written through that fd, so a plant is never opened, and the path
    printed back is the real file."""

    def test_a_planted_symlink_at_the_old_name_is_not_followed(self, tmp_path: Path) -> None:
        stamp = "20990101-000000"
        log = tmp_path / "hal0-install-abc123.log"
        log.write_text("log\n")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        victim = elsewhere / "victim"
        victim.write_text("precious\n")
        planted = tmp_path / f"hal0-install-report-{stamp}.txt"
        planted.symlink_to(victim)
        # Fail redaction so the fail-closed stub branch writes the report: that
        # branch opened the report path with a plain `>` redirect.
        script = f"""
IFS=$'\\n\\t'
source "{FAILURE_REPORT}"
date() {{ echo "{stamp}"; }}
_hal0_report_redact_file() {{ return 1; }}
export HAL0_INSTALL_LOG="{log}"
report="$(hal0_write_failure_report "Pre-flight checks")"
echo "report=$report"
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        assert victim.read_text() == "precious\n"
        assert planted.is_symlink()
        line = next(line for line in proc.stdout.splitlines() if line.startswith("report="))
        report = Path(line.removeprefix("report="))
        assert report != planted
        assert report.parent == tmp_path
        assert report.name.startswith(f"hal0-install-report-{stamp}-")
        assert report.name.endswith(".txt")
        assert report.is_file() and not report.is_symlink()
        assert (report.stat().st_mode & 0o777) == 0o600
        assert "Phase: Pre-flight checks" in report.read_text()

    @staticmethod
    def _swap_script(tmp_path: Path, victim: Path, extra: str) -> str:
        """A report run in which, mid-harvest, a hostile owner of the report
        dir unlinks the freshly created report and plants a symlink to
        ``victim`` in its place. ``_hal0_report_body`` runs after the report
        file exists, so it plays the attacker."""
        log = tmp_path / "hal0-install-abc123.log"
        log.write_text("log\n")
        return f"""
IFS=$'\\n\\t'
source "{FAILURE_REPORT}"
_hal0_report_body() {{
    local f
    for f in "{tmp_path}"/hal0-install-report-*.txt; do
        rm -f "$f"
        ln -s "{victim}" "$f"
    done
    echo "body"
}}
{extra}
export HAL0_INSTALL_LOG="{log}"
report="$(hal0_write_failure_report "Pre-flight checks")"
echo "report=$report"
"""

    @staticmethod
    def _victim(tmp_path: Path) -> Path:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        victim = elsewhere / "victim"
        victim.write_text("precious\n")
        victim.chmod(0o644)
        return victim

    def test_a_report_swapped_for_a_symlink_mid_harvest_is_not_written_through(
        self, tmp_path: Path
    ) -> None:
        """#2407 review: the stub `>"$report"` and the `chmod "$report"`
        reopened the report by name after creation."""
        victim = self._victim(tmp_path)
        script = self._swap_script(tmp_path, victim, "_hal0_report_redact_file() { return 1; }")
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        assert victim.read_text() == "precious\n", proc.stdout + proc.stderr
        assert (victim.stat().st_mode & 0o777) == 0o644
        # The name now points at someone else's file: it is not handed back
        # to the operator as "the report".
        assert proc.stdout.strip() == "report=", proc.stdout

    def test_a_report_swapped_mid_harvest_on_the_redacted_path_is_safe(
        self, tmp_path: Path
    ) -> None:
        victim = self._victim(tmp_path)
        script = self._swap_script(tmp_path, victim, "")
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        assert victim.read_text() == "precious\n", proc.stdout + proc.stderr
        assert (victim.stat().st_mode & 0o777) == 0o644

    def test_scratch_dir_is_not_inside_the_report_dir(self, tmp_path: Path) -> None:
        """The unredacted body is staged in a scratch dir. In the report dir
        (writable by the hal0 uid) its name could be swapped for the
        attacker's own dir, which would then receive the raw secrets."""
        log = tmp_path / "hal0-install-abc123.log"
        log.write_text("log\n")
        seen = tmp_path / "seen-work"
        script = f"""
source "{FAILURE_REPORT}"
_hal0_report_body() {{ printf '%s\\n' "$2" >"{seen}"; echo body; }}
export HAL0_INSTALL_LOG="{log}"
hal0_write_failure_report "x" >/dev/null
"""
        subprocess.run(["bash", "-c", script], check=False, cwd=str(REPO))
        work = Path(seen.read_text().strip())
        assert tmp_path not in work.parents, work
        assert not work.exists()  # cleaned up

    def test_log_tail_is_read_through_the_log_fd_not_its_name(self, tmp_path: Path) -> None:
        log = tmp_path / "hal0-install-abc123.log"
        secret = tmp_path / "root-only"
        secret.write_text("root-only-content\n")
        script = f"""
source "{FAILURE_REPORT}"
exec {{lfd}}>"{log}"
echo "genuine log line" >&"$lfd"
export HAL0_INSTALL_LOG="{log}" HAL0_INSTALL_LOG_FD="$lfd"
rm -f "{log}"
ln -s "{secret}" "{log}"
report="$(hal0_write_failure_report "x")"
cat "$report"
"""
        proc = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, cwd=str(REPO)
        )
        assert "genuine log line" in proc.stdout, proc.stdout + proc.stderr
        assert "root-only-content" not in proc.stdout


# ── #2618: a long line of glued secrets harvests in linear time ─────────────


class TestHarvestOfALongLineIsLinear:
    """#2618: ``_hal0_report_emit_secret`` took the line's trailing CR off with
    ``${line%$'\\r'}``. With no CR at the end bash tries every suffix length
    against that pattern, so a harvested value as long as the line cost time
    quadratic in its length (320 KB of ``X_KEY=a.`` units took 1.2 s, 1 MB about
    12 s)."""

    # 640 KB of glued units: ~0.25 s once linear, ~5.7 s when quadratic. The
    # bound is ~10x the first so a loaded CI runner does not trip it (#2610).
    _BOUND_S = 3.0

    @pytest.mark.timing
    def test_a_long_line_of_glued_units_is_harvested_fast(self, tmp_path: Path) -> None:
        line = tmp_path / "line.log"
        line.write_text("X_KEY=a." * 80_000 + "\n")
        start = time.perf_counter()
        proc = _bash(f'_hal0_report_harvest_report_text "{line}"')
        elapsed = time.perf_counter() - start
        assert proc.returncode == 0, proc.stderr
        assert elapsed < self._BOUND_S, f"{line.stat().st_size} bytes took {elapsed:.2f}s"
        # The one value is still harvested whole: everything after `X_KEY=`.
        assert proc.stdout == "a." + "X_KEY=a." * 79_999 + "\n"

    @pytest.mark.timing
    def test_a_long_value_is_emitted_fast(self) -> None:
        # With no CR at the end every suffix length was tried and failed (one
        # that ends in a CR matched at once and was fast), whatever the content.
        size = 640_000
        start = time.perf_counter()
        proc = _bash(f"v=$(head -c {size} /dev/zero | tr '\\0' a); _hal0_report_emit_secret \"$v\"")
        elapsed = time.perf_counter() - start
        assert proc.returncode == 0, proc.stderr
        assert elapsed < self._BOUND_S, f"{size} chars took {elapsed:.2f}s"
        assert proc.stdout == "a" * size + "\n"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("abcdefgh\r", ["abcdefgh"]),
            # Only one CR comes off, as before (a CR is shown as `@` below:
            # text-mode capture would turn it into a newline).
            ("abcdefgh\r\r", ["abcdefgh@"]),
            ("abcdefgh\r\nijklmnop\r", ["abcdefgh", "ijklmnop"]),
            # A line that is shorter than 4 once the CR is gone is skipped.
            ("abc\r", []),
            ("\r", []),
            ("abcdefgh", ["abcdefgh"]),
        ],
    )
    def test_one_trailing_cr_is_still_taken_off(self, raw: str, expected: list[str]) -> None:
        script = "v=" + "".join(
            "$'\\r'" if c == "\r" else "$'\\n'" if c == "\n" else c for c in raw
        )
        proc = _bash(f'{script}; _hal0_report_emit_secret "$v" | tr "\\r" "@"')
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.split("\n")[:-1] == expected


class TestHarvestOfALongBareValueIsLinear:
    """#2626: the check that a harvested value ends in a name and its separator
    (``api_key=`` in ``Y_KEY=   api_key= ``, #2594) was a regex bash backtracks
    over at every position, so a long value of name characters took quadratic
    time (320 KB of ``a`` took 1.3 s). Past a length it now goes to ``grep -E``,
    the same pattern run as a DFA."""

    # 640 KB: ~0.2 s once linear, ~5 s when quadratic; ~10x headroom (#2610).
    _BOUND_S = 3.0

    @pytest.mark.timing
    @pytest.mark.parametrize("end", ["", "=", "==", "_key=", "token:"])
    def test_a_long_bare_value_is_harvested_fast(self, tmp_path: Path, end: str) -> None:
        line = tmp_path / "line.log"
        line.write_text("X_KEY=" + "a" * 640_000 + end + "\n")
        start = time.perf_counter()
        proc = _bash(f'_hal0_report_harvest_report_text "{line}"')
        elapsed = time.perf_counter() - start
        assert proc.returncode == 0, proc.stderr
        assert elapsed < self._BOUND_S, f"ends in {end!r}: took {elapsed:.2f}s"
        # A value that ends in a name and its separator is not harvested.
        harvested = proc.stdout.splitlines()
        if end in ("_key=", "token:"):
            assert harvested == []
        else:
            assert harvested == ["a" * 640_000 + end]

    @pytest.mark.parametrize("bash_max", ["8192", "0"])
    @pytest.mark.parametrize(
        ("line", "harvested"),
        [
            # A value that ends in a name (a secret word, or `key` after `_`
            # or `-`) and its separator is skipped.
            ("X_KEY=abcdefgh12345678token=", []),
            ("X_KEY=abcdefgh12345678_key:", []),
            ("HF_TOKEN=abcdefgh12345678x-api-key=", []),
            ("X_KEY=abcdefgh12345678.token=", []),
            ("X_KEY=abcdefgh12345678.tokens=", []),
            # `key` right after a name character is part of no name here, and a
            # name needs a secret word.
            ("X_KEY=abcdefgh1234key=", ["abcdefgh1234key="]),
            ("X_KEY=abcdefgh12345678=", ["abcdefgh12345678="]),
            ("X_KEY=abcdefgh12345678token", ["abcdefgh12345678token"]),
        ],
    )
    def test_both_paths_judge_the_tail_alike(
        self, tmp_path: Path, bash_max: str, line: str, harvested: list[str]
    ) -> None:
        """``0`` sends every value through grep, the default keeps short ones on
        bash's own regex; they must agree."""
        log = tmp_path / "line.log"
        log.write_text(line + "\n")
        proc = _bash(
            f'_HAL0_REPORT_TAIL_BASH_MAX={bash_max}; _hal0_report_harvest_report_text "{log}"'
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == harvested


# ── hal0's own dotted keys: the shell pass masks them as the Python rule does ──


def _dotted_key_fixture_lines() -> tuple[list[tuple[str, str]], list[str]]:
    import json

    shapes = json.loads((REPO / "tests" / "fixtures" / "redaction_shapes.json").read_text())
    prefixes = ("hal0bk_", "hal0ag_")
    masked = [(line, secret) for line, secret in shapes["mask"] if any(p in line for p in prefixes)]
    keep = [line for line in shapes["keep"] if any(p in line for p in prefixes)]
    assert {p for p in prefixes if any(p in line for line, _ in masked)} == set(prefixes)
    return masked, keep


@pytest.mark.parametrize("case", _dotted_key_fixture_lines()[0])
def test_the_shell_pass_masks_a_dotted_key_as_python_does(case: tuple[str, str]) -> None:
    from hal0.redaction import redact_log_line

    line, secret = case
    shell = _mask_patterns(line).strip()
    assert secret not in shell, shell
    assert shell == redact_log_line(line), (shell, redact_log_line(line))


@pytest.mark.parametrize("line", _dotted_key_fixture_lines()[1])
def test_the_shell_pass_keeps_a_bare_dotted_key_prefix(line: str) -> None:
    assert _mask_patterns(line).strip() == line
