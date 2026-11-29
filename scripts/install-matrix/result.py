#!/usr/bin/env python3
"""Assemble one install-matrix result.json from the pieces of a run.

    python3 -I result.py assemble --shape ID --source S --vmid N \
        --pre FILE --post FILE --probe FILE --driver FILE --summary FILE \
        --prereqs LIST --started ISO --out result.json \
        [--run FILE] [--install-sh PATH]

``--pre``, ``--post`` and ``--probe`` are ``key=value`` files printed by
collect.sh. ``--run`` is the harness's own ``run.txt`` (also ``key=value``); it
gives ``aborted`` (why the watchdog stopped the run, or, from ``ended``, why the
run ended before the install: ``no_network``, ``start_failed``, ``push_failed``
and so on) and ``abort_detail`` (from ``abort_detail`` or ``ended_detail``), both
null when absent, ``collection_cut`` (true when run.txt has ``collection_cut=1``: the
collection in cleanup was cut short; never part of ``aborted``) with
``collection_cut_detail``, and ``installed_version`` (the hal0 version read from the
guest after the install; null when absent or not version-shaped). ``--driver`` is the JSON tty_drive.py
(or run-shape.sh, for an unattended run) wrote. ``--summary`` is the installer's
``--summary-json`` file. Any input may be missing or unreadable: its fields
come out as null. A number collect.sh could not measure (-1) is also null.

``--leftovers`` is the ``key=value`` file ``collect.sh leftovers`` printed after an
uninstall; with the ``pre_`` keys of ``--pre`` and the ``uninstall_mode``,
``uninstall_source`` and ``uninstall_exit`` lines of ``--run`` it gives
``uninstall``: ``{mode, source, exit, items: [{name, expect, found, pass}]}``,
null when no uninstall ran. Each item is judged against the guest's own state
before the install, and a value that is not of its key's shape reads as
``unknown`` and fails.

``last_step`` is the last ``ui_step "<title>"`` title, in the order of the
installer's source, that has a duration in the summary. The summary's own key
order is a bash hash order and is never used.

The file is written mode 0600. Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

SCHEMA = "hal0.install-matrix.v1"
HERE = Path(__file__).resolve().parent
DEFAULT_INSTALL_SH = HERE.parents[1] / "installer" / "install.sh"
_STEP = re.compile(r'^ui_step\s+"([^"]+)"', re.MULTILINE)


DEFAULT_MAX_INPUT_BYTES = 8 * 1024 * 1024


def max_input_bytes() -> int:
    """HAL0_MATRIX_MAX_INPUT_BYTES (digits only), else 8 MiB."""
    raw = os.environ.get("HAL0_MATRIX_MAX_INPUT_BYTES", "")
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,14}", raw) else DEFAULT_MAX_INPUT_BYTES


def read_capped(path: str | None, *, quiet: bool = False) -> bytes | None:
    """The bytes of a regular file of at most max_input_bytes(), else None.

    A guest chose what is in these files. A file that is missing is None
    silently; one that is too large or not a regular file (a FIFO or a device
    would block or never end) is None with one line on stderr unless ``quiet``
    (report.py says its own line). The file is opened without blocking and
    never read past the cap.
    """
    if not path:
        return None
    cap = max_input_bytes()

    def refuse(why: str) -> None:
        if not quiet:
            print(f"result: {Path(path).name} is {why}; ignored", file=sys.stderr)

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            refuse("not a regular file")
            return None
        if info.st_size > cap:
            refuse(f"larger than {cap} bytes")
            return None
        data = b""
        while len(data) <= cap:
            chunk = os.read(fd, min(65536, cap + 1 - len(data)))
            if not chunk:
                return data
            data += chunk
        refuse(f"larger than {cap} bytes")
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def read_kv(path: str | None) -> dict[str, str] | None:
    raw = read_capped(path)
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace")
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


def read_json(path: str | None) -> dict | None:
    raw = read_capped(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:  # ValueError, RecursionError, MemoryError: all mean unreadable
        return None
    return data if isinstance(data, dict) else None


def num(kv: dict[str, str] | None, key: str, *, as_float: bool = False):
    """A measured number, or None when absent, unparsable or -1 (unknown)."""
    if kv is None or key not in kv:
        return None
    try:
        value = float(kv[key]) if as_float else int(kv[key])
    except ValueError:
        return None
    return None if value < 0 or value != value or value == float("inf") else value


# What a guest wrote is checked for its type before it goes into result.json:
# a wrong type or an unbounded shape becomes null, never an error.
def _int(value: object):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _real(value: object):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return value if ok and value == value and abs(value) != float("inf") else None


def _bool(value: object):
    return value if isinstance(value, bool) else None


def _str(value: object):
    return value if isinstance(value, str) and len(value) <= 200 else None


def _flat_map(value: object, *, numbers_only: bool):
    """A small flat dict of strings, numbers and booleans, else None."""
    if not isinstance(value, dict) or len(value) > 200:
        return None
    for key, item in value.items():
        if not isinstance(key, str) or len(key) > 200:
            return None
        if numbers_only:
            ok = _real(item) is not None
        else:
            ok = _str(item) is not None or _real(item) is not None or isinstance(item, bool)
        if not ok:
            return None
    return dict(value)


def flag(kv: dict[str, str] | None, key: str):
    if kv is None or key not in kv:
        return None
    return kv[key] == "1"


def text(kv: dict[str, str] | None, key: str):
    if kv is None or key not in kv:
        return None
    return kv[key]


def names(kv: dict[str, str] | None, key: str):
    value = text(kv, key)
    if value is None:
        return None
    return [n for n in value.split(",") if n]


def new_names(post: dict[str, str] | None, pre: dict[str, str] | None, key: str):
    """The names in post's list that pre's ``pre_<key>`` list does not hold, in
    post's order. None when post has no list. When pre has none either there is
    nothing to subtract, so every name in post stays (nothing is hidden)."""
    after = names(post, key)
    if after is None:
        return None
    before = names(pre, f"pre_{key}")
    if before is None:
        return after
    return [n for n in after if n not in before]


# The probe's read states for the memory write (collect.sh probe_memory).
MEMORY_READ_STATES = ("recalled", "not_recalled_after_drain", "queue_not_drained", "unknown")


def capped(kv: dict[str, str] | None, key: str, limit: int):
    """A measured whole number, at most ``limit``; None when unknown."""
    value = num(kv, key)
    return None if value is None else min(value, limit)


def read_state(kv: dict[str, str] | None):
    value = text(kv, "memory_read_state")
    return value if value in MEMORY_READ_STATES else None


def memory_block(probe: dict[str, str] | None):
    """``memory`` for result.json: null when the probe did not run. The queue
    numbers are bounded and the read state is one of the fixed words."""
    if probe is None:
        return None
    done = text(probe, "memory_write_op_done")
    return {
        "write_ok": flag(probe, "memory_write_ok"),
        "read_ok": flag(probe, "memory_read_ok"),
        "read_state": read_state(probe),
        "queue_depth": capped(probe, "memory_queue_depth", 999999),
        "queue_oldest_s": capped(probe, "memory_queue_oldest_s", 99999999),
        "write_op_done": {"1": True, "0": False}.get(done) if done is not None else None,
    }


def delta(post: dict[str, str] | None, pre: dict[str, str] | None, key: str):
    a, b = num(post, key), num(pre, key)
    if a is None or b is None:
        return None
    return a - b


def installer_steps(install_sh: Path) -> list[str]:
    try:
        return _STEP.findall(install_sh.read_text(encoding="utf-8"))
    except OSError:
        return []


def last_step(durations: object, order: list[str]):
    if not isinstance(durations, dict):
        return None
    reached = [title for title in order if title in durations]
    return reached[-1] if reached else None


def shape_row(shape_id: str):
    try:
        spec = importlib.util.spec_from_file_location("_matrix_shape", HERE / "shape.py")
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for shape in module.load(module.DEFAULT_FILE):
            if shape["id"] == shape_id:
                return shape["row"]
    except Exception:
        return None
    return None


_VERSION = re.compile(r"[0-9][0-9A-Za-z.+~_-]{0,63}( \(release [0-9A-Za-z.+~_-]{1,64}\))?")


def version_text(note: dict[str, str] | None):
    """The hal0 version run-shape.sh read from the guest after the install
    (``installed_version=`` in run.txt). The guest wrote it, so it is checked
    again here: one version-shaped line, 100 characters at most, else null."""
    value = text(note, "installed_version")
    if value and len(value) <= 100 and _VERSION.fullmatch(value):
        return value
    return None


_DIAG = re.compile(r"[\x20-\x7e]{0,200}")


def diag_text(kv: dict[str, str] | None, key: str):
    """A diagnostic string collect.sh printed (guest_path, hal0_bin). The guest
    wrote it, so it is checked again: printable ASCII, 200 characters at most,
    else null. An empty value stays empty (hal0 was looked for and not found)."""
    value = text(kv, key)
    if value is not None and _DIAG.fullmatch(value):
        return value
    return None


_REASON = re.compile(r"[a-z][a-z0-9_]{0,39}")
_DETAIL = re.compile(r"[\x20-\x7e]{1,200}")


def abort_fields(note: dict[str, str] | None):
    """(aborted, abort_detail) for result.json, from run.txt.

    The memory watch's ``aborted``/``abort_detail`` come first. A run that ended
    early on its own account (no network, a failed start or push) wrote
    ``ended`` and ``ended_detail`` instead; the same two fields carry them. The
    reason must be a short lowercase key and the detail one plain line of at
    most 200 printable characters, else the field is null: run.txt was written
    by the harness, but part of the detail comes from what a guest answered.
    """
    reason = text(note, "aborted")
    if reason:
        return reason, text(note, "abort_detail") or None
    ended = text(note, "ended")
    if not ended or not _REASON.fullmatch(ended):
        return None, None
    detail = text(note, "ended_detail") or ""
    return ended, detail if _DETAIL.fullmatch(detail) else None


def collection_cut_fields(note: dict[str, str] | None):
    """(collection_cut, collection_cut_detail) for result.json, from run.txt.

    The collection in cleanup passed its limit and was cut short: some
    measurements may be missing. That says nothing about the install, so it is
    its own field and never ``aborted``. The detail is checked like an abort's.
    """
    if text(note, "collection_cut") != "1":
        return False, None
    detail = text(note, "collection_cut_detail") or ""
    return True, detail if _DETAIL.fullmatch(detail) else None


# --- the uninstall verdict ---------------------------------------------------
# collect.sh leftovers (after the uninstall) and the pre_-prefixed copy in pre.txt
# (before the install) are compared here. A guest wrote both, so every value is
# checked again against the one shape its key can have; anything else reads as
# "unknown", which never passes.
_LO_COUNT = re.compile(r"[0-9]{1,6}")
_LO_SHA = re.compile(r"[0-9a-f]{64}")
_LO_BAD_NAME = re.compile(r"[^A-Za-z0-9@._:+-]")
_LO_MAX_NAMES = 20
_LO_MAX_NAME = 60
_UNKNOWN = "unknown"


def _lo_count(kv: dict[str, str] | None, key: str) -> int | None:
    value = text(kv, key)
    return int(value) if value is not None and _LO_COUNT.fullmatch(value) else None


def _lo_state(kv: dict[str, str] | None, key: str) -> str | None:
    value = text(kv, key)
    return value if value in ("present", "absent") else None


def _lo_sha(kv: dict[str, str] | None, key: str) -> str | None:
    value = text(kv, key)
    if value is not None and (value == "absent" or _LO_SHA.fullmatch(value)):
        return value
    return None


def _lo_names(kv: dict[str, str] | None, key: str) -> list[str] | None:
    """A comma list of names, each cut down to its plain characters; None for an
    absent key or the collector's own ``unknown``. At most 20 names, the rest
    shown as ``+more``."""
    value = text(kv, key)
    if value is None or value == _UNKNOWN:
        return None
    names = [_LO_BAD_NAME.sub("", n)[:_LO_MAX_NAME] for n in value.split(",")]
    names = [n for n in names if n]
    if len(names) > _LO_MAX_NAMES:
        names = [*names[:_LO_MAX_NAMES], "+more"]
    return names


def _lo_item(name: str, expect: str, found: str, ok: bool) -> dict:
    return {"name": name, "expect": expect[:200], "found": found[:200], "pass": ok}


def _pre_key(key: str) -> str:
    return f"pre_{key}"


def _lo_count_item(key: str, left, pre, *, names: list[str] | None = None) -> dict:
    """A count that may not exceed what the guest had before the install."""
    found = _lo_count(left, key)
    before = _lo_count(pre, _pre_key(key))
    limit = before if before is not None else 0
    if found is None:
        return _lo_item(key, str(limit), _UNKNOWN, False)
    shown = str(found)
    if names:
        shown += f" ({', '.join(names)})"
    return _lo_item(key, str(limit), shown, found <= limit)


def _lo_state_item(key: str, left, pre, *, expect: str | None = None) -> dict:
    """present/absent: absent unless the guest already had it before the install."""
    found = _lo_state(left, key)
    if expect is None:
        expect = "present" if _lo_state(pre, _pre_key(key)) == "present" else "absent"
    return _lo_item(key, expect, found or _UNKNOWN, found == expect)


def _lo_names_item(key: str, left, pre) -> dict:
    """A name list with nothing in it that the guest did not already have."""
    found = _lo_names(left, key)
    before = _lo_names(pre, _pre_key(key)) or []
    expect = "none" if not before else "only " + ",".join(before)
    if found is None:
        return _lo_item(key, expect, _UNKNOWN, False)
    return _lo_item(key, expect, ",".join(found) or "none", all(n in before for n in found))


def _lo_sha_item(key: str, left, pre) -> dict:
    """A checksum equal to the one from before the install."""
    found = _lo_sha(left, key)
    before = _lo_sha(pre, _pre_key(key))
    if before is None:
        return _lo_item(key, "unknown (no pre-install value)", found or _UNKNOWN, False)
    return _lo_item(key, before, found or _UNKNOWN, found == before)


def _lo_avahi_sha_item(left, pre) -> dict:
    """The Avahi config checksum. When the guest had its own active host-name=
    under [server] before the install, the install replaced it and the uninstaller
    does not restore it (it withdraws only the line it wrote), so the checksum
    cannot match: not judged then, both values still shown."""
    key = "avahi_conf_sha256"
    strict = _lo_sha_item(key, left, pre)
    if _lo_state(pre, _pre_key("avahi_conf_active_hostname")) != "present":
        return strict
    return _lo_item(
        key, "n/a", f"{strict['found']} (before: {_lo_sha(pre, _pre_key(key)) or _UNKNOWN})", True
    )


def _lo_na_item(key: str, left, kind: str = "state") -> dict:
    """Not judged in this mode: the value is shown, and the item passes."""
    if kind == "names":
        names = _lo_names(left, key)
        found = _UNKNOWN if names is None else (",".join(names) or "none")
    else:
        found = _lo_state(left, key) or _UNKNOWN
    return _lo_item(key, "n/a", found, True)


def uninstall_items(mode: str, left: dict[str, str] | None, pre: dict[str, str] | None) -> list:
    """What each mode is judged on is what hal0's uninstaller promises in it
    (installer/uninstall.sh on main, and docs/getting-started/install.mdx):

    both modes: every hal0 unit stopped and its unit files, Quadlet files, sudoers
    grants and enablement links removed; no process of the hal0 uid; hal0's
    containers, /usr/lib/hal0, /opt/hal0 and the four /usr/local/bin shims
    removed; the Avahi and containers.conf changes undone.
    --purge only: the account and group, /etc/hal0, /var/lib/hal0, hal0's images,
    the memory engine drop-ins, /var/log/hal0 and /run/hal0
    (remove_hal0_leftovers runs only in the purge branch). A default run keeps
    /var/lib/hal0 and does not judge the account, the drop-ins or those two
    directories (/run/hal0 also survives unit stops: RuntimeDirectoryPreserve=yes).
    """
    if not left:  # nothing, or nothing readable: never a clean bill
        return [_lo_item("leftovers_collected", "collected", "missing", False)]
    procs = _lo_names(left, "hal0_uid_proc_names")
    items = [
        _lo_count_item("hal0_uid_procs", left, pre, names=procs),
        _lo_names_item("units_loaded", left, pre),
        _lo_names_item("unit_files", left, pre),
        _lo_names_item("unit_dropin_dirs", left, pre),
        _lo_names_item("quadlet_slot_files", left, pre),
        _lo_names_item("sudoers_files", left, pre),
        _lo_names_item("wants_links", left, pre),
        _lo_count_item("podman_containers", left, pre),
        _lo_state_item("path_usr_lib_hal0", left, pre),
        _lo_state_item("path_opt_hal0", left, pre),
        _lo_state_item("path_usr_local_bin_hal0", left, pre),
        _lo_state_item("path_usr_local_bin_hal0_agent", left, pre),
        _lo_state_item("path_usr_local_bin_hermes", left, pre),
        _lo_state_item("path_usr_local_bin_hal0_hermes", left, pre),
        _lo_sha_item("containers_conf_sha256", left, pre),
        _lo_avahi_sha_item(left, pre),
        _lo_state_item("avahi_conf_hal0_marker", left, pre, expect="absent"),
        _lo_names_item("avahi_hal0_services", left, pre),
        _lo_state_item("apparmor_record", left, pre),
    ]
    if mode == "purge":
        items += [
            _lo_names_item("memory_dropins", left, pre),
            _lo_state_item("path_run_hal0", left, pre),
            _lo_state_item("hal0_user", left, pre),
            _lo_state_item("hal0_group", left, pre),
            _lo_state_item("path_etc_hal0", left, pre),
            _lo_state_item("path_var_lib_hal0", left, pre),
            _lo_state_item("path_var_log_hal0", left, pre),
            _lo_count_item("podman_images_hal0ai", left, pre),
        ]
    else:  # default: the data stays, the account may, and a purge's extras are not judged
        items += [
            _lo_state_item("path_var_lib_hal0", left, pre, expect="present"),
            _lo_na_item("hal0_user", left),
            _lo_na_item("hal0_group", left),
            _lo_na_item("memory_dropins", left, "names"),
            _lo_na_item("path_run_hal0", left),
            _lo_na_item("path_var_log_hal0", left),
        ]
    return items


def uninstall_exit(note: dict[str, str] | None):
    value = text(note, "uninstall_exit")
    if value in ("timeout", "interrupted", "no_report", "skipped_held"):
        return value
    if value is not None and re.fullmatch(r"[0-9]{1,3}", value):
        return int(value)
    return None


def uninstall_block(note, pre, left):
    """``uninstall`` for result.json: null when no uninstall ran. The mode and
    the source come from run.txt (the harness wrote them), checked against the
    fixed words; the items come from the guest's snapshots."""
    mode = text(note, "uninstall_mode")
    if mode not in ("default", "purge"):
        return None
    source = text(note, "uninstall_source")
    return {
        "mode": mode,
        "source": source if source in ("tree", "installed") else None,
        "exit": uninstall_exit(note),
        "items": uninstall_items(mode, left, pre),
    }


def diag_block(note: dict[str, str] | None):
    """``diag`` for result.json: null when the diagnostic step did not run. Else
    its exit (a number, or ``timeout``; run.txt's ``diag_exit``) and the name of
    the file it wrote in the run folder. Never part of any verdict."""
    value = text(note, "diag_exit")
    if value == "timeout":
        return {"exit": "timeout", "file": "diag.txt"}
    if value is not None and re.fullmatch(r"[0-9]{1,3}", value):
        return {"exit": int(value), "file": "diag.txt"}
    return None


PROOF_LINE = re.compile(r"PROOF ([a-z0-9-]{1,32}) (PASS|FAIL) (.+)")
MAX_PROOF_LINES = 200
MAX_PROOF_REASON = 200
PROOF_EXIT_WORDS = ("timeout", "ssh_failed", "interrupted")
PROOF_REBOOT_WORDS = ("done", "refused", "refused_no_time", "failed")
PROOF_PART_B_WORDS = ("ran", "not_run")
#: What only the harness writes. A proof script's own line that claims one of
#: these is dropped: the harness's word on part B is the one run.txt gives.
HARNESS_PROOF_IDS = ("after-reboot",)
HARNESS_PROOF_PREFIX = "harness-"
MAX_PART_B_REASON = 160


def proof_lines(path: str | None) -> list[dict[str, str]]:
    """The ``PROOF <id> PASS|FAIL <reason>`` lines of proof.txt, in order. The
    file is what a guest script printed: a line must start at column 0 and fit
    the form exactly, the reason keeps only printable ASCII and is cut at 200
    characters, and at most 200 lines are kept."""
    raw = read_capped(path)
    if raw is None:
        return []
    found: list[dict[str, str]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        match = PROOF_LINE.fullmatch(line)
        if not match:
            continue
        if match.group(1) in HARNESS_PROOF_IDS or match.group(1).startswith(HARNESS_PROOF_PREFIX):
            continue
        reason = "".join(ch for ch in match.group(3) if " " <= ch <= "~")[:MAX_PROOF_REASON]
        if not reason.strip():
            continue
        found.append({"id": match.group(1), "result": match.group(2), "reason": reason})
        if len(found) >= MAX_PROOF_LINES:
            break
    return found


def proof_block(note: dict[str, str] | None, path: str | None):
    """``proof`` for result.json: null when no proof step ran (run.txt has no
    valid ``proof_exit``). Else its exit (a number, or timeout, ssh_failed or
    interrupted), the proof file's name, the reboot outcome (done, refused or
    failed; null when none was asked) and the parsed lines. Never part of any
    verdict."""
    value = text(note, "proof_exit")
    if value in PROOF_EXIT_WORDS:
        code: int | str = value
    elif value is not None and re.fullmatch(r"[0-9]{1,3}", value):
        code = int(value)
    else:
        return None
    reboot = text(note, "proof_reboot")
    part_b = text(note, "proof_part_b")
    if part_b not in PROOF_PART_B_WORDS:
        part_b = None
    why = None
    lines = proof_lines(path)
    if part_b == "not_run":
        raw = text(note, "proof_part_b_reason") or "no reason given"
        why = "".join(ch for ch in raw if " " <= ch <= "~")[:MAX_PART_B_REASON] or "no reason given"
        # the harness's own statement that part B is missing
        lines.append({"id": "after-reboot", "result": "FAIL", "reason": f"not run: {why}"})
    return {
        "exit": code,
        "file": "proof.txt",
        "reboot": reboot if reboot in PROOF_REBOOT_WORDS else None,
        "part_b": part_b,
        "part_b_reason": why,
        "lines": lines,
    }


def assemble(args: argparse.Namespace) -> dict:
    pre, post, probe = read_kv(args.pre), read_kv(args.post), read_kv(args.probe)
    leftovers = read_kv(args.leftovers)
    driver, summary = read_json(args.driver), read_json(args.summary)
    summary = summary or {}
    note = read_kv(args.run)
    durations = _flat_map(summary.get("step_durations_seconds"), numbers_only=True)
    prereqs = [p for p in re.split(r"[,\s]+", args.prereqs or "") if p]
    aborted, abort_detail = abort_fields(note)
    collection_cut, collection_cut_detail = collection_cut_fields(note)
    return {
        "schema": SCHEMA,
        "shape": args.shape,
        "row": shape_row(args.shape),
        "source": args.source,
        "hal0_version": _str(summary.get("hal0_version")),
        "started_at": args.started,
        "install_exit_code": _int(driver.get("exit_code")) if driver else None,
        "timed_out": _bool(driver.get("timed_out")) if driver else None,
        "idle_timed_out": _bool(driver.get("idle_timed_out")) if driver else None,
        "questions_asked": _int(driver.get("questions_answered")) if driver else None,
        "elapsed_seconds": _real(summary.get("elapsed_seconds")),
        "step_durations_seconds": durations if isinstance(durations, dict) else None,
        "last_step": last_step(durations, installer_steps(Path(args.install_sh))),
        "disk_used_bytes": delta(post, pre, "disk_used_bytes"),
        "bytes_downloaded": delta(post, pre, "net_rx_bytes"),
        "slot_count": num(post, "slot_count"),
        "slots": names(post, "slots"),
        "doctor": None
        if probe is None
        else {
            "ok": num(probe, "doctor_ok"),
            "warn": num(probe, "doctor_warn"),
            "critical": num(probe, "doctor_critical"),
            "exit": num(probe, "doctor_exit"),
        },
        "failed_units": names(post, "failed_units"),
        "failed_units_new": new_names(post, pre, "failed_units"),
        "api_health_seconds": num(probe, "api_health_s", as_float=True),
        "chat": None
        if probe is None
        else {
            "ok": flag(probe, "chat_ok"),
            "first_token_seconds": num(probe, "chat_first_token_s", as_float=True),
            "model": text(probe, "chat_model") or None,
        },
        "memory": memory_block(probe),
        "hermes": None
        if probe is None
        else {
            "reply_ok": flag(probe, "hermes_reply_ok"),
            "reply_seconds": num(probe, "hermes_reply_s", as_float=True),
        },
        "harness_prereqs": prereqs,
        "warnings": _int(summary.get("warnings")),
        "errors": _int(summary.get("errors")),
        "components": _flat_map(summary.get("components"), numbers_only=False),
        "aborted": aborted,
        "abort_detail": abort_detail,
        "collection_cut": collection_cut,
        "collection_cut_detail": collection_cut_detail,
        "installed_version": version_text(note),
        "guest_path": diag_text(post, "guest_path"),
        "hal0_bin": diag_text(post, "hal0_bin"),
        "uninstall": uninstall_block(note, pre, leftovers),
        "diag": diag_block(note),
        "proof": proof_block(note, getattr(args, "proof", None)),
    }


def write_private(path: str, payload: dict) -> None:
    target = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:  # mkstemp makes it 0600
            fh.write(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assemble")
    a.add_argument("--shape", required=True)
    a.add_argument("--source", required=True)
    a.add_argument("--vmid", type=int, required=True)
    for name in ("pre", "post", "probe", "leftovers", "driver", "summary", "run", "proof"):
        a.add_argument(f"--{name}", default=None)
    a.add_argument("--prereqs", default="")
    a.add_argument("--started", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--install-sh", default=str(DEFAULT_INSTALL_SH))
    args = ap.parse_args(argv)
    try:
        payload = assemble(args)
    except Exception:  # a result is always written: fall back to no inputs at all
        blank = {
            name: None
            for name in ("pre", "post", "probe", "leftovers", "driver", "summary", "run", "proof")
        }
        payload = assemble(argparse.Namespace(**{**vars(args), **blank}))
    write_private(args.out, payload)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
