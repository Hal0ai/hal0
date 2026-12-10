import { AgentMark, duration, Icon, IconButton, ListGrid, SlotPill, StateMark, type Column } from '../../ui'
import type { Agent, ApprovalRequest, Install, Run, RunTreeNode, Step } from '../../api/v2/types'
import { ApprovalCard, ApprovalsEmpty, ApprovalsWaiting } from './ApprovalCard'
import { ChatTree } from './ChatTree'
import { COPY, copyText } from './copy'
import { stateTip, stateTone, stepTip, stepTone } from './state'
import './runs.css'

export interface RunTreeProps {
  root: RunTreeNode
  /** The tool steps of each run, by run id. */
  steps: Record<string, Step[]>
  /** The questions the tree asked. A child's question shows under that child. */
  approvals: ApprovalRequest[]
  /** Which runs show their steps, by run id. */
  open: Record<string, boolean>
  /** Why a run waits, by run id. A run queued for a swap says why in its tip. */
  queueReasons?: Record<string, string>
  onToggle(runId: string): void
  onDecide(approvalId: string, choice: 'approve' | 'deny'): Promise<void>
  onOpenInActivity?(runId: string): void
  onOpenInChat?(runId: string): void
  /** The agents and installs the caller knows. They name the monogram and mark an outside agent. */
  agents?: Agent[]
  installs?: Install[]
  /** `chat` draws the tree the way the thread does; Activity keeps the table. */
  variant?: 'table' | 'chat'
}

interface Row {
  run: Run
  lead: boolean
  /** Why a run waits, when it waits for a slot to swap. */
  queueReason?: string
}

const byStart = (a: Run, b: Run): number => {
  if (a.started_at === b.started_at) return 0
  if (a.started_at === null) return 1
  if (b.started_at === null) return -1
  return a.started_at < b.started_at ? -1 : 1
}

/** The seconds a run took. A running run counts to now; a run that never started has no time. */
function elapsed(run: Run, now: number): number {
  if (!run.started_at) return Number.NaN
  const start = Date.parse(run.started_at)
  if (!Number.isFinite(start)) return Number.NaN
  const end = run.ended_at ? Date.parse(run.ended_at) : now
  if (!Number.isFinite(end)) return Number.NaN
  return (end - start) / 1000
}

/**
 * The run tree: the lead run first, then its children in the order they started.
 * Every column is a mark, a monogram, a pill, a text, a number or an action; the
 * identifiers live in the tips.
 */
export function RunTree({
  root,
  steps,
  approvals,
  open,
  onToggle,
  onDecide,
  onOpenInActivity,
  onOpenInChat,
  agents,
  installs,
  queueReasons,
  variant = 'table',
}: RunTreeProps) {
  if (variant === 'chat') {
    return (
      <ChatTree
        root={root}
        steps={steps}
        approvals={approvals}
        open={open}
        onToggle={onToggle}
        onDecide={onDecide}
        onOpenInActivity={onOpenInActivity}
        agents={agents}
        installs={installs}
        queueReasons={queueReasons}
      />
    )
  }
  const children = [...(root.children ?? [])].sort(byStart)
  const kindOf = (name: string) => agents?.find((a) => a.name === name)?.kind ?? 'hermes-profile'
  const outside = (run: Run) => kindOf(run.agent) !== 'hermes-profile'

  const tipOf = (run: Run): string => {
    const parts = [run.agent]
    const install = installs?.find((i) => i.id === run.install_id)
    if (install) parts.push(install.label)
    else if (run.install_id) parts.push(run.install_id)
    parts.push(run.id)
    return parts.join(' · ')
  }

  const rows: Row[] = [
    { run: root, lead: true, queueReason: queueReasons?.[root.id] ?? root.queue_reason },
    ...children.map((run) => ({ run, lead: false, queueReason: queueReasons?.[run.id] ?? run.queue_reason })),
  ]
  const now = Date.now()

  const columns: Column<Row>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (row) => <StateMark tone={stateTone(row.run.state)} tip={stateTip(row.run.state, row.queueReason)} />,
    },
    {
      key: 'agent',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (row) => (
        <span className="runs-agent">
          <AgentMark name={row.run.agent} tip={tipOf(row.run)} />
          {outside(row.run) ? (
            <span className="runs-headless" role="img" aria-label={COPY.tip.headless} data-tip={COPY.tip.headless} tabIndex={0}>
              <Icon name="tool" />
            </span>
          ) : null}
        </span>
      ),
    },
    {
      key: 'slot',
      header: COPY.header.slot,
      kind: 'pill',
      phone: 'drop',
      // The pill carries the slot address in its own tip; a tip here would show a second one.
      cell: (row) => (row.run.slot ? <SlotPill slot={row.run.slot} kind="model" /> : null),
    },
    {
      key: 'task',
      header: COPY.header.task,
      kind: 'text',
      phone: 'line',
      cell: (row) => <span className={`runs-task${row.lead ? '' : ' runs-task-child'}`}>{row.run.task}</span>,
      tip: (row) => row.run.task,
    },
    {
      key: 'tools',
      header: COPY.header.tools,
      kind: 'num',
      phone: 'drop',
      cell: (row) => String((steps[row.run.id] ?? []).length),
    },
    {
      key: 'time',
      header: COPY.header.time,
      kind: 'num',
      phone: 'line',
      cell: (row) => duration(elapsed(row.run, now)),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'drop',
      cell: (row) => (
        <>
          <IconButton
            icon={open[row.run.id] ? 'down' : 'right'}
            label={open[row.run.id] ? COPY.action.collapse : COPY.action.expand}
            onClick={() => onToggle(row.run.id)}
          />
          {onOpenInActivity ? <IconButton icon="activity" label={COPY.action.openActivity} onClick={() => onOpenInActivity?.(row.run.id)} /> : null}
          {onOpenInChat ? <IconButton icon="chat" label={COPY.action.openChat} onClick={() => onOpenInChat?.(row.run.id)} /> : null}
        </>
      ),
    },
  ]

  const tree = [root, ...children]
  const details = tree.filter((run) => Boolean(open[run.id]) || approvals.some((a) => a.run_id === run.id))

  return (
    <div className="runs-tree">
      <ListGrid<Row>
        id="run-tree"
        columns={columns}
        groups={[{ key: 'runs', rows }]}
        rowKey={(row) => row.run.id}
        empty={<span>{copyText('noRuns')}</span>}
      />
      <ApprovalsWaiting count={approvals.filter((a) => a.state === 'pending').length} />
      {approvals.some((a) => a.state === 'pending') ? null : <ApprovalsEmpty />}
      {details.map((run) => (
        <div className="runs-detail" key={run.id} data-run={run.id}>
          {open[run.id] ? (
            <>
              <div className="runs-detail-head">
                <AgentMark name={run.agent} tip={tipOf(run)} />
                <span className="runs-detail-task">{run.task}</span>
                {run.writes ? <span className="runs-detail-flag" data-tip={COPY.tip.worktree}>{COPY.label.worktree}</span> : null}
                {run.writes ? null : <span className="runs-detail-flag" data-tip={COPY.tip.readOnly}>{COPY.label.readOnly}</span>}
              </div>
              <ol className="runs-steps">
                {(steps[run.id] ?? []).map((step) => (
                  <li className="runs-step" key={step.tool_id}>
                    <StateMark tone={stepTone(step.state)} tip={stepTip(step.state)} />
                    <span className="runs-step-name">{step.name || step.tool_id}</span>
                    <span className="runs-step-summary">{step.summary}</span>
                    <span className="runs-step-time">{step.duration_ms === null ? '' : duration(step.duration_ms / 1000)}</span>
                  </li>
                ))}
              </ol>
            </>
          ) : null}
          {approvals
            .filter((a) => a.run_id === run.id)
            .map((a) => (
              <ApprovalCard key={a.id} approval={a} agentKind={kindOf(a.agent)} onDecide={(choice) => onDecide(a.id, choice)} />
            ))}
        </div>
      ))}
    </div>
  )
}
