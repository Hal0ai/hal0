"""Tests for ``hal0 doctor bundle`` (§21.4 §3).

Runs the real ``build_bundle`` orchestration against ``tmp_hal0_home`` with
no live API. Tests that assert missing-tool degradation force that condition
explicitly instead of depending on binaries installed in the test sandbox.
Asserts: the layout lands, the manifest is well-formed, ``commands.tsv`` has
one row per probe, and a sensitive-keyed ``hal0.toml`` value gets redacted
rather than echoed.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path

import pytest

from hal0.cli import doctor_bundle
from hal0.cli.doctor_bundle import build_bundle


@pytest.fixture(autouse=True)
def _no_live_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every diagnostics/*.json GET degrades to unreachable — no API is up."""
    from hal0.cli import _shared

    def _boom(path: str, *, base=None, **kw):
        raise _shared.CliApiError(f"{path} unreachable")

    monkeypatch.setattr(_shared, "api_get", _boom)


def _force_rocminfo_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make only rocminfo unavailable while preserving every other real probe."""
    original_run = doctor_bundle.subprocess.run

    def run_without_rocminfo(argv, *args, **kwargs):
        if argv[0] == "rocminfo":
            raise FileNotFoundError("forced missing rocminfo")
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(doctor_bundle.subprocess, "run", run_without_rocminfo)


def test_bundle_layout_matches_spec(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_rocminfo_missing(monkeypatch)
    out = tmp_path / "bundle"
    written, _failed = build_bundle(out)

    assert written == out
    assert (out / "manifest.json").is_file()
    assert (out / "commands.tsv").is_file()
    assert (out / "system").is_dir()
    assert (out / "diagnostics").is_dir()
    assert (out / "doctor-summary.txt").is_file()
    # Every _CORE_PROBES command produced SOME file (present or a stub).
    assert (out / "system" / "uname.txt").is_file()
    # The deterministically missing rocminfo binary degrades to a stub.
    assert "not found" in (out / "system" / "rocminfo.txt").read_text()


def test_bundle_manifest_shape(tmp_hal0_home: str, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    build_bundle(out)
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert manifest["schema_version"] == 1
    assert manifest["hostname"]
    assert "generated_at_utc" in manifest
    assert set(manifest["sections"]) >= {"manifest.json", "commands.tsv", "system/", "config/"}
    assert isinstance(manifest["redaction_applied"], list)
    assert "SECRET" in manifest["redaction_policy"]
    assert manifest["command_count"] > 0


def test_commands_tsv_has_header_and_one_row_per_probe(tmp_hal0_home: str, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    lines = (out / "commands.tsv").read_text().splitlines()
    assert lines[0].split("\t") == [
        "command",
        "exit_code",
        "stdout_bytes",
        "stderr_bytes",
        "ts_utc",
        "duration_ms",
    ]
    # header + one row per _CORE_PROBES entry (rocm probes skipped).
    from hal0.cli.doctor_bundle import _CORE_PROBES

    assert len(lines) == 1 + len(_CORE_PROBES)


def test_bundle_skips_rocm_probes_when_disabled(tmp_hal0_home: str, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    assert not (out / "system" / "rocminfo.txt").exists()


def test_bundle_redacts_sensitive_toml_keys(tmp_hal0_home: str, tmp_path: Path) -> None:
    from hal0.config import paths as cfg_paths

    hal0_toml = cfg_paths.hal0_toml()
    hal0_toml.parent.mkdir(parents=True, exist_ok=True)
    hal0_toml.write_text(
        '[upstreams.openai]\napi_key = "sk-super-secret-value"\nbase_url = "https://api.openai.com"\n'
    )

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    dumped = (out / "config" / "hal0.toml").read_text()
    assert "sk-super-secret-value" not in dumped
    assert "REDACTED" in dumped
    # non-sensitive keys pass through unredacted.
    assert "api.openai.com" in dumped

    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert "config/hal0.toml" in manifest["redaction_applied"]


def test_bundle_redacts_api_env_values_but_keeps_key_names(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.config import paths as cfg_paths

    api_env = cfg_paths.etc() / "api.env"
    api_env.parent.mkdir(parents=True, exist_ok=True)
    api_env.write_text("HAL0_ADMIN_TOKEN=abc123\nHAL0_BIND_ADDR=0.0.0.0\n")

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    dumped = (out / "config" / "api.env").read_text()
    assert "abc123" not in dumped
    assert "HAL0_ADMIN_TOKEN=" in dumped
    assert "HAL0_BIND_ADDR=0.0.0.0" in dumped


def test_bundle_diagnostics_section_writes_expected_files(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    diag_dir = out / "diagnostics"
    for name in ("perms.json", "profiles.json", "verify.json", "models.json"):
        assert (diag_dir / name).is_file(), name
    perms = jsonlib.loads((diag_dir / "perms.json").read_text())
    assert isinstance(perms, list) and perms  # never empty — HAL0-DOCTOR-OK at minimum
    models = jsonlib.loads((diag_dir / "models.json").read_text())
    assert models == {"_unavailable": "/api/models"}  # API is down in this test


def test_bundle_profile_repair_is_device_aware(tmp_hal0_home: str, tmp_path: Path) -> None:
    """The bundle's profiles.json must recommend the same repair doctor does.

    #1830: a profile-less capability slot is drift, and the repair is
    device-keyed — an ``npu`` embedding slot runs the FLM runtime, so telling
    the operator to write llama-server's ``embedding`` profile would move it
    onto the wrong runtime family. The bundle path built its rows without the
    slot devices while the interactive path passed them.
    """
    slots_dir = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    (slots_dir / "npu-embed.toml").write_text(
        'name = "npu-embed"\ntype = "embedding"\ndevice = "npu"\nport = 8099\n'
    )

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    profiles = jsonlib.dumps(jsonlib.loads((out / "diagnostics" / "profiles.json").read_text()))
    assert "hal0 slot edit npu-embed --profile flm" in profiles


def test_bundle_no_logs_flag_skips_logs_dir(tmp_hal0_home: str, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False, include_logs=False)
    assert not (out / "logs").exists()
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert "logs/" not in manifest["sections"]


def test_bundle_includes_the_latest_install_log_redacted(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_dir = tmp_path / "var-log-hal0"
    log_dir.mkdir()
    older = log_dir / "install-20260101-000000.log"
    older.write_text("stale run\nHF_TOKEN=hf_should_not_appear\n")
    newer = log_dir / "install-20260102-000000.log"
    newer.write_text("latest run\nAuthorization: Bearer super-secret-token\n")
    # mtime, not filename order, decides "latest" — make it explicit.
    import os
    import time

    now = time.time()
    os.utime(older, (now - 100, now - 100))
    os.utime(newer, (now, now))

    monkeypatch.setattr(doctor_bundle, "_INSTALL_LOG_GLOBS", ((str(log_dir), "install-*.log"),))

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    dest = out / "logs" / "install.log"
    assert dest.is_file()
    body = dest.read_text()
    assert "latest run" in body
    assert "stale run" not in body
    assert "super-secret-token" not in body
    assert "Bearer ***REDACTED***" in body

    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert "logs/" in manifest["sections"]


def test_bundle_redacts_name_value_secrets_in_the_latest_install_log(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2360: the copied install log is redacted like the failure report,
    so a ``NAME=value`` secret in the NEWEST log does not reach the bundle."""
    log_dir = tmp_path / "var-log-hal0"
    log_dir.mkdir()
    log = log_dir / "install-20261008-000000.log"
    log.write_text(
        "==> Step 3/16: Python environment\n"
        "+ HF_TOKEN=hf_abc123installsecret hf auth whoami\n"
        "export HAL0_CLIENT_KEY=h0c_install_client_key_42\n"
        "GET https://x.invalid/v1?apiKey=apik3yinst4llval\n"
        "benign HAL0_PORT=8080 kept\n"
    )
    monkeypatch.setattr(doctor_bundle, "_INSTALL_LOG_GLOBS", ((str(log_dir), "install-*.log"),))

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    body = (out / "logs" / "install.log").read_text()
    for secret in ("hf_abc123installsecret", "h0c_install_client_key_42", "apik3yinst4llval"):
        assert secret not in body, secret
    assert "HF_TOKEN=***REDACTED***" in body
    assert "HAL0_CLIENT_KEY=***REDACTED***" in body
    assert "benign HAL0_PORT=8080 kept" in body
    assert "Step 3/16: Python environment" in body


@pytest.mark.parametrize(
    ("line", "secret", "kept"),
    [
        ("git clone https://user:urlpw_Rr44Ee55@example.com/r.git", "urlpw_Rr44Ee55", "user:"),
        ("Authorization: Basic dXNlcjpodW50ZXIy", "dXNlcjpodW50ZXIy", "Authorization: Basic "),
        ("hf download --token flagtok_Ww12Qq34 m", "flagtok_Ww12Qq34", "--token "),
        ("loaded hf_" + "a" * 30, "hf_" + "a" * 30, "loaded "),
        ("Environment=HAL0_SECRET=sysd_Qq12Ww34Ee56", "sysd_Qq12Ww34Ee56", "HAL0_SECRET="),
        # CodeRabbit on #2398: hyphenated, colon-separated and quoted JSON
        # names, with the original quoting and separator kept.
        ("X-Api-Key: HdrK3y_55eeff00", "HdrK3y_55eeff00", "X-Api-Key: ***REDACTED***"),
        ('{"apiKey": "abcd1234efgh"}', "abcd1234efgh", '{"apiKey": "***REDACTED***"}'),
        ("registry password: Colon_Secret_77aa", "Colon_Secret_77aa", "password: "),
    ],
)
def test_install_text_redaction_covers_the_failure_report_shapes(
    line: str, secret: str, kept: str
) -> None:
    """#2409: the bundle's install-log copy masks every shape the installer's
    own failure report masks."""
    out = doctor_bundle._redact_install_text(line)
    assert secret not in out
    assert kept in out


def test_install_text_redaction_masks_a_learned_value_where_it_reappears() -> None:
    """CodeRabbit on #2398: a sensitive assignment's value is masked at every
    later literal occurrence, not only on its own line."""
    out = doctor_bundle._redact_install_text(
        "+ HF_TOKEN=Zq8vR2mW9xK4tL7pQ3 hf auth whoami\n"
        '{"password": "Colon_Secret_77aa"}\n'
        "retry https://example.invalid/hook?t=Zq8vR2mW9xK4tL7pQ3\n"
        "reused bare: Colon_Secret_77aa end\n"
    )
    assert "Zq8vR2mW9xK4tL7pQ3" not in out
    assert "Colon_Secret_77aa" not in out
    assert "reused bare: ***REDACTED*** end" in out


def test_install_text_redaction_masks_many_distinct_reappearing_secrets() -> None:
    """#2533: with thousands of distinct secrets, including ones that are
    prefixes of each other, every reappearance is masked in the bundle
    text, wherever it lands on a line."""
    secrets = [f"Tok{i:05d}xyz" for i in range(3_000)]
    secrets += [s + "Extra" for s in secrets[::7]]
    text = "\n".join(
        f"export API_TOKEN={s}\ncurl https://example.invalid/?t={s}&n=1\nbare {s}, {s}."
        for s in secrets
    )
    out = doctor_bundle._redact_install_text(text)
    assert not [s for s in secrets if s in out]
    assert "Tok0" not in out


def test_install_text_redaction_leaves_lookalikes_alone() -> None:
    text = "llama: max_tokens=4096\nlayout keyboard: us\nport 14096 budget 4096\n"
    assert doctor_bundle._redact_install_text(text) == text.rstrip("\n")


def test_bundle_surfaces_install_artifacts_and_copies_the_failure_report(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2307: the manifest's ``install_artifacts`` names the latest install
    log and failure report (what a HAL0-INSTALL-* diagnosis keys off), and
    the report itself lands in logs/, redacted once more on the way in."""
    log_dir = tmp_path / "var-log-hal0"
    log_dir.mkdir()
    log = log_dir / "install-20261008-000000.log"
    log.write_text("run\n")
    report = log_dir / "hal0-install-report-20261008-000001.txt"
    report.write_text("Phase: Service start\nHAL0_CLIENT_KEY=h0c_leaked_value_123\n")
    monkeypatch.setattr(doctor_bundle, "_INSTALL_LOG_GLOBS", ((str(log_dir), "install-*.log"),))
    monkeypatch.setattr(
        doctor_bundle,
        "_INSTALL_REPORT_GLOBS",
        ((str(log_dir), "hal0-install-report-*.txt"),),
    )

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    manifest = jsonlib.loads((out / "manifest.json").read_text())
    artifacts = manifest["install_artifacts"]
    assert artifacts["install_log"]["path"] == str(log)
    assert artifacts["failure_report"]["path"] == str(report)
    assert artifacts["failure_report"]["mtime_utc"].endswith("Z")

    dest = out / "logs" / "install-failure-report.txt"
    body = dest.read_text()
    assert "Phase: Service start" in body
    assert "h0c_leaked_value_123" not in body


def test_bundle_install_artifacts_are_null_when_none_exist(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nowhere = str(tmp_path / "nowhere")
    monkeypatch.setattr(doctor_bundle, "_INSTALL_LOG_GLOBS", ((nowhere, "install-*.log"),))
    monkeypatch.setattr(
        doctor_bundle, "_INSTALL_REPORT_GLOBS", ((nowhere, "hal0-install-report-*.txt"),)
    )
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert manifest["install_artifacts"] == {"install_log": None, "failure_report": None}
    assert not (out / "logs" / "install-failure-report.txt").exists()


def test_bundle_with_no_install_log_present_writes_nothing_for_it(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor_bundle, "_INSTALL_LOG_GLOBS", ((str(tmp_path / "nowhere"), "install-*.log"),)
    )
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    assert not (out / "logs" / "install.log").exists()


def test_bundle_skips_an_install_log_it_cannot_read(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2361: the install log is 0600 root-owned, so a non-root bundle can't
    read it. That must skip the log, not fail the bundle. (Simulated with a
    patched open: the suite may run as root, which ignores file modes.)"""
    log_dir = tmp_path / "var-log-hal0"
    log_dir.mkdir()
    log = log_dir / "install-20260101-000000.log"
    log.write_text("root-only\n")
    monkeypatch.setattr(doctor_bundle, "_INSTALL_LOG_GLOBS", ((str(log_dir), "install-*.log"),))

    real_open = doctor_bundle.os.open

    def _open(path: object, *args: object, **kwargs: object) -> int:
        if str(path) == log.name:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(doctor_bundle.os, "open", _open)

    out = tmp_path / "bundle"
    _, _failed = build_bundle(out, include_rocm_smi=False)
    assert not (out / "logs" / "install.log").exists()
    assert (out / "manifest.json").is_file()


def test_bundle_returns_nonzero_failed_count_when_probes_missing(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_rocminfo_missing(monkeypatch)
    out = tmp_path / "bundle"
    _, failed = build_bundle(out, include_rocm_smi=True)
    # The forced rocminfo failure guarantees at least one failed probe.
    assert failed > 0


def test_latest_match_skips_a_file_that_vanishes_before_stat(tmp_path, monkeypatch) -> None:
    """A log deleted between glob() and lstat() is skipped, not fatal."""
    import os
    from pathlib import Path

    import hal0.cli.doctor_bundle as db

    keep = tmp_path / "hal0-install-a.log"
    gone = tmp_path / "hal0-install-b.log"
    keep.write_text("x")
    gone.write_text("y")
    # The vanishing file is the newer one, so selecting it is a visible bug
    # rather than an mtime tie that glob order happens to break.
    os.utime(keep, (1_000_000_000, 1_000_000_000))
    os.utime(gone, (2_000_000_000, 2_000_000_000))
    real_lstat = Path.lstat

    # Patch lstat, the call _latest_candidate makes. Patching Path.stat only
    # worked up to Python 3.13, where Path.lstat delegates to self.stat();
    # from 3.14 it calls os.lstat directly and bypassed the patch.
    def flaky_lstat(self):
        if self == gone:
            raise FileNotFoundError(self)
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", flaky_lstat)
    assert db._latest_match(((str(tmp_path), "hal0-install-*.log"),)) == keep


# The seven #2403 secret shapes, as one journald line (#2434). Each value is
# what must not reach the bundle.
_JOURNAL_SECRET_LINE = (
    "HF_TOKEN=hf_FAKE1journal apikey=FAKE2journal "
    '{"apiKey": "FAKE3journal"} Authorization: ApiKey FAKE4journal '
    "https://u:FAKE5journal@x.test --token FAKE6journal "
    "Authorization: Bearer FAKE7journal"
)


def test_bundle_journal_captures_mask_every_secret_shape(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2434: the journal captures under logs/ get the same redaction as the
    install-log copy, not only the Bearer/JWT scrub."""
    original_run = doctor_bundle.subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv[0] == "journalctl":
            import subprocess

            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=(
                    "Oct 09 hal0-api[1]: mcp.tool.invoked tool=slot_list\n"
                    f"Oct 09 hal0-api[1]: {_JOURNAL_SECRET_LINE}\n"
                    "Oct 09 hal0-api[1]: llama: max_tokens=4096 HAL0_PORT=8080\n"
                ),
                stderr="",
            )
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(doctor_bundle.subprocess, "run", fake_run)

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    for name, _unit in doctor_bundle._LOG_UNITS:
        body = (out / "logs" / f"{name}.log").read_text()
        assert "FAKE" not in body, (name, body)
        assert "mcp.tool.invoked tool=slot_list" in body
        assert "max_tokens=4096 HAL0_PORT=8080" in body
        assert body.endswith("\n")


# Audit rows written before #2434 carry the args verbatim. An opaque value
# with no known token prefix and no secret-looking name: only the tool's own
# secret-arg list says it is a credential.
_PRE_FIX_AUDIT_ROWS = (
    # structlog ConsoleRenderer (the API's default) renders args as a repr.
    "Oct 09 hal0-api[1]: 2026-10-01 [info     ] mcp.tool.invoked               "
    "args={'name': 'openai', 'key': 'OPENAI_API_KEY', 'value': 'OPAQUEdictrepr42'} "
    "client_id=c1 gated=True outcome=enqueued timestamp=1.0 tool=provider_credential_write\n"
    # A JSON rendering of the same row.
    'Oct 09 hal0-api[1]: {"event": "mcp.tool.invoked", "client_id": "c1", '
    '"tool": "provider_credential_write", "args": {"name": "openai", '
    '"key": "OPENAI_API_KEY", "value": "OPAQUEjson42"}, "gated": true}\n'
    # mcp_server_config_write: every env value is sent as a header.
    "Oct 09 hal0-api[1]: mcp.tool.invoked args={'server_id': 'notes', "
    "'env': {'X-Auth': 'OPAQUEenv1', 'Other': \"it's OPAQUEenv2\"}, 'enabled': True} "
    "tool=mcp_server_config_write\n"
    'Oct 09 hal0-api[1]: {"event": "mcp.tool.invoked", "tool": "mcp_server_config_write", '
    '"args": {"server_id": "notes", "env": {"X-Auth": "OPAQUEenv3", "B": "x\\"}OPAQUEenv4"}}}\n'
    # Another tool's "value" arg is not a secret and stays readable.
    "Oct 09 hal0-api[1]: mcp.tool.invoked args={'path': 'a.b', 'value': 'keepme'} "
    "tool=config_write\n"
)


def test_bundle_masks_secret_args_in_pre_fix_audit_rows(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2434: an audit row logged before the write-time fix still has the
    credential in clear; the bundle export masks the tool's secret args."""
    import subprocess

    original_run = doctor_bundle.subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv[0] == "journalctl":
            return subprocess.CompletedProcess(argv, 0, stdout=_PRE_FIX_AUDIT_ROWS, stderr="")
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(doctor_bundle.subprocess, "run", fake_run)

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    body = (out / "logs" / f"{doctor_bundle._LOG_UNITS[0][0]}.log").read_text()
    assert "OPAQUE" not in body, body
    assert "'name': 'openai'" in body
    assert '"name": "openai"' in body
    assert "'X-Auth':" in body and '"X-Auth":' in body
    assert "'server_id': 'notes'" in body
    assert "'value': 'keepme'" in body
    assert body.count("mcp.tool.invoked") == 5


# ── #2522: the bundle never follows a planted link into a root-only file ──────

_PLANTED = "planted-target-content-must-not-reach-the-bundle"


def _link_target(tmp_path: Path) -> Path:
    """Stand-in for a root-only file such as /etc/shadow: what a planted link points at."""
    target = tmp_path / "link-target"
    target.mkdir(exist_ok=True)
    victim = target / "root-only.txt"
    victim.write_text(_PLANTED + "\n")
    return victim


def _two_log_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point the install-log and report globs at /var/log/hal0 and /tmp stand-ins."""
    var_log = tmp_path / "var-log-hal0"
    tmp_dir = tmp_path / "tmp"
    var_log.mkdir()
    tmp_dir.mkdir()
    monkeypatch.setattr(
        doctor_bundle,
        "_INSTALL_LOG_GLOBS",
        ((str(var_log), "install-*.log"), (str(tmp_dir), "hal0-install-*.log")),
    )
    monkeypatch.setattr(
        doctor_bundle,
        "_INSTALL_REPORT_GLOBS",
        (
            (str(var_log), "hal0-install-report-*.txt"),
            (str(tmp_dir), "hal0-install-report-*.txt"),
        ),
    )
    return var_log, tmp_dir


def _age(path: Path, seconds: float) -> None:
    import os
    import time

    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def _bundle_text(out: Path) -> str:
    return "\n".join(p.read_text(errors="replace") for p in out.rglob("*") if p.is_file())


@pytest.mark.parametrize("planted_in", ["var_log", "tmp"])
def test_bundle_skips_a_planted_symlink_install_log_and_report(
    planted_in: str, tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2522: a newer symlink named like an install log or failure report, in
    either directory, is skipped; its target never reaches the bundle and the
    real (older) file is still collected."""
    victim = _link_target(tmp_path)
    var_log, tmp_dir = _two_log_dirs(tmp_path, monkeypatch)
    real_log = var_log / "install-20261001-000000-AbCdEf.log"
    real_log.write_text("real install run\n")
    real_report = var_log / "hal0-install-report-20261001-000000.txt"
    real_report.write_text("Phase: real report\n")
    _age(real_log, 100)
    _age(real_report, 100)

    d = var_log if planted_in == "var_log" else tmp_dir
    log_name = "install-zzz.log" if planted_in == "var_log" else "hal0-install-zzz.log"
    planted_log = d / log_name
    planted_report = d / "hal0-install-report-zzz.txt"
    planted_log.symlink_to(victim)
    planted_report.symlink_to(victim)

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert _PLANTED not in _bundle_text(out)
    assert "real install run" in (out / "logs" / "install.log").read_text()
    assert "Phase: real report" in (out / "logs" / "install-failure-report.txt").read_text()
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert manifest["install_artifacts"]["install_log"]["path"] == str(real_log)
    skipped = {row["path"]: row["reason"] for row in manifest["skipped_files"]}
    assert skipped[str(planted_log)] == "symlink"
    assert skipped[str(planted_report)] == "symlink"


def test_bundle_skips_a_hard_linked_install_log(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hard link keeps the target's owner, so the owner check alone would
    pass it; the bundle rejects any multiply linked candidate."""
    import os

    victim = _link_target(tmp_path)
    _, tmp_dir = _two_log_dirs(tmp_path, monkeypatch)
    os.link(victim, tmp_dir / "hal0-install-zzz.log")

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert _PLANTED not in _bundle_text(out)
    assert not (out / "logs" / "install.log").exists()


def test_bundle_skips_an_install_log_owned_by_another_uid(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only root or the running euid may own a copied install log."""
    import os

    var_log, _ = _two_log_dirs(tmp_path, monkeypatch)
    foreign = var_log / "install-20261001-000000.log"
    foreign.write_text("written by someone else\n")
    if os.geteuid() == 0:
        os.chown(foreign, 65534, 65534)
        foreign_uid = 65534
    else:
        # Not root, so the file cannot be given away: make our own uid untrusted.
        monkeypatch.setattr(doctor_bundle, "_trusted_uids", lambda: frozenset({0}))
        foreign_uid = os.geteuid()

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert not (out / "logs" / "install.log").exists()
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert manifest["install_artifacts"]["install_log"] is None
    assert {"path": str(foreign), "reason": f"owned by uid {foreign_uid}"} in manifest[
        "skipped_files"
    ]


def test_bundle_still_collects_a_regular_own_uid_install_log(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tmp_dir = _two_log_dirs(tmp_path, monkeypatch)
    (tmp_dir / "hal0-install-AbCdEf.log").write_text("dev install run\n")

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert "dev install run" in (out / "logs" / "install.log").read_text()
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert manifest["skipped_files"] == []


@pytest.mark.parametrize("swap_to", ["symlink", "new_file"])
def test_install_log_swapped_after_selection_is_rejected(
    swap_to: str, tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: the selected log is replaced between selection and read, by a
    symlink or by a different file under the same name. Neither is copied."""
    import os

    victim = _link_target(tmp_path)
    _, tmp_dir = _two_log_dirs(tmp_path, monkeypatch)
    log = tmp_dir / "hal0-install-AbCdEf.log"
    log.write_text("genuine\n")

    real_select = doctor_bundle._latest_candidate

    def select_then_swap(globs, **kw):
        found = real_select(globs, **kw)
        if found is not None and found[0] == log:
            if swap_to == "symlink":
                os.unlink(log)
                log.symlink_to(victim)
            else:
                # Create the replacement before the original goes, so it
                # can't be handed the freed inode: an unlink-then-write can
                # reuse it, and (st_dev, st_ino) would then match.
                planted = log.with_name(log.name + ".new")
                planted.write_text(_PLANTED + "\n")
                os.replace(planted, log)
        return found

    monkeypatch.setattr(doctor_bundle, "_latest_candidate", select_then_swap)

    out = tmp_path / "bundle"
    assert doctor_bundle._write_install_log(out) == []
    assert not (out / "logs" / "install.log").exists()


def test_install_log_swapped_to_a_symlink_just_before_open_is_rejected(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU at the open itself: the file passes the lstat checks and is
    swapped for a symlink before os.open; O_NOFOLLOW refuses it."""
    import os

    victim = _link_target(tmp_path)
    _, tmp_dir = _two_log_dirs(tmp_path, monkeypatch)
    log = tmp_dir / "hal0-install-AbCdEf.log"
    log.write_text("genuine\n")

    real_open = os.open

    def swapping_open(path, flags, *args, **kwargs):
        if str(path) == log.name:
            os.unlink(log)
            log.symlink_to(victim)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(doctor_bundle.os, "open", swapping_open)
    skipped: list[dict[str, str]] = []
    out = tmp_path / "bundle"

    assert doctor_bundle._write_install_log(out, skipped=skipped) == []
    assert not (out / "logs" / "install.log").exists()
    assert skipped == [{"path": str(log), "reason": "replaced by a symlink before it was opened"}]


@pytest.mark.parametrize("name", ["api.env", "manifest.json", "hal0.toml"])
def test_bundle_config_section_skips_a_planted_symlink(
    name: str, tmp_hal0_home: str, tmp_path: Path
) -> None:
    """/etc/hal0 is the service user's under the ownership flip, so the config
    dumps take the same safe read: api.env keeps non-KEY=value lines verbatim
    and manifest.json is copied as is, so a followed symlink would leak."""
    from hal0.config import paths as cfg_paths

    victim = _link_target(tmp_path)
    etc = cfg_paths.etc()
    etc.mkdir(parents=True, exist_ok=True)
    (etc / name).symlink_to(victim)

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert _PLANTED not in _bundle_text(out)
    manifest = jsonlib.loads((out / "manifest.json").read_text())
    assert {"path": str(etc / name), "reason": "symlink"} in manifest["skipped_files"]


def test_bundle_config_section_still_reads_regular_files(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.config import paths as cfg_paths

    etc = cfg_paths.etc()
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "api.env").write_text("# comment\nHAL0_PORT=8080\n")
    slots = cfg_paths.slots_config_dir()
    slots.mkdir(parents=True, exist_ok=True)
    (slots / "chat.toml").write_text('name = "chat"\n')

    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)

    assert "HAL0_PORT=8080" in (out / "config" / "api.env").read_text()
    assert (out / "config" / "slots" / "chat.toml").is_file()


# ── #2528: the bundle never writes through a planted link or into someone
#    else's directory ────────────────────────────────────────────────────────

_VICTIM_TEXT = "victim-file-must-stay-untouched\n"


def _victim(tmp_path: Path) -> Path:
    """Stand-in for a file root must not overwrite (e.g. /etc/passwd)."""
    d = tmp_path / "victim"
    d.mkdir(exist_ok=True)
    v = d / "victim.txt"
    v.write_text(_VICTIM_TEXT)
    return v


def test_default_out_ignores_a_pre_created_guessable_dir(
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A local user pre-creates ./hal0-doctor-bundle-<host>-<ts> in a shared
    cwd with commands.tsv -> victim. The default run must not write there; it
    makes a fresh, private directory and prints that one."""
    import os
    import socket
    from datetime import UTC, datetime

    import typer

    fixed = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fixed

    monkeypatch.setattr(doctor_bundle, "datetime", _FrozenDatetime)
    victim = _victim(tmp_path)
    cwd = tmp_path / "shared-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    ts = fixed.strftime("%Y%m%dT%H%M%SZ")
    planted = cwd / f"hal0-doctor-bundle-{socket.gethostname()}-{ts}"
    planted.mkdir()
    (planted / "commands.tsv").symlink_to(victim)

    with pytest.raises(typer.Exit):
        doctor_bundle.doctor_bundle_cmd(out=None, no_rocm_smi=True, include_logs="no")

    assert victim.read_text() == _VICTIM_TEXT
    assert sorted(p.name for p in planted.iterdir()) == ["commands.tsv"]
    printed = capsys.readouterr().out
    written = [p for p in cwd.iterdir() if p != planted]
    assert len(written) == 1
    bundle = written[0]
    assert str(bundle) in printed.replace("\n", "")
    assert bundle.name.startswith(planted.name + "-")
    assert os.lstat(bundle).st_mode & 0o777 == 0o700
    assert (bundle / "commands.tsv").is_file()


def test_out_with_a_planted_symlink_is_refused_and_not_followed(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    victim = _victim(tmp_path)
    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    (out / "commands.tsv").symlink_to(victim)

    with pytest.raises(OSError):
        build_bundle(out, include_rocm_smi=False, include_logs=False)

    assert victim.read_text() == _VICTIM_TEXT


def test_existing_non_empty_out_is_refused(tmp_hal0_home: str, tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    keep = out / "notes.txt"
    keep.write_text("mine\n")

    with pytest.raises(OSError):
        build_bundle(out, include_rocm_smi=False, include_logs=False)

    assert sorted(p.name for p in out.iterdir()) == ["notes.txt"]
    assert keep.read_text() == "mine\n"


def test_out_that_is_a_symlink_or_shared_is_refused(tmp_hal0_home: str, tmp_path: Path) -> None:
    import os

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(OSError):
        build_bundle(link, include_rocm_smi=False, include_logs=False)
    assert list(real.iterdir()) == []

    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    with pytest.raises(OSError):
        build_bundle(shared, include_rocm_smi=False, include_logs=False)
    assert list(shared.iterdir()) == []


def test_out_owned_by_another_uid_is_refused(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    if os.geteuid() == 0:
        os.chown(out, 65534, 65534)
    else:
        real_uid = os.geteuid()
        monkeypatch.setattr(doctor_bundle.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(OSError):
        build_bundle(out, include_rocm_smi=False, include_logs=False)


def test_a_link_planted_mid_run_is_not_written_through(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every file is created O_EXCL|O_NOFOLLOW relative to the bundle's fd, so
    even a link that appears inside the bundle mid-run is never followed."""
    victim = _victim(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = tmp_path / "out"
    real_tsv = doctor_bundle._write_commands_tsv

    def plant_then_write(o: Path, rows: list[list[str]]) -> None:
        (o / "commands.tsv").symlink_to(victim)
        (o / "config").symlink_to(elsewhere, target_is_directory=True)
        real_tsv(o, rows)

    monkeypatch.setattr(doctor_bundle, "_write_commands_tsv", plant_then_write)

    with pytest.raises(OSError):
        build_bundle(out, include_rocm_smi=False, include_logs=False)
    assert victim.read_text() == _VICTIM_TEXT

    # And a planted subdirectory link is refused too (config/ is walked O_NOFOLLOW).
    from hal0.config import paths as cfg_paths

    cfg_paths.etc().mkdir(parents=True, exist_ok=True)
    cfg_paths.hal0_toml().write_text('x = "y"\n')
    out2 = tmp_path / "out2"

    def plant_dir_then_write(o: Path, rows: list[list[str]]) -> None:
        (o / "config").symlink_to(elsewhere, target_is_directory=True)
        real_tsv(o, rows)

    monkeypatch.setattr(doctor_bundle, "_write_commands_tsv", plant_dir_then_write)
    with pytest.raises(OSError):
        build_bundle(out2, include_rocm_smi=False, include_logs=False)
    assert list(elsewhere.iterdir()) == []


def test_normal_run_writes_private_files_and_dirs(tmp_hal0_home: str, tmp_path: Path) -> None:
    import os
    import stat

    out = tmp_path / "out"
    written, _ = build_bundle(out, include_rocm_smi=False)

    assert written == out
    assert (out / "manifest.json").is_file()
    assert (out / "doctor-summary.txt").is_file()
    assert os.lstat(out).st_mode & 0o777 == 0o700
    for p in out.rglob("*"):
        st = os.lstat(p)
        assert not stat.S_ISLNK(st.st_mode), p
        want = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
        assert st.st_mode & 0o777 == want, (p, oct(st.st_mode))


def test_existing_empty_own_out_is_accepted_and_tightened(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    import os

    out = tmp_path / "out"
    out.mkdir()
    os.chmod(out, 0o755)
    build_bundle(out, include_rocm_smi=False, include_logs=False)
    assert (out / "manifest.json").is_file()
    assert os.lstat(out).st_mode & 0o777 == 0o700


def test_a_write_outside_the_active_bundle_is_refused(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a bundle is being written, a path outside it never takes the
    weaker stand-alone write path."""
    stray = tmp_path / "stray.txt"
    real_tsv = doctor_bundle._write_commands_tsv

    def write_stray(o: Path, rows: list[list[str]]) -> None:
        real_tsv(o, rows)
        doctor_bundle._write_file(stray, "x")

    monkeypatch.setattr(doctor_bundle, "_write_commands_tsv", write_stray)
    with pytest.raises(doctor_bundle.BundleOutputError):
        build_bundle(tmp_path / "out", include_rocm_smi=False, include_logs=False)
    assert not stray.exists()


def test_api_answers_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slot row's flags and environment must not carry a key into the bundle."""
    from hal0.cli import _shared

    row = {
        "name": "agent",
        "n_tokens": 12,
        "env": {"HF_TOKEN": "hf_abcdefghijklmnopqrstuvwxyz012345"},
        "extra_args": "--ctx 4096 --api-key s3cretvalue1234567890",
        "note": "Authorization: Bearer abcdef0123456789abcdef",
    }
    monkeypatch.setattr(_shared, "api_get", lambda path, **kw: [row])
    got = doctor_bundle._api_get_or_unavailable("/api/slots", None)
    text = jsonlib.dumps(got)
    for secret in ("hf_abcdef", "s3cretvalue", "abcdef0123456789"):
        assert secret not in text
    assert got[0]["name"] == "agent"
    assert "--ctx 4096" in got[0]["extra_args"]


def test_logs_cover_the_template_units_agents_and_slots_run_as(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hal0-agent`` alone names no unit: the installed ones are ``hal0-agent@<name>``."""
    asked: list[str] = []
    original_run_one = doctor_bundle._run_one

    def run_one(argv, dest, **kwargs):
        if argv[0] == "journalctl":
            asked.append(argv[argv.index("-u") + 1])
        return original_run_one(argv, dest, **kwargs)

    monkeypatch.setattr(doctor_bundle, "_run_one", run_one)
    out = tmp_path / "bundle"
    build_bundle(out, include_rocm_smi=False)
    assert asked == ["hal0-api", "hal0-agent@*", "hal0-slot@*"]
    assert (out / "logs" / "hal0-slots.log").is_file()


def test_images_come_from_the_store_slots_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``hal0`` account's own podman store is empty, which says nothing about slots."""
    from hal0.cli import doctor_commands
    from hal0.providers import podman_introspect
    from hal0.system import seam

    plain = ("podman", "images")
    monkeypatch.setattr(seam, "is_hal0_service_user", lambda: False)
    assert doctor_bundle._images_argv(plain) == plain
    monkeypatch.setattr(seam, "is_hal0_service_user", lambda: True)
    assert doctor_bundle._images_argv(plain)[-2:] == (podman_introspect.SEAM_BIN, "images-digests")

    def result(context: str) -> podman_introspect.PodmanImagesResult:
        return podman_introspect.PodmanImagesResult(repos={"ghcr.io/x"}, context=context)  # type: ignore[arg-type]

    monkeypatch.setattr(podman_introspect, "images", lambda: result("rootful"))
    assert doctor_commands._local_image_repos() == {"ghcr.io/x"}
    monkeypatch.setattr(podman_introspect, "images", lambda: result("rootless"))
    assert doctor_commands._local_image_repos() is None
