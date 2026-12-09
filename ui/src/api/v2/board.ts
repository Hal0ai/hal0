import { useCallback, useRef, useState } from 'react'
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { Hal0Error, api } from '../client'
import { areaKey } from './index'

// The Operator Board is the Hermes kanban, reached through the hal0 proxy (src/hal0/api/routes/board.py).
// Shapes read from the plugin at the pinned Hermes (plugins/kanban/dashboard/plugin_api.py) and
// checked against a live box. The whole prefix is one admin rule (security/exposure.py:453).
const enc = encodeURIComponent

export const BOARD = {
  boards: '/api/board/boards',
  board: '/api/board/board',
  switchTo: (slug: string) => `/api/board/boards/${enc(slug)}/switch`,
  boardOne: (slug: string) => `/api/board/boards/${enc(slug)}`,
  tasks: '/api/board/tasks',
  task: (id: string) => `/api/board/tasks/${enc(id)}`,
  comments: (id: string) => `/api/board/tasks/${enc(id)}/comments`,
  log: (id: string) => `/api/board/tasks/${enc(id)}/log`,
  reassign: (id: string) => `/api/board/tasks/${enc(id)}/reassign`,
  reclaim: (id: string) => `/api/board/tasks/${enc(id)}/reclaim`,
  specify: (id: string) => `/api/board/tasks/${enc(id)}/specify`,
  decompose: (id: string) => `/api/board/tasks/${enc(id)}/decompose`,
  bulk: '/api/board/tasks/bulk',
  links: '/api/board/links',
  assignees: '/api/board/assignees',
  workers: '/api/board/workers/active',
  run: (id: string | number) => `/api/board/runs/${enc(String(id))}`,
  config: '/api/board/config',
  orchestration: '/api/board/orchestration',
  profiles: '/api/board/profiles',
  events: '/api/board/events',
} as const

/** The plugin's workflow columns in board order (kanban_workflow.DEFAULT_WORKFLOW). */
export const COLUMNS = ['triage', 'todo', 'scheduled', 'ready', 'running', 'blocked', 'review', 'done'] as const
export type Status = (typeof COLUMNS)[number]

export interface BoardTask {
  id: string
  title: string
  body?: string | null
  status: string
  assignee?: string | null
  priority?: number | null
  tenant?: string | null
  created_by?: string | null
  created_at?: number | null
  started_at?: number | null
  completed_at?: number | null
  result?: string | null
  block_reason?: string | null
  comment_count?: number
  link_counts?: { parents?: number; children?: number }
  progress?: { done?: number; total?: number } | null
  warnings?: unknown
  latest_summary?: string | null
  current_run_started_at?: number | null
}

export interface BoardColumn {
  name: string
  tasks: BoardTask[]
}

export interface BoardData {
  columns: BoardColumn[]
  tenants: string[]
  assignees: string[]
  latest_event_id: number
  now: number
}

export interface BoardInfo {
  slug: string
  name: string
  description?: string
  icon?: string
  color?: string
  is_current?: boolean
  archived?: boolean
  total?: number
  counts?: Record<string, number>
  project_name?: string | null
  default_workdir?: string | null
}

export interface BoardList {
  boards: BoardInfo[]
  current: string
}

export interface TaskComment {
  id?: number
  author?: string | null
  body: string
  created_at?: number | null
}

export interface TaskRun {
  id: number
  status?: string | null
  state?: string | null
  profile?: string | null
  outcome?: string | null
  summary?: string | null
  error?: string | null
  started_at?: number | null
  ended_at?: number | null
}

export interface TaskDetail {
  task: BoardTask
  comments?: TaskComment[]
  events?: unknown[]
  links?: { parents?: string[]; children?: string[] }
  runs?: TaskRun[]
}

export interface TaskLog {
  task_id?: string
  path?: string | null
  exists?: boolean
  size_bytes?: number
  content?: string
  truncated?: boolean
}

export interface ActiveWorker {
  task_id?: string
  title?: string
  profile?: string | null
  run_id?: number | null
  started_at?: number | null
  [k: string]: unknown
}

/** What the page draws instead of the board. Codes: hal0.board.client (BoardNotInstalled, BoardNoToken, BoardUnreachable). */
export type BoardFault = 'not_installed' | 'no_token' | 'unreachable' | 'error'

export function faultOf(e: unknown): BoardFault {
  if (e instanceof Hal0Error) {
    if (e.code === 'board.not_installed') return 'not_installed'
    if (e.code === 'board.no_token') return 'no_token'
    if (e.code === 'board.unreachable') return 'unreachable'
  }
  return 'error'
}

export type BoardRead<T> =
  | { status: 'loading' }
  | { status: 'ok'; data: T }
  | { status: 'fault'; fault: BoardFault; message: string; retry(): void; stale?: T; gone: boolean }

export const boardKey = (board?: string | null, archived = false) => (archived ? (['board', board ?? '', 'archived'] as const) : (['board', board ?? ''] as const))
export const boardsKey = ['boards'] as const
/** Drop a task's detail and log reads from the cache (the task is gone). */
export const forgetTask = (qc: QueryClient, id: string): void => {
  qc.removeQueries({ predicate: (q) => (q.queryKey[0] === 'board-task' || q.queryKey[0] === 'board-log') && q.queryKey[2] === id })
}

export const taskKey = (id: string, board?: string | null) => ['board-task', board ?? '', id] as const
export const logKey = (id: string, board?: string | null) => ['board-log', board ?? '', id] as const
export const workersKey = (board?: string | null) => ['board-workers', board ?? ''] as const
export const configKey = ['board-config'] as const

export const withBoard = (path: string, board?: string | null, extra: Record<string, string> = {}): string => {
  const q = new URLSearchParams(extra)
  if (board) q.set('board', board)
  const s = q.toString()
  return s ? `${path}?${s}` : path
}

/** A read that keeps its last good answer, so a dropped link shows "reconnecting" over the board and not a blank page. */
export function useBoardRead<T>(key: readonly unknown[], path: string, opts: { refetchMs?: number; enabled?: boolean; pick?: (raw: unknown) => T } = {}): BoardRead<T> {
  const q = useQuery<T, Error>({
    queryKey: areaKey(key),
    queryFn: async () => {
      const raw = await api<unknown>(path)
      return (opts.pick ? opts.pick(raw) : raw) as T
    },
    refetchInterval: opts.refetchMs,
    enabled: opts.enabled ?? true,
    retry: false,
  })
  if (q.isError) {
    return { status: 'fault', fault: faultOf(q.error), message: q.error.message, retry: () => void q.refetch(), stale: q.data, gone: q.error instanceof Hal0Error && q.error.status === 404 }
  }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

const POLL_MS = 5000

export function useBoards(): BoardRead<BoardList> {
  return useBoardRead<BoardList>(boardsKey, BOARD.boards, { refetchMs: POLL_MS * 4 })
}

export function useBoard(board?: string | null, enabled = true, archived = false): BoardRead<BoardData> {
  return useBoardRead<BoardData>(boardKey(board, archived), withBoard(BOARD.board, board, archived ? { include_archived: 'true' } : {}), { refetchMs: enabled ? POLL_MS : undefined, enabled })
}

/** The writes below invalidate every board read, so a card moves as soon as the proxy answers. */
const ALL_BOARD = ['board', 'boards', 'board-task', 'board-log', 'board-workers', 'board-orchestration', 'board-profiles', 'board-config']

/** Refetch every board read. Keys carry the board slug and an id after their name, so match on the name alone. */
export const isBoardQuery = (key: readonly unknown[]): boolean => typeof key[0] === 'string' && ALL_BOARD.includes(key[0])

/** Run one write and keep its error text for a modal to show. */
export function useBoardAction() {
  const qc = useQueryClient()
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const run = useCallback(
    async (method: 'POST' | 'PATCH' | 'PUT' | 'DELETE', path: string, body?: unknown): Promise<unknown | undefined> => {
      setPending(true)
      setError(null)
      try {
        const out = await api<unknown>(path, { method, body: body as Record<string, unknown> | undefined })
        await qc.invalidateQueries({ predicate: (q) => isBoardQuery(q.queryKey) })
        return out ?? {}
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
        return undefined
      } finally {
        setPending(false)
      }
    },
    [qc],
  )
  return { run, pending, error, clear: () => setError(null) }
}
