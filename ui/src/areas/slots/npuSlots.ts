// The NPU slots of GET /api/slots, read for the lanes (#4628), ported from the 1.9 slot-shared.js
// npuAnchorSlot, npu-modality.js isNpuShadowSlot and slotModelFit.js isXdnaSlot. Every field is read
// loosely: the lane shows a real field or a dash, never a guess.

export interface NpuSlot {
  name: string
  port: number | null
  /** The server's status word (serving, idle, ready, loading, offline, failed ...). */
  status: string
  type: string
  binary: string
  device: string
  model: string | null
  profile: string | null
  autoload: boolean
  /** The slot's own [npu] table (FLM roles). */
  npu: Record<string, unknown> | null
  pmode: string | null
  tuneKnobs: number
  xdnaPath: 'fused' | 'per-op' | null
  xdnaReason: string
  toks: number | null
  ttft: number | null
  memGb: number | null
}

type Obj = Record<string, unknown>
const obj = (v: unknown): Obj => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Obj) : {})
const str = (v: unknown): string | null => (typeof v === 'string' && v !== '' ? v : null)
const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

const deviceOf = (o: Obj): string => {
  const d = (str(o.device_class) ?? str(o.device) ?? str(o.backend) ?? '').toLowerCase()
  return d.includes('npu') || d === 'flm' || d === 'xdna' ? 'npu' : d
}

/** Every slot that lives on the NPU, FLM and ggml-xdna both. */
export function npuSlotsOf(raw: unknown): NpuSlot[] {
  const list = Array.isArray(raw) ? raw : []
  return list
    .map(obj)
    .filter((o) => str(o.name) !== null && o._synthetic !== true)
    .map((o): NpuSlot => {
      const metrics = obj(o.metrics)
      const binary = str(o.binary) ?? ''
      const path = o.xdna_path === 'fused' || o.xdna_path === 'per-op' ? o.xdna_path : null
      const tune = obj(o.tune)
      return {
        name: str(o.name) ?? '',
        port: num(o.port),
        status: (str(o.status) ?? str(o.state) ?? '').toLowerCase(),
        type: str(o.type) ?? 'llm',
        binary,
        device: binary === 'xdna' ? 'npu' : deviceOf(o),
        model: str(o.model_id) ?? str(o.model),
        profile: str(o.profile),
        autoload: o.autoload === true,
        npu: o.npu && typeof o.npu === 'object' ? (o.npu as Obj) : null,
        pmode: str(o.pmode),
        tuneKnobs: Object.keys(tune).length,
        xdnaPath: path,
        xdnaReason: str(o.xdna_reason) ?? '',
        toks: num(metrics.toks) ?? num(metrics.tokens_per_sec),
        ttft: num(metrics.ttft),
        memGb: num(metrics.mem),
      }
    })
    .filter((s) => s.device === 'npu')
}

/** A ggml-xdna slot: the runner key the slot API serves is `binary`. */
export const isXdna = (s: Pick<NpuSlot, 'binary'>): boolean => s.binary === 'xdna'

/** The trio shadows (speech-to-text and embeddings) ride the anchor's FLM process. */
export const isShadow = (s: Pick<NpuSlot, 'binary' | 'type'>): boolean => !isXdna(s) && (s.type === 'transcription' || s.type === 'embedding')

/** The FLM anchor: the llm slot on the NPU that is neither a shadow nor ggml-xdna; null when none. */
export function flmAnchor(slots: readonly NpuSlot[]): NpuSlot | null {
  const flm = slots.filter((s) => !isXdna(s) && !isShadow(s))
  return flm.find((s) => s.type === 'llm') ?? flm[0] ?? null
}

const UP = new Set(['serving', 'ready', 'idle', 'loaded', 'warming', 'stale'])
const BUSY = new Set(['loading', 'starting', 'pulling', 'restarting'])

/** What the controls offer: off, a start in progress or running. */
export type LanePhase = 'off' | 'busy' | 'up'
export const lanePhase = (s: Pick<NpuSlot, 'status'>): LanePhase => (UP.has(s.status) ? 'up' : BUSY.has(s.status) ? 'busy' : 'off')
