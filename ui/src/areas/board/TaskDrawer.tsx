import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { BOARD, forgetTask, logKey, taskKey, useBoardAction, useBoardRead, withBoard, type TaskDetail, type TaskLog } from '../../api/v2/board'
import { Banner, Button, Drawer, Field, IconButton, KeyValue, StateMark, TextInput, Unavailable, relTime, type Tone } from '../../ui'
import { COPY } from './copy'
import type { TaskModal } from './TaskModals'

const TONE: Record<string, Tone> = { running: 'live', ready: 'ok', done: 'idle', blocked: 'err', review: 'warn', scheduled: 'warn', triage: 'idle', todo: 'idle' }
const LOG_TAIL = '20000'
const SEC = COPY.section ?? {}
const label = (s: string): string => String((COPY.label as Record<string, string>)[s] ?? s)

export interface TaskDrawerProps {
  id: string
  board?: string | null
  onClose(): void
  onOpen(id: string): void
  onModal(m: TaskModal): void
}

export function TaskDrawer({ id, board, onClose, onOpen, onModal }: TaskDrawerProps) {
  const [closed, setClosed] = useState(false)
  const detail = useBoardRead<TaskDetail>(taskKey(id, board), withBoard(BOARD.task(id), board), { refetchMs: 5000, enabled: !closed })
  const live = detail.status === 'ok' && detail.data.task.status === 'running'
  const act = useBoardAction()
  const qc = useQueryClient()
  const gone = closed || (detail.status === 'fault' && detail.gone)
  // The task is gone (deleted here or elsewhere): drop its reads and close.
  useEffect(() => {
    if (!gone) return
    setClosed(true)
    forgetTask(qc, id)
    onClose()
  }, [gone])
  const log = useBoardRead<TaskLog>(logKey(id, board), withBoard(BOARD.log(id), board, { tail: LOG_TAIL }), { refetchMs: live ? 3000 : undefined, enabled: !gone })
  const [comment, setComment] = useState('')
  const [parent, setParent] = useState('')

  const sendComment = async () => {
    const text = comment.trim()
    if (!text) return
    if ((await act.run('POST', withBoard(BOARD.comments(id), board), { body: text })) !== undefined) setComment('')
  }
  const addParent = async () => {
    const p = parent.trim()
    if (!p) return
    if ((await act.run('POST', withBoard(BOARD.links, board), { parent_id: p, child_id: id })) !== undefined) setParent('')
  }
  const dropLink = (parentId: string, childId: string) => void act.run('DELETE', withBoard(BOARD.links, board, { parent_id: parentId, child_id: childId }))

  const d = detail.status === 'ok' ? detail.data : undefined
  const t = d?.task
  const parents = d?.links?.parents ?? []
  const children = d?.links?.children ?? []

  return (
    <Drawer title={t?.title ?? id} open onClose={onClose} lead={t ? <StateMark tone={TONE[t.status] ?? 'idle'} tip={label(t.status)} /> : undefined} className="bd-drawer"
      footer={
        t ? (
          <>
            <Button variant="ghost" icon="edit" onClick={() => onModal({ kind: 'edit', task: t })}>{COPY.action.edit}</Button>
            <Button variant="ghost" icon="agents" onClick={() => onModal({ kind: 'reassign', task: t })}>{COPY.action.reassign}</Button>
            <Button variant="ghost" icon="trash" onClick={() => onModal({ kind: 'delete', task: t })}>{COPY.action.delete}</Button>
          </>
        ) : undefined
      }
    >
      {detail.status === 'fault' ? <Unavailable reason={detail.message || String(COPY.text.failed)} retry={detail.retry} /> : null}
      {act.error ? <Banner tone="err" title={act.error} /> : null}
      {t ? (
        <div className="bd-drawer-body">
          <KeyValue
            rows={[
              { label: COPY.label.status, value: label(t.status) },
              { label: COPY.label.assignee, value: t.assignee ?? COPY.label.unassigned },
              { label: COPY.label.priority, value: String(t.priority ?? 0) },
              ...(t.created_at ? [{ label: COPY.label.created, value: new Date(t.created_at * 1000).toLocaleString() }] : []),
              ...(t.block_reason ? [{ label: COPY.label.blockReason, value: t.block_reason }] : []),
              ...(t.result ? [{ label: COPY.label.result, value: t.result }] : []),
            ]}
          />
          <h3 className="bd-sec">{COPY.label.description}</h3>
          <p className="bd-drawer-text">{t.body || String(COPY.text.noBody)}</p>

          <h3 className="bd-sec">{SEC.dependencies}</h3>
          <ul className="bd-links">
            {parents.map((p) => (
              <li key={`p-${p}`}>
                <span className="bd-link-kind">{COPY.label.parents}</span>
                <button type="button" className="bd-link" onClick={() => onOpen(p)}>{p}</button>
                <IconButton icon="x" label={COPY.action.unlink} onClick={() => dropLink(p, id)} />
              </li>
            ))}
            {children.map((c) => (
              <li key={`c-${c}`}>
                <span className="bd-link-kind">{COPY.label.children}</span>
                <button type="button" className="bd-link" onClick={() => onOpen(c)}>{c}</button>
                <IconButton icon="x" label={COPY.action.unlink} onClick={() => dropLink(id, c)} />
              </li>
            ))}
          </ul>
          <div className="bd-inline">
            <Field label={COPY.label.parentId}>
              <TextInput value={parent} onChange={setParent} label={COPY.label.parentId} onCommit={() => void addParent()} mono />
            </Field>
            <Button variant="ghost" size="sm" icon="link" pending={act.pending} onClick={() => void addParent()}>{COPY.action.link}</Button>
          </div>

          <h3 className="bd-sec">{SEC.comments}</h3>
          <ul className="bd-comments">
            {(d?.comments ?? []).map((c, i) => (
              <li key={c.id ?? i}>
                <span className="bd-comment-by">{c.author ?? ''}{c.created_at ? ` ${relTime(new Date(c.created_at * 1000).toISOString(), new Date())}` : ''}</span>
                <span>{c.body}</span>
              </li>
            ))}
          </ul>
          <div className="bd-inline">
            <Field label={COPY.label.newComment}>
              <TextInput value={comment} onChange={setComment} label={COPY.label.newComment} onCommit={() => void sendComment()} />
            </Field>
            <Button variant="primary" size="sm" icon="send" pending={act.pending} onClick={() => void sendComment()}>{COPY.action.comment}</Button>
          </div>

          <h3 className="bd-sec">{SEC.log}</h3>
          <WorkerLog log={log.status === 'ok' ? log.data : undefined} />
        </div>
      ) : null}
    </Drawer>
  )
}

/** The Hermes worker log is written when the worker process exits; before that it holds one "Session:" line. */
export function logState(log: TaskLog | undefined): 'none' | 'session' | 'full' {
  const text = (log?.content ?? '').trim()
  if (!log?.exists || text === '') return 'none'
  return text.split('\n').filter((l) => l.trim() !== '').length <= 1 && /^Session:/.test(text) ? 'session' : 'full'
}

function WorkerLog({ log }: { log: TaskLog | undefined }) {
  const state = logState(log)
  if (state === 'none') return <p className="bd-log bd-log-empty">{String(COPY.text.noWorkerOutput)}</p>
  if (state === 'session') {
    return (
      <div className="bd-log bd-log-empty">
        <div>{(log?.content ?? '').trim()}</div>
        <div>{String(COPY.text.outputOnExit)}</div>
      </div>
    )
  }
  return (
    <pre className="bd-log" tabIndex={0} aria-label={SEC.log}>
      {log?.content}
    </pre>
  )
}
