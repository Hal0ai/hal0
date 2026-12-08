// What a delegated run adds to a turn: the run tree when the lead handed work out, the lead's own
// question inline when it has no children, and the merge card at the end.
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import { toRunInActivity } from '../../app/links'
import { toHash } from '../../app/route'
import { useMergeActions, useRunMerge } from '../../api/v2/projects'
import { runApprovalsKey, useRunApprovals, useRunTree } from '../../api/v2/runs'
import type { Agent, MergeMode, MergeView } from '../../api/v2/types'
import { useAreaQuery } from '../../api/v2'
import { ApprovalCard } from '../../features/runs/ApprovalCard'
import { MergeCard } from '../../features/runs/MergeCard'
import { RunTree } from '../../features/runs/RunTree'
import { useChildSteps } from '../../features/runs/useChildSteps'
import { COPY } from './copy'
import { useProjects } from './projects'

export function useRunSlot(runId: string | null) {
  const id = runId ?? ''
  const tree = useRunTree(id)
  const approvals = useRunApprovals(id)
  const merge = useRunMerge(id, tree.status === 'ok' ? tree.data.project : null)
  return {
    tree: runId && tree.status === 'ok' ? tree.data : null,
    approvals: runId && approvals.status === 'ok' ? approvals.data : [],
    merge: runId && merge.status === 'ok' ? merge.data : null,
  }
}

/** The tree, or the lead's own question when it has no children. */
export function RunTreeSlot({ runId }: { runId: string | null }) {
  const { tree, approvals } = useRunSlot(runId)
  const agents = useAreaQuery<Agent[]>(['chat', 'agents'], V2.agents)
  const qc = useQueryClient()
  const [open, setOpen] = useState<Record<string, boolean>>({})
  // Only a child that is open reads its own stream; the rest stay quiet.
  const openIds = tree ? [tree, ...tree.children].map((r) => r.id).filter((id) => open[id]) : []
  const steps = useChildSteps(openIds)
  if (!runId || !tree) return null
  const list = agents.status === 'ok' ? agents.data : []
  const openInActivity = (id: string) => {
    window.location.hash = toHash(toRunInActivity(id))
  }
  const decide = async (id: string, choice: 'approve' | 'deny') => {
    await api(V2.approvalDecide(id), { method: 'POST', body: { choice } })
    await qc.invalidateQueries({ queryKey: runApprovalsKey(runId) })
  }
  if (tree.children.length > 0) {
    return (
      <RunTree
        variant="chat"
        root={tree}
        steps={steps}
        approvals={approvals}
        open={open}
        queueReasons={tree.queue_reason ? { [tree.id]: tree.queue_reason } : undefined}
        onToggle={(id) => setOpen((o) => ({ ...o, [id]: !o[id] }))}
        onDecide={decide}
        onOpenInActivity={openInActivity}
        agents={list}
      />
    )
  }
  return (
    <>
      {approvals
        .filter((a) => a.state === 'pending' && a.run_id === tree.id)
        .map((a) => (
          <ApprovalCard
            variant="chat"
            key={a.id}
            approval={a}
            agentKind={list.find((x) => x.name === a.agent)?.kind ?? 'generic-mcp'}
            onDecide={(choice) => decide(a.id, choice)}
          />
        ))}
    </>
  )
}

/** The merge gate of the run, after the tree. `known` is the merge a live stream already holds. */
export function MergeSlot({ runId, known }: { runId: string | null; known: MergeView | null }) {
  const { tree, merge } = useRunSlot(runId)
  const projects = useProjects()
  const view = known ?? merge
  const actions = useMergeActions(runId ?? '', tree?.project, tree?.base ?? 'main', view)
  if (!runId || !view) return null
  const project = projects.status === 'ok' ? projects.data.find((p) => p.slug === tree?.project) : undefined
  return (
    <MergeCard
      variant="chat"
      runId={runId}
      merge={view}
      mode={(project?.merge_mode ?? 'manual') as MergeMode}
      target={tree?.base ?? 'main'}
      actions={actions}
    />
  )
}

/** The footer of a turn whose run the operator stopped. */
export function StoppedSlot({ runId }: { runId: string | null }) {
  const { tree } = useRunSlot(runId)
  if (!tree || tree.state !== 'cancelled') return null
  return <p className="chat-stopped">{COPY.label.stopped}</p>
}
