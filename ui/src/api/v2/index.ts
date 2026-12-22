import { useCallback, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient, type QueryKey } from '@tanstack/react-query'
import { COPY } from '../../app/copy'
import { useAuthChallengeStore } from '../../stores/useAuthChallengeStore'
import { promptForRefusedAction } from '../../lib/queryClient'
import { Hal0Error, api, isSignedOut } from '../client'

export * from './endpoints'
export { useLogout } from '../hooks/useAuthActions'
export type * from './types'

export type AreaQuery<T> =
  | { status: 'loading' }
  | { status: 'ok'; data: T }
  | { status: 'unavailable'; reason: string; retry(): void }

const NOT_BUILT = String(COPY.text.notBuilt)

/** The codes a memory route answers when the engine behind it is not on the box (memory_admin.py, memory2.py). */
const NO_ENGINE = new Set(['memory.engine_unsupported', 'memory.unavailable'])

/** Why a read is unavailable: no memory engine on the box, a route that has not landed (404), or the error's own text. */
export function reasonFor(e: unknown): string {
  if (e instanceof Hal0Error && NO_ENGINE.has(e.code)) return String(COPY.text.noMemoryEngine)
  if (isSignedOut(e)) return String(COPY.text.signInToSee)
  if (e instanceof Hal0Error && e.status === 404) return NOT_BUILT
  return e instanceof Error && e.message ? e.message : NOT_BUILT
}

/** The routes that answer a list inside an object. One entry per route: the key the list sits under. */
const ENVELOPES: { match: RegExp; key: string }[] = [
  { match: /^\/api\/identity\/agents$/, key: 'agents' },
  { match: /^\/api\/identity\/agents\/[^/]+\/installs$/, key: 'installs' },
  { match: /^\/api\/projects$/, key: 'projects' },
  { match: /^\/api\/runs$/, key: 'runs' },
  { match: /^\/api\/chat\/sessions$/, key: 'sessions' },
  { match: /^\/api\/runs\/[^/]+\/approvals$/, key: 'approvals' },
]

/** The list of a route that wraps it. A shape the route should not answer is an error, so only that part is unavailable. */
export function unwrapRoute(path: string, raw: unknown): unknown {
  const hit = ENVELOPES.find((e) => e.match.test(path.split('?')[0]))
  if (!hit) return raw
  const inner = (raw as Record<string, unknown> | null)?.[hit.key]
  if (!Array.isArray(inner)) throw new Error(String(COPY.text.notBuilt))
  return inner
}

/**
 * Where an area query lives in the cache. The plain hooks under `api/hooks`
 * keep their own, already-shaped rows under keys such as `['models']`; an area
 * query for the same route stores the route's answer as the area reads it. The
 * marker keeps the two apart while a prefix invalidation of `['models']` still
 * refreshes both.
 */
const AREA_MARK = { shape: 'area' } as const
export const areaKey = (key: QueryKey): QueryKey => [...key, AREA_MARK]

export type RefetchMs<T> = number | ((data: T | undefined) => number | false)

export function useAreaQuery<T>(key: QueryKey, path: string, opts: { refetchMs?: RefetchMs<T>; enabled?: boolean; select?: (raw: unknown) => T } = {}): AreaQuery<T> {
  const refetch = opts.refetchMs
  const q = useQuery<T, Error>({
    queryKey: areaKey(key),
    // A refused read never opens the sign-in dialog (a poll is not the operator's action): the area
    // shows Unavailable, and the front door re-reads posture when a session is lost.
    queryFn: async () => {
      const raw = await api<unknown>(path)
      const body = opts.select ? raw : unwrapRoute(path, raw)
      return (opts.select ? opts.select(raw) : body) as T
    },
    refetchInterval: typeof refetch === 'function' ? (query) => refetch(query.state.data) : refetch,
    enabled: opts.enabled ?? true,
    retry: false,
  })
  // The button of a refused read signs in (only a click opens the dialog); the read is retried by the sign-in itself.
  if (q.isError) return { status: 'unavailable', reason: reasonFor(q.error), retry: isSignedOut(q.error) ? () => useAuthChallengeStore.getState().prompt() : () => void q.refetch() }
  if (q.data === undefined) return { status: 'loading' }
  return { status: 'ok', data: q.data }
}

export interface AreaMutation<TBody, TOut> {
  run(body: TBody): Promise<TOut>
  pending: boolean
  error: string | null
}

/** One request at a time: `run` while pending returns the in-flight promise. No optimistic cache write. */
export function useAreaMutation<TBody, TOut = unknown>(
  method: 'POST' | 'PATCH' | 'PUT' | 'DELETE',
  path: (body: TBody) => string,
  /** `body` picks what goes on the wire when the route takes less than the whole request (a path key stays out). */
  opts: { invalidate: QueryKey[]; body?: (body: TBody) => unknown },
): AreaMutation<TBody, TOut> {
  const qc = useQueryClient()
  // A repeat of a request still running shares its answer (a double click); a different one is always sent.
  const inflight = useRef(new Map<string, Promise<TOut>>())
  const [error, setError] = useState<string | null>(null)
  const m = useMutation<TOut, Error, TBody>({
    mutationFn: async (body) => (await api<TOut>(path(body), { method, body: (opts.body ? opts.body(body) : body) as Record<string, unknown> })) as TOut,
  })
  const { mutateAsync } = m
  const invalidate = opts.invalidate
  const run = useCallback(
    (body: TBody): Promise<TOut> => {
      const same = JSON.stringify(body) ?? ''
      const running = inflight.current.get(same)
      if (running) return running
      setError(null)
      const p = mutateAsync(body)
        .then(async (out) => {
          await Promise.all(invalidate.map((k) => qc.invalidateQueries({ queryKey: k })))
          return out
        })
        .catch((e: unknown) => {
          promptForRefusedAction(e)
          setError(e instanceof Error ? e.message : String(e))
          throw e
        })
        .finally(() => {
          inflight.current.delete(same)
        })
      inflight.current.set(same, p)
      return p
    },
    [mutateAsync, invalidate, qc],
  )
  return { run, pending: m.isPending, error }
}
