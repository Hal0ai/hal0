// The merge gate of a run: what it says, and the three answers the operator gives.
import { useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { areaKey, useAreaMutation, useAreaQuery, type AreaQuery } from './index'
import { V2 } from './endpoints'
import type { MergeView } from './types'

export const runMergeKey = (runId: string) => ['run-merge', runId] as const

/** The gate's stored view has no file list yet (the backend does not give per-file diffs). */
const toMergeView = (raw: unknown): MergeView => {
  const v = raw as MergeView
  return v.state === 'needs-operator' ? { ...v, files: v.files ?? [] } : v
}

/** What the merge gate says about a run. The route is the project's, so it waits for the slug. */
export function useRunMerge(runId: string, slug: string | null | undefined): AreaQuery<MergeView> {
  return useAreaQuery<MergeView>(runMergeKey(runId), V2.runMerge(slug ?? '', runId), {
    enabled: Boolean(slug && runId),
    select: toMergeView,
  })
}

export interface MergeActions {
  merge(): Promise<void>
  decline(): Promise<void>
  undo(): Promise<void>
  pending: boolean
  error: string | null
}

/**
 * The three answers of the merge gate. One request at a time: a double click sends
 * nothing twice, and the merge view is read again after every answer.
 */
export function useMergeActions(
  runId: string,
  slug: string | null | undefined,
  target: string,
  view: MergeView | null | undefined,
): MergeActions {
  const qc = useQueryClient()
  const key = runMergeKey(runId)
  const project = slug ?? ''
  const merge = useAreaMutation<{ target: string }, unknown>('POST', () => V2.runMergeDo(project, runId), { invalidate: [key] })
  const decline = useAreaMutation<void, unknown>('POST', () => V2.runMergeDecline(project, runId), { invalidate: [key] })
  const undo = useAreaMutation<{ undo_tag: string }, unknown>('POST', () => V2.runMergeUndo(project), { invalidate: [] })
  const inflight = useRef<Promise<unknown> | null>(null)

  const once = async (run: () => Promise<unknown>): Promise<void> => {
    if (inflight.current) {
      await inflight.current
      return
    }
    const p = run()
      .then(() => undefined)
      .finally(() => {
        inflight.current = null
      })
    inflight.current = p
    await p
  }

  return {
    merge: () => once(() => merge.run({ target })),
    decline: () => once(() => decline.run(undefined)),
    // The backend does not rewrite the stored view when a merge is undone, so the page records the answer itself.
    undo: () =>
      once(async () => {
        await undo.run({ undo_tag: view?.state === 'merged' ? view.undo_tag : '' })
        qc.setQueryData(areaKey(key), { state: 'undone' } satisfies MergeView)
      }),
    pending: merge.pending || decline.pending || undo.pending,
    error: merge.error ?? decline.error ?? undo.error,
  }
}
