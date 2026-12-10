// FLM catalogue helpers for the lane's model picker (#4628), ported from the 1.9 npu-models-pure.ts.

export interface FlmModelUse { role: string; slot: string }
export interface FlmModel {
  model: string
  installed: boolean
  capabilities?: string[]
  family?: string | null
  /** FLM's reported download size; 0 or absent when unknown. */
  size_bytes?: number
  in_use_by?: FlmModelUse[]
}
export interface FlmCatalog { models: FlmModel[]; probe_ok: boolean }

/** A degraded payload (an object with no list, a bare array) never leaves a non-array `models`. */
export function normalizeFlmCatalog(d: unknown): FlmCatalog {
  const o = (d ?? {}) as { models?: unknown; probe_ok?: unknown }
  const models = Array.isArray(o.models) ? o.models : Array.isArray(d) ? (d as unknown[]) : []
  return { models: models as FlmModel[], probe_ok: o.probe_ok === true }
}

export interface FlmPickerOption {
  id: string
  installed: boolean
  sizeBytes: number | null
  family: string | null
  /** A chat model that also takes audio input (the catalogue lists it as chat + stt). */
  audio: boolean
}
export interface FlmPickerGroups {
  installed: FlmPickerOption[]
  download: FlmPickerOption[]
}
/** The modality a picker serves, spelled as the catalogue spells its capabilities. */
export type FlmPickerCap = 'chat' | 'stt' | 'embed'

/** Does a catalogue row serve `cap`? A row with no `capabilities` field at all (an older
 *  payload) is treated as chat-only, as the lane has always done; an empty list serves nothing. */
export function flmServes(m: Pick<FlmModel, 'capabilities'>, cap: FlmPickerCap): boolean {
  if (!m.capabilities) return cap === 'chat'
  return m.capabilities.includes(cap)
}

/** Options for one modality's model dropdown, split into installed and download-on-pick.
 *  Each group is sorted by family (none last), then name. `current` (the saved or staged model)
 *  is always offered, as an installed row when the catalogue does not list it. */
export function flmPickerOptions(models: FlmModel[] | null | undefined, cap: FlmPickerCap, current?: string | null): FlmPickerGroups {
  const opts: FlmPickerOption[] = []
  for (const m of models ?? []) {
    if (!m.model || !flmServes(m, cap)) continue
    opts.push({
      id: m.model,
      installed: m.installed !== false,
      sizeBytes: typeof m.size_bytes === 'number' && m.size_bytes > 0 ? m.size_bytes : null,
      family: m.family || null,
      audio: cap === 'chat' && (m.capabilities ?? []).includes('stt'),
    })
  }
  if (current && !opts.some((o) => o.id === current)) {
    opts.push({ id: current, installed: true, sizeBytes: null, family: null, audio: false })
  }
  const cmp = (a: FlmPickerOption, b: FlmPickerOption) =>
    (a.family ?? '\uffff').localeCompare(b.family ?? '\uffff') || a.id.localeCompare(b.id)
  return {
    installed: opts.filter((o) => o.installed).sort(cmp),
    download: opts.filter((o) => !o.installed).sort(cmp),
  }
}


/** `6.4 GB`, `640 MB`; null when the catalogue gave no size. */
export function formatFlmSize(bytes: number | null | undefined): string | null {
  if (typeof bytes !== 'number' || !(bytes > 0)) return null
  const gb = bytes / 1e9
  if (gb >= 0.95) return `${gb >= 10 ? Math.round(gb) : gb.toFixed(1)} GB`
  return `${Math.round(bytes / 1e6)} MB`
}
