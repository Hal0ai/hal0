import { useState } from 'react'
import { BOARD, COLUMNS, useBoardAction, withBoard, type BoardInfo, type BoardTask } from '../../api/v2/board'
import { Banner, Button, ConfirmModal, Field, Modal, Select, Switch, TextInput } from '../../ui'
import { COPY } from './copy'

export type BoardModal = { kind: 'create' } | { kind: 'delete'; board: BoardInfo } | { kind: 'bulk' }

export interface BoardModalsProps {
  modal: BoardModal | null
  board?: string | null
  tasks: BoardTask[]
  assignees: string[]
  onClose(): void
  onSwitched(slug: string): void
}

export function BoardModals({ modal, board, tasks, assignees, onClose, onSwitched }: BoardModalsProps) {
  if (!modal) return null
  if (modal.kind === 'create') return <CreateBoard onClose={onClose} onSwitched={onSwitched} />
  if (modal.kind === 'delete') return <DeleteBoard target={modal.board} onClose={onClose} onSwitched={onSwitched} />
  return <Bulk board={board} tasks={tasks} assignees={assignees} onClose={onClose} />
}

const SLUG = /^[a-z0-9][a-z0-9-]*$/

function CreateBoard({ onClose, onSwitched }: { onClose(): void; onSwitched(slug: string): void }) {
  const act = useBoardAction()
  const [slug, setSlug] = useState('')
  const [name, setName] = useState('')
  const bad = slug !== '' && !SLUG.test(slug) ? String(COPY.text.slugShape) : undefined
  const go = async () => {
    if (!SLUG.test(slug)) return
    const out = await act.run('POST', BOARD.boards, { slug, name: name.trim() || undefined, switch: true })
    if (out !== undefined) {
      onSwitched(slug)
      onClose()
    }
  }
  return (
    <Modal
      title={COPY.action.createBoard}
      purpose={String(COPY.text.createBoardPurpose)}
      size="sm"
      open
      pending={act.pending}
      onClose={onClose}
      onSubmit={() => SLUG.test(slug) && void go()}
      notice={act.error ? <Banner tone="err" title={act.error} /> : null}
      why={SLUG.test(slug) ? undefined : String(COPY.text.slugNeeded)}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={act.pending} disabled={!SLUG.test(slug)} tip={SLUG.test(slug) ? undefined : String(COPY.text.slugNeeded)} onClick={() => void go()}>{COPY.action.create}</Button>
        </>
      }
    >
      <Field label={COPY.label.slug} error={bad}>
        <TextInput value={slug} onChange={setSlug} label={COPY.label.slug} mono />
      </Field>
      <Field label={COPY.label.name}>
        <TextInput value={name} onChange={setName} label={COPY.label.name} />
      </Field>
    </Modal>
  )
}

function DeleteBoard({ target, onClose, onSwitched }: { target: BoardInfo; onClose(): void; onSwitched(slug: string): void }) {
  const act = useBoardAction()
  const [hard, setHard] = useState(false)
  return (
    <ConfirmModal
      title={COPY.action.archiveOrDelete}
      purpose={target.name || target.slug}
      affects={[String(hard ? COPY.text.deleteBoardHard : COPY.text.deleteBoardSoft)]}
      open
      onClose={onClose}
      confirmLabel={hard ? COPY.action.deleteBoardForGood : COPY.action.archiveBoard}
      typeToConfirm={hard ? target.slug : undefined}
      onConfirm={async () => {
        const out = (await act.run('DELETE', `${BOARD.boardOne(target.slug)}${hard ? '?delete=true' : ''}`)) as { current?: string } | undefined
        if (out === undefined) throw new Error(act.error ?? String(COPY.text.failed))
        onSwitched(out.current ?? '')
        onClose()
      }}
    >
      <p className="bd-hint">{String(COPY.text.deleteBoardHint)}</p>
      <div className="bd-switch-row">
        <Switch label={COPY.label.hardDelete} checked={hard} onChange={setHard} />
        <span>{COPY.label.hardDelete}</span>
      </div>
      {hard ? <p className="bd-hint">{String(COPY.text.typeSlug)}</p> : null}
    </ConfirmModal>
  )
}

type BulkKind = 'status' | 'assignee' | 'archive'

function Bulk({ board, tasks, assignees, onClose }: { board?: string | null; tasks: BoardTask[]; assignees: string[]; onClose(): void }) {
  const act = useBoardAction()
  const [ids, setIds] = useState<string[]>([])
  const [kind, setKind] = useState<BulkKind>('status')
  const [status, setStatus] = useState('ready')
  const [assignee, setAssignee] = useState('')
  const toggle = (id: string) => setIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]))
  const go = async () => {
    if (ids.length === 0) return
    const change = kind === 'status' ? { status } : kind === 'assignee' ? { assignee } : { archive: true }
    const out = await act.run('POST', withBoard(BOARD.bulk, board), { ids, ...change })
    if (out !== undefined) onClose()
  }
  const label = (c: string) => String((COPY.label as Record<string, string>)[c] ?? c)
  return (
    <Modal
      title={COPY.action.bulk}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={act.pending} disabled={ids.length === 0} onClick={() => void go()}>{COPY.action.apply}</Button>
        </>
      }
    >
      {act.error ? <Banner tone="err" title={act.error} /> : null}
      <Field label={COPY.label.change}>
        <Select
          label={COPY.label.change}
          value={kind}
          options={[
            { value: 'status', label: COPY.label.moveTo },
            { value: 'assignee', label: COPY.label.assignee },
            { value: 'archive', label: COPY.label.archive },
          ]}
          onChange={setKind}
        />
      </Field>
      {kind === 'status' ? (
        <Field label={COPY.label.moveTo}>
          <Select label={COPY.label.moveTo} value={status} options={COLUMNS.filter((c) => c !== 'running').map((c) => ({ value: c, label: label(c) }))} onChange={setStatus} />
        </Field>
      ) : null}
      {kind === 'assignee' ? (
        <Field label={COPY.label.assignee}>
          <Select label={COPY.label.assignee} value={assignee} options={[{ value: '', label: COPY.label.unassigned }, ...assignees.map((n) => ({ value: n, label: n }))]} onChange={setAssignee} />
        </Field>
      ) : null}
      <ul className="bd-pick">
        {tasks.map((t) => (
          <li key={t.id}>
            <label className="bd-pick-row">
              <input type="checkbox" aria-label={t.title} checked={ids.includes(t.id)} onChange={() => toggle(t.id)} />
              <span className="bd-card-title">{t.title}</span>
              <span className="bd-card-none">{label(t.status)}</span>
            </label>
          </li>
        ))}
      </ul>
    </Modal>
  )
}
