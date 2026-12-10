// Memory Operations: the engine's queue of work (#4648).
//
// The rows are the engine's own operations list, read through the passthrough in
// src/hal0/api/routes/memory_admin.py:1166 (one bank at a time, newest first). The cause of a
// stalled queue comes from GET /api/memory/health (src/hal0/api/routes/memory_health.py:82).
// Retry and discard are the passthrough's per-operation routes (memory_admin.py:1186 and :1180).
import { useCallback, useEffect, useRef } from 'react'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../client'
import { BANKS_KEY } from './memory'

const enc = encodeURIComponent

export const OPS = {
  /** One bank's operations. src/hal0/api/routes/memory_admin.py:1166 */
  list: (bank: string) => `/api/memory/banks/${enc(bank)}/operations`,
  /** Queue one failed operation again. src/hal0/api/routes/memory_admin.py:1186 */
  retry: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/operations/${enc(id)}/retry`,
  /** Remove a failed, cancelled or finished record. The bare DELETE is the engine's cancel and 409s on a failed row. src/hal0/api/routes/memory_admin.py:1180 */
  discard: (bank: string, id: string) => `/api/memory/banks/${enc(bank)}/operations/${enc(id)}/delete`,
  /** The queue figures and the step that has to be fixed first. */
  health: '/api/memory/health',
} as const

/** One row of the engine's operations list. Every field but the id may be missing on an older engine. */
export interface BankOperation {
  id: string
  task_type?: string
  operation_type?: string
  status?: string
  created_at?: string
  updated_at?: string | null
  error_message?: string | null
  retry_count?: number
  next_retry_at?: string | null
  document_id?: string | null
  mental_model_id?: string | null
  filename?: string | null
}

/** The engine's envelope: `{bank_id, total, limit, offset, operations}`. */
export interface BankOperations {
  bank_id?: string
  total?: number
  limit?: number
  offset?: number
  operations: BankOperation[]
}

/** The engine's largest page. */
const ENGINE_PAGE = 100
const IN_FLIGHT = new Set(['pending', 'processing'])
/** How long the server reuses one health answer. */
const HEALTH_CACHE_MS = 10_000

export const OPS_KEY = ['memory', 'ops'] as const
export const OPS_HEALTH_KEY = [...OPS_KEY, 'health'] as const

/** The health answer as it came; `ops-pure.readQueueHealth` reads it. */
export function useQueueHealth() {
  return useQuery<unknown>({
    queryKey: OPS_HEALTH_KEY,
    queryFn: () => api<unknown>(OPS.health),
    staleTime: 10_000,
    refetchInterval: 30_000,
    retry: 1,
  })
}

/** The list asks the engine to leave a split batch's parent row out, so a row is one piece of work. */
function listUrl(bank: string, status: string | undefined, limit: number, offset: number): string {
  const query = new URLSearchParams()
  if (status) query.set('status', status)
  query.set('limit', String(limit))
  query.set('offset', String(offset))
  query.set('exclude_parents', 'true')
  return `${OPS.list(bank)}?${query.toString()}`
}

/** One bank's answer, as the list reads it. */
export interface OperationListEntry {
  bankId: string
  operations: BankOperation[]
  /** How many rows the bank has in this status; null when the engine did not say. */
  total: number | null
  isLoading: boolean
  isError: boolean
  error: unknown
}

export interface OperationListsOptions {
  /** The engine's status value; leave out for every status. */
  status?: string
  limit: number
  offset?: number
  enabled?: boolean
}

/**
 * One page of operations from each of `bankIds`, newest first. One bank is re-read every few
 * seconds while it has work in flight; several banks at once are re-read slowly.
 */
export function useOperationLists(bankIds: string[], { status, limit, offset = 0, enabled = true }: OperationListsOptions): { entries: OperationListEntry[]; refetch: () => void } {
  const statusKey = status ?? 'all'
  const single = bankIds.length === 1
  const results = useQueries({
    queries: bankIds.map((bank) => ({
      queryKey: [...OPS_KEY, 'list', bank, statusKey, { limit, offset }] as const,
      queryFn: () => api<BankOperations>(listUrl(bank, status, limit, offset)),
      enabled,
      staleTime: 3_000,
      retry: false,
      // Keep the page on screen while the next one loads, but never show one bank's rows, or one status's, under another's name.
      placeholderData: (previous: BankOperations | undefined, previousQuery: { queryKey: readonly unknown[] } | undefined) =>
        previousQuery && previousQuery.queryKey[3] === bank && previousQuery.queryKey[4] === statusKey ? previous : undefined,
      refetchInterval: (query: { state: { data?: BankOperations } }) => {
        if (!single) return 30_000
        const rows = query.state.data?.operations ?? []
        return rows.some((op) => IN_FLIGHT.has(String(op.status))) ? 5_000 : 20_000
      },
    })),
  })
  const entries = bankIds.map((bankId, at): OperationListEntry => {
    const result = results[at]
    const data = result?.data
    return {
      bankId,
      operations: Array.isArray(data?.operations) ? data.operations : [],
      total: typeof data?.total === 'number' ? data.total : null,
      isLoading: data === undefined && !result?.isError,
      isError: !!result?.isError && data === undefined,
      error: result?.error ?? null,
    }
  })
  return {
    entries,
    refetch: () => {
      for (const result of results) void result.refetch()
    },
  }
}

export interface BulkTarget {
  bank: string
  id: string
}

/** The failed operations of `bankIds`, read to the end or to `cap`. `more` says the cap was reached with failed operations unread. */
export async function collectFailed(bankIds: string[], cap: number): Promise<{ targets: BulkTarget[]; more: boolean }> {
  const targets: BulkTarget[] = []
  for (const bank of bankIds) {
    let offset = 0
    for (;;) {
      const page = await api<BankOperations>(listUrl(bank, 'failed', ENGINE_PAGE, offset))
      const rows: BankOperation[] = Array.isArray(page?.operations) ? page.operations : []
      for (const op of rows) {
        if (!op?.id || op.status !== 'failed') continue
        if (targets.length >= cap) return { targets, more: true }
        targets.push({ bank, id: op.id })
      }
      offset += rows.length
      const total = typeof page?.total === 'number' ? page.total : null
      if (rows.length < ENGINE_PAGE || (total !== null && offset >= total)) break
    }
  }
  return { targets, more: false }
}

export function retryOperation(bank: string, id: string): Promise<unknown> {
  return api(OPS.retry(bank, id), { method: 'POST', body: {} })
}

export function discardOperation(bank: string, id: string): Promise<unknown> {
  return api(OPS.discard(bank, id), { method: 'DELETE' })
}

/**
 * Re-read what an action changed: the lists, the banks' figures and the health answer. The server
 * may hand back the health answer it already had for up to ten seconds, so that one is asked for a
 * second time once it has aged out.
 */
export function useQueueRefresh(): () => void {
  const qc = useQueryClient()
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current)
    },
    [],
  )
  return useCallback(() => {
    void qc.invalidateQueries({ queryKey: OPS_KEY })
    void qc.invalidateQueries({ queryKey: BANKS_KEY })
    if (timer.current) clearTimeout(timer.current)
    timer.current = setTimeout(() => {
      void qc.invalidateQueries({ queryKey: OPS_HEALTH_KEY })
    }, HEALTH_CACHE_MS + 1_000)
  }, [qc])
}
