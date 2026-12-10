// Types and hooks for the Image area. Shapes come from src/hal0/api/routes/comfyui.py
// (`/status`, `/render/cancel`, `/restart`, `/logs`); not yet checked against a live box.
import { useAreaMutation, useAreaQuery, type AreaMutation, type AreaQuery } from '../../api/v2'

export interface RenderProgress {
  model?: string
  step?: number
  total?: number
  node?: string
  elapsed_s?: number
}

export interface Arbiter {
  mode: string
  pinned: boolean
  saved_llm_slots: string[]
  switching: boolean
  image_jobs: number
  phase?: string | null
  /** The slots paused for a render; null outside image mode. src/hal0/slots/arbiter.py:1538 */
  unload_set?: string[] | null
}

export interface GateRefusal {
  at: number
  reason: string
}

export interface ComfyStatus {
  mode: 'generation' | 'inference' | null
  reachable: boolean
  engine: 'generating' | 'running' | 'starting' | 'stopped'
  container: { name: string; state: string }
  endpoint: string | null
  queue: { running: number; pending: number }
  progress: RenderProgress | null
  arbiter: Arbiter | null
  /** The GPU gate's state. src/hal0/api/routes/comfyui.py `_gate_state`; absent on an older backend. */
  gate?: { state: 'no_credential' | 'stale' | 'unknown' | 'current'; version_seen: string | null }
  /** The latest prompt the gate refused: epoch seconds and its reason. src/hal0/api/routes/comfyui.py `_gate_refusal_view`; absent on an older backend. */
  gate_refusal?: GateRefusal | null
  util?: number | null
  temp?: number | null
  clock?: number | null
}

export const STATUS_KEY = ['image', 'status']
export const LOGS_KEY = ['image', 'logs']

export const useStatus = (): AreaQuery<ComfyStatus> => useAreaQuery<ComfyStatus>(STATUS_KEY, '/api/comfyui/status', { refetchMs: 3000 })
export const useLogs = (tail = 60): AreaQuery<string[]> =>
  useAreaQuery<string[]>([...LOGS_KEY, tail], `/api/comfyui/logs?tail=${tail}`, {
    refetchMs: 5000,
    select: (raw) => ((raw as { lines?: string[] }).lines ?? []),
  })
export const useCancelRender = (): AreaMutation<void, unknown> => useAreaMutation<void>('POST', () => '/api/comfyui/render/cancel', { invalidate: [STATUS_KEY] })
export const useRestart = (): AreaMutation<void, unknown> => useAreaMutation<void>('POST', () => '/api/comfyui/restart', { invalidate: [STATUS_KEY, LOGS_KEY] })

/** The one state the page shows. The hand-over is a temporary state, never a mode. */
export type PageState = 'down' | 'starting' | 'idle' | 'rendering' | 'waiting'
export function pageState(s: ComfyStatus): PageState {
  if (s.engine === 'stopped' || (!s.reachable && s.engine !== 'starting')) return 'down'
  if (s.engine === 'starting') return 'starting'
  if (s.queue.running > 0 || s.engine === 'generating') return 'rendering'
  if (s.queue.pending > 0) return 'waiting'
  return 'idle'
}

/** A control's request, as the buttons call it. */
export type Action = () => PromiseLike<unknown>

export interface Fit {
  verdict: 'fits' | 'tight' | 'wont_fit'
  reason: string | null
  render_free_gb: number
  ram_free_gb: number
}
export interface InstallJob {
  job_id: string
  model_id: string
  state: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  bytes_downloaded: number
  bytes_total: number
  error: string | null
}
export interface CatalogModel {
  id: string
  label: string
  task: string
  api_renderable: boolean
  recommended: boolean
  approx_gb: number
  missing_gb: number
  state: 'none' | 'partial' | 'complete'
  sizes: string[]
  job: InstallJob | null
  fit: Fit | null
}
export interface Catalog {
  models: CatalogModel[]
  store: { free_gb: number | null; path: string }
  /** Whether this host can run an image engine at all; `reason` says why not. Absent on older engines. */
  engine?: { available: boolean; reason: string | null }
}
export interface DiskFile {
  subdir: string
  relpath: string
  size_gb?: number
}

export const MODELS_KEY = ['image', 'models']
export const FILES_KEY = ['image', 'files']

export const useCatalog = (busy: boolean): AreaQuery<Catalog> => useAreaQuery<Catalog>(MODELS_KEY, '/api/comfyui/models', { refetchMs: busy ? 2000 : undefined })
export const useFiles = (): AreaQuery<{ root: string; files: DiskFile[] }> => useAreaQuery(FILES_KEY, '/api/comfyui/files')
export const useInstall = (): AreaMutation<string, unknown> => useAreaMutation<string>('POST', (id) => `/api/comfyui/models/${encodeURIComponent(id)}/install`, { invalidate: [MODELS_KEY] })
export const useCancelInstall = (): AreaMutation<string, unknown> => useAreaMutation<string>('POST', (id) => `/api/comfyui/jobs/${encodeURIComponent(id)}/cancel`, { invalidate: [MODELS_KEY] })
export const useRemoveModel = (): AreaMutation<string, unknown> => useAreaMutation<string>('DELETE', (id) => `/api/comfyui/models/${encodeURIComponent(id)}`, { invalidate: [MODELS_KEY, FILES_KEY] })
export const useDeleteFile = (): AreaMutation<DiskFile, unknown> =>
  useAreaMutation<DiskFile>('DELETE', (f) => `/api/comfyui/files/${encodeURIComponent(f.subdir)}/${f.relpath.split('/').map(encodeURIComponent).join('/')}`, { invalidate: [FILES_KEY] })

/** The row's one state: an install wins, then fit, then what is on disk. */
export type ModelState = 'installing' | 'failed' | 'wont_fit' | 'installed' | 'partial' | 'empty'
export function modelState(m: CatalogModel): ModelState {
  if (m.job && (m.job.state === 'queued' || m.job.state === 'running')) return 'installing'
  if (m.job && m.job.state === 'failed') return 'failed'
  if (m.fit?.verdict === 'wont_fit') return 'wont_fit'
  if (m.state === 'complete') return 'installed'
  if (m.state === 'partial') return 'partial'
  return 'empty'
}

export interface GenerateBody {
  model: string
  prompt: string
  size: string
}
export interface GenerateOut {
  data: { url?: string }[]
}
export const useGenerate = (): AreaMutation<GenerateBody, GenerateOut> =>
  useAreaMutation<GenerateBody, GenerateOut>('POST', () => '/v1/images/generations', { invalidate: [STATUS_KEY, GALLERY_KEY], body: (b) => ({ ...b, response_format: 'url' }) })
export const useFit = (model: string, size: string): AreaQuery<{ fit: Fit | null; size: string | null }> =>
  useAreaQuery(['image', 'fit', model, size], `/api/comfyui/models/${encodeURIComponent(model)}/fit?size=${encodeURIComponent(size)}`, { enabled: model !== '' && size !== '' })

/** Models the Generate tab may offer: the route renders them through the image API. */
export const canGenerate = (m: CatalogModel): boolean => m.state === 'complete' && m.task === 'txt2img' && m.api_renderable

export type TaskGroup = 'image' | 'edit' | 'video' | 'upscale'
export const groupOf = (m: CatalogModel): TaskGroup => (m.task === 'txt2img' ? 'image' : m.task === 'img2img' ? 'edit' : m.task === 'upscale' ? 'upscale' : 'video')

export interface GalleryItem {
  name: string
  prompt: string
  model: string
  size: string
  seed: number | null
  steps: number | null
  created: number | string
  agent: string | null
  asker_kind: 'operator' | 'agent' | 'unknown' | string
  bytes: number
  url: string
}
export interface GalleryPage {
  items: GalleryItem[]
  total: number
  limit: number
  offset: number
}
export const GALLERY_KEY = ['image', 'gallery']
export const GALLERY_STEP = 24

export const useGallery = (model: string, agent: string, limit: number): AreaQuery<GalleryPage> => {
  const q = new URLSearchParams({ limit: String(limit), offset: '0' })
  if (model) q.set('model', model)
  if (agent) q.set('agent', agent)
  return useAreaQuery<GalleryPage>([...GALLERY_KEY, model, agent, limit], `/api/images?${q.toString()}`)
}
export const useDeleteImage = (): AreaMutation<string, unknown> => useAreaMutation<string>('DELETE', (name) => `/api/images/${encodeURIComponent(name)}`, { invalidate: [GALLERY_KEY] })

/** Who asked, as a person reads it: the agent's name, or You / Unknown. */
export const askerOf = (i: GalleryItem): 'you' | 'unknown' | string => (i.asker_kind === 'operator' ? 'you' : i.agent ? i.agent : 'unknown')
