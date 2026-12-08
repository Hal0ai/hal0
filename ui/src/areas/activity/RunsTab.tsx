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
import { AgentMark, Card, Chip, EmptyState, Icon, IconButton, ListGrid, StateMark, Unavailable, duration, type Column } from '../../ui'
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

/** What the gate decided for one finished run, as the prototype words it. */
function MergePill({ run, mode }: { run: Run; mode: string | undefined }) {
  const merge = useRunMerge(run.id, run.project)
  if (!run.writes || merge.status !== 'ok') return null
  const m = merge.data
  if (m.state === 'merged') {
    const how = m.mode === 'manual' ? COPY.label.mergedByHand : `${COPY.label.merged} (${m.mode})`
    return <Chip tone="ok">{how}</Chip>
  }
  if (m.state === 'needs-operator') return <Chip tone="warn">{COPY.label.asks}</Chip>
  void mode
  return <Chip tone="err">{COPY.label.nothingMerged}</Chip>
}

export function RunsTab({ route }: { route: Route }) {
  const [, go] = useRoute()
  const [open, setOpen] = useState<string | null>(route.id ?? null)
  const runs = useAreaQuery<Run[]>(runsKey, V2.runs, { refetchMs: 5000 })
  const projects = useAreaQuery<Project[]>(['projects'], V2.projects)
  const agents = useAreaQuery<Agent[]>(['agents', 'v2'], V2.agents)

  if (runs.status === 'unavailable') return <Unavailable reason={runs.reason} retry={runs.retry} />
  if (runs.status === 'loading') return null

  const all = runs.data
  const roots = all.filter((r) => r.parent_id === null).sort((a, b) => started(b) - started(a))
  const current = roots.find((r) => r.id === open) ?? null
  const modeOf = (r: Run) => (projects.status === 'ok' ? projects.data.find((p) => p.slug === r.project)?.merge_mode : undefined)

  const columns: Column<Run>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => (
        <span className="ac-runmark">
          <span className="ac-chev">
            <Icon name={open === r.id ? 'down' : 'right'} />
          </span>
          <StateMark tone={stateTone(r.state)} tip={stateTip(r.state)} />
        </span>
      ),
      tip: (r) => stateTip(r.state),
      phone: 'line',
    },
    { key: 'task', header: COPY.header.task, kind: 'text', cell: (r) => r.task, tip: (r) => r.task, phone: 'line' },
    { key: 'agent', header: COPY.header.agent, kind: 'mark', cell: (r) => <AgentMark name={r.agent} />, phone: 'line' },
    { key: 'time', header: COPY.header.when, kind: 'num', cell: (r) => duration(seconds(r)), phone: 1 },
    { key: 'merge', header: COPY.header.merge, kind: 'chips', cell: (r) => <MergePill run={r} mode={modeOf(r)} />, phone: 'drop' },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (r) => <IconButton icon="chat" label={RUNS_COPY.action.openChat} onClick={() => go({ area: 'chat', id: r.id, params: {} })} />,
      phone: 'drop',
    },
  ]

  // The open run's detail sits right under its row, as a group label between two groups of rows.
  const at = current ? roots.indexOf(current) + 1 : 0
  const groups = [
    { key: 'runs-a', rows: roots.slice(0, at) },
    ...(current
      ? [
          {
            key: 'runs-detail',
            label: (
              <RunDetail root={current} projects={projects.status === 'ok' ? projects.data : []} agents={agents.status === 'ok' ? agents.data : []} />
            ),
            rows: [] as Run[],
          },
        ]
      : []),
    { key: 'runs-b', rows: roots.slice(at) },
  ].filter((g) => g.rows.length > 0 || g.label)

  return (
    <div className="ac-pg">
      <Card
        title={COPY.label.runs}
        tip={COPY.tip.runs}
        actions={<span className="ac-note">{`${roots.length} ${roots.length === 1 ? COPY.label.runOne : COPY.label.runMany}, ${COPY.label.newestFirst}`}</span>}
      >
        <ListGrid
          id="actruns"
          head={false}
          columns={columns}
          groups={groups}
          rowKey={(r) => r.id}
          onRowClick={(r) => setOpen((o) => (o === r.id ? null : r.id))}
          empty={<EmptyState title={String(COPY.text.noRuns)} />}
        />
      </Card>
    </div>
  )
}
