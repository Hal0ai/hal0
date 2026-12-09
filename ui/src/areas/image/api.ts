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
