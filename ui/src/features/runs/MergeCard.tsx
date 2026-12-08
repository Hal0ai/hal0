import { Banner, Button, Card, Chip, ListGrid, StateMark, type Column } from '../../ui'
import type { DiffFile, MergeMode, MergeView } from '../../api/v2/types'
import type { MergeActions } from '../../api/v2/projects'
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
export function MergeCard({ runId, merge, mode, target, actions, compact, onReview }: MergeCardProps) {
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

