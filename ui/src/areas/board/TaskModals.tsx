import { useState } from 'react'
import { BOARD, useBoardAction, withBoard, type BoardTask } from '../../api/v2/board'
import { Banner, Button, ConfirmModal, Field, Modal, Select, TextInput } from '../../ui'
import { COPY } from './copy'

export type TaskModal = { kind: 'add' } | { kind: 'edit'; task: BoardTask } | { kind: 'delete'; task: BoardTask } | { kind: 'reassign'; task: BoardTask }

export interface ModalProps {
  modal: TaskModal | null
  board?: string | null
  assignees: string[]
  onClose(): void
  /** After a delete, the drawer for that task has nothing to show. */
  onDeleted(id: string): void
}

const NONE = ''

export function TaskModals({ modal, board, assignees, onClose, onDeleted }: ModalProps) {
  if (!modal) return null
  if (modal.kind === 'delete') return <DeleteTask task={modal.task} board={board} onClose={onClose} onDeleted={onDeleted} />
  if (modal.kind === 'reassign') return <Reassign task={modal.task} board={board} assignees={assignees} onClose={onClose} />
  return <TaskForm task={modal.kind === 'edit' ? modal.task : undefined} board={board} assignees={assignees} onClose={onClose} />
}

const assigneeOptions = (names: string[], current?: string | null) => {
  const all = current && !names.includes(current) ? [...names, current] : names
  return [{ value: NONE, label: COPY.label.unassigned }, ...all.map((n) => ({ value: n, label: n }))]
}

function TaskForm({ task, board, assignees, onClose }: { task?: BoardTask; board?: string | null; assignees: string[]; onClose(): void }) {
  const act = useBoardAction()
  const [title, setTitle] = useState(task?.title ?? '')
  const [body, setBody] = useState(task?.body ?? '')
  const [assignee, setAssignee] = useState(task?.assignee ?? NONE)
  const [priority, setPriority] = useState(String(task?.priority ?? 0))
  const bad = title.trim() === '' ? String(COPY.text.titleNeeded) : undefined
  const prio = Number.parseInt(priority, 10)
  const badPrio = Number.isFinite(prio) ? undefined : String(COPY.text.priorityNumber)

  const save = async () => {
    if (bad || badPrio) return
    const fields = { title: title.trim(), body, assignee: assignee || null, priority: prio }
    const out = task ? await act.run('PATCH', withBoard(BOARD.task(task.id), board), fields) : await act.run('POST', withBoard(BOARD.tasks, board), fields)
    if (out !== undefined) onClose()
  }

  return (
    <Modal
      title={task ? COPY.action.edit : COPY.action.add}
      purpose={String(task ? COPY.text.editPurpose : COPY.text.newPurpose)}
      open
      pending={act.pending}
      onClose={onClose}
      onSubmit={() => !(bad || badPrio) && void save()}
      notice={act.error ? <Banner tone="err" title={act.error} /> : null}
      why={bad ?? badPrio}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={act.pending} disabled={Boolean(bad || badPrio)} tip={bad ?? badPrio} onClick={() => void save()}>{task ? COPY.action.save : COPY.action.create}</Button>
        </>
      }
    >
      <Field label={COPY.label.title} error={task && bad ? bad : undefined}>
        <TextInput value={title} onChange={setTitle} label={COPY.label.title} />
      </Field>
      <Field label={COPY.label.description}>
        <textarea className="u-input bd-textarea" aria-label={COPY.label.description} value={body} onChange={(e) => setBody(e.target.value)} />
      </Field>
      <Field label={COPY.label.assignee} tip={String(COPY.tip.unassigned)}>
        <Select label={COPY.label.assignee} value={assignee} options={assigneeOptions(assignees, task?.assignee)} onChange={setAssignee} />
      </Field>
      {assignee === NONE ? <p className="bd-hint">{String(COPY.tip.unassigned)}</p> : null}
      <Field label={COPY.label.priority} error={badPrio}>
        <TextInput value={priority} onChange={setPriority} label={COPY.label.priority} mono />
      </Field>
    </Modal>
  )
}

function Reassign({ task, board, assignees, onClose }: { task: BoardTask; board?: string | null; assignees: string[]; onClose(): void }) {
  const act = useBoardAction()
  const [to, setTo] = useState(task.assignee ?? NONE)
  const running = task.status === 'running'
  const errBanner = act.error ? <Banner tone="err" title={act.error} /> : null
  const warnBanner = running ? <Banner tone="warn" title={String(COPY.text.reclaimFirst)} /> : null
  const go = async () => {
    const out = await act.run('POST', withBoard(BOARD.reassign(task.id), board), { profile: to, reclaim_first: true })
    if (out !== undefined) onClose()
  }
  return (
    <Modal
      title={COPY.action.reassign}
      purpose={String(COPY.text.reassignPurpose)}
      size="sm"
      open
      pending={act.pending}
      onClose={onClose}
      notice={errBanner ?? warnBanner}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={act.pending} onClick={() => void go()}>{COPY.action.reassign}</Button>
        </>
      }
    >
      <Field label={COPY.label.assignee}>
        <Select label={COPY.label.assignee} value={to} options={assigneeOptions(assignees, task.assignee)} onChange={setTo} />
      </Field>
    </Modal>
  )
}

function DeleteTask({ task, board, onClose, onDeleted }: { task: BoardTask; board?: string | null; onClose(): void; onDeleted(id: string): void }) {
  const act = useBoardAction()
  const running = task.status === 'running'
  // The server stops a running task's worker before it deletes (#4578), so this is a plain DELETE.
  return (
    <ConfirmModal
      title={COPY.action.delete}
      purpose={task.title}
      affects={[String(COPY.text.deleteAffects)]}
      open
      onClose={onClose}
      confirmLabel={COPY.action.delete}
      onConfirm={async () => {
        const out = await act.run('DELETE', withBoard(BOARD.task(task.id), board))
        if (out === undefined) throw new Error(act.error ?? String(COPY.text.failed))
        onDeleted(task.id)
        onClose()
      }}
    >
      {running ? <p className="bd-hint">{String(COPY.text.runningDelete)}</p> : null}
    </ConfirmModal>
  )
}
