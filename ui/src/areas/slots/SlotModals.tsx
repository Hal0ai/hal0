// The slot dialogs: create, rename, delete and swap. Every one of them asks first
// and reports what the server said.
import { useState } from 'react'
import { Banner, Button, bytes, ConfirmModal, Field, Meter, Modal, Select, SlotPill, TextInput, type Tone } from '../../ui'
import { COPY, say } from './copy'
import { fits, isValidSlotName, type ModelRow, type ProfileRow, type SlotJob, type SlotRow } from './rows'

export type SlotModalKind = 'create' | 'rename' | 'delete' | 'swap' | 'profile'

export interface SlotModal {
  kind: SlotModalKind
  row?: SlotRow
  /** Which list the New slot row was in: it picks the first kind. */
  group?: 'model' | 'utility'
}

export type SlotModalBody =
  | { kind: 'create'; name: string; job: SlotJob; model: string; profile: string }
  | { kind: 'rename'; name: string; row: SlotRow }
  | { kind: 'delete'; name: string; row: SlotRow }
  | { kind: 'swap'; name: string; model: string; row: SlotRow }
  | { kind: 'profile'; profile: string; row: SlotRow }

export interface SlotModalsProps {
  modal: SlotModal | null
  models: ModelRow[]
  profiles: ProfileRow[]
  slots: SlotRow[]
  freeBytes: number
  onClose(): void
  onConfirm(body: SlotModalBody): Promise<void>
}

const JOB_OPTIONS: { value: SlotJob; label: string }[] = [
  { value: 'text', label: COPY.label.modelSlot },
  { value: 'image', label: COPY.label.imageSlot },
  { value: 'stt', label: COPY.label.speechToText },
  { value: 'tts', label: COPY.label.textToSpeech },
  { value: 'embed', label: COPY.label.embeddings },
  { value: 'rerank', label: COPY.label.reranking },
]

function CreateModal({ group, models, profiles, slots, onClose, onConfirm }: Omit<SlotModalsProps, 'modal' | 'freeBytes'> & { group?: 'model' | 'utility' }) {
  const [name, setName] = useState('')
  const [job, setJob] = useState<SlotJob>(group === 'utility' ? 'stt' : 'text')
  const [model, setModel] = useState('')
  const [profile, setProfile] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const usable = models.filter((m) => m.jobs.includes(job))
  const chosen = usable.find((m) => m.id === model) ?? null
  const duplicate = slots.some((s) => s.name === name)
  const named = isValidSlotName(name)
  const ready = named && !duplicate

  const submit = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'create', name, job, model: chosen?.id ?? '', profile })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.newSlot}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!ready} onClick={() => void submit()}>
            {COPY.action.create}
          </Button>
        </>
      }
    >
      <Field label={COPY.label.name} error={duplicate ? say('createRefused') : named || name === '' ? undefined : say('createBadName')}>
        <TextInput value={name} onChange={setName} mono label={COPY.label.name} invalid={!named || duplicate} />
      </Field>
      <Field label={COPY.label.kind}>
        <Select<SlotJob> label={COPY.label.kind} value={job} options={JOB_OPTIONS} onChange={setJob} />
      </Field>
      <Field label={COPY.label.model}>
        <Select
          label={COPY.label.model}
          value={chosen?.id ?? ''}
          options={[{ value: '', label: COPY.label.noModel }, ...usable.map((m) => ({ value: m.id, label: m.name }))]}
          onChange={setModel}
        />
      </Field>
      <Field label={COPY.label.profile}>
        <Select
          label={COPY.label.profile}
          value={profile}
          options={[{ value: '', label: COPY.label.noModel }, ...profiles.map((p) => ({ value: p.name, label: p.name }))]}
          onChange={setProfile}
        />
      </Field>
      <p className="slots-note">{COPY.tip.createNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

function RenameModal({ row, slots, onClose, onConfirm }: { row: SlotRow; slots: SlotRow[] } & Omit<SlotModalsProps, 'modal' | 'freeBytes' | 'models' | 'profiles'>) {
  const [name, setName] = useState(row.name)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const duplicate = slots.some((s) => s.name === name && s.name !== row.name)
  const ready = isValidSlotName(name) && !duplicate && name !== row.name

  const submit = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'rename', name, row })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.renameSlot}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!ready} onClick={() => void submit()}>
            {COPY.action.save}
          </Button>
        </>
      }
    >
      <Field label={COPY.label.name}>
        <TextInput value={name} onChange={setName} mono label={COPY.label.name} invalid={duplicate || !isValidSlotName(name)} />
      </Field>
      <p className="slots-note">{COPY.tip.renameNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

function DeleteModal({ row, onClose, onConfirm }: { row: SlotRow } & Omit<SlotModalsProps, 'modal' | 'freeBytes' | 'models' | 'profiles' | 'slots'>) {
  return (
    <ConfirmModal
      title={COPY.label.deleteSlot}
      open
      onClose={onClose}
      confirmLabel={COPY.action.delete}
      typeToConfirm={row.callers.length > 0 ? row.name : undefined}
      onConfirm={async () => {
        await onConfirm({ kind: 'delete', name: row.name, row })
      }}
    >
      <p className="slots-note">{row.callers.length > 0 ? COPY.tip.deleteBlocked : COPY.tip.deleteNote}</p>
    </ConfirmModal>
  )
}

function SwapModal({ row, models, freeBytes, onClose, onConfirm }: { row: SlotRow; freeBytes: number } & Omit<SlotModalsProps, 'modal' | 'profiles' | 'slots'>) {
  const [picked, setPicked] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const model = models.find((m) => m.id === picked) ?? null
  const fit = model ? fits({ bytes: model.bytes ?? 0 }, freeBytes, row) : null
  const parts: { key: string; value: number; tone: Tone; tip: string }[] = model
    ? [
        { key: 'free', value: freeBytes, tone: 'idle', tip: `${COPY.label.free}: ${bytes(freeBytes)}` },
        { key: 'need', value: model.bytes ?? 0, tone: fit?.ok ? 'ok' : 'err', tip: `${model.name}: ${bytes(model.bytes ?? 0)}` },
      ]
    : []

  const submit = async () => {
    if (!model || !fit?.ok || pending) return
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'swap', name: row.name, model: model.id, row })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.swapModel}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!fit?.ok} onClick={() => void submit()}>
            {COPY.action.swap}
          </Button>
        </>
      }
    >
      <div className="slots-swap-slot">
        <SlotPill slot={row.name} kind={row.kind} />
      </div>
      <Field label={COPY.label.model}>
        <Select
          label={COPY.label.model}
          value={picked}
          options={[{ value: '', label: COPY.label.noModel }, ...models.map((m) => ({ value: m.id, label: m.name }))]}
          onChange={setPicked}
        />
      </Field>
      {model && fit ? (
        <div className="slots-fit">
          <Meter parts={parts} total={freeBytes + (model.bytes ?? 0)} />
          <span className={fit.ok ? 'slots-fit-ok' : 'slots-fit-bad'}>
            {fit.ok ? say('fitOk') : `${say('fitShort')} ${COPY.label.shortBy} ${bytes(fit.shortBytes)}.`}
          </span>
        </div>
      ) : null}
      <p className="slots-note">{COPY.tip.swapNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

function ProfileModal({ row, profiles, onClose, onConfirm }: { row: SlotRow } & Pick<SlotModalsProps, 'profiles' | 'onClose' | 'onConfirm'>) {
  const [picked, setPicked] = useState(row.profile ?? '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'profile', profile: picked, row })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }
  return (
    <Modal title={COPY.label.setProfile} open onClose={onClose} footer={<Button variant="primary" disabled={!picked || picked === row.profile} pending={pending} onClick={() => void submit()}>{COPY.action.save}</Button>}>
      <Field label={COPY.label.profile}>
        <Select label={COPY.label.profile} value={picked} onChange={setPicked} options={profiles.map((p) => ({ value: p.name, label: p.name }))} />
      </Field>
      <p className="slots-note">{COPY.tip.setProfileNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

export function SlotModals({ modal, models, profiles, slots, freeBytes, onClose, onConfirm }: SlotModalsProps) {
  if (!modal) return null
  if (modal.kind === 'create') return <CreateModal group={modal.group} models={models} profiles={profiles} slots={slots} onClose={onClose} onConfirm={onConfirm} />
  if (modal.kind === 'rename' && modal.row) {
    return <RenameModal row={modal.row} slots={slots} onClose={onClose} onConfirm={onConfirm} />
  }
  if (modal.kind === 'delete' && modal.row) {
    return <DeleteModal row={modal.row} onClose={onClose} onConfirm={onConfirm} />
  }
  if (modal.kind === 'profile' && modal.row) return <ProfileModal row={modal.row} profiles={profiles} onClose={onClose} onConfirm={onConfirm} />
  if (modal.kind === 'swap' && modal.row) {
    return <SwapModal row={modal.row} models={models} freeBytes={freeBytes} onClose={onClose} onConfirm={onConfirm} />
  }
  return null
}
