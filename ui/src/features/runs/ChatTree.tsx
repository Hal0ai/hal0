// The run tree as the chat thread draws it: a lead row, one row per child (monogram, slot jack, task,
// state chip, time, worktree mark, caret), a note under a child that waits, and the questions after it.
// Activity keeps the table in RunTree; this is the `variant="chat"` of the same component.
import { Button, Icon } from '../../ui'
import type { Run, RunState, RunTreeNode } from '../../api/v2/types'
import { ApprovalCard, ApprovalsWaiting } from './ApprovalCard'
import { AgentTile, Chip, SlotJack, branchOf, type Tone } from './ChatBits'
import { COPY, copyText } from './copy'
import { runTime, stepTime } from './time'
import type { RunTreeProps } from './RunTree'
import './chat-tree.css'
import '../../ui/RunGrid.css'

const CHIP: Record<RunState, { word: string; tone: Tone }> = {
  queued: { word: COPY.label.chipQueued, tone: '' },
  'queued-for-swap': { word: COPY.label.chipSwap, tone: 'warn' },
  running: { word: COPY.label.chipRunning, tone: 'amber' },
  'waiting-approval': { word: COPY.label.chipWaiting, tone: 'amber' },
  done: { word: COPY.label.chipDone, tone: 'ok' },
  failed: { word: COPY.label.chipFailed, tone: 'err' },
  cancelled: { word: COPY.label.chipStopped, tone: '' },
}

const byStart = (a: Run, b: Run): number => {
  if (a.started_at === b.started_at) return 0
  if (a.started_at === null) return 1
  if (b.started_at === null) return -1
  return a.started_at < b.started_at ? -1 : 1
}

function elapsed(run: Run, now: number): number {
  if (!run.started_at) return Number.NaN
  const start = Date.parse(run.started_at)
  const end = run.ended_at ? Date.parse(run.ended_at) : now
  return Number.isFinite(start) && Number.isFinite(end) ? (end - start) / 1000 : Number.NaN
}

export function ChatTree({ root, steps, approvals, open, onToggle, onDecide, onOpenInActivity, agents, installs, queueReasons }: RunTreeProps) {
  const kids = [...(root.children ?? [])].sort(byStart)
  const kindOf = (name: string) => agents?.find((a) => a.name === name)?.kind ?? 'hermes-profile'
  const outside = (run: Run) => kindOf(run.agent) !== 'hermes-profile'
  const now = Date.now()
  const done = kids.filter((k) => k.state === 'done').length
  const swapping = kids.find((k) => k.state === 'queued-for-swap')
  const lead: { word: string; tone: Tone } =
    root.state === 'running' && swapping ? { word: `${COPY.label.waitingOn} ${swapping.agent}`, tone: 'amber' } : CHIP[root.state]
  const branch = branchOf(root.id)
  const tip = (run: Run) => {
    const install = installs?.find((i) => i.id === run.install_id)
    return [run.agent, install?.label ?? run.install_id, run.id].filter(Boolean).join(' · ')
  }
  const blocker = kids.find((k) => k.state === 'queued-for-swap' || k.state === 'running')

  const child = (run: Run & { queue_reason?: string }) => {
    const ext = outside(run)
    const isOpen = Boolean(open[run.id])
    const waiting = run.state === 'queued' || run.state === 'queued-for-swap'
    const time = waiting ? COPY.label.waiting : runTime(elapsed(run, now))
    const rows = steps[run.id] ?? []
    return (
      <div className="rt-kid" key={run.id} data-id={run.id} data-st={run.state}>
        <button type="button" className="rt-g rt-kh" aria-expanded={isOpen} aria-label={`${run.agent}, ${CHIP[run.state].word}`} onClick={() => onToggle(run.id)}>
          <span className="rt-who">
            <AgentTile name={run.agent} outside={ext} tip={tip(run)} />
            <b>{run.agent}</b>
          </span>
          <span className="rt-sl">
            {ext || !run.slot ? (
              <span className="rt-noslot" data-tip={COPY.tip.noSlot}>
                {COPY.label.none}
              </span>
            ) : (
              <SlotJack slot={run.slot} off={run.state === 'queued-for-swap'} />
            )}
          </span>
          <span className="rt-nt">
            {ext ? (
              <>
                <span className="rt-headless" data-tip={COPY.tip.headless}>
                  <Icon name="tool" />
                </span>
                <span className="rt-later" data-tip={COPY.tip.later}>
                  {COPY.label.later}
                </span>
              </>
            ) : null}
          </span>
          <span className="rt-task">{run.task}</span>
          <span className="rt-st">
            <Chip {...CHIP[run.state]} tip={waiting ? (queueReasons?.[run.id] ?? run.queue_reason) : undefined} />
          </span>
          <span className="rt-time">{time}</span>
          <span className="rt-wm">
            <span className={`rt-wr${run.writes ? ' rt-wr-w' : ''}`} data-tip={run.writes ? COPY.tip.worktree : COPY.tip.readOnly}>
              <Icon name={run.writes ? 'edit' : 'file'} />
              {run.writes ? COPY.label.worktree.toLowerCase() : COPY.label.readOnly.toLowerCase().replace(' ', '-')}
            </span>
          </span>
          <span className="rt-car">
            <Icon name={isOpen ? 'down' : 'right'} />
          </span>
        </button>
        {run.state === 'queued-for-swap' ? (
          <div className="rt-note">
            <Icon name="info" />
            <span>
              {COPY.label.waitingForSlot} <b>{run.slot}</b>. {copyText('swapA')} {copyText('swapB')}
            </span>
          </div>
        ) : null}
        {run.state === 'queued' ? (
          <div className="rt-note">
            <Icon name="info" />
            <span>{blocker ? `${COPY.label.waitsFor} ${blocker.agent} ${COPY.label.toFinish}` : COPY.label.waiting}</span>
          </div>
        ) : null}
        {isOpen ? (
          <div className="rt-kb">
            <div className="rt-steps">
              {rows.length === 0 ? (
                <div className="rt-s rt-dim">{copyText('noSteps')}</div>
              ) : (
                rows.map((step) => (
                  <div className="rt-s" key={step.tool_id}>
                    <span className={`rt-dot rt-dot-${step.state}`} />
                    <span className="rt-tn">{step.name || step.tool_id}</span>
                    <span className="rt-ta">{step.summary}</span>
                    <span className={`rt-ts${step.state === 'running' ? ' rt-ts-run' : ''}`}>
                      {step.duration_ms === null ? COPY.label.chipRunning : stepTime(step.duration_ms)}
                    </span>
                  </div>
                ))
              )}
            </div>
            <div className="rt-wt">
              <Icon name="folder" />
              <span>
                {run.writes ? (
                  <>
                    {COPY.label.ownWorktree} <code>{`.worktrees/${run.id}`}</code> {COPY.label.onBranch} <code>{branch}</code>. {copyText('foldsIn')}
                  </>
                ) : (
                  copyText('readOnlyNote')
                )}
              </span>
            </div>
          </div>
        ) : null}
      </div>
    )
  }

  const tree: RunTreeNode = root
  return (
    <>
      <section className="rt" data-list="run-tree" aria-label={tree.id}>
        <div className="rt-g rt-lead">
          <span className="rt-who">
            <AgentTile name={root.agent} outside={outside(root)} tip={tip(root)} />
            <b>{root.agent}</b>
            <span className="rt-leads" tabIndex={0} data-tip={`${root.agent} ${COPY.tip.leads}`}>
              {COPY.label.leads}
            </span>
          </span>
          <span className="rt-sl">{root.slot ? <SlotJack slot={root.slot} /> : null}</span>
          <span className="rt-nt">
            <span className="rt-tx" data-tip={`${root.id} · ${done} ${COPY.label.of} ${kids.length}`}>
              <code>{root.id}</code>
              {` · ${done} ${COPY.label.of} ${kids.length} ${COPY.label.chipDone}`}
            </span>
          </span>
          <span className="rt-st">
            <Chip {...lead} />
          </span>
          <span className="rt-time">{runTime(elapsed(root, now))}</span>
          <span className="rt-la">
            {onOpenInActivity ? (
              <span data-tip={COPY.action.openActivity}>
                <Button variant="ghost" size="sm" icon="activity" onClick={() => onOpenInActivity(root.id)}>
                  {COPY.label.activity}
                </Button>
              </span>
            ) : null}
          </span>
        </div>
        <div className="rt-kids">{kids.map(child)}</div>
      </section>
      <ApprovalsWaiting count={approvals.filter((a) => a.state === 'pending').length} />
      {approvals.map((a) => (
        <ApprovalCard key={a.id} variant="chat" approval={a} agentKind={kindOf(a.agent)} onDecide={(choice) => onDecide(a.id, choice)} />
      ))}
    </>
  )
}
