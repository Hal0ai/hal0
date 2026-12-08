// hal0 v3 dashboard — hardware hook (Phase B1).
//
// /api/hardware — read-only host info: CPU, GPU, NPU, memory, disk.
// Low refresh cadence (10s) — values are slow-moving but the memory
// section shows used/free which is worth refreshing.

import { useQuery } from '@tanstack/react-query'
import { apiGet } from '../client'
import { ENDPOINTS } from '../endpoints'

export interface Hardware {
  name: string
  uptime: string
  kernel: string
  distro: string
  platformLabel: string
  cpu: string
  cores: string
  /** The probe's raw GPU string; on AMD an lspci line such as "… Device 1586 (rev c1)". */
  gpu: string
  /** The label to show an operator: the server's `gpu_display_name`, or `gpu` when it sends none. */
  gpuDisplayName: string
  gpuVendor: string
  computeCapable: boolean
  vulkanCapable: boolean
  ram: { total: number; used: number; free: number }
  /** Free space on the models disk, in MB. 0 when the probe did not report it. */
  diskFreeMb: number
  diskTotalMb: number
  unifiedMb: number
  gttTotalMb: number
  // Live host-truth GTT occupancy (amdgpu sysfs). null = counter not
  // available on this host (non-AMD / no GPU) — distinct from 0.
  gttUsedMb: number | null
  gttFreeMb: number | null
  memoryKind: string
  npu: {
    present: boolean
    vendor: string
    name: string
    driver: string
    columns: number
    ctx: number
  }
}

// Format whole seconds-since-boot into "Nd HH:MM" (matching the old
// display string). Returns '' for 0 / missing so the row renders "—".
function formatUptime(seconds: number): string {
  if (!seconds || seconds <= 0) return ''
  const d = Math.floor(seconds / 86400)
  const h = Math.floor((seconds % 86400) / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const hh = String(h).padStart(2, '0')
  const mm = String(m).padStart(2, '0')
  return d > 0 ? `${d}d ${hh}:${mm}` : `${hh}:${mm}`
}

// Strip the leading "Linux version " the probe keeps for /proc/version
// parity, so the card shows just "7.0.6-2-pve".
function shortKernel(kernel: string): string {
  return (kernel || '').replace(/^Linux version\s+/i, '').trim()
}

// Backend /api/hardware returns a flat shape (cpu_model, ram_mb, gpu_name,
// npu.{present}, hostname, uptime_s, kernel, distro, …). The Hardware view
// dereferences nested fields like H.ram.total directly — passing the raw
// response makes the page crash with "Cannot read properties of undefined".
// Normalize into the v3 component shape, falling back to neutral defaults
// (and the legacy display-shape keys, for the e2e mock / HAL0_DATA seed)
// for fields a given backend doesn't surface.
export function normalizeHardware(raw: any): Hardware {
  const ramTotalMb = Number(raw?.ram_total_mb ?? raw?.ram_mb ?? 0)
  const ramFreeMb = Number(raw?.ram_available_mb ?? 0)
  const ramUsedMb = Math.max(0, ramTotalMb - ramFreeMb)
  const mbToGb = (mb: number) => Math.round((mb / 1024) * 10) / 10
  const cores = Number(raw?.cpu_cores ?? 0)
  const threads = Number(raw?.cpu_threads ?? cores)
  const gpu0 = raw?.gpus?.[0] ?? {}
  const gpu = raw?.gpu_name ?? gpu0?.name ?? raw?.gpu ?? ''
  const npu = raw?.npu ?? {}
  // Legacy display-shape (e2e mock-data + HAL0_DATA seed expose ram:{}).
  const ram = raw?.ram ?? {}
  return {
    name: raw?.hostname ?? raw?.name ?? raw?.extra?.hostname ?? '',
    uptime: raw?.uptime ?? formatUptime(Number(raw?.uptime_s ?? 0)),
    kernel: shortKernel(raw?.kernel ?? raw?.extra?.kernel ?? ''),
    distro: raw?.distro ?? '',
    platformLabel: raw?.platform_label ?? raw?.platform ?? '',
    cpu: raw?.cpu_model ?? raw?.cpu_name ?? raw?.cpu ?? '',
    cores: cores ? `${cores}c · ${threads}t` : (raw?.cores ?? ''),
    gpu,
    gpuDisplayName: raw?.gpu_display_name || gpu,
    gpuVendor: raw?.gpu_vendor ?? gpu0?.vendor ?? '',
    // `compute_capable` alone is a HOST rocminfo probe — false on a box
    // where /dev/kfd is passed through but rocminfo isn't installed on the
    // host (containers bring their own ROCm userland). Such a box actively
    // runs ROCm slots, so fold in the same `kfd_present` host-truth signal
    // the backend's own feasibility gate uses (kfd_present is AMD-only —
    // never set on an NVIDIA box — so this can't leak a false CUDA signal).
    // Otherwise the Hardware & Runtimes page shows "ROCm / compute capable:
    // no" on a box that is, in fact, running ROCm.
    computeCapable: !!(gpu0?.compute_capable || raw?.kfd_present),
    vulkanCapable: !!gpu0?.vulkan_capable,
    ram: {
      total: ramTotalMb ? mbToGb(ramTotalMb) : Number(ram?.total ?? 0),
      used: ramTotalMb ? mbToGb(ramUsedMb) : Number(ram?.used ?? 0),
      free: ramTotalMb ? mbToGb(ramFreeMb) : Number(ram?.free ?? 0),
    },
    diskFreeMb: Number(raw?.disk_free_mb ?? 0),
    diskTotalMb: Number(raw?.disk_total_mb ?? 0),
    unifiedMb: Number(raw?.unified_memory_mb ?? 0),
    gttTotalMb: Number(raw?.gtt_total_mb ?? 0),
    gttUsedMb: raw?.gtt_used_mb == null ? null : Number(raw.gtt_used_mb),
    gttFreeMb: raw?.gtt_free_mb == null ? null : Number(raw.gtt_free_mb),
    // Authoritative UMA signal is backend memory_kind; fall back to a
    // populated unified_memory_mb (Strix Halo UMA reports it, discrete
    // GPUs don't) so the memory-map pool label is right even on older
    // probes that omit the field.
    memoryKind:
      raw?.memory_kind ?? (Number(raw?.unified_memory_mb ?? 0) > 0 ? 'unified' : 'system'),
    npu: {
      present: !!(npu?.present ?? raw?.npu_present),
      vendor: npu?.vendor ?? '',
      name: npu?.name ?? raw?.npu_name ?? '',
      driver: npu?.driver ?? '',
      columns: Number(npu?.columns ?? 0),
      ctx: Number(npu?.ctx ?? 0),
    },
  }
}

// #2674: a box can drive its GPU through ROCm (computeCapable) or only
// through Vulkan (a render node passed through, no /dev/kfd). Either way a
// serving slot is on the GPU, so GPU rows gate on both — the same predicate
// the dashboard (dashboard-redesign.jsx) uses. A CPU-only LXC (#1797) has neither, so the host-leak
// guard still holds.
export function hasGpuAccess(hw: Hardware | undefined | null): boolean {
  return !!(hw?.computeCapable || hw?.vulkanCapable)
}

// NPU rows get their own predicate: an XDNA device is not implied by GPU
// access of either kind.
export function hasNpuAccess(hw: Hardware | undefined | null): boolean {
  return !!hw?.npu?.present
}

const POLL_MS = 10_000

export function useHardware() {
  return useQuery({
    queryKey: ['hardware'],
    queryFn: async () => normalizeHardware(await apiGet<any>(ENDPOINTS.hardware)),
    refetchInterval: POLL_MS,
  })
}
