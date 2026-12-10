import { useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import { useAreaQuery } from '../../api/v2'
import { runApprovalsKey } from '../../api/v2/runs'
import { ENDPOINTS } from '../../api/endpoints'
import { noteDecision } from '../../api/hooks/approvalOutcomes'
import type { ApprovalEntry } from '../../api/hooks/useAgents'
import type { ApprovalRequest } from '../../api/v2/types'

const POLL_MS = 2000

/**
 * While `on`, answer every pending approval of the run with approve, through the same operator
 * route the card's button uses. Nothing is answered while it is off, and an approval is tried once.
 *
 * The same goes for hal0's own queue (a gated hal0 tool call such as a slot restart), which the run's list
 * does not hold. A queue item names only who asked (`agent:<name>`), not the run or chat, so the match is
 * the run's agent plus "not already waiting when the switch went on": the first read after the switch goes
 * on is taken as the items to leave alone. Another chat with the same agent shares that reach.
 */
export function useAutoApprove(runId: string | null, on: boolean, agent?: string): void {
  // The list is not pushed to the page, so while the switch is on it is asked for every two seconds.
  const approvals = useAreaQuery<ApprovalRequest[]>(runApprovalsKey(runId ?? ''), V2.runApprovals(runId ?? ''), { enabled: on && Boolean(runId), refetchMs: on ? POLL_MS : undefined })
  useAutoApproveQueue(agent, on)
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

/** Queue items the chat's agent raised after the switch went on, answered with approve once each. */
function useAutoApproveQueue(agent: string | undefined, on: boolean): void {
  const qc = useQueryClient()
  const queue = useAreaQuery<{ approvals: ApprovalEntry[] } | ApprovalEntry[]>(['chat', 'queue-approvals'], ENDPOINTS.agentApprovals, { enabled: on && Boolean(agent), refetchMs: on ? POLL_MS : undefined })
  const tried = useRef(new Set<string>())
  const before = useRef<Set<string> | null>(null)
  useEffect(() => {
    if (!on) before.current = null
  }, [on])
  useEffect(() => {
    if (!on || !agent || queue.status !== 'ok') return
    const list = Array.isArray(queue.data) ? queue.data : queue.data.approvals ?? []
    const pending = list.filter((a) => a.state === undefined || a.state === 'pending')
    if (before.current === null) {
      before.current = new Set(pending.map((a) => a.id))
      return
    }
    const todo = pending.filter((a) => a.client_id === `agent:${agent}` && !before.current?.has(a.id) && !tried.current.has(a.id))
    if (todo.length === 0) return
    for (const a of todo) tried.current.add(a.id)
    void Promise.allSettled(
      todo.map(async (a) => noteDecision(a, await api(ENDPOINTS.agentApprovalApprove(a.id), { method: 'POST', body: { choice: 'approve', auto: true } }))),
    ).then(() => qc.invalidateQueries({ queryKey: ['agents', 'approvals'] }))
  }, [on, agent, queue, qc])
}
