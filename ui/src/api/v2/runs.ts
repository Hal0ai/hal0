// The run routes of the 2.0 contract: the tree, the approvals, and the actions a run answers to.
// The paths come from V2 (api/v2/endpoints.ts); the shapes come from api/v2/types.ts.
import { useCallback, useRef } from 'react'
import { useAreaMutation, useAreaQuery, type AreaQuery, type RefetchMs } from './index'
import { V2 } from './endpoints'
import type { ApprovalRequest, Run, RunTreeNode } from './types'

/** Exactly the fields the start route takes; it refuses any other (runs.py StartBody). */
export interface StartRunBody {
  agent: string
  task: string
  project?: string
  writes: boolean
  /** The finished run of the same agent whose conversation this message continues. */
  continues?: string
  /** One of the agent's granted slots to run on, instead of its default. */
  slot?: string
  /** Project-relative files the message names; needs a project. */
  files?: string[]
}

export const runTreeKey = (rootId: string) => ['run-tree', rootId] as const
export const runApprovalsKey = (rootId: string) => ['run-approvals', rootId] as const
export const runsKey = ['runs'] as const

/** The run and its children. */
export function useRunTree(rootId: string, opts: { refetchMs?: RefetchMs<RunTreeNode> } = {}): AreaQuery<RunTreeNode> {
  return useAreaQuery<RunTreeNode>(runTreeKey(rootId), V2.runTree(rootId), {
    enabled: Boolean(rootId),
    refetchMs: opts.refetchMs,
  })
}

/** The open questions of a run tree. */
export function useRunApprovals(rootId: string): AreaQuery<ApprovalRequest[]> {
  return useAreaQuery<ApprovalRequest[]>(runApprovalsKey(rootId), V2.runApprovals(rootId), { enabled: Boolean(rootId) })
}

/** Start a run. The body names the agent, the task and whether it writes. */
export function useStartRun() {
  return useAreaMutation<StartRunBody, Run>('POST', () => V2.runs, { invalidate: [runsKey] })
}

/** Send a message to a live run. */
export function useSteerRun(id: string) {
  return useAreaMutation<{ text: string }, unknown>('POST', () => V2.runSteer(id), { invalidate: [] })
}

/** Answer a question a live run asked. */
export function useAnswerRun(id: string) {
  return useAreaMutation<{ text: string }, unknown>('POST', () => V2.runAnswer(id), { invalidate: [] })
}

/** Stop a run. One request: a second stop is ignored, so a double click sends nothing twice. */
export function useStopRun(id: string): { stop(): Promise<void>; pending: boolean } {
  const mutation = useAreaMutation<void, unknown>('POST', () => V2.runStop(id), { invalidate: [runsKey] })
  const asked = useRef(false)
  const stop = useCallback(async (): Promise<void> => {
    if (asked.current) return
    asked.current = true
    try {
      await mutation.run(undefined)
    } catch (e) {
      asked.current = false
      throw e
    }
  }, [mutation])
  return { stop, pending: mutation.pending }
}
