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
"""

from __future__ import annotations

import json
import os
import sys
import time

DELAYS = [3, 5, 8, 12, 19, 30, 48, 76, 120, 190, 300]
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


def decide(box: dict) -> tuple[str, str]:
    """(outcome, reason) of a start now, as the gate would decide it."""
    repo = box["repo"]
    if not os.path.isfile(GATE):
        return "online", "gate not installed"
    if not os.path.isdir(RUN_DIR):
        return (
            "refuse",
            f"the runtime directory {RUN_DIR} is missing, so every start of the engine is "
            "refused until it is made right; run `sudo hal0 doctor wrappers --fix`",
        )
    if complete(box):
        return "offline", f"every file is in the snapshot ({repo})"
    if forced():
        return "refuse", (
            f"embedder {repo}: modules.json is missing, and the unit sets HF_HUB_OFFLINE itself"
        )
    if cut() and "no_refuse" not in BUGS:
        return "refuse", f"embedder {repo}: modules.json is missing, and the host did not answer"
    return "online", f"embedder {repo}: modules.json is missing, and the host answers"


def attempt(box: dict, real: float) -> bool:
    """One start attempt at ``real``: True when the unit is active after it."""
    outcome, reason = decide(box)
    if outcome == "refuse":
        if os.path.isdir(RUN_DIR):
            write_env("")
        log(box, real, REFUSE + reason)
        return False
    write_env(OFFLINE_TEXT if outcome == "offline" else "")
    if outcome == "online":
        fetch(box)
    box["unit"] = "active"
    box["active_sim"] = sim(box, real)
    os.makedirs(f"{PROC}/{PID}", exist_ok=True)
    with open(f"{PROC}/{PID}/environ", "w", encoding="utf-8") as fh:
        fh.write(
            "\0".join(OFFLINE_TEXT.split()) + "\0" if outcome == "offline" else "PATH=/usr/bin\0"
        )
    log(box, real, "Started hindsight-api")
    return True


def tick(box: dict) -> None:
    now = time.time()
    while box["unit"] == "retrying" and box["next"] <= now:
        at = box["next"]
        if attempt(box, at):
            return
        box["idx"] += 1
        box["nrestarts"] += 1
        box["next"] = at + DELAYS[min(box["idx"], len(DELAYS) - 1)] / RATE


def stop(box: dict) -> None:
    if box["unit"] != "inactive" and os.path.isdir(RUN_DIR):
        write_env("")
    box["unit"] = "inactive"


def begin(box: dict) -> int:
    stop(box)
    box["idx"] = 0
    now = time.time()
    if attempt(box, now):
        return 0
    box["unit"] = "retrying"
    box["next"] = now + DELAYS[0] / RATE
    return 1


def systemctl(argv: list[str]) -> int:
    box = load()
    tick(box)
    verb = argv[0] if argv else ""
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
            print(f"HF_HOME={HF} HINDSIGHT_API_EMBEDDINGS_PROVIDER=local")
    elif verb in ("start", "restart"):
        if "hang" in BUGS:
            time.sleep(60)
        rc = begin(box)
    elif verb == "stop":
        stop(box)
    elif verb == "reset-failed":
        box["idx"] = 0
        if box["unit"] == "retrying":
            box["next"] = time.time() + DELAYS[0] / RATE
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
    outcome, reason = decide(box)
    state = {"offline": "offline", "online": "online", "refuse": "refuse"}[outcome]
    result: dict = {
        "state": state, "reason": reason, "runtime_problem": None,
        "models": [{"role": "embedder", "repo": box["repo"], "revision": box["rev"],
                    "missing": None if complete(box) else "modules.json is missing"}],
    }  # fmt: skip
    if not os.path.isfile(GATE):
        result["state"] = "gate_missing"
        result["reason"] = (
            "gate not installed: the drop-in is in place but the gate file is missing, so the "
            "engine starts online with no check at all; run `sudo hal0 doctor wrappers --fix`"
        )
    if not os.path.isdir(RUN_DIR):
        result["runtime_problem"] = (
            f"the runtime directory {RUN_DIR} is missing, so every start of the engine is "
            "refused until it is made right; run `sudo hal0 doctor wrappers --fix`"
        )
    if "wrong_report" in BUGS:
        result["state"] = "offline"
    result["line"] = f"next start: {result['state']} ({result['reason']})"
    if result["runtime_problem"]:
        result["line"] += "; " + result["runtime_problem"]
    return result


def doctor_fix(box: dict) -> None:
    if "fix_no_gate" not in BUGS and not os.path.isfile(GATE):
        os.makedirs(os.path.dirname(GATE), exist_ok=True)
        with open(GATE, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\n")
    os.makedirs(RUN_DIR, exist_ok=True)
    if "fix_leaves_strays" not in BUGS:
        for name in os.listdir(RUN_DIR):
            if name != "offline.env":
                path = os.path.join(RUN_DIR, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    os.rmdir(path)
                else:
                    os.unlink(path)
    env = os.path.join(RUN_DIR, "offline.env")
    if not os.path.exists(env):
        with open(env, "w", encoding="utf-8"):
            pass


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
        data = report(box)
        line = data["line"]
        if "status_silent" in BUGS:
            line = line.replace("not installed", "absent")
        print(f"Offline start  {line}")
    elif argv[:2] == ["doctor", "all"]:
        data = report(box)
        line = data["line"]
        if "status_silent" in BUGS:
            line = line.replace("not installed", "absent")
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
        if "switch_fails" in BUGS:
            sys.stderr.write("switch failed\n")
            return 1
        deadline = time.time() + 30
        while cut() and time.time() < deadline:
            time.sleep(0.1)
        box = load()
        box["repo"], box["rev"] = "intfloat/e5-small-v2", "rev2"
        fetch(box)
        save(box)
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
    if in_run and "account_can" not in BUGS:
        name = os.path.basename(cmd[0])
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
