// Quick tuning on a slot: a short list of launch values and the speculation mode. A value filled in here wins over the
// profile's; empty means the profile's. Everything else comes from the profile.
import { Field, IconButton, Select, TextInput } from '../../ui'
import { COPY } from './copy'

/** What `GET /api/slots/{name}/resolved` says about the slot's tune. */
export interface TuneView {
  ctx_size?: number | null
  parallel?: number | null
  batch_size?: number | null
  ubatch_size?: number | null
  kv_cache_type?: string | null
  flash_attn?: string | null
  speculation?: string | null
  sources?: Record<string, string>
}

/** The slot's own stored values: `[tune]` plus its GPU layers and CPU threads. */
export interface TuneStored {
  tune: Record<string, unknown>
  n_gpu_layers: number
  threads: number
}

export type TuneKey = 'ctx_size' | 'parallel' | 'n_gpu_layers' | 'batch_size' | 'ubatch_size' | 'kv_cache_type' | 'flash_attn' | 'threads' | 'speculation'

/** The edits: a key holds the text typed, '' meaning back to the profile's. Untouched keys are absent. */
export type TuneDraft = Partial<Record<TuneKey, string>>

interface Spec {
  key: TuneKey
  label: string
  kind: 'int' | 'choice'
  choices?: string[]
  note?: string
}

const SPECS: Spec[] = [
  { key: 'ctx_size', label: COPY.label.qtContext, kind: 'int' },
  { key: 'parallel', label: COPY.label.qtParallel, kind: 'int' },
  { key: 'n_gpu_layers', label: COPY.label.qtGpuLayers, kind: 'int', note: COPY.tip.gpuLayersNote },
  { key: 'batch_size', label: COPY.label.qtBatch, kind: 'int' },
  { key: 'ubatch_size', label: COPY.label.qtMicroBatch, kind: 'int' },
  { key: 'kv_cache_type', label: COPY.label.qtKvCache, kind: 'choice', choices: ['f16', 'bf16', 'q8_0', 'q5_0', 'q5_1', 'q4_0', 'q4_1', 'iq4_nl', 'f32'] },
  { key: 'flash_attn', label: COPY.label.qtFlash, kind: 'choice', choices: ['auto', 'on', 'off'] },
  { key: 'threads', label: COPY.label.qtThreads, kind: 'int' },
  { key: 'speculation', label: COPY.label.speculation, kind: 'choice', choices: ['auto', 'off', 'ngram'] },
]

/** The value stored on the slot, as text; '' when the slot sets nothing. */
export function storedText(key: TuneKey, stored: TuneStored): string {
  if (key === 'n_gpu_layers') return String(stored.n_gpu_layers)
  if (key === 'threads') return stored.threads > 0 ? String(stored.threads) : ''
  const v = stored.tune[key]
  return v === undefined || v === null ? '' : String(v)
}

/** The text a field shows: the draft when edited, else what the slot stores. */
export function shownText(key: TuneKey, draft: TuneDraft, stored: TuneStored): string {
  return draft[key] ?? storedText(key, stored)
}

export function tuneDirty(draft: TuneDraft, stored: TuneStored): boolean {
  return (Object.keys(draft) as TuneKey[]).some((k) => draft[k] !== storedText(k, stored))
}

/** True when an int field holds something the server would refuse. */
export function tuneInvalid(draft: TuneDraft): boolean {
  return (Object.entries(draft) as [TuneKey, string][]).some(([k, v]) => {
    if (v === '') return false
    const spec = SPECS.find((s) => s.key === k)
    if (spec?.kind !== 'int') return false
    if (!/^-?\d+$/.test(v)) return true
    const n = Number(v)
    return k === 'n_gpu_layers' ? n < -1 : n < 1 || (k === 'threads' && n < 1)
  })
}

/** The `PUT /api/slots/{name}/config` body for a draft: null clears a `[tune]` key. */
export function tuneBody(draft: TuneDraft): Record<string, unknown> {
  const tune: Record<string, unknown> = {}
  const body: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(draft) as [TuneKey, string][]) {
    const spec = SPECS.find((s) => s.key === k)
    const value = v === '' ? null : spec?.kind === 'int' ? Number(v) : v
    if (k === 'n_gpu_layers') body.n_gpu_layers = v === '' ? -1 : Number(v)
    else if (k === 'threads') body.threads = v === '' ? 0 : Number(v)
    else tune[k] = value
  }
  if (Object.keys(tune).length > 0) body.tune = tune
  return body
}

export interface QuickTuningProps {
  tune: TuneView | null
  stored: TuneStored
  draft: TuneDraft
  onChange(draft: TuneDraft): void
  /** True on an engine with no n-gram drafter (halogen): the option is not offered. */
  noNgram?: boolean
  /** Draft acceptance over the last 30 s: a ratio, null with no drafting, undefined when not loaded. */
  liveAcceptance?: number | null
}

/** The live line under the speculation row. */
export function acceptanceLine(live: number | null | undefined): string | null {
  if (live === undefined) return null
  return live === null ? COPY.tip.specLiveNone : COPY.tip.specLive.replace('{n}', String(Math.round(live * 100)))
}

export function QuickTuning({ tune, stored, draft, onChange, noNgram = false, liveAcceptance }: QuickTuningProps) {
  return (
    <div className="slots-quick">
      <p className="slots-drawer-note">{COPY.tip.quickTuningNote}</p>
      {SPECS.map((spec) => {
        const text = shownText(spec.key, draft, stored)
        const own = spec.key === 'n_gpu_layers' ? true : text !== ''
        const fromSlot = spec.key === 'n_gpu_layers' ? text !== '-1' : own
        const seen = spec.key === 'n_gpu_layers' || spec.key === 'threads' ? null : (tune as Record<string, unknown> | null)?.[spec.key]
        const placeholder = seen === null || seen === undefined ? COPY.label.engineDefault : String(seen)
        const set = (v: string) => onChange({ ...draft, [spec.key]: v })
        return (
          <Field key={spec.key} label={spec.label}>
            <div className="slots-quick-row">
              {spec.kind === 'choice' ? (
                <Select
                  label={spec.label}
                  value={text}
                  onChange={set}
                  options={[{ value: '', label: `${COPY.label.fromProfile}: ${placeholder}` }, ...(spec.choices ?? []).filter((c) => !(noNgram && c === 'ngram' && text !== 'ngram')).map((c) => ({ value: c, label: c }))]}
                />
              ) : (
                <TextInput value={text} onChange={set} mono label={spec.label} placeholder={placeholder} invalid={tuneInvalid({ [spec.key]: text })} />
              )}
              <span className={`slots-quick-src${fromSlot ? ' slots-quick-own' : ''}`}>{fromSlot ? COPY.tip.setOnSlot : COPY.label.fromProfile}</span>
              {spec.key !== 'n_gpu_layers' && text !== '' ? <IconButton icon="close" label={`${COPY.tip.clearValue}: ${spec.label}`} onClick={() => set('')} /> : null}
            </div>
            {spec.note ? <p className="slots-drawer-note">{spec.note}</p> : null}
            {spec.key === 'speculation' && acceptanceLine(liveAcceptance) ? <p className="slots-drawer-note" data-testid="spec-live">{acceptanceLine(liveAcceptance)}</p> : null}
          </Field>
        )
      })}
    </div>
  )
}
