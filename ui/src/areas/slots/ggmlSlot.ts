// Pure helpers behind the ggml-xdna slot form (#4628), ported from the 1.9 ggml-slot-pure.ts: drafts,
// validation and the create and edit request bodies. A GGML slot is an xdna slot: `binary: 'xdna'`,
// `device: 'npu'`. The fit chips and the requantize command live in npuPanels.ts.
import { isValidSlotName } from './rows'

export type GgmlDraft = {
  name: string
  model: string | null
  profile: string
  /** null = use the profile's `ctx_size`. */
  ctxSize: number | null
  pmode: string | null
  env: Record<string, string>
  host_xrt: string | null
  autoload: boolean
}

export type GgmlProfileRow = { name: string; runner?: string | null; runtime_family?: string | null; quarantined?: boolean }
export type GgmlProfileOption = { name: string; disabled: boolean; reason?: string }

export const GGML_CTX_PRESETS = [8192, 16384, 32768, 65536]
export const GGML_CTX_MIN = 128
export const GGML_CTX_MAX = 16777216
export const GGML_BASE_NAME = 'npu-gguf'

/** Profile bound (profiles.toml header): an integer in 128..16777216. */
export function ggmlCtxError(n: number): string | null {
  if (!Number.isInteger(n)) return 'whole number'
  if (n < GGML_CTX_MIN || n > GGML_CTX_MAX) return `${GGML_CTX_MIN}..${GGML_CTX_MAX.toLocaleString('en-US')}`
  return null
}

export function nextGgmlName(allSlotNames: string[]): string {
  const taken = new Set(allSlotNames)
  if (!taken.has(GGML_BASE_NAME)) return GGML_BASE_NAME
  for (let i = 2; ; i += 1) {
    const n = `${GGML_BASE_NAME}-${i}`
    if (!taken.has(n)) return n
  }
}

/** Checked against every slot name (GPU, remote alias, FLM shadow), not just NPU ones. */
export function ggmlNameError(name: string, allSlotNames: string[]): string | null {
  if (!isValidSlotName(name)) return 'lowercase letters, numbers and dashes only'
  if (allSlotNames.includes(name)) return 'name already in use'
  return null
}

/** Profiles an xdna slot may use: runner unset or `xdna`, llama-server family. `xdna` first. */
export function ggmlProfileOptions(profiles: GgmlProfileRow[] | null | undefined): GgmlProfileOption[] {
  const out: GgmlProfileOption[] = (profiles ?? [])
    .filter((p) => p && !p.quarantined)
    .map((p) => {
      const runner = p.runner || ''
      const family = p.runtime_family || ''
      if (runner && runner !== 'xdna') return { name: p.name, disabled: true, reason: `runs on ${runner}, not ggml-xdna` }
      if (family && family !== 'llama-server') return { name: p.name, disabled: true, reason: `${family} profile, not llama-server` }
      return { name: p.name, disabled: false }
    })
  return out.sort((a, b) => Number(b.name === 'xdna') - Number(a.name === 'xdna'))
}

type XdnaTable = { pmode: string | null; env: Record<string, string>; host_xrt: string | null }

/** Never sent from the UI, whatever the saved env holds (hal0 pins it). */
export const GGML_ALWAYS_FIXED = 'GGML_XDNA_PGEMM_GLU_A'

function xdnaTable(d: GgmlDraft, fixed: readonly string[] = []): XdnaTable {
  const env: Record<string, string> = {}
  for (const [k, v] of Object.entries(d.env || {})) {
    if (k === GGML_ALWAYS_FIXED || fixed.includes(k)) continue
    if (v !== '' && v != null) env[k] = v
  }
  return { pmode: d.pmode || null, env, host_xrt: d.host_xrt || null }
}

function sameXdna(a: XdnaTable, b: XdnaTable): boolean {
  if (a.pmode !== b.pmode || a.host_xrt !== b.host_xrt) return false
  const ak = Object.keys(a.env)
  return ak.length === Object.keys(b.env).length && ak.every((k) => a.env[k] === b.env[k])
}

const xdnaEmpty = (t: XdnaTable) => !t.pmode && !t.host_xrt && Object.keys(t.env).length === 0

export function ggmlCreateBody(d: GgmlDraft, fixed: readonly string[] = []): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: d.name,
    type: 'llm',
    runtime: 'container',
    binary: 'xdna',
    device: 'npu',
    model: d.model,
    profile: d.profile,
    autoload: d.autoload,
  }
  const x = xdnaTable(d, fixed)
  if (!xdnaEmpty(x)) body.xdna = x
  if (d.ctxSize != null) body.tune = { ctx_size: d.ctxSize }
  return body
}

export function ggmlEditBody(d: GgmlDraft, saved: GgmlDraft, fixed: readonly string[] = []): Record<string, unknown> {
  const body: Record<string, unknown> = {}
  if (d.model !== saved.model && d.model) body.model = { default: d.model }
  if (d.profile !== saved.profile) body.profile = d.profile
  if (d.autoload !== saved.autoload) body.autoload = d.autoload
  if (d.ctxSize !== saved.ctxSize) body.tune = { ctx_size: d.ctxSize }
  const x = xdnaTable(d, fixed)
  const s = xdnaTable(saved, fixed)
  if (!sameXdna(x, s)) body.xdna = xdnaEmpty(x) ? null : x
  return body
}

/** One row of a GGML slot card's model dropdown. */
export interface GgmlPickerRow {
  id: string
  path: 'fused' | 'per-op'
  reason: string
  quant: string | null
  size: string | null
  /** false = the registry lists it but the file is not on disk yet. */
  installed: boolean
  /** false = the backend marks it impractical on the NPU (`npu_ok`); a missing field is ok. */
  npuOk: boolean
  npuNote: string | null
}

type FitLike = { xdna_path: string | null; reason?: string; npu_ok?: boolean; npu_note?: string | null }
type RegLike = { id: string; type?: string; quant?: string | null; size?: string | null; installed?: boolean }

/** Models an xdna slot can run: fit rows with a non-null `xdna_path` (the backend's authority for
 *  "GGUF chat model that runs on the NPU"), minus registry rows known to be a non-llm type. */
export function ggmlPickerRows(models: RegLike[] | null | undefined, fit: Record<string, FitLike> | null | undefined): GgmlPickerRow[] {
  const reg = new Map((models ?? []).map((m) => [m.id, m]))
  const rows: GgmlPickerRow[] = []
  for (const [id, f] of Object.entries(fit ?? {})) {
    if (!f || (f.xdna_path !== 'fused' && f.xdna_path !== 'per-op')) continue
    const m = reg.get(id)
    if (m && m.type && m.type !== 'llm') continue
    rows.push({
      id,
      path: f.xdna_path,
      reason: f.reason || '',
      quant: m?.quant || null,
      size: m?.size || null,
      installed: m ? m.installed !== false : true,
      npuOk: f.npu_ok !== false,
      npuNote: f.npu_note || null,
    })
  }
  return rows
}

/** Rows the dropdown lists: `npu_ok === false` rows are hidden unless `showAll`. The slot's current
 *  model always stays listed so the closed trigger can name it. */
export function ggmlVisibleRows(rows: GgmlPickerRow[], showAll: boolean, current?: string | null): { rows: GgmlPickerRow[]; hidden: number } {
  const hidden = rows.filter((r) => !r.npuOk && r.id !== current).length
  return { rows: showAll ? rows : rows.filter((r) => r.npuOk || r.id === current), hidden }
}

/** One plain sentence for the card's per-op line, from the model_fit.py reason. Null for a fused or
 *  unknown row. An unrecognised reason is passed through verbatim. */
export function ggmlPerOpLine(row: { xdna_path: string | null; reason?: string } | null | undefined): string | null {
  if (!row || row.xdna_path !== 'per-op') return null
  const r = row.reason || ''
  const tail = 'Correct, slower decode.'
  let m = /^architecture '([^']*)' is not '([^']*)'/.exec(r)
  if (m) return `Per-op path: architecture ${m[1] || '?'}, not ${m[2]}. ${tail}`
  m = /^embedding_length (\S+) is not (\d+)/.exec(r)
  if (m) return `Per-op path: embedding width ${m[1]}, not ${m[2]}. ${tail}`
  m = /ssm_out\.weight is (.+), not Q5_K/.exec(r)
  if (m) return `Per-op path: ssm_out is ${m[1]}, not Q5_K. ${tail}`
  return r ? `Per-op path: ${r}` : `Per-op path. ${tail}`
}
