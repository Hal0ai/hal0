// Row adapters for the Slots and models area. One place reads the wire shapes; the
// tabs render rows, never raw payloads.
//
// Field names are read from the backend routes this area reads:
//   GET  /api/slots          src/hal0/api/routes/slots.py:490
//   GET  /api/models         src/hal0/api/routes/models.py:187 (payload src/hal0/services/models_service.py:1745)
//   GET  /api/models/catalogue src/hal0/api/routes/models.py:229 (rows src/hal0/registry/curated.py:43)
//   GET  /api/models/pulls   src/hal0/api/routes/models.py:604 (rows src/hal0/services/models_service.py:298)
//   GET  /api/profiles       src/hal0/api/routes/profiles.py:250
//   GET  /api/runner-images  src/hal0/api/routes/runner_images.py:472 (families src/hal0/api/routes/runner_images.py:239)
//   GET  /api/upstreams      src/hal0/api/routes/providers.py:254
import type { Agent } from '../../api/v2/types'
import { backendLabel, bytes, type Tone } from '../../ui'
import { COPY } from './copy'
import { fitSentence } from './feasibility'

/** The kept routes this area reads and writes. The paths live in src/hal0/api/routes/. */
export const ROUTES = {
  slots: '/api/slots',
  slot: (name: string) => `/api/slots/${encodeURIComponent(name)}`,
  load: (name: string) => `/api/slots/${encodeURIComponent(name)}/load`,
  unload: (name: string) => `/api/slots/${encodeURIComponent(name)}/unload`,
  restart: (name: string) => `/api/slots/${encodeURIComponent(name)}/restart`,
  resolved: (name: string) => `/api/slots/${encodeURIComponent(name)}/resolved`,
  config: (name: string) => `/api/slots/${encodeURIComponent(name)}/config`,
  swap: (name: string) => `/api/slots/${encodeURIComponent(name)}/swap`,
  rename: (name: string) => `/api/slots/${encodeURIComponent(name)}/rename`,
  logs: (name: string) => `/api/slots/${encodeURIComponent(name)}/logs`,
  models: '/api/models',
  catalogue: '/api/models/catalogue',
  pulls: '/api/models/pulls',
  model: (id: string) => `/api/models/${encodeURIComponent(id)}`,
  modelFiles: (id: string) => `/api/models/${encodeURIComponent(id)}/files`,
  modelPull: (id: string) => `/api/models/${encodeURIComponent(id)}/pull`,
  modelPullCancel: (id: string) => `/api/models/${encodeURIComponent(id)}/pull/cancel`,
  modelUpdate: (id: string) => `/api/models/${encodeURIComponent(id)}/update`,
  modelInspect: '/api/models/inspect',
  modelAddFromPath: '/api/models/add-from-path',
  profiles: '/api/profiles',
  profile: (name: string) => `/api/profiles/${encodeURIComponent(name)}`,
  runnerImages: '/api/runner-images',
  runnerImagePull: (id: string) => `/api/runner-images/${encodeURIComponent(id)}/pull`,
  runnerImagesSync: '/api/runner-images/sync',
  runnerImagesRestartAffected: '/api/runner-images/restart-affected',
  runnerImageTag: (id: string, tag: string) => `/api/runner-images/${encodeURIComponent(id)}/tags/${encodeURIComponent(tag)}`,
  hardware: '/api/hardware',
  backends: '/api/backends',
  backend: (id: string) => `/api/backends/${encodeURIComponent(id)}`,
  upstreams: '/api/upstreams',
  upstream: (name: string) => `/api/upstreams/${encodeURIComponent(name)}`,
  upstreamTest: (name: string) => `/api/upstreams/${encodeURIComponent(name)}/test`,
} as const

export type SlotState = 'loaded' | 'loading' | 'unloaded' | 'failed'
export type SlotJob = 'text' | 'image' | 'stt' | 'tts' | 'embed' | 'rerank'

import { typedFromProfile, type ProfileTyped } from './profileTyped'
import { breakerChip, type BreakerView } from './breaker'

export interface SlotRow {
  name: string
  /** What a person reads for the model; `model` stays the id. */
  modelName?: string | null
  kind: 'model' | 'utility'
  job: SlotJob
  state: SlotState
  reason: string | null
  /** The crash-loop breaker view, present only while the breaker is not closed (#4630). */
  breaker: BreakerView | null
  model: string | null
  vision: boolean
  ctx: number | null
  memBytes: number | null
  tokensPerS: number | null
  /** Draft acceptance over the last 30 s (0-1); null when the slot is not drafting. */
  liveAcceptance?: number | null
  backend: string
  profile: string | null
  callers: string[]
  address: string
}

export interface ModelRow {
  id: string
  name: string
  /** The registry name, as a slot may report it. */
  rawName?: string
  source: 'box' | 'catalog' | 'upstream'
  bytes: number | null
  ctx: number | null
  /** When the model was added, in unix seconds (src/hal0/services/models_service.py list_all). */
  created?: number | null
  /** The parameter count, a number or a label such as "27B"; no list route sends one yet. */
  params?: number | string | null
  vision: boolean
  /** The jobs the model can serve, from its capabilities. */
  jobs: SlotJob[]
  slots: string[]
  /** The slots that serve the model right now. */
  loaded: string[]
  update: boolean
  onBox: boolean
  /** The Hugging Face repository the model came from. */
  repo: string | null
  /** Where the model's file lives on the box. */
  path?: string | null
  /** The one profile suggested for the model; a hint, never applied by itself. */
  suggestedProfile?: string | null
  /** The file facts the registry stores on the model row (src/hal0/registry/model.py:139-290). */
  facts?: ModelFacts
  pull: { percent: number; state: 'running' | 'paused' | 'failed' } | null
}

/** What the model row says about its file and its kind. A fact, never a tune (ADR-0029). */
export interface ModelFacts {
  tags: string[]
  /** The dispatch type: llm, embedding, reranking, transcription, tts or image. */
  type: string | null
  architecture: string | null
  /** The lanes the model can run on: gpu-rocm, gpu-vulkan, cpu, npu. Null when the route did not say. */
  runsOn: string[] | null
  /** Tri-state: null = the tag decides. */
  mtp: boolean | null
  /** Tri-state: null = launch with --jinja. */
  jinja: boolean | null
  chatTemplate: string | null
  provider: string | null
  providerEffective: string | null
  mmproj: string | null
  draft: string | null
  draftKind: string | null
}

export interface PullRow {
  id: string
  name: string
  percent: number
  state: 'running' | 'paused' | 'failed'
  bytes: number | null
  ctx: number | null
  reason: string | null
  terminal?: boolean
}

export interface ProfileRow {
  name: string
  builtIn: boolean
  description: string
  /** The flags the profile launches the model with. */
  flags: string
  /** The runner family the profile runs on (a backend id), when it names one. */
  runner: string | null
  backend: string
  ctx: number | null
  parallel: number | null
  slots: string[]
  /** The slots that launch with the profile right now. */
  loaded: string[]
  /** A built-in the person changed, and whether a release has since shipped a newer default. */
  edited: boolean
  defaultUpdated: boolean
  /** What the built-in ships with, to restore to. */
  shipped: { ctx: number | null; flags: string } | null
  /** The typed fields the form edits, as stored (#4629). */
  typed: ProfileTyped
}

export interface BackendRow {
  id: string
  label: string
  /** The device lanes the engine can serve, as a short line. */
  kinds: string
  build: string
  image: string
  channel: 'stable' | 'nightly'
  slots: string[]
  installed: boolean
  update: boolean
  /** The build the catalogue offers, when it is newer than the one on the box. */
  next: string | null
  previous: string | null
  busy: boolean
  /** The device the engine runs on, as a key (gpu lanes read rocm or vulkan). */
  device: string
  /** The download size of the build on offer, when the catalogue says. */
  sizeBytes: number | null
}

export interface ProviderRow {
  name: string
  description: string
  connected: boolean
  /** Added by the system, not the operator: no Remove. */
  pinned: boolean
  slots: string[]
  models: { id: string; name: string; bytes: number | null; ctx: number | null }[]
}

// ── wire helpers ───────────────────────────────────────────────────────────

type Obj = Record<string, unknown>

const asObj = (v: unknown): Obj => (v && typeof v === 'object' ? (v as Obj) : {})
const asList = (v: unknown): unknown[] => (Array.isArray(v) ? v : [])
const str = (v: unknown): string | null => (typeof v === 'string' && v.trim() ? v.trim() : null)
const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)
const strList = (v: unknown): string[] => asList(v).map(str).filter((x): x is string => x !== null)

/** The slot lifecycle states the backend reports (src/hal0/slots/state.py:52). */
const LOADED = new Set(['ready', 'serving', 'idle', 'loaded'])
const LOADING = new Set(['pulling', 'starting', 'warming', 'loading', 'booting'])
const FAILED = new Set(['error', 'failed', 'crashed'])

export function slotState(status: string | null): SlotState {
  const s = (status ?? '').toLowerCase()
  if (LOADED.has(s)) return 'loaded'
  if (LOADING.has(s)) return 'loading'
  if (FAILED.has(s)) return 'failed'
  return 'unloaded'
}

export function stateTone(state: SlotState): Tone {
  if (state === 'loaded') return 'ok'
  if (state === 'loading') return 'live'
  if (state === 'failed') return 'err'
  return 'idle'
}

/** The job a slot does. Utility jobs are features, never chat slots (global rule 13). */
export function slotJob(type: string | null, group: string | null): SlotJob {
  const t = `${type ?? ''} ${group ?? ''}`.toLowerCase()
  if (t.includes('embed')) return 'embed'
  if (t.includes('rerank')) return 'rerank'
  if (t.includes('transcri') || t.includes('asr') || t.includes('stt')) return 'stt'
  if (t.includes('tts') || t.includes('synth')) return 'tts'
  if (t.includes('image') || t.includes('img') || t.includes('comfy')) return 'image'
  return 'text'
}

export const isUtilityJob = (job: SlotJob): boolean => job === 'stt' || job === 'tts' || job === 'embed' || job === 'rerank'

/** The jobs a model can serve, from the capabilities the registry carries. */
export function modelJobs(capabilities: string[]): SlotJob[] {
  const caps = capabilities.map((c) => c.toLowerCase())
  const jobs = new Set<SlotJob>()
  if (caps.includes('chat') || caps.includes('coding') || caps.includes('tool-calling')) jobs.add('text')
  if (caps.includes('image')) jobs.add('image')
  if (caps.includes('transcription') || caps.includes('asr')) jobs.add('stt')
  if (caps.includes('tts')) jobs.add('tts')
  if (caps.includes('embed') || caps.includes('embeddings')) jobs.add('embed')
  if (caps.includes('rerank') || caps.includes('reranking')) jobs.add('rerank')
  return [...jobs]
}

/** The slot name rule (src/hal0/slots/naming.py:37). */
export const isValidSlotName = (name: string): boolean => /^[a-z0-9][a-z0-9_-]{0,31}$/.test(name)

/** The profile name rule (src/hal0/api/routes/profiles.py:65). */
export const isValidProfileName = (name: string): boolean => /^[a-z0-9][a-z0-9_-]{0,31}$/.test(name)

/** The engine of each runner family, from src/hal0/runners/__init__.py:129. */
const FAMILY_ENGINE: Record<string, string> = {
  standard: 'llama-server',
  cpu: 'llama-server',
  flm: 'flm',
  kokoro: 'kokoro',
  moonshine: 'moonshine',
  comfyui: 'comfyui',
  qwen3tts: 'qwen3tts',
  xdna: 'llama-server',
  cuda: 'llama-server',
  halogen: 'halogen',
}

/** The device of each runner family, from src/hal0/runners/__init__.py:129. */
const FAMILY_DEVICE: Record<string, string> = {
  standard: 'rocm',
  cpu: 'cpu',
  flm: 'npu',
  kokoro: 'cpu',
  moonshine: 'cpu',
  comfyui: 'rocm',
  qwen3tts: 'rocm',
  xdna: 'npu',
  cuda: 'cuda',
  halogen: 'rocm',
}

/** "gpu-vulkan" and "vulkan" name the same device. */
export function deviceKey(device: string | null): string {
  const d = (device ?? '').toLowerCase()
  if (d.startsWith('gpu-')) return d.slice(4)
  if (d.startsWith('device-')) return d.slice(7)
  return d
}

const MB = 1024 * 1024

/** The model behind a slot, whichever field carries it. */
function slotModel(o: Obj): string | null {
  return str(o.model) ?? str(o.model_id) ?? str(asList(o.models)[0]) ?? null
}

/** Why a slot failed, wherever the payload keeps it. */
function slotReason(o: Obj): string | null {
  const meta = asObj(o.metadata)
  return (
    str(o.error) ??
    str(o.last_error) ??
    str(o.failure_reason) ??
    str(meta.error) ??
    str(meta.failure_reason) ??
    str(meta.message) ??
    null
  )
}

/** The breaker view the manager stamps into slot metadata, or null when it is closed. */
function breakerView(o: Obj): BreakerView | null {
  const meta = asObj(o.metadata)
  const b = asObj(meta.breaker)
  const state = str(b.state)
  if (state !== 'backoff' && state !== 'parked' && state !== 'half-open') return null
  return { state, failures: num(b.failures) ?? 0, retryAfterS: num(b.retry_after_s) ?? 0, crashLine: str(meta.last_crash_line) }
}

/** The context window the slot launches with. */
function slotCtx(o: Obj): number | null {
  const tune = asObj(o.tune_effective)
  return num(tune.ctx_size) ?? num(asObj(o.metrics).ctx) ?? num(o.ctx_size) ?? null
}

/** Vision is a property of the model, never of the slot kind. */
function modelVision(o: Obj): boolean {
  const caps = strList(o.capabilities).map((c) => c.toLowerCase())
  if (caps.includes('vision') || caps.includes('multimodal')) return true
  return Boolean(str(o.mmproj_file))
}

function modelCtx(o: Obj): number | null {
  return num(asObj(o.metadata).context_length) ?? num(asObj(o.capability_flags).context_length) ?? null
}

const triState = (v: unknown): boolean | null => (typeof v === 'boolean' ? v : null)

function modelFacts(o: Obj): ModelFacts {
  return {
    tags: strList(o.tags),
    type: str(o.type),
    architecture: str(o.architecture),
    runsOn: Array.isArray(o.runs_on) ? strList(o.runs_on) : null,
    mtp: triState(o.mtp),
    jinja: triState(o.jinja),
    chatTemplate: str(o.chat_template),
    provider: str(o.provider),
    providerEffective: str(o.provider_effective),
    mmproj: str(o.mmproj),
    draft: str(o.draft),
    draftKind: str(o.draft_kind),
  }
}

/** The models of the box, with the slots that use them. */
/** The name a person reads: display_name, else the registry name; a file that is just `model.gguf` takes its folder's name. */
export function modelDisplayName(o: Obj, id: string): string {
  const named = str(o.display_name) ?? str(o.name) ?? id
  if (named !== 'model') return named
  const parts = (str(o.path) ?? '').split('/').filter(Boolean)
  return parts.length >= 2 ? parts[parts.length - 2] : named
}

/**
 * The name a person reads for the model a slot holds. The engine serves its one model under the
 * alias `model`; the registry row with that id knows the real name (its folder), so resolve through it (#4572).
 */
export function slotModelLabel(slot: unknown, registry: ModelRow[]): string {
  const model = slotModel(asObj(slot))
  if (model === null) return ''
  const row = registry.find((m) => m.id === model) ?? registry.find((m) => m.name === model || m.rawName === model)
  return row?.name ?? model
}

/** The models with the slots that hold them. A slot reports the model by id (or the alias `model`); both match. */
export function attachSlots(models: ModelRow[], slots: SlotRow[]): ModelRow[] {
  return models.map((m) => {
    const mine = slots.filter((s) => s.model !== null && (s.model === m.id || s.model === m.rawName))
    return { ...m, slots: mine.map((s) => s.name), loaded: mine.filter((s) => s.state === 'loaded').map((s) => s.name) }
  })
}

export function modelRows(models: unknown[], slots: SlotRow[] = []): ModelRow[] {
  const used = new Map<string, string[]>()
  const serving = new Map<string, string[]>()
  for (const s of slots) {
    if (!s.model) continue
    used.set(s.model, [...(used.get(s.model) ?? []), s.name])
    if (s.state === 'loaded') serving.set(s.model, [...(serving.get(s.model) ?? []), s.name])
  }
  return asList(models).filter((m) => str(asObj(m).origin) !== 'upstream').map((m) => {
    const o = asObj(m)
    const id = str(o.id) ?? ''
    const name = modelDisplayName(o, id)
    const upstream = false
    return {
      id,
      name,
      rawName: str(o.name) ?? id,
      source: upstream ? 'upstream' : 'box',
      bytes: num(o.size_bytes),
      ctx: modelCtx(o),
      created: num(o.created),
      params: num(o.params) ?? str(o.params),
      vision: modelVision(o),
      jobs: modelJobs(strList(o.capabilities)),
      slots: used.get(id) ?? used.get(name) ?? [],
      loaded: serving.get(id) ?? serving.get(name) ?? [],
      update: o.update_available === true,
      onBox: !upstream,
      pull: null,
      repo: str(o.hf_repo),
      path: str(o.path),
      suggestedProfile: str(o.suggested_profile),
      facts: modelFacts(o),
    }
  })
}

/** The catalog of models that can be pulled. */
export function catalogRows(catalogue: unknown, box: ModelRow[]): ModelRow[] {
  const payload = asObj(catalogue)
  const entries = asList(payload.pullable).length ? asList(payload.pullable) : asList(catalogue)
  const onBox = new Set(box.map((m) => m.id))
  return entries.map((e) => {
    const o = asObj(e)
    const id = str(o.id) ?? ''
    const sizeGb = num(o.size_gb)
    return {
      id,
      name: str(o.display_name) ?? str(o.name) ?? id,
      source: 'catalog',
      bytes: sizeGb === null ? null : Math.round(sizeGb * 1024 ** 3),
      ctx: num(o.context_length) ?? null,
      vision: Boolean(str(o.mmproj_file)),
      jobs: modelJobs(strList(o.capabilities)),
      slots: [],
      loaded: [],
      update: false,
      onBox: onBox.has(id),
      pull: null,
      repo: str(o.hf_repo),
    }
  })
}

/** The downloads running now. Terminal jobs are not listed. */
export function pullRows(pulls: unknown[]): PullRow[] {
  const TERMINAL = ['done', 'completed', 'cancelled', 'canceled', 'failed_download']
  return asList(pulls)
    .map((p) => {
      const o = asObj(p)
      const total = num(o.bytes_total) ?? 0
      const done = num(o.bytes_downloaded) ?? 0
      const raw = (str(o.state) ?? '').toLowerCase()
      const state: PullRow['state'] = raw === 'paused' ? 'paused' : raw === 'failed' || raw === 'error' ? 'failed' : 'running'
      return {
        id: str(o.model_id) ?? str(o.job_id) ?? '',
        name: str(o.model_id) ?? str(o.hf_repo) ?? '',
        percent: total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0,
        state,
        bytes: total > 0 ? total : null,
        ctx: null,
        reason: str(o.error),
        terminal: TERMINAL.includes(raw),
      }
    })
    .filter((p) => p.id !== '' && !p.terminal)
}

/** The mark of a model row: where it runs, or whether it fits. */
export function modelMark(row: ModelRow, freeBytes: number): { tone: Tone; tip: string } {
  if (row.source === 'catalog') {
    if (row.pull) return { tone: 'live', tip: COPY.state.downloading }
    if (row.onBox) return { tone: 'ok', tip: COPY.state.onBox }
    const fit = catalogFit(row, freeBytes)
    return { tone: fit.tone, tip: fit.tip }
  }
  if (row.loaded.length > 0) return { tone: 'ok', tip: `${COPY.state.loadedIn} ${row.loaded.join(', ')}` }
  if (row.slots.length > 0) return { tone: 'idle', tip: COPY.state.inSlotIdle }
  return { tone: 'idle', tip: COPY.state.noSlot }
}

/** Whether a catalog model fits the free memory of the box. */
export function catalogFit(row: ModelRow, freeBytes: number): { tone: Tone; tip: string } {
  const need = row.bytes ?? 0
  const say = fitSentence(need, freeBytes)
  if (need <= 0 || freeBytes <= 0) return { tone: need <= freeBytes ? 'ok' : 'err', tip: need <= freeBytes ? COPY.state.fits : COPY.state.tooBig }
  return { tone: say.tone ?? 'ok', tip: say.text }
}

/** The pinned slot that holds the memory engine's own models; it has its own area. */
export const MEMORY_SLOT = 'memory'

/** The `type` names `POST /api/slots` accepts (`model_meta.SLOT_TYPES`), by the job the form picks. */
export const SLOT_TYPE: Record<SlotJob, string> = {
  text: 'llm',
  image: 'image',
  stt: 'transcription',
  tts: 'tts',
  embed: 'embedding',
  rerank: 'reranking',
}

/** The memory engine's own slot: shown as one link row, not in the lists. */
export interface MemorySlot {
  state: SlotState
  bytes: number | null
}

export function memorySlot(slots: unknown[]): MemorySlot | null {
  const o = asList(slots).map(asObj).find((s) => str(s.name) === MEMORY_SLOT && s._synthetic !== true)
  if (!o) return null
  const [row] = slotRows([o], [], [], true)
  return { state: row?.state ?? 'unloaded', bytes: row?.memBytes ?? null }
}

/** A row the list shows: a real lifecycle slot, not a synthetic upstream and not the memory slot. */
function isModelHost(s: unknown): boolean {
  const o = asObj(s)
  return o._synthetic !== true && str(o.name) !== MEMORY_SLOT
}

/** The states in which a slot holds a model and can answer (src/hal0/slots/state.py, DISPATCHABLE_STATES). */
export const LOADED_STATES: ReadonlySet<string> = new Set(['ready', 'serving', 'idle'])

/**
 * The one slot count the shell and Activity both show: a slot is a real lifecycle slot, so no
 * synthetic upstream row and not the memory slot. `loaded` is how many of them hold a model.
 */
export function countSlots(slots: readonly unknown[], paused: readonly string[] = []): { loaded: number; total: number } {
  // A slot paused for a render is counted out of both numbers (#4571, decided 2026-12-09).
  const real = asList(slots as unknown[]).filter((s) => isModelHost(s) && !paused.includes(str(asObj(s).name) ?? ''))
  return { loaded: real.filter((s) => LOADED_STATES.has(str(asObj(s).state)?.toLowerCase() ?? '')).length, total: real.length }
}

/** The slot rows of one box. Agents give the callers column. */
export function slotRows(slots: unknown[], agents: Agent[] = [], models: ModelRow[] = [], includeMemory = false): SlotRow[] {
  const byModel = new Map(models.map((m) => [m.id, m]))
  const byName = new Map(models.map((m) => [m.name, m]))
  return asList(slots).filter((s) => isModelHost(s) || (includeMemory && asObj(s)._synthetic !== true)).map((s) => {
    const o = asObj(s)
    const name = str(o.name) ?? ''
    const job = slotJob(str(o.type), str(o.group))
    const model = slotModel(o)
    const modelRow = model === null ? null : byModel.get(model) ?? byName.get(model) ?? null
    const callers = agents.filter((a) => (a.grants?.slots ?? []).includes(name)).map((a) => a.name)
    const engine = str(o.provider) ?? str(o.runtime_family) ?? 'llama-server'
    const device = deviceKey(str(o.backend) ?? str(o.device))
    const memMb = num(o.mem_mb)
    return {
      name,
      kind: isUtilityJob(job) ? 'utility' : 'model',
      job,
      state: slotState(str(o.status) ?? str(o.state)),
      reason: slotReason(o),
      breaker: breakerView(o),
      model,
      modelName: modelRow?.name ?? model,
      vision: modelRow?.vision ?? false,
      ctx: slotCtx(o) ?? modelRow?.ctx ?? null,
      memBytes: memMb === null ? null : Math.round(memMb * MB),
      tokensPerS: num(asObj(o.metrics).tokens_per_sec) ?? num(asObj(o.metrics).toks) ?? null,
      liveAcceptance: num(asObj(asObj(o.metrics).spec).live_acceptance) ?? null,
      backend: backendLabel(engine, device),
      profile: str(o.profile),
      callers,
      address: `hal0/${name}`,
    }
  })
}

/** The two slot groups, one template. */
export function slotGroups(rows: SlotRow[]): { key: 'model' | 'utility'; label: string; rows: SlotRow[] }[] {
  return [
    { key: 'model', label: COPY.label.modelSlots, rows: rows.filter((r) => r.kind === 'model') },
    { key: 'utility', label: COPY.label.utilitySlots, rows: rows.filter((r) => r.kind === 'utility') },
  ]
}

/** The word of the state mark. The mark carries it; the row never spells it out. */
export function stateTip(row: SlotRow): string {
  const word = COPY.state[row.state]
  const chip = breakerChip(row.breaker)
  if (row.state === 'failed' && row.reason) return `${word}. ${row.reason}${chip ? ` ${chip.tooltip}` : ''}`
  if (chip && row.state === 'failed') return `${word}. ${chip.tooltip}`
  if (row.state === 'unloaded' && !row.model) return COPY.state.empty
  return word
}

/** Whether a model fits the free memory of the box; the replaced model is freed. */
export function fits(model: { bytes: number }, freeBytes: number, replacing: SlotRow | null): { ok: boolean; shortBytes: number } {
  const need = Math.max(0, model.bytes)
  const room = Math.max(0, freeBytes) + Math.max(0, replacing?.memBytes ?? 0)
  return { ok: need <= room, shortBytes: Math.max(0, need - room) }
}

/** The memory meter parts. They never add up to more than the box has. */
export function memoryParts(rows: SlotRow[], totalBytes: number): { key: string; value: number; tone: Tone; tip: string }[] {
  const total = Math.max(0, totalBytes)
  const held = rows.filter((r) => (r.memBytes ?? 0) > 0)
  const used = held.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  if (used <= total) {
    const parts = held.map((r) => ({ key: r.name, value: r.memBytes ?? 0, tone: 'live' as Tone, tip: `${r.name}: ${bytes(r.memBytes ?? 0)}` }))
    parts.push({ key: 'free', value: total - used, tone: 'idle' as Tone, tip: `${COPY.label.free}: ${bytes(total - used)}` })
    return parts
  }
  const scale = total / used
  return held.map((r) => ({ key: r.name, value: Math.round((r.memBytes ?? 0) * scale), tone: 'live' as Tone, tip: `${r.name}: ${bytes(r.memBytes ?? 0)}` }))
}

/** The download state of the catalog rows. */
export function applyPulls(catalog: ModelRow[], pulls: PullRow[]): ModelRow[] {
  const byId = new Map(pulls.map((p) => [p.id, p]))
  return catalog.map((row) => {
    const pull = byId.get(row.id)
    return pull ? { ...row, pull: { percent: pull.percent, state: pull.state } } : row
  })
}

/** The mark of a profile row: whether a slot launches with it right now. */
export function profileMark(profile: ProfileRow): { tone: Tone; tip: string } {
  if (profile.loaded.length > 0) return { tone: 'ok', tip: `${COPY.state.inUse}: ${profile.loaded.join(', ')}` }
  if (profile.slots.length > 0) return { tone: 'idle', tip: COPY.state.slotsUse }
  return { tone: 'idle', tip: COPY.state.unused }
}

/** The profiles of the box. */
export function profileRows(profiles: unknown[], slots: SlotRow[] = []): ProfileRow[] {
  return asList(profiles).map((p) => {
    const o = asObj(p)
    const name = str(o.name) ?? ''
    const engine = str(o.runtime_family) ?? 'llama-server'
    const runner = str(o.runner)
    const device = runner ? (FAMILY_DEVICE[runner] ?? deviceKey(runner)) : deviceKey(str(o.device))
    const flags = str(o.flags) ?? ''
    const parallel = /-np\s+(\d+)/.exec(flags)?.[1]
    return {
      name,
      builtIn: o.seed === true,
      description: str(o.intent) ?? '',
      flags,
      runner: runner ?? null,
      backend: backendLabel(engine, device),
      ctx: num(o.ctx_size),
      parallel: parallel === undefined ? null : Number(parallel),
      slots: slots.filter((s) => s.profile === name).map((s) => s.name),
      loaded: slots.filter((s) => s.profile === name && s.state === 'loaded').map((s) => s.name),
      edited: o.edited === true,
      defaultUpdated: o.default_updated === true,
      typed: typedFromProfile(o),
      shipped: o.default && typeof o.default === 'object' ? { ctx: num(asObj(o.default).ctx_size), flags: str(asObj(o.default).flags) ?? '' } : null,
    }
  })
}

/** The quick-tuning values a profile's flags and context give, for the placeholders. */
export function profileTune(flags: string, ctx: number | null): Record<string, number | string | null> {
  const int = (re: RegExp) => {
    const m = re.exec(flags)
    return m ? Number(m[1]) : null
  }
  const word = (re: RegExp) => re.exec(flags)?.[1] ?? null
  return {
    ctx_size: ctx,
    parallel: int(/(?:^|\s)(?:-np|--parallel)\s+(\d+)/),
    batch_size: int(/(?:^|\s)(?:-b|--batch-size)\s+(\d+)/),
    ubatch_size: int(/(?:^|\s)(?:-ub|--ubatch-size)\s+(\d+)/),
    kv_cache_type: word(/(?:^|\s)(?:-ctk|--cache-type-k)\s+(\S+)/),
    flash_attn: word(/(?:^|\s)(?:-fa|--flash-attn)\s+(\S+)/),
  }
}

/** The flags of a profile with another number of parallel requests. */
export function withParallel(flags: string, parallel: number | null): string {
  if (parallel === null) return flags
  if (/-np\s+\d+/.test(flags)) return flags.replace(/-np\s+\d+/, `-np ${parallel}`)
  return `${flags} -np ${parallel}`.trim()
}

/** The mark of a backend row: what is on the box and what the catalogue offers. */
export function backendMark(row: BackendRow): { tone: Tone; tip: string } {
  if (row.busy) return { tone: 'live', tip: COPY.state.updating }
  if (!row.installed) return { tone: 'idle', tip: COPY.state.notInstalled }
  if (row.update && row.next) return { tone: 'warn', tip: `${COPY.state.updateReady}: ${row.next}` }
  return { tone: 'ok', tip: COPY.state.upToDate }
}

function tagSize(image: Obj | undefined, build: string): number | null {
  for (const t of asList(image?.tags).map(asObj)) {
    if (str(t.tag) === build && typeof t.size_bytes === 'number') return t.size_bytes
  }
  return null
}

/** The backends of the box: one row per runner family. */
export function backendRows(images: unknown[], families: unknown[], slots: SlotRow[] = []): BackendRow[] {
  const imageRows = asList(images).map(asObj)
  const byId = new Map(imageRows.map((i) => [str(i.id) ?? '', i]))
  return asList(families).map((f) => {
    const o = asObj(f)
    const id = str(o.family) ?? str(o.id) ?? ''
    const image = byId.get(id)
    const ref = str(o.effective_ref) ?? str(image?.image) ?? ''
    // The route names the tag it launches; a digest never reaches the screen.
    const build = str(o.build) ?? (ref.includes('@') || !ref.includes(':') ? '–' : ref.slice(ref.lastIndexOf(':') + 1))
    const tags = asList(image?.tags).map((t) => str(asObj(t).tag)).filter((t): t is string => t !== null)
    const previous = tags.find((t) => t !== build) ?? null
    const engine = FAMILY_ENGINE[id] ?? (str(o.engine) === 'llama-server' ? 'llama-server' : (str(o.engine) ?? 'llama-server'))
    const familySlots = strList(o.slots)
    const lanes = strList(o.lanes)
    // The device a running slot reports wins over the family's first lane.
    const onSlot = slots.find((s) => familySlots.includes(s.name))
    const device = onSlot ? deviceKey(onSlot.backend.split('·').pop()?.trim() ?? onSlot.backend) : FAMILY_DEVICE[id] ?? deviceKey(lanes[0] ?? str(o.device))
    return {
      id,
      label: backendLabel(engine, device),
      kinds: lanes.map((l) => deviceKey(l).toUpperCase()).join(', '),
      build,
      image: ref,
      channel: 'stable',
      slots: familySlots.length ? familySlots : slots.filter((s) => s.backend === backendLabel(engine, device)).map((s) => s.name),
      installed: str(o.store_state) === 'present',
      update: o.update_available === true,
      next: str(asObj(o.newest_release).tag),
      previous,
      busy: false,
      device,
      sizeBytes: tagSize(image, build),
    }
  })
}

/** The upstream providers a slot can point at. */
export function providerRows(upstreams: unknown[], slots: SlotRow[] = []): ProviderRow[] {
  // A slot-backed upstream points at a local slot: it is not a provider. An agent-managed one is read-only.
  return asList(upstreams).filter((u) => str(asObj(u).kind) !== 'slot').map((u) => {
    const o = asObj(u)
    const name = str(o.name) ?? ''
    return {
      name,
      pinned: o.pinned === true || str(o.managed_by) !== null,
      description: str(o.description) ?? str(o.url) ?? '',
      connected: o.enabled !== false && str(o.kind) !== 'disabled',
      slots: slots.filter((s) => s.backend === name).map((s) => s.name),
      models: asList(o.models).map((m) => {
        if (typeof m === 'string') return { id: m, name: m, bytes: null, ctx: null }
        const mo = asObj(m)
        return {
          id: str(mo.id) ?? str(mo.model_id) ?? '',
          name: str(mo.name) ?? str(mo.id) ?? '',
          bytes: num(mo.size_bytes),
          ctx: num(asObj(mo.metadata).context_length),
        }
      }),
    }
  })
}

/** A context window as a short number: 32768 becomes 32k. */
export function ctxLabel(ctx: number | null): string {
  if (ctx === null || !Number.isFinite(ctx) || ctx <= 0) return '–'
  if (ctx >= 1_000_000) return `${Math.round(ctx / 100_000) / 10}M`
  if (ctx >= 1000) return `${Math.round(ctx / 1000)}k`
  return String(ctx)
}

/** Tokens per second as a short number. */
export function speedLabel(tps: number | null): string {
  if (tps === null || !Number.isFinite(tps) || tps <= 0) return '–'
  return `${Math.round(tps * 10) / 10}`
}
