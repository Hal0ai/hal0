// Pure builders for the NPU tab's Models and Engines & profiles panels (#4628), ported from the
// 1.9 helpers npu-models-pure.ts (GGUF rows), npu-engines-pure.ts (host readiness, NPU profiles)
// and ggml-slot-pure.ts (xdnaBlocker). Every readout is a real field or a dash.

export type FitPath = 'fused' | 'per-op' | null

/** One row of GET /api/runners/xdna/fit (src/hal0/api/routes/runners.py:48). */
export interface XdnaFitRow {
  xdna_path: FitPath
  reason: string
  npu_ok?: boolean
  npu_note?: string | null
}
export type XdnaFit = Record<string, XdnaFitRow>

/** The fit map of the route: `{ models: { id: row } }`; any other shape reads as empty. */
export function fitMap(raw: unknown): XdnaFit {
  const m = (raw as { models?: unknown } | null)?.models
  return m && typeof m === 'object' && !Array.isArray(m) ? (m as XdnaFit) : {}
}

export const GGML_REQUANT_CMD = 'llama-quantize --tensor-type ssm_out=q5_K <in> <out> Q4_K_M'

export interface XdnaBlocker {
  label: string
  title: string
  /** A requantize clears this blocker. */
  fix: boolean
}

/** One chip naming what keeps a model off the fused path, parsed from the three per-op reasons
 *  (architecture, embedding_length, ssm_out type). Null for fused, a null path, or a reason this
 *  does not know; the caller keeps the full reason as the tooltip either way. */
export function xdnaBlocker(row: { xdna_path: FitPath; reason?: string } | null | undefined): XdnaBlocker | null {
  if (!row || row.xdna_path !== 'per-op') return null
  const r = row.reason || ''
  let m = /^architecture '([^']*)' is not 'qwen35'/.exec(r)
  if (m) return { label: `${m[1] || '?'} arch`, title: `The fused kernel is Qwen3.5-only (${r})`, fix: false }
  m = /^embedding_length (\S+) is not (\d+)/.exec(r)
  if (m) return { label: `${m[1]} wide`, title: `The fused kernel needs a ${m[2]}-wide model (${r})`, fix: false }
  m = /ssm_out\.weight is (.+), not Q5_K/.exec(r)
  if (m && m[1] === 'missing') return { label: 'no ssm_out', title: `The fused kernel needs an ssm_out tensor in Q5_K (${r})`, fix: false }
  if (m) return { label: `ssm_out ${m[1].toLowerCase()}`, title: `The fused kernel needs ssm_out in Q5_K; requantize to fix (${r})`, fix: true }
  return null
}

interface RawModel { id?: unknown; type?: unknown; size_bytes?: unknown; architecture?: unknown }
interface RawSlot { name?: unknown; binary?: unknown; model?: unknown; profile?: unknown }

export interface GgufRow {
  id: string
  arch: string | null
  bytes: number | null
  fit: FitPath
  reason: string
  usedBy: string[]
}

const s = (v: unknown): string | null => (typeof v === 'string' && v !== '' ? v : null)

/** GGUF chat rows with their NPU fit. The fit map's keys decide membership (the route already
 *  selected the GGUF chat rows); a registry row of another type is dropped, a missing one shows bare.
 *  A slot uses a row when it runs the ggml-xdna engine (its own `binary`, or a name the occupancy
 *  route lists under that engine) on the model. */
export function ggufNpuRows(models: unknown[] | null | undefined, fit: XdnaFit | null | undefined, slots: unknown[] | null | undefined, xdnaSlotNames: ReadonlySet<string> = new Set()): GgufRow[] {
  const reg = new Map<string, RawModel>()
  for (const m of (Array.isArray(models) ? models : []) as RawModel[]) if (s(m?.id)) reg.set(String(m.id), m)
  const hosts = ((Array.isArray(slots) ? slots : []) as RawSlot[]).filter((x) => s(x?.name) && (x.binary === 'xdna' || xdnaSlotNames.has(String(x.name))))
  const out: GgufRow[] = []
  for (const [id, row] of Object.entries(fit ?? {})) {
    const m = reg.get(id)
    if (m && m.type !== undefined && m.type !== 'llm') continue
    const size = Number(m?.size_bytes)
    out.push({
      id,
      arch: s(m?.architecture),
      bytes: Number.isFinite(size) && size > 0 ? size : null,
      fit: row?.xdna_path ?? null,
      reason: row?.reason ?? '',
      usedBy: hosts.filter((x) => x.model === id).map((x) => String(x.name)),
    })
  }
  return out
}

export type ReadinessState = 'ok' | 'warn' | 'info' | 'unknown'
export interface ReadinessRow {
  id: string
  label: string
  state: ReadinessState
  detail: string
  command?: string
}

export const PMODE_TURBO_CMD = 'sudo xrt-smi configure --pmode turbo'
export const XRT_SMI_INSTALL_CMD = 'sudo apt install libxrt-utils-npu'

/** The npu_host block of GET /api/npu/occupancy (src/hal0/api/routes/npu.py:_none_host). */
export interface NpuHostFacts {
  device_node?: string | null
  driver_loaded?: boolean | null
  firmware_version?: string | null
  firmware_min?: string | null
  firmware_ok?: boolean | null
  xrt_version?: string | null
  xrt_min?: string | null
  xrt_ok?: boolean | null
  cmdline_missing?: string[] | null
  memlock?: string | null
  fclk_held?: boolean | null
  fclk_perf_level?: string | null
}
type Hw = { npu_pmode?: string | null; npu_fclk?: number | null } | null | undefined

/** Eight readiness rows. Every row is judged from a fact hal0 read; a null fact is `unknown` (or
 *  `info`) with the reason, never `ok`. */
export function readinessRows(host: NpuHostFacts | null | undefined, hw: Hw): ReadinessRow[] {
  const pmode = hw?.npu_pmode ?? null
  const fclk = hw?.npu_fclk ?? null
  const notReported = 'not reported'

  const fwMin = host?.firmware_min ?? '1.1.2.65'
  const firmware: ReadinessRow = !host
    ? { id: 'firmware', label: 'Firmware', state: 'unknown', detail: notReported }
    : host.firmware_version == null
      ? { id: 'firmware', label: 'Firmware', state: 'unknown', detail: `needs ≥ ${fwMin}; could not read /sys/class/accel/accel*/device/fw_version` }
      : host.firmware_ok === false
        ? { id: 'firmware', label: 'Firmware', state: 'warn', detail: `${host.firmware_version}; the ggml-xdna lane needs ≥ ${fwMin}` }
        : { id: 'firmware', label: 'Firmware', state: 'ok', detail: `${host.firmware_version} (needs ≥ ${fwMin})` }

  const xrtMin = host?.xrt_min ?? '2.25.0'
  const xrt: ReadinessRow = !host
    ? { id: 'xrt', label: 'XRT', state: 'unknown', detail: notReported }
    : host.xrt_version == null
      ? { id: 'xrt', label: 'XRT', state: 'info', detail: `no XRT library on the host; GGML slots use the userspace XRT bundled in the ggml-xdna image (a host copy, ${xrtMin}, only matters with [xdna].host_xrt)` }
      : host.xrt_ok === false
        ? { id: 'xrt', label: 'XRT', state: 'warn', detail: `host ${host.xrt_version}; the ggml-xdna image is built against ${xrtMin}` }
        : { id: 'xrt', label: 'XRT', state: 'ok', detail: `host ${host.xrt_version} (needs ${xrtMin})` }

  const iommu: ReadinessRow = !host
    ? { id: 'iommu', label: 'Kernel params', state: 'unknown', detail: notReported }
    : host.cmdline_missing == null
      ? { id: 'iommu', label: 'Kernel params', state: 'unknown', detail: 'needs `iommu=pt amd_iommu=on`; could not read /proc/cmdline' }
      : host.cmdline_missing.length > 0
        ? { id: 'iommu', label: 'Kernel params', state: 'warn', detail: `missing ${host.cmdline_missing.map((t) => `\`${t}\``).join(' ')} on the host kernel command line` }
        : { id: 'iommu', label: 'Kernel params', state: 'ok', detail: '`iommu=pt amd_iommu=on` set' }

  const pmodeRow: ReadinessRow =
    pmode == null
      ? { id: 'pmode', label: 'Power mode', state: 'unknown', detail: 'not reported: hal0 reads it with xrt-smi on the host; install it (package libxrt-utils-npu, lemonade-team PPA), then set turbo', command: XRT_SMI_INSTALL_CMD }
      : pmode === 'turbo'
        ? { id: 'pmode', label: 'Power mode', state: 'ok', detail: 'turbo' }
        : { id: 'pmode', label: 'Power mode', state: 'warn', detail: `${pmode}; turbo measured about +15% prefill and +20% decode over the default power mode`, command: PMODE_TURBO_CMD }

  const mhz = fclk == null ? null : `${fclk} MHz`
  const fclkRow: ReadinessRow =
    host?.fclk_held === true
      ? { id: 'fclk', label: 'GPU fabric clock', state: 'ok', detail: `${mhz ? `${mhz}, ` : ''}held at the top level (${host.fclk_perf_level ?? 'high'})` }
      : host?.fclk_held === false
        ? { id: 'fclk', label: 'GPU fabric clock', state: 'warn', detail: `${mhz ? `${mhz}, ` : ''}not held (${host.fclk_perf_level ?? 'unknown level'}); running GPU slots beside an NPU slot can hang the box (ADR-0054), hold it on the Proxmox host with \`hal0-fabric-clock hold\`` }
        : fclk == null
          ? { id: 'fclk', label: 'GPU fabric clock', state: 'unknown', detail: 'could not read the GPU fabric clock from sysfs' }
          : { id: 'fclk', label: 'GPU fabric clock', state: 'info', detail: `${mhz}; whether it is held could not be read from here (ADR-0054: only the Proxmox host can hold it)` }

  const memlock: ReadinessRow =
    host?.memlock === 'unlimited'
      ? { id: 'memlock', label: 'Memlock', state: 'ok', detail: 'hal0 starts GGML slot containers with `--ulimit memlock=-1` (unlimited)' }
      : { id: 'memlock', label: 'Memlock', state: 'unknown', detail: notReported }

  return [
    host?.device_node
      ? { id: 'device', label: 'Device node', state: 'ok', detail: host.device_node }
      : { id: 'device', label: 'Device node', state: 'unknown', detail: host ? 'no device node found' : notReported },
    host?.driver_loaded == null
      ? { id: 'driver', label: 'amdxdna driver', state: 'unknown', detail: notReported }
      : host.driver_loaded
        ? { id: 'driver', label: 'amdxdna driver', state: 'ok', detail: 'loaded' }
        : { id: 'driver', label: 'amdxdna driver', state: 'warn', detail: 'not detected (hal0 may be unable to read the module list from its container)' },
    firmware,
    xrt,
    iommu,
    pmodeRow,
    fclkRow,
    memlock,
  ]
}

export interface NpuProfileRow {
  name: string
  engine: 'flm' | 'xdna'
  seed: boolean
  body: string
  usedBy: string[]
}

interface RawProfile {
  name?: unknown
  runner?: unknown
  cloned_from?: unknown
  seed?: unknown
  quarantined?: unknown
  ctx_size?: unknown
  vision?: unknown
  flags?: unknown
  used_by?: unknown
}

function engineOf(p: RawProfile): 'flm' | 'xdna' | null {
  if (p.runner === 'xdna' || p.cloned_from === 'xdna') return 'xdna'
  if (p.name === 'flm' || p.runner === 'flm' || p.cloned_from === 'flm') return 'flm'
  return null
}

function bodyOf(p: RawProfile): string {
  const parts: string[] = []
  if (typeof p.ctx_size === 'number') parts.push(`ctx ${p.ctx_size}`)
  if (s(p.vision)) parts.push(`vision ${String(p.vision)}`)
  parts.push(s(p.flags) ? `flags ${String(p.flags)}` : 'no flags')
  return parts.join(' · ')
}

/** NPU profiles: the `xdna` family's, plus `flm` and clones of `flm` or `xdna`. Built-ins first. */
export function npuProfiles(profiles: unknown[] | null | undefined, slots: unknown[] | null | undefined): NpuProfileRow[] {
  const out: NpuProfileRow[] = []
  for (const p of (Array.isArray(profiles) ? profiles : []) as RawProfile[]) {
    const name = s(p?.name)
    if (!name || p.quarantined) continue
    const engine = engineOf(p)
    if (!engine) continue
    const listed = Array.isArray(p.used_by) ? (p.used_by as unknown[]).filter((x): x is string => typeof x === 'string') : []
    const bound = ((Array.isArray(slots) ? slots : []) as RawSlot[]).filter((x) => x?.profile === name && s(x.name)).map((x) => String(x.name))
    out.push({ name, engine, seed: p.seed === true, body: bodyOf(p), usedBy: [...new Set([...listed, ...bound])] })
  }
  return out.sort((a, b) => Number(b.seed) - Number(a.seed) || a.name.localeCompare(b.name))
}
