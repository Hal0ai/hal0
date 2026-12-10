import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import { useAreaQuery } from '../../api/v2'
import { runApprovalsKey } from '../../api/v2/runs'
import { ENDPOINTS } from '../../api/endpoints'
import type { ApprovalEntry } from '../../api/hooks/useAgents'
import type { ApprovalRequest } from '../../api/v2/types'

const POLL_MS = 2000

/**
 * While `on`, answer every pending approval of the run with approve, through the same operator
 * route the card's button uses. Nothing is answered while it is off, and an approval is tried once.
 *
 * The same goes for hal0's own queue (a gated hal0 tool call such as a slot restart), which the run's list
 * does not hold. Each queue item names the Hermes session it was made in, and only items of this chat's
 * session are answered, and only when the key's client id is this chat's agent too (the session header is
 * the agent's own claim, the client id is not), so a message from another chat, a delegated run or a messaging platform is not
 * approved by this switch. Items already waiting when the switch went on are left alone.
 */
export function useAutoApprove(runId: string | null, on: boolean, agent?: string): void {
  // The list is not pushed to the page, so while the switch is on it is asked for every two seconds.
  const approvals = useAreaQuery<ApprovalRequest[]>(runApprovalsKey(runId ?? ''), V2.runApprovals(runId ?? ''), { enabled: on && Boolean(runId), refetchMs: on ? POLL_MS : undefined })
  useAutoApproveQueue(runId, on, agent)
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

/** The Hermes session of the chat a run began, once the box knows it (its run status carries it). */
function useHermesSession(runId: string | null, on: boolean): string | null {
  const [found, setFound] = useState<string | null>(null)
  const lookup = useAreaQuery<string>(['chat', 'run-session', runId ?? ''], `/api/chat/sessions/${encodeURIComponent(`run:${runId ?? ''}`)}`, {
    enabled: on && Boolean(runId) && found === null,
    refetchMs: on && found === null ? POLL_MS : undefined,
    select: (raw) => String((raw as { session?: { id?: string } }).session?.id ?? '').replace(/^[^:]*:/, ''),
  })
  const id = lookup.status === 'ok' && lookup.data ? lookup.data : null
  useEffect(() => {
    setFound(id)
  }, [id, runId])
  return found ?? id
}

/** Queue items made in this chat's session after the switch went on, answered with approve once each. */
function useAutoApproveQueue(runId: string | null, on: boolean, agent: string | undefined): void {
  const qc = useQueryClient()
  const session = useHermesSession(runId, on)
  const queue = useAreaQuery<{ approvals: ApprovalEntry[] } | ApprovalEntry[]>(['chat', 'queue-approvals'], ENDPOINTS.agentApprovals, { enabled: on && session !== null, refetchMs: on ? POLL_MS : undefined })
  const tried = useRef(new Set<string>())
  const before = useRef<Set<string> | null>(null)
  useEffect(() => {
    if (!on) before.current = null
  }, [on])
  useEffect(() => {
    if (!on || !session || !agent || queue.status !== 'ok') return
    const list = Array.isArray(queue.data) ? queue.data : queue.data.approvals ?? []
    const pending = list.filter((a) => a.state === undefined || a.state === 'pending')
    if (before.current === null) {
      before.current = new Set(pending.map((a) => a.id))
      return
    }
    const todo = pending.filter((a) => a.client_id === `agent:${agent}` && a.session_id === session && !before.current?.has(a.id) && !tried.current.has(a.id))
    if (todo.length === 0) return
    for (const a of todo) tried.current.add(a.id)
    void Promise.allSettled(todo.map((a) => api(ENDPOINTS.agentApprovalApprove(a.id), { method: 'POST', body: { choice: 'approve', auto: true } }))).then(() => qc.invalidateQueries({ queryKey: ['agents', 'approvals'] }))
  }, [on, session, agent, queue, qc])
}
