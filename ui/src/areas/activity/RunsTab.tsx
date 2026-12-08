import { useState } from 'react'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import { useAreaQuery } from '../../api/v2'
import { runApprovalsKey, runsKey, useRunApprovals, useRunTree } from '../../api/v2/runs'
import { useMergeActions, useRunMerge } from '../../api/v2/projects'
import type { Agent, MergeMode, Project, Run, RunTreeNode } from '../../api/v2/types'
import { useQueryClient } from '@tanstack/react-query'
import { useRoute, type Route } from '../../app/route'
import { MergeCard } from '../../features/runs/MergeCard'
import { RunTree } from '../../features/runs/RunTree'
import { useRunStream } from '../../features/runs/useRunStream'
import { COPY as RUNS_COPY } from '../../features/runs/copy'
import { stateTip, stateTone } from '../../features/runs/state'
import { AgentMark, Card, Chip, EmptyState, IconButton, ListGrid, SlotPill, StateMark, Unavailable, duration, type Column } from '../../ui'
import { COPY } from './copy'

const started = (r: Run): number => (r.started_at ? Date.parse(r.started_at) : 0)

function seconds(r: Run): number {
  if (!r.started_at) return Number.NaN
  const end = r.ended_at ? Date.parse(r.ended_at) : Date.now()
  return (end - Date.parse(r.started_at)) / 1000
}

/** One open run: its tree, its questions and its merge gate. */
function RunDetail({ root, projects, agents }: { root: Run; projects: Project[]; agents: Agent[] }) {
  const [, go] = useRoute()
  const qc = useQueryClient()
  const tree = useRunTree(root.id)
  const approvals = useRunApprovals(root.id)
  const merge = useRunMerge(root.id, root.project)
  const actions = useMergeActions(root.id, root.project, root.base ?? 'main', merge.status === 'ok' ? merge.data : null)
  const stream = useRunStream(root.id)
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const project = projects.find((p) => p.slug === root.project)

  const decide = async (id: string, choice: 'approve' | 'deny') => {
    await api(V2.approvalDecide(id), { method: 'POST', body: { choice } })
    await qc.invalidateQueries({ queryKey: runApprovalsKey(root.id) })
  }
  const node: RunTreeNode | null = tree.status === 'ok' ? tree.data : null
  return (
    <div className="ac-run-detail">
      {tree.status === 'unavailable' ? <Unavailable reason={tree.reason} retry={tree.retry} /> : null}
      {node ? (
        <RunTree
          root={node}
          steps={{ [root.id]: stream.rich.steps }}
          approvals={approvals.status === 'ok' ? approvals.data : []}
          open={open}
          queueReasons={node.queue_reason ? { [node.id]: node.queue_reason } : undefined}
          onToggle={(id) => setOpen((o) => ({ ...o, [id]: !o[id] }))}
          onDecide={decide}
          onOpenInChat={(id) => go({ area: 'chat', id, params: {} })}
          agents={agents}
        />
      ) : null}
      {merge.status === 'ok' ? (
        <MergeCard runId={root.id} merge={merge.data} mode={(project?.merge_mode ?? 'manual') as MergeMode} target={project?.name ?? root.project ?? ''} actions={actions} compact />
      ) : null}
    </div>
  )
}

export function RunsTab({ route }: { route: Route }) {
  const [, go] = useRoute()
  const [open, setOpen] = useState<string | null>(route.id ?? null)
  const runs = useAreaQuery<Run[]>(runsKey, V2.runs, { refetchMs: 5000, select: (raw) => ((raw as { runs?: Run[] }).runs ?? []) })
  const projects = useAreaQuery<Project[]>(['projects'], V2.projects)
  const agents = useAreaQuery<Agent[]>(['agents', 'v2'], V2.agents)

  if (runs.status === 'unavailable') return <Unavailable reason={runs.reason} retry={runs.retry} />
  if (runs.status === 'loading') return null

  const all = runs.data
  const roots = all.filter((r) => r.parent_id === null).sort((a, b) => started(b) - started(a))
  const kids = (id: string) => all.filter((r) => r.root_id === id && r.parent_id !== null).length
  const current = roots.find((r) => r.id === open) ?? null

  const columns: Column<Run>[] = [
    { key: 'state', header: '', kind: 'mark', cell: (r) => <StateMark tone={stateTone(r.state)} tip={stateTip(r.state)} />, phone: 'line' },
    { key: 'agent', header: COPY.header.agent, kind: 'mark', cell: (r) => <AgentMark name={r.agent} />, phone: 'line' },
    { key: 'slot', header: COPY.header.slot, kind: 'pill', cell: (r) => (r.slot ? <SlotPill slot={r.slot} kind="model" /> : null), phone: 'drop' },
    { key: 'task', header: COPY.header.task, kind: 'text', cell: (r) => r.task, tip: (r) => r.task, phone: 'line' },
    { key: 'children', header: COPY.header.children, kind: 'num', cell: (r) => String(kids(r.id)), phone: 'drop' },
    { key: 'time', header: COPY.header.when, kind: 'num', cell: (r) => duration(seconds(r)), phone: 1 },
    {
      key: 'merge',
      header: COPY.header.merge,
      kind: 'chips',
      cell: (r) => {
        const mode = projects.status === 'ok' ? projects.data.find((p) => p.slug === r.project)?.merge_mode : undefined
        return r.writes ? <Chip>{mode && mode !== 'manual' ? mode : COPY.label.asks}</Chip> : null
      },
      phone: 'drop',
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <IconButton icon="chat" label={RUNS_COPY.action.openChat} onClick={() => go({ area: 'chat', id: r.id, params: {} })} />,
      phone: 'drop',
    },
  ]

  return (
    <div className="ac-cols">
      <ListGrid
        id="runs"
        columns={columns}
        groups={[{ key: 'runs', rows: roots }]}
        rowKey={(r) => r.id}
        onRowClick={(r) => setOpen((o) => (o === r.id ? null : r.id))}
        empty={<EmptyState title={String(COPY.text.noRuns)} />}
      />
      {current ? (
        <Card title={current.task}>
          <RunDetail
            root={current}
            projects={projects.status === 'ok' ? projects.data : []}
            agents={agents.status === 'ok' ? agents.data : []}
          />
        </Card>
      ) : null}
    </div>
  )
}
