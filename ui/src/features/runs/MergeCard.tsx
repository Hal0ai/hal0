import { useState } from 'react'
import { Banner, Button, Card, Chip, ListGrid, StateMark, type Column } from '../../ui'
import type { DiffFile, MergeMode, MergeView } from '../../api/v2/types'
import type { MergeActions } from '../../api/v2/projects'
import { Icon } from '../../ui'
import { branchOf } from './ChatBits'
import { COPY, copyText } from './copy'
import { mergeTip, mergeTone, testsTip, testsTone } from './state'
import './runs.css'

export interface MergeCardProps {
  runId: string
  merge: MergeView
  mode: MergeMode
  target: string
  actions: MergeActions
  /** One row instead of the whole card. Activity uses it. */
  compact?: boolean
  /** Ask for the review again after a decline. Without it the line has no button. */
  onReview?(): void
  /** `chat` draws the merge the way the thread does; Activity keeps the card. */
  variant?: 'card' | 'chat'
}

const fileColumns: Column<DiffFile>[] = [
  {
    key: 'path',
    header: COPY.header.path,
    kind: 'text',
    phone: 'line',
    cell: (file) => (
      <span className="runs-file">
        {file.protected ? <StateMark tone="warn" tip={COPY.tip.protectedPath} /> : null}
        <span className="runs-file-path" data-tip={file.path} tabIndex={0}>
          {file.path}
        </span>
      </span>
    ),
  },
  { key: 'added', header: COPY.header.added, kind: 'num', phone: 1, cell: (file) => `+${file.added}` },
  { key: 'removed', header: COPY.header.removed, kind: 'num', phone: 2, cell: (file) => `-${file.removed}` },
]

/**
 * The merge gate of one run. It asks the operator when a change touches a protected path,
 * when there is no test command, when the tests are red, or when the judge sent it up. The
 * identifiers of the merge stay in the tips.
 */
export function MergeCard({ runId, merge, mode, target, actions, compact, onReview, variant = 'card' }: MergeCardProps) {
  if (variant === 'chat' && !compact) return <ChatMerge runId={runId} merge={merge} mode={mode} target={target} actions={actions} onReview={onReview} />
  const modeLabel = COPY.label[mode]
  const answer = (run: MergeActions['merge']) => () => {
    void run().catch(() => undefined)
  }

  if (compact) {
    return (
      <div className="runs-merge-compact" data-run={runId}>
        <StateMark tone={mergeTone(merge)} tip={mergeTip(merge)} />
        <span className="runs-merge-target">{target}</span>
        {merge.state === 'needs-operator' ? (
          <>
            <Button variant="primary" size="sm" pending={actions.pending} onClick={answer(actions.merge)}>
              {COPY.action.merge}
            </Button>
            <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.decline)}>
              {COPY.action.decline}
            </Button>
          </>
        ) : null}
        {merge.state === 'merged' ? (
          <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.undo)}>
            {COPY.action.undo}
          </Button>
        ) : null}
      </div>
    )
  }

  if (merge.state === 'needs-operator') {
    return (
      <Card title={`${copyText('mergeInto')} ${target}?`}>
        <div className="runs-merge" data-run={runId}>
          <Banner tone="warn" title={merge.reason} />
          <div className="runs-merge-head">
            <StateMark tone={testsTone(merge.tests)} tip={testsTip(merge.tests)} />
            <span className="runs-merge-target">{merge.diff_stat}</span>
            <Chip tip={COPY.tip.mode}>{modeLabel}</Chip>
          </div>
          <ListGrid<DiffFile>
            id="merge-files"
            columns={fileColumns}
            groups={[{ key: 'files', rows: merge.files }]}
            rowKey={(file) => file.path}
            empty={<span>{copyText('noFiles')}</span>}
          />
          <div className="runs-merge-actions">
            <Button variant="primary" pending={actions.pending} onClick={answer(actions.merge)}>
              {COPY.action.merge}
            </Button>
            <Button variant="ghost" pending={actions.pending} onClick={answer(actions.decline)}>
              {COPY.action.decline}
            </Button>
          </div>
          {actions.error ? <Banner tone="err" title={copyText('mergeFailed')} tip={actions.error} /> : null}
        </div>
      </Card>
    )
  }

  // A smart merge is quiet: one line that says it is in, with the way back.
  if (merge.state === 'merged' && merge.mode === 'smart') {
    return (
      <div className="runs-merge-line" data-run={runId} data-mode="smart">
        <StateMark tone="ok" tip={COPY.state.merged} />
        <span className="runs-merge-note">{`${copyText('mergedInto')} ${target}`}</span>
        <span className="runs-merge-undo" data-tip={`${copyText('undoTip')}: ${merge.undo_tag}`} tabIndex={0}>
          <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.undo)}>
            {COPY.action.undo}
          </Button>
        </span>
      </div>
    )
  }

  if (merge.state === 'merged') {
    return (
      <Card title={`${copyText('mergeInto')} ${target}?`}>
        <div className="runs-merge" data-run={runId}>
          <div className="runs-merge-head">
            <StateMark tone="ok" tip={COPY.state.merged} />
            <Chip tip={COPY.tip.mode}>{modeLabel}</Chip>
          </div>
          <div className="runs-merge-actions">
            <span className="runs-merge-undo" data-tip={`${copyText('undoTip')}: ${merge.undo_tag}`} tabIndex={0}>
              <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.undo)}>
                {COPY.action.undo}
              </Button>
            </span>
          </div>
          {actions.error ? <Banner tone="err" title={copyText('mergeFailed')} tip={actions.error} /> : null}
        </div>
      </Card>
    )
  }

  if (merge.state === 'declined') {
    return (
      <div className="runs-merge-line" data-run={runId}>
        <StateMark tone="idle" tip={COPY.state.declined} />
        <span className="runs-merge-note">{copyText('branchKept')}</span>
        {onReview ? (
          <Button variant="ghost" size="sm" onClick={() => onReview()}>
            {COPY.action.reviewAgain}
          </Button>
        ) : null}
      </div>
    )
  }

  if (merge.state === 'undone') {
    return (
      <div className="runs-merge-line" data-run={runId}>
        <StateMark tone="warn" tip={COPY.state.undone} />
        <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.merge)}>
          {COPY.action.mergeAgain}
        </Button>
      </div>
    )
  }

  return (
    <div className="runs-merge-line" data-run={runId}>
      <StateMark tone="err" tip={COPY.state.denied} />
      <span className="runs-merge-note">{merge.reason}</span>
    </div>
  )
}


const FILE_ROWS = 6

function Tick({ children }: { children: string }) {
  return (
    <span className="rt-tick">
      <span className="rt-ok">
        <Icon name="ok" />
      </span>
      {children}
    </span>
  )
}

/** The merge as the thread draws it: one quiet line when it merged by itself, a card when it asks. */
function ChatMerge({ runId, merge, mode, target, actions, onReview }: Omit<MergeCardProps, 'compact' | 'variant'>) {
  const [diff, setDiff] = useState(false)
  const answer = (run: MergeActions['merge']) => () => {
    void run().catch(() => undefined)
  }
  const branch = branchOf(runId)
  const modeLabel = COPY.label[mode]
  const undo = (
    <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.undo)}>
      {COPY.action.undo}
    </Button>
  )
  const err = actions.error ? <Banner tone="err" title={copyText('mergeFailed')} tip={actions.error} /> : null

  if (merge.state === 'needs-operator') {
    const protectedFiles = merge.files.filter((f) => f.protected)
    const added = merge.files.reduce((n, f) => n + f.added, 0)
    const removed = merge.files.reduce((n, f) => n + f.removed, 0)
    return (
      <div className="rt-mg" data-run={runId} data-st="needs-operator">
        <div className="rt-mh">
          <Icon name="link" />
          <b>{`${copyText('mergeInto')} ${target}?`}</b>
          <Chip tip={COPY.tip.mode}>{modeLabel}</Chip>
          <span className="rt-info" data-tip={COPY.tip.pushNote} tabIndex={0}>
            <Icon name="info" />
          </span>
        </div>
        <div className="rt-branch">
          <code>{branch}</code>
          <span className="rt-dim">{COPY.label.into}</span>
          <code>{target}</code>
        </div>
        {protectedFiles.length > 0 || merge.reason ? (
          <div className="rt-warnbar">
            <Icon name="warn" />
            <span>{protectedFiles.length > 0 ? `${COPY.label.protectedChanged}: ${protectedFiles.map((f) => f.path).join(', ')}. ${COPY.label.alwaysAsks}` : merge.reason}</span>
          </div>
        ) : null}
        <div className="rt-stat">
          <span>
            <b>{merge.files.length}</b> {COPY.label.files}
          </span>
          <span className="rt-add">{`+${added}`}</span>
          <span className="rt-del">{`-${removed}`}</span>
          <span className="rt-tests">
            <Tick>{merge.tests === 'green' ? copyText('testsGreen') : merge.tests === 'red' ? copyText('testsRed') : copyText('testsNone')}</Tick>
          </span>
        </div>
        {diff ? (
          <div className="rt-files">
            {merge.files.slice(0, FILE_ROWS).map((f) => (
              <div className="rt-fr" key={f.path}>
                {f.protected ? <Icon name="warn" /> : null}
                <span className="rt-sp">{f.path}</span>
                <span className="rt-add">{`+${f.added}`}</span>
                <span className="rt-del">{`-${f.removed}`}</span>
              </div>
            ))}
          </div>
        ) : null}
        <div className="rt-acts rt-acts-flush">
          <Button variant="primary" size="sm" pending={actions.pending} onClick={answer(actions.merge)}>
            {COPY.action.merge}
          </Button>
          <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.decline)}>
            {COPY.action.dontMerge}
          </Button>
          <Button variant="ghost" size="sm" onClick={() => setDiff((v) => !v)}>
            {diff ? COPY.action.hideDiff : COPY.action.viewDiff}
          </Button>
        </div>
        {err}
      </div>
    )
  }

  if (merge.state === 'merged') {
    const auto = merge.mode !== 'manual'
    return (
      <div className="rt-mline" data-run={runId} data-st={auto ? 'auto' : 'merged'} data-mode={merge.mode}>
        <div className="rt-mh">
          <span className="rt-ok">
            <Icon name="ok" />
          </span>
          <b>{auto ? `${COPY.label.mergedAuto} (${merge.mode})` : `${copyText('mergedInto')} ${target}`}</b>
          <span className="rt-dim rt-mono">{auto ? `${branch} ${COPY.label.to} ${target}` : COPY.label.byYou}</span>
          <span className="rt-info" data-tip={COPY.tip.pushNote} tabIndex={0}>
            <Icon name="info" />
          </span>
          <span className="rt-sp" />
          <span className="rt-dim" data-tip={`${copyText('undoTip')}: ${merge.undo_tag}`}>
            <code>{merge.undo_tag}</code>
          </span>
          {undo}
        </div>
        {auto ? (
          <div className="rt-ticks">
            <Tick>{copyText('testsGreen')}</Tick>
            <Tick>{copyText('cleanMerge')}</Tick>
            {merge.mode === 'smart' ? <Tick>{copyText('diffMatches')}</Tick> : null}
          </div>
        ) : null}
        {err}
      </div>
    )
  }

  if (merge.state === 'declined') {
    return (
      <div className="rt-mline" data-run={runId} data-st="declined">
        <div className="rt-mh">
          <span className="rt-dim">
            <Icon name="x" />
          </span>
          <b>{COPY.label.notMerged}</b>
          <span className="rt-dim">{copyText('branchKept')}</span>
          <span className="rt-sp" />
          {onReview ? (
            <Button variant="ghost" size="sm" onClick={() => onReview()}>
              {COPY.action.reviewAgain}
            </Button>
          ) : null}
        </div>
      </div>
    )
  }

  if (merge.state === 'undone') {
    return (
      <div className="rt-mline" data-run={runId} data-st="undone">
        <div className="rt-mh">
          <span className="rt-warn">
            <Icon name="warn" />
          </span>
          <b>{COPY.label.undone}</b>
          <span className="rt-dim">{`${target} ${copyText('undoneNote')}`}</span>
          <span className="rt-sp" />
          <Button variant="ghost" size="sm" pending={actions.pending} onClick={answer(actions.merge)}>
            {COPY.action.mergeAgain}
          </Button>
        </div>
        {err}
      </div>
    )
  }

  return (
    <div className="rt-mline" data-run={runId} data-st="denied">
      <div className="rt-mh">
        <span className="rt-err">
          <Icon name="x" />
        </span>
        <b>{COPY.label.notMerged}</b>
        <span className="rt-dim">{merge.reason}</span>
      </div>
    </div>
  )
}
