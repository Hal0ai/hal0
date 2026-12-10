import { useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import { useAreaQuery } from '../../api/v2'
import { runApprovalsKey } from '../../api/v2/runs'
import type { ApprovalRequest } from '../../api/v2/types'

const POLL_MS = 2000

/**
 * While `on`, answer every pending approval of the run with approve, through the same operator
 * route the card's button uses. Nothing is answered while it is off, and an approval is tried once.
 */
export function useAutoApprove(runId: string | null, on: boolean): void {
  // The list is not pushed to the page, so while the switch is on it is asked for every two seconds.
  const approvals = useAreaQuery<ApprovalRequest[]>(runApprovalsKey(runId ?? ''), V2.runApprovals(runId ?? ''), { enabled: on && Boolean(runId), refetchMs: on ? POLL_MS : undefined })
  const qc = useQueryClient()
  const tried = useRef(new Set<string>())
  useEffect(() => {
    if (!on || !runId || approvals.status !== 'ok') return
    const todo = approvals.data.filter((a) => a.state === 'pending' && !tried.current.has(a.id))
    if (todo.length === 0) return
    for (const a of todo) tried.current.add(a.id)
    void Promise.allSettled(todo.map((a) => api(V2.approvalDecide(a.id), { method: 'POST', body: { choice: 'approve', auto: true } }))).then(() => qc.invalidateQueries({ queryKey: runApprovalsKey(runId) }))
  }, [on, runId, approvals, qc])
}
