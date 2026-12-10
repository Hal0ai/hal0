import { useFailedCalls, type FailedCall } from '../api/hooks/approvalOutcomes'
import { useApprovalList, type ApprovalEntry } from '../api/hooks/useAgents'
import { usePullsList } from '../api/hooks/useModels'
import { useSlots } from '../api/hooks/useSlots'
import { useSlotDrift, useUpdateState } from '../api/hooks/useUpdates'
import type { Route } from './route'

/** One row in the bell. `kind` picks the actions the row offers. */
export type Notice =
  | { kind: 'approval'; key: string; approval: ApprovalEntry; go: Route }
  | { kind: 'failed-call'; key: string; call: FailedCall; clear(): void }
  | { kind: 'slot'; key: string; name: string; go: Route }
  | { kind: 'pull'; key: string; modelId: string; name: string }
  | { kind: 'update'; key: string; version: string; go: Route }
  | { kind: 'drift'; key: string; count: number; go: Route }

export interface Notices {
  items: Notice[]
  /** Some source has not answered yet and nothing else was found. */
  checking: boolean
  /** A source failed and nothing else was found. A quiet bell would be a claim the page cannot back. */
  unavailable: boolean
}

/** "12 min" under an hour, else "1 h 5 min"; empty when the server gave no time. */
export function waitingText(enqueuedAt: number | undefined, nowMs: number = Date.now()): string {
  if (typeof enqueuedAt !== 'number') return ''
  const mins = Math.max(0, Math.round((nowMs / 1000 - enqueuedAt) / 60))
  return mins < 60 ? `${mins} min` : `${Math.floor(mins / 60)} h ${mins % 60} min`
}

/** The first text argument of a gated call, the one the notice names. */
export function firstTextArg(args: Record<string, unknown> | undefined): string {
  const first = Object.values(args ?? {}).find((v): v is string => typeof v === 'string' && v !== '')
  return first ?? ''
}

/** Everything that waits for the operator, from the reads the app already makes. */
export function useNotices(): Notices {
  const approvals = useApprovalList()
  const slots = useSlots()
  const pulls = usePullsList()
  const updates = useUpdateState()
  const drift = useSlotDrift()

  const failed = useFailedCalls()
  const items: Notice[] = []
  for (const a of approvals.data?.approvals ?? []) items.push({ kind: 'approval', key: `approval:${a.id}`, approval: a, go: { area: 'agents', params: {} } })
  for (const c of failed.calls) items.push({ kind: 'failed-call', key: `failed-call:${c.id}`, call: c, clear: () => failed.clear(c.id) })
  for (const s of slots.data ?? []) {
    if (s.state === 'failed' || s.container_status === 'crashed') items.push({ kind: 'slot', key: `slot:${s.name}`, name: s.name, go: { area: 'slots', tab: 'slots', id: s.name, params: {} } })
  }
  for (const j of pulls.jobs) {
    if (j.state === 'failed') items.push({ kind: 'pull', key: `pull:${j.job_id}`, modelId: j.model_id, name: j.hf_repo || j.model_id })
  }
  const available = updates.data?.hal0?.available
  if (available) items.push({ kind: 'update', key: `update:${available}`, version: available, go: { area: 'settings', tab: 'updates', params: {} } })
  if ((drift.data?.count ?? 0) > 0) items.push({ kind: 'drift', key: 'drift', count: drift.data?.count ?? 0, go: { area: 'slots', tab: 'slots', params: {} } })

  const reads = [approvals, slots, updates, drift]
  const waiting = reads.some((q) => q.isPending)
  // One read that failed with no earlier answer is a source we cannot vouch for, so the bell cannot say all clear.
  const unavailable = reads.some((q) => q.isError && q.data === undefined)
  return { items, checking: items.length === 0 && !unavailable && waiting, unavailable: items.length === 0 && unavailable }
}
