#!/usr/bin/env bash
# The smallest proof: shows that run-shape.sh --proof pushed a script into the
# guest, ran it as root, and brought its files back. It changes nothing on the
# guest but /root/hal0-proof/smoke.txt. Run it first on a new harness or a new
# guest template before a long proof.
#
# A proof script prints one line per check, `PROOF <id> PASS|FAIL <reason>`
# (id: a-z, 0-9 and -, at most 32 characters; reason: printable ASCII), and may
# write files under /root/hal0-proof/, which the harness copies out. To ask for
# one reboot of the guest it prints PROOF-REBOOT-REQUEST as its last line and
# exits 0; it is then run again with --after-reboot (see run-shape.sh).
set -u

dir="${HAL0_PROOF_DIR:-/root/hal0-proof}"
mkdir -p "$dir"
printf 'smoke ran at %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$dir/smoke.txt"
# SigIgn: the signals this process was started with ignored, as a hex mask (bit 0 is
# HUP, bit 1 INT, bit 14 TERM). An ignored signal cannot be trapped, so a proof that
# restores something on INT, HUP or TERM needs to know; the first real run records it.
sigign="$(awk '/^SigIgn:/ {print $2}' /proc/self/status 2>/dev/null)"
printf 'PROOF smoke PASS the proof step ran in the guest as %s, SigIgn=%s\n' "$(id -un)" "${sigign:-unknown}"
exit 0
