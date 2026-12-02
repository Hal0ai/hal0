"""A pretend guest for scripts/install-matrix/proofs/4003-offline-gate.sh.

Not a test: ``test_install_matrix_proof_4003.py`` puts shims named systemctl,
journalctl, runuser, hal0, curl and stat first on the proof script's PATH, and
each shim runs ``python3 fakebox.py <name> <args>``. The box lives in
``$FAKEBOX_DIR`` and in the paths the script is pointed at (``HAL0_PROOF_*``).

It models the start gate of hindsight-api (#4003): on every start it decides
offline, online or refused from the files (the embedder snapshot's modules.json
link, the resolver, the unit's drop-in, the gate file, the runtime directory),
writes ``offline.env`` the way the real gate does, and retries a refused start
with a stepped delay that runs ``FAKEBOX_RATE`` simulated seconds per real
second. ``FAKEBOX_BUG`` names a defect to play (comma-separated):

  wrong_report      offline-check always says offline
  no_refuse         a start with the network cut starts online instead of refusing
  account_can       the engine's account may create files in the runtime directory
  status_silent     status and doctor never say "not installed"
  fix_no_gate       doctor wrappers --fix does not put the gate back
  fix_leaves_strays doctor wrappers --fix leaves what is in the runtime directory
  hang              systemctl start/restart never returns
  switch_fails      the embedder switch exits 1
  environ_lacks     an engine that starts offline has no offline variables in its own environment
  hub_retry         an engine that starts offline stays active but logs name-resolution retries
                    of the model hub (the #4003 symptom)

``FAKEBOX_UNIT_ENV`` adds words to the unit's ``Environment`` property.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import time

DELAYS = [3, 5, 8, 12, 19, 30, 48, 76, 120, 190, 300]
DIP_DELAYS = [3, 5, 8, 300, 12, 19, 30, 48, 76, 120, 190, 300]  # a delay that goes down again
STATE = os.path.join(os.environ["FAKEBOX_DIR"], "box.json")
RATE = float(os.environ.get("FAKEBOX_RATE", "100"))
BUGS = set(filter(None, os.environ.get("FAKEBOX_BUG", "").split(",")))
RESOLV = os.environ["HAL0_PROOF_RESOLV"]
RUN_DIR = os.environ["HAL0_PROOF_RUN_DIR"]
UNIT_DIR = os.environ["HAL0_PROOF_UNIT_DIR"]
GATE = os.environ["HAL0_PROOF_GATE"]
PROC = os.environ.get("FAKEBOX_PROC", os.environ["HAL0_PROOF_PROC"])
HF = os.environ["FAKEBOX_HF"]
PID = 4242
OFFLINE_TEXT = "HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n"
REFUSE = "hal0-hs-start-gate: refusing the start: "


def load() -> dict:
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    now = time.time()
    return {
        "unit": "inactive", "idx": 0, "next": 0.0, "nrestarts": 0, "active_sim": now,
        "origin": now, "journal": [], "repo": "org/emb", "rev": "rev1",
    }  # fmt: skip


def save(box: dict) -> None:
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(box, fh)


def sim(box: dict, real: float) -> float:
    return box["origin"] + (real - box["origin"]) * RATE


def log(box: dict, real: float, msg: str) -> None:
    box["journal"].append({"real": real, "sim": sim(box, real), "msg": msg})


def snap_link(box: dict) -> str:
    repo = box["repo"].replace("/", "--")
    return f"{HF}/hub/models--{repo}/snapshots/{box['rev']}/modules.json"


def complete(box: dict) -> bool:
    return os.path.lexists(snap_link(box))


def fetch(box: dict) -> None:
    link = snap_link(box)
    os.makedirs(os.path.dirname(link), exist_ok=True)
    if not os.path.lexists(link):
        os.symlink("../../blobs/b1", link)


def cut() -> bool:
    try:
        with open(RESOLV, encoding="utf-8") as fh:
            return "127.0.0.9" in fh.read()
    except OSError:
        return False


def forced() -> bool:
    return os.path.exists(os.path.join(UNIT_DIR, "zz-proof-operator.conf"))


def write_env(text: str) -> None:
    try:
        with open(os.path.join(RUN_DIR, "offline.env"), "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


def nostop() -> bool:
    """The proof's drop-in that empties the unit's stop hooks (ExecStopPost=)."""
    return os.path.exists(os.path.join(UNIT_DIR, "zz-proof-nostop.conf"))


def decide(box: dict) -> tuple[str, str]:
    """(outcome, reason) of a start now, as the gate would decide it."""
    if not os.path.isfile(GATE):
        if "gate_missing_refuses" in BUGS:
            return "refuse", "gate not installed, and the drop-in's guard refuses anyway"
        return "online", "gate not installed"
    if not os.path.isdir(RUN_DIR) and "start_ignores_missing_dir" not in BUGS:
        return (
            "refuse",
            f"the runtime directory {RUN_DIR} is missing, so every start of the engine is "
            "refused until it is made right; run `sudo hal0 doctor wrappers --fix`",
        )
    if forced() and "forced_blocks_complete" in BUGS:
        return "refuse", "the unit sets HF_HUB_OFFLINE itself and the start is refused anyway"
    outcome, reason = snapshot_decision(box)
    # defects of the START alone: the report (snapshot_decision) still says the truth
    if outcome == "refuse" and "start_online_despite_cut" in BUGS:
        return "online", reason
    if outcome == "offline" and "complete_start_online" in BUGS:
        return "online", reason
    return outcome, reason


def snapshot_decision(box: dict) -> tuple[str, str]:
    """What the gate decides from the files alone (what its --report mode says)."""
    repo = box["repo"]
    if complete(box):
        return "offline", f"every file is in the snapshot ({repo})"
    if forced():
        why = "and the unit sets HF_HUB_OFFLINE itself"
        if "forced_text_missing" in BUGS:
            why = "and the engine would start offline without it"
        return "refuse", f"embedder {repo}: modules.json is missing, {why}"
    if cut() and "no_refuse" not in BUGS:
        if "refusal_names_nothing" in BUGS:
            return "refuse", f"embedder {repo}: a file is missing, and the host did not answer"
        return "refuse", f"embedder {repo}: modules.json is missing, and the host did not answer"
    return "online", f"embedder {repo}: modules.json is missing, and the host answers"


def attempt(box: dict, real: float) -> bool:
    """One start attempt at ``real``: True when the unit is active after it."""
    outcome, reason = decide(box)
    if "never_recover" in BUGS and box["unit"] == "retrying":
        outcome, reason = "refuse", "embedder: modules.json is missing, and the host did not answer"
    if outcome == "refuse":
        # the gate empties the runtime file first, even when it refuses...
        if os.path.isdir(RUN_DIR) and "gate_keeps_file" not in BUGS:
            write_env("")
        log(box, real, REFUSE + reason)
        # ...and the unit's stop hook empties it again after the failed start
        if os.path.isdir(RUN_DIR) and not nostop():
            write_env("")
        return False
    write_env(OFFLINE_TEXT if outcome == "offline" else "")
    if outcome == "online" and "no_fetch" not in BUGS:
        fetch(box)
    box["unit"] = "active"
    box["idx"] = 0
    box["active_sim"] = sim(box, real)
    os.makedirs(f"{PROC}/{PID}", exist_ok=True)
    with open(f"{PROC}/{PID}/environ", "w", encoding="utf-8") as fh:
        has_both = outcome == "offline" and "environ_lacks" not in BUGS
        fh.write("\0".join(OFFLINE_TEXT.split()) + "\0" if has_both else "PATH=/usr/bin\0")
    log(box, real, "Started hindsight-api")
    if "hub_retry" in BUGS:
        log(
            box, real,
            "huggingface_hub: ConnectionError: Temporary failure in name resolution "
            "(retrying for hindsight-ai/hs-embed-1)",
        )  # fmt: skip
    return True


def tick(box: dict) -> None:
    now = time.time()
    while box["unit"] == "retrying" and box["next"] <= now:
        at = box["next"]
        if attempt(box, at):
            return
        box["idx"] += 1
        box["nrestarts"] += 1
        box["next"] = at + delay(box["idx"], box) / RATE


def delay(idx: int, box: dict | None = None) -> float:
    """The restart delay at step ``idx`` (RestartSec=3 stepping to RestartMaxDelaySec=300)."""
    if "flat_delay" in BUGS:
        return 300
    if "slow_start_until_reset" in BUGS and box is not None and not box.get("reset_seen"):
        # the first delays are long (but never shrink) until reset-failed puts them right
        return [100, 100, 100, 200, 300, 300][min(idx, 5)]
    steps = DIP_DELAYS if "dip_delay" in BUGS else DELAYS
    if "ceiling_600" in BUGS:
        steps = [3, 5, 8, 12, 19, 30, 48, 76, 120, 190, 300, 450, 600]
    return steps[min(idx, len(steps) - 1)]


def stop(box: dict) -> None:
    if (
        box["unit"] != "inactive"
        and os.path.isdir(RUN_DIR)
        and not nostop()
        and "stop_keeps_file" not in BUGS
    ):
        write_env("")
    box["unit"] = "inactive"


def begin(box: dict) -> int:
    # A manual restart keeps the restart step a retrying unit had reached: one
    # attempt at once, then the delays go on from there. A fresh start begins at step 0.
    was_retrying = box["unit"] == "retrying"
    box["started_once"] = True
    stop(box)
    if not was_retrying or "restart_resets_steps" in BUGS:
        box["idx"] = 0
    now = time.time()
    if was_retrying and "restart_no_attempt_now" in BUGS:
        box["unit"] = "retrying"  # a restart that only re-arms the timer
        box["next"] = now + 1200 / RATE  # (well after the script has looked for an attempt)
        return 1
    if attempt(box, now):
        return 0
    box["unit"] = "retrying"
    box["next"] = now + delay(box["idx"], box) / RATE
    if was_retrying and "manual_restart_slow_first" in BUGS:
        box["next"] = now + 4000 / RATE  # the first delay after a manual restart is far too long
    return 1


def spawn_term_proof_child(pid_file: str) -> None:
    """A child that ignores TERM and sleeps: only a KILL of the whole group ends it
    (a timeout above this process sees and kills only this process)."""
    pid = os.fork()
    if pid == 0:
        quiet = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(quiet, fd)  # holds no pipe of the test open
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open(os.path.join(os.environ["FAKEBOX_DIR"], pid_file), "w") as fh:
            fh.write(f"{os.getpid()}\n")
        time.sleep(60)
        os._exit(0)


def systemctl(argv: list[str]) -> int:
    box = load()
    verb = argv[0] if argv else ""
    if verb in ("start", "restart", "reset-failed"):
        # The script reads the clock in whole seconds and runs the command a moment later;
        # journalctl --since uses this to tell what happened before the command from what
        # followed it, which a whole second cannot do when the attempts come this fast.
        box["cmd_real"] = time.time()
    # A start or restart cancels the retry timer that was running; every other call
    # first lets the attempts that fell due meanwhile happen.
    if verb not in ("start", "restart"):
        tick(box)
    rc = 0
    if verb == "is-active":
        state = {"active": "active", "retrying": "activating"}.get(box["unit"], "inactive")
        print(state)
        rc = 0 if state == "active" else 3
    elif verb == "show":
        prop = argv[argv.index("-p") + 1] if "-p" in argv else ""
        if prop == "MainPID":
            print(PID if box["unit"] == "active" else 0)
        elif prop == "NRestarts":
            print(box["nrestarts"])
        elif prop == "ActiveEnterTimestamp":
            print(time.strftime("%a %Y-%m-%d %H:%M:%S UTC", time.gmtime(box["active_sim"])))
        elif prop == "Environment":
            extra = os.environ.get("FAKEBOX_UNIT_ENV", "")
            print(f"HF_HOME={HF} HINDSIGHT_API_EMBEDDINGS_PROVIDER=local {extra}".rstrip())
    elif verb == "start" and "start_dead" in BUGS:
        pass  # the start does nothing: the unit stays down
    elif verb in ("start", "restart"):
        if "hang" in BUGS or ("hang_on_start_only" in BUGS and verb == "start"):
            with open(os.path.join(os.environ["FAKEBOX_DIR"], "hang.pid"), "a") as fh:
                fh.write(f"{os.getpid()}\n")
            if "grandchild_ignores_term" in BUGS:
                spawn_term_proof_child("hang.child.pid")
            if "hang_ignores_term" in BUGS:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(60)
        rc = begin(box)
    elif verb == "stop":
        stop(box)
    elif verb == "reset-failed":
        # the restart step goes back to the bottom; an attempt already waiting keeps its time
        if "no_reset" not in BUGS:
            box["idx"] = 0
        box["reset_seen"] = True
        if "reset_stalls" in BUGS and box["unit"] == "retrying":
            box["next"] = (
                time.time() + 4000 / RATE
            )  # the waiting attempt is far away (past the wait)
    save(box)
    return rc


def journalctl(argv: list[str]) -> int:
    box = load()
    tick(box)
    save(box)
    since = 0.0
    if "--since" in argv:
        value = argv[argv.index("--since") + 1]
        since = float(value[1:]) if value.startswith("@") else 0.0
        if 0 <= box.get("cmd_real", 0) - since < 1.5:
            since = box["cmd_real"]
    fmt = argv[argv.index("-o") + 1] if "-o" in argv else "short"
    for row in box["journal"]:
        if row["real"] < since:
            continue
        if fmt == "short-unix":
            print(f"{row['sim']:.6f} box hindsight-api[1]: {row['msg']}")
        elif fmt == "short-iso":
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(row["sim"]))
            print(f"{stamp} box hindsight-api[1]: {row['msg']}")
        else:
            print(row["msg"])
    return 0


def report(box: dict) -> dict:
    # The report mode of the gate looks at the files only; a runtime directory that
    # is wrong shows in runtime_problem, not in state.
    outcome, reason = snapshot_decision(box)
    state = {"offline": "offline", "online": "online", "refuse": "refuse"}[outcome]
    result: dict = {
        "state": state, "reason": reason, "runtime_problem": None,
        "models": [{"role": "embedder", "repo": box["repo"], "revision": box["rev"],
                    "missing": None if complete(box) else "modules.json is missing"}],
    }  # fmt: skip
    if "no_models" in BUGS:
        result["models"] = []
    # reports that go wrong only once the unit has been started
    if box.get("started_once"):
        if "late_report_online" in BUGS:
            result["state"] = "online"
        if "late_report_offline" in BUGS:
            result["state"] = "offline"
    if not os.path.isfile(GATE):
        result["state"] = "gate_missing"
        result["reason"] = (
            "gate not installed: the drop-in is in place but the gate file is missing, so the "
            "engine starts online with no check at all; run `sudo hal0 doctor wrappers --fix`"
        )
    if not os.path.isdir(RUN_DIR) and "report_ignores_missing_dir" not in BUGS:
        result["runtime_problem"] = (
            f"the runtime directory {RUN_DIR} is missing, so every start of the engine is "
            "refused until it is made right; run `sudo hal0 doctor wrappers --fix`"
        )
        if "problem_text_vague" in BUGS:
            result["runtime_problem"] = "something under /run is wrong"
    if "wrong_report" in BUGS:
        result["state"] = "offline"
    result["line"] = f"next start: {result['state']} ({result['reason']})"
    if result["runtime_problem"]:
        result["line"] += "; " + result["runtime_problem"]
    if "json_problem_missing" in BUGS:
        result["runtime_problem"] = None  # the text still says it; the JSON does not
    return result


def doctor_fix(box: dict) -> None:
    if "fix_no_gate" not in BUGS and not os.path.isfile(GATE):
        os.makedirs(os.path.dirname(GATE), exist_ok=True)
        with open(GATE, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\n")
    if "fix_no_dir" not in BUGS:
        os.makedirs(RUN_DIR, exist_ok=True)
    if os.path.isdir(RUN_DIR) and "fix_follows_link" in BUGS:
        # a fix that writes THROUGH a stray symlink in the directory
        for name in os.listdir(RUN_DIR):
            path = os.path.join(RUN_DIR, name)
            if os.path.islink(path):
                with open(os.readlink(path), "a", encoding="utf-8") as fh:
                    fh.write("changed\n")
    if os.path.isdir(RUN_DIR) and "fix_leaves_strays" not in BUGS:
        for name in os.listdir(RUN_DIR):
            if name != "offline.env":
                path = os.path.join(RUN_DIR, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    os.rmdir(path)
                else:
                    os.unlink(path)
    env = os.path.join(RUN_DIR, "offline.env")
    if os.path.isdir(RUN_DIR) and not os.path.exists(env):
        with open(env, "w", encoding="utf-8"):
            pass


def reworded(line: str, silent_bug: str) -> str:
    """The product's line, with the "gate not installed" wording damaged by a defect."""
    if silent_bug in BUGS:
        return line.replace("gate not installed", "gate absent")
    if "wording_close" in BUGS:
        return line.replace("gate not installed", "the gate is not installed")
    return line


def hal0(argv: list[str]) -> int:
    box = load()
    tick(box)
    if argv[:2] == ["memory", "offline-check"]:
        data = report(box)
        if "--json" in argv:
            print(json.dumps(data))
        else:
            print(data["line"])
    elif argv[:2] == ["memory", "status"]:
        line = reworded(report(box)["line"], "status_silent")
        print(f"Offline start  {line}")
    elif argv[:2] == ["doctor", "all"]:
        line = reworded(report(box)["line"], "doctor_silent")
        print(f"Memory engine offline start  {line}")
    elif argv[:3] == ["doctor", "wrappers", "--fix"]:
        doctor_fix(box)
        print("wrappers refreshed")
    elif argv[:3] == ["memory", "ops", "list"]:
        path = os.path.join(os.environ["FAKEBOX_DIR"], "ops.json")
        text = '{"operations": []}'
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        print(text)
    elif argv[:3] == ["memory", "embedder", "switch"]:
        with open(os.path.join(os.environ["FAKEBOX_DIR"], "switch.argv"), "w") as fh:
            fh.write(" ".join(argv) + "\n")
        with open(os.path.join(os.environ["FAKEBOX_DIR"], "switch.pid"), "w") as fh:
            fh.write(f"{os.getpid()}\n")
        if "switch_grandchild_ignores_term" in BUGS:
            spawn_term_proof_child("switch.child.pid")
        if "switch_marks_term" in BUGS:

            def on_term(_sig, _frame):
                with open(os.path.join(os.environ["FAKEBOX_DIR"], "switch.term-seen"), "w") as mark:
                    mark.write("TERM\n")
                os._exit(143)

            signal.signal(signal.SIGTERM, on_term)
        if "switch_fails" in BUGS:
            sys.stderr.write("switch failed\n")
            return 1
        if cut() and "switch_no_refusal" not in BUGS:
            # the switch restarts the engine, and with the network cut the gate refuses
            now = time.time()
            box = load()
            why = "the new model is missing, and the host did not answer"
            log(box, now, REFUSE + f"embedder {box['repo']}: {why}")
            save(box)
        if "switch_hangs" in BUGS:
            time.sleep(60)
        deadline = time.time() + float(os.environ.get("FAKEBOX_CUT_WAIT", "30"))
        while cut() and time.time() < deadline:
            time.sleep(0.1)
        box = load()
        box["repo"], box["rev"] = "intfloat/e5-small-v2", "rev2"
        fetch(box)
        save(box)
        if "switch_fails_late" in BUGS:
            sys.stderr.write("switch failed after the engine was back\n")
            return 1  # the engine was refused during the cut, came back, and the switch still fails
        print(json.dumps({"status": "completed"}))
        return 0
    else:
        return 3
    save(box)
    return 0


def runuser(argv: list[str]) -> int:
    cmd = argv[argv.index("--") + 1 :] if "--" in argv else []
    in_run = [a for a in cmd if a.startswith(RUN_DIR)]
    env_file = os.path.join(RUN_DIR, "offline.env")
    if "swap_but_fail" in BUGS and os.path.basename(cmd[0]) == "mv" and env_file in in_run:
        # the move REPORTS failure but the file was replaced all the same
        staged = env_file + ".swap"
        shutil.copyfile(cmd[-2], staged)  # the source may be on another filesystem
        os.replace(staged, env_file)
        sys.stderr.write("mv: cannot move: Permission denied\n")
        return 1
    name = os.path.basename(cmd[0]) if cmd else ""
    # defects: a command that reports failure but did its work, and one that "succeeds" idly
    if in_run and name == "touch" and "touch_but_fail" in BUGS:
        open(in_run[0], "a").close()
        return 1
    if in_run and name == "ln" and "ln_but_fail" in BUGS:
        os.symlink(cmd[-2], in_run[0])
        return 1
    if in_run and name == "mv" and "mv_away_but_fail" in BUGS and cmd[-2] == env_file:
        os.rename(env_file, cmd[-1])
        return 1
    if in_run and name in ("touch", "ln", "mv", "rm") and "account_noop_success" in BUGS:
        return 0
    if name == "sh" and env_file in in_run and len(cmd) > 2:
        if "account_write_denied" in BUGS and "printf" in cmd[2]:
            sys.stderr.write("sh: Permission denied\n")
            return 1
        if "account_empty_denied" in BUGS and cmd[2].startswith(":"):
            sys.stderr.write("sh: Permission denied\n")
            return 1
    if in_run and "account_can" not in BUGS:
        if name in ("touch", "ln", "mv", "rm"):
            sys.stderr.write(f"{name}: cannot modify '{in_run[0]}': Permission denied\n")
            return 1
        if name == "sh" and env_file not in in_run:
            sys.stderr.write("sh: Permission denied\n")
            return 1
    os.execvp(cmd[0], cmd)
    return 127


def curl(argv: list[str]) -> int:
    box = load()
    tick(box)
    save(box)
    if "unhealthy" in BUGS:
        return 22
    return 0 if box["unit"] == "active" else 22


def main() -> int:
    name, argv = sys.argv[1], sys.argv[2:]
    handler = {
        "systemctl": systemctl, "journalctl": journalctl, "hal0": hal0,
        "runuser": runuser, "curl": curl,
    }[name]  # fmt: skip
    return handler(argv)


if __name__ == "__main__":
    sys.exit(main())
