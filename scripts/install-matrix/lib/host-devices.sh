#!/usr/bin/env bash
# Runs ON the Proxmox host: pve_run 'bash -s -- gpu+npu' < host-devices.sh
# Prints `dev <path> <group>` lines for the nodes to forward into a container.
# The nodes are the ones the rebuilt helper script forwards
# (scripts/proxmox-ve/README.md): /dev/dri/renderD*, /dev/dri/card* and
# /dev/kfd, plus /dev/accel/accel* with gpu+npu. Symlinks are skipped.
#
# The group is the group the node must carry INSIDE the container: the render
# nodes and /dev/kfd take the container's render group, the card nodes the
# container's video group. The gid itself is the container's own, not the
# host's: it cannot be known before the container exists, so the harness reads
# it from the guest (lib/pve.sh, ct_group_gid) the way the helper's engine
# does.
#
# HAL0_MATRIX_DEV_ROOT prefixes the paths read (test hook). When it is set the
# tests cannot create character devices without root, so regular files count.
set -euo pipefail

mode="${1:-}"
case "$mode" in
  gpu | gpu+npu) ;;
  *)
    echo "usage: host-devices.sh gpu|gpu+npu" >&2
    exit 2
    ;;
esac

root="${HAL0_MATRIX_DEV_ROOT:-}"

is_node() {
  [[ ! -L "$1" ]] || return 1
  if [[ -n "$root" ]]; then [[ -f "$1" ]]; else [[ -c "$1" ]]; fi
}

# emit <path> <group>: one line for a node that is there.
emit() {
  local path="$1" group="$2" real
  real="${root}${path}"
  is_node "$real" || return 0
  echo "dev ${path} ${group}"
}

shopt -s nullglob
for node in "${root}"/dev/dri/renderD*; do
  emit "${node#"$root"}" render
done
for node in "${root}"/dev/dri/card*; do
  emit "${node#"$root"}" video
done
emit /dev/kfd render
if [[ "$mode" == "gpu+npu" ]]; then
  for node in "${root}"/dev/accel/accel*; do
    emit "${node#"$root"}" render
  done
fi
