// The merge gate of a run: what it says, and the three answers the operator gives.
import { useRef } from 'react'
import { useAreaMutation, useAreaQuery, type AreaQuery } from './index'
import { V2 } from './endpoints'
import type { MergeView } from './types'

export const runMergeKey = (runId: string) => ['run-merge', runId] as const

/** What the merge gate says about a run. */
export function useRunMerge(runId: string): AreaQuery<MergeView> {
  return useAreaQuery<MergeView>(runMergeKey(runId), V2.runMerge(runId))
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
export function useMergeActions(runId: string): MergeActions {
  const merge = useAreaMutation<void, MergeView>('POST', () => V2.runMergeDo(runId), { invalidate: [runMergeKey(runId)] })
  const decline = useAreaMutation<void, MergeView>('POST', () => V2.runMergeDecline(runId), { invalidate: [runMergeKey(runId)] })
  const undo = useAreaMutation<void, MergeView>('POST', () => V2.runMergeUndo(runId), { invalidate: [runMergeKey(runId)] })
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
    merge: () => once(() => merge.run(undefined)),
    decline: () => once(() => decline.run(undefined)),
    undo: () => once(() => undo.run(undefined)),
    pending: merge.pending || decline.pending || undo.pending,
    error: merge.error ?? decline.error ?? undo.error,
  }
}
