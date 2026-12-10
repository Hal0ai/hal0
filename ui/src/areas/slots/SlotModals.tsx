// The slot dialogs: create, rename, delete and swap. Every one of them asks first
// and reports what the server said.
import { useEffect, useState } from 'react'
import { useModelsFeasibility } from '../../api/hooks/useModelsFeasibility'
import { feasibilityHint, fitSentence } from './feasibility'
import { useAreaQuery } from '../../api/v2'
import { Banner, Button, Columns, bytes, ConfirmModal, Field, Meter, Modal, Segmented, Select, SlotPill, StateMark, TextInput, type Tone } from '../../ui'
import { COPY, say } from './copy'
import { diffFlags, envPairs } from './flagsTune.js'
import type { ProfileTyped } from './profileTyped'
import { ctxLabel, fits, isValidSlotName, type BackendRow, type ModelRow, type ProfileRow, type SlotJob, type SlotRow, ROUTES } from './rows'

export type SlotModalKind = 'create' | 'rename' | 'delete' | 'swap' | 'profile' | 'load'

export interface SlotModal {
  kind: SlotModalKind
  row?: SlotRow
  /** Which list the New slot row was in: it picks the first kind. */
  group?: 'model' | 'utility'
}

export type SlotModalBody =
  | { kind: 'create'; name: string; job: SlotJob; model: string; profile: string; pullBackend: string | null }
  | { kind: 'rename'; name: string; row: SlotRow }
  | { kind: 'delete'; name: string; row: SlotRow }
  | { kind: 'swap'; name: string; model: string; row: SlotRow; unload: string[] }
  | { kind: 'load'; row: SlotRow; unload: string[] }
  | { kind: 'profile'; profile: string; row: SlotRow }

export interface SlotModalsProps {
  modal: SlotModal | null
  models: ModelRow[]
  profiles: ProfileRow[]
  backends?: BackendRow[]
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

function CreateModal({ group, models, profiles, backends = [], slots, freeBytes, onClose, onConfirm }: Omit<SlotModalsProps, 'modal'> & { group?: 'model' | 'utility' }) {
  const [name, setName] = useState('')
  const [job, setJob] = useState<SlotJob>(group === 'utility' ? 'stt' : 'text')
  const [model, setModel] = useState('')
  const [profile, setProfile] = useState('')
  const [device, setDevice] = useState('')
  const [backendId, setBackendId] = useState(() => backends.find((b) => b.installed)?.id ?? '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const devices = [...new Set(backends.map((b) => b.device))]
  const shown = backends.filter((b) => device === '' || b.device === device)
  const backend = backends.find((b) => b.id === backendId) ?? null
  const onBackend = backend ? profiles.filter((p) => p.runner === backend.id) : profiles
  const usable = models.filter((m) => m.jobs.includes(job))
  const chosen = usable.find((m) => m.id === model) ?? null
  const duplicate = slots.some((s) => s.name === name)
  const named = isValidSlotName(name)
  const ready = named && !duplicate
  const why = ready ? null : duplicate ? COPY.tip.whyNameTaken : name === '' ? COPY.tip.whyNeedName : COPY.tip.whyNameBad

  const submit = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'create', name, job, model: chosen?.id ?? '', profile, pullBackend: backend && !backend.installed ? backend.id : null })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.newSlot}
      size="lg"
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          {why ? <span className="slots-why" role="note">{why}</span> : null}
          <Button variant="primary" pending={pending} disabled={!ready} tip={why ?? undefined} onClick={() => void submit()}>
            {COPY.action.create}
          </Button>
        </>
      }
    >
      <Columns>
        <div className="slots-col">
      <Field label={COPY.label.name} error={duplicate ? say('createRefused') : named || name === '' ? undefined : say('createBadName')}>
        <span className="slots-prefixed">
          <i>{COPY.label.addressPrefix}</i>
          <TextInput value={name} onChange={setName} mono label={COPY.label.name} invalid={name !== '' && (!named || duplicate)} />
        </span>
      </Field>
      <Field label={COPY.label.kind}>
        <Segmented<SlotJob> label={COPY.label.kind} value={job} options={JOB_OPTIONS.filter((o) => (group === 'utility' ? o.value !== 'text' && o.value !== 'image' : group === 'model' ? o.value === 'text' || o.value === 'image' : true))} onChange={(v) => { setJob(v); setModel('') }} />
      </Field>
      <Field label={COPY.label.model}>
        <div role="radiogroup" aria-label={COPY.label.model} className="slots-pick">
          {usable.length === 0 ? <p className="slots-note">{COPY.tip.noModelOfKind}</p> : null}
          {usable.map((m) => {
            const fit = m.bytes === null ? null : fits({ bytes: m.bytes }, freeBytes, null)
            return (
              <button key={m.id} type="button" role="radio" aria-checked={chosen?.id === m.id} className="slots-pick-row" onClick={() => setModel(chosen?.id === m.id ? '' : m.id)}>
                <b>{m.name}</b>
                <span>{m.bytes === null ? '–' : bytes(m.bytes)}</span>
                {fit ? <StateMark tone={rowFit(m.bytes, freeBytes, fit.ok).tone} tip={rowFit(m.bytes, freeBytes, fit.ok).tip} /> : null}
              </button>
            )
          })}
        </div>
      </Field>
        </div>
        <div className="slots-col">
      <Field label={COPY.label.pickBackend}>
        <div className="slots-devices" role="group" aria-label={COPY.label.pickBackend}>
          <button type="button" className="slots-device" aria-pressed={device === ''} onClick={() => setDevice('')}>{COPY.label.deviceAll}</button>
          {devices.map((d) => (
            <button key={d} type="button" className="slots-device" aria-pressed={device === d} onClick={() => setDevice(device === d ? '' : d)}>{d}</button>
          ))}
        </div>
        <div role="radiogroup" aria-label={COPY.label.pickBackend} className="slots-pick slots-backends">
          {shown.map((b) => (
            <button key={b.id} type="button" role="radio" aria-checked={backendId === b.id} className="slots-pick-row" onClick={() => { setBackendId(b.id); setProfile('') }}>
              <b>{b.label}</b>
              <span className="slots-pick-note">{[b.kinds, b.build ? `${COPY.label.buildNo} ${b.build}` : null, b.sizeBytes ? bytes(b.sizeBytes) : null].filter(Boolean).join(' · ')}</span>
              <StateMark tone={b.installed ? 'ok' : 'warn'} tip={b.installed ? COPY.label.installedMark : COPY.label.notInstalled} />
            </button>
          ))}
        </div>
        {backend && !backend.installed ? <p className="slots-note">{COPY.tip.downloadOnCreate}</p> : null}
        {backend && onBackend.length === 0 ? <p className="slots-note">{COPY.tip.noBackendFor}</p> : null}
      </Field>
      <Field label={COPY.label.profile}>
        <Select
          label={COPY.label.profile}
          value={profile}
          options={[{ value: '', label: COPY.tip.noProfile }, ...onBackend.map((p) => ({ value: p.name, label: [p.name, p.ctx ? ctxLabel(p.ctx) : null, p.parallel ? `${p.parallel}x` : null].filter(Boolean).join(' · ') }))]}
          onChange={setProfile}
        />
      </Field>
      {profile && profiles.find((p) => p.name === profile) ? <p className="slots-note">{COPY.label.runsOn}: {profiles.find((p) => p.name === profile)?.backend}</p> : null}
        </div>
      </Columns>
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
  const live = row.state === 'loaded' || row.state === 'loading'
  const ready = isValidSlotName(name) && !duplicate && name !== row.name && !live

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
      {live ? <Banner tone="warn" title={COPY.tip.renameOffline} /> : null}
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

/** The slots that hold memory now: tick the ones to unload to make room. */
function RoomList({ slots, skip, ticked, onTick }: { slots: SlotRow[]; skip: string; ticked: string[]; onTick(next: string[]): void }) {
  const held = slots.filter((s) => s.name !== skip && (s.memBytes ?? 0) > 0)
  return (
    <div className="slots-room">
      <b>{COPY.tip.unloadToMakeRoom}</b>
      {held.map((s) => (
        <label key={s.name} className="slots-room-row">
          <input type="checkbox" checked={ticked.includes(s.name)} onChange={(e) => onTick(e.target.checked ? [...ticked, s.name] : ticked.filter((n) => n !== s.name))} />
          <SlotPill slot={s.name} kind={s.kind} />
          <span>{bytes(s.memBytes ?? 0)}</span>
          {s.callers.length > 0 ? <span className="slots-room-note">{COPY.label.callersStop}</span> : null}
        </label>
      ))}
    </div>
  )
}

/** The mark of a pick row: the verdict sentence when the size is known, else fits or too big. */
function rowFit(size: number | null, freeBytes: number, ok: boolean): { tone: Tone; tip: string } {
  const say = fitSentence(size, freeBytes)
  if (say.tone) return { tone: say.tone, tip: say.text }
  return { tone: ok ? 'ok' : 'err', tip: ok ? COPY.state.fitsNow : COPY.state.tooBig }
}

function SwapModal({ row, models, slots, freeBytes, onClose, onConfirm }: { row: SlotRow; freeBytes: number } & Omit<SlotModalsProps, 'modal' | 'profiles'>) {
  const [picked, setPicked] = useState('')
  const [ticked, setTicked] = useState<string[]>([])
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const model = models.find((m) => m.id === picked) ?? null
  const freed = slots.filter((s) => ticked.includes(s.name)).reduce((n, s) => n + (s.memBytes ?? 0), 0)
  const fit = model ? fits({ bytes: model.bytes ?? 0 }, freeBytes + freed, row) : null
  const feas = useModelsFeasibility()
  const { mutate: probe, reset: clearProbe } = feas
  const pickedId = model?.id ?? ''
  useEffect(() => {
    clearProbe()
    if (pickedId) probe({ models: [{ model_id: pickedId, slot: row.name }] })
  }, [pickedId, row.name, probe, clearProbe])
  const hint = feas.data?.results[0] ? feasibilityHint(feas.data.results[0]) : null
  const parts: { key: string; value: number; tone: Tone; tip: string }[] = model
    ? [
        { key: 'free', value: freeBytes + freed, tone: 'idle', tip: `${COPY.label.free}: ${bytes(freeBytes + freed)}` },
        { key: 'need', value: model.bytes ?? 0, tone: fit?.ok ? 'ok' : 'err', tip: `${model.name}: ${bytes(model.bytes ?? 0)}` },
      ]
    : []

  const submit = async () => {
    if (!model || !fit?.ok || pending) return
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'swap', name: row.name, model: model.id, row, unload: ticked })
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
        {row.callers.length > 0 ? <span className="slots-room-note">{COPY.tip.callersKeep}</span> : null}
      </div>
      <Field label={COPY.label.model}>
        <div role="radiogroup" aria-label={COPY.label.model} className="slots-pick">
          {models.filter((m) => m.jobs.length === 0 || m.jobs.includes(row.job)).map((m) => {
            const f = fits({ bytes: m.bytes ?? 0 }, freeBytes + freed, row)
            const also = m.slots.filter((n) => n !== row.name)
            return (
              <button key={m.id} type="button" role="radio" aria-checked={picked === m.id} className="slots-pick-row" onClick={() => setPicked(m.id)}>
                <b>{m.name}</b>
                <span>{m.bytes === null ? '–' : bytes(m.bytes)}</span>
                {also.length > 0 ? <span>{COPY.label.alsoIn} {also.join(', ')}</span> : null}
                <StateMark tone={rowFit(m.bytes, freeBytes + freed, f.ok).tone} tip={rowFit(m.bytes, freeBytes + freed, f.ok).tip} />
              </button>
            )
          })}
        </div>
      </Field>
      {model && fit ? (
        <div className="slots-fit">
          <Meter parts={parts} total={freeBytes + freed + (model.bytes ?? 0)} />
          <span className={fit.ok ? 'slots-fit-ok' : 'slots-fit-bad'}>
            {fit.ok ? say('fitOk') : `${say('fitShort')} ${COPY.label.shortBy} ${bytes(fit.shortBytes)}.`}
          </span>
          {hint && hint.tone ? <span className={hint.tone === 'ok' ? 'slots-fit-ok' : 'slots-fit-bad'} data-testid="fit-hint">{hint.text}</span> : null}
        </div>
      ) : null}
      {model && fit && !fit.ok ? <RoomList slots={slots} skip={row.name} ticked={ticked} onTick={setTicked} /> : null}
      <p className="slots-note">{COPY.tip.swapNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

/** Load a slot whose model does not fit: choose what to unload first. */
function LoadModal({ row, models, slots, freeBytes, onClose, onConfirm }: { row: SlotRow; freeBytes: number } & Omit<SlotModalsProps, 'modal' | 'profiles'>) {
  const [ticked, setTicked] = useState<string[]>([])
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const model = models.find((m) => m.id === row.model || m.rawName === row.model || m.name === row.model) ?? null
  const freed = slots.filter((s) => ticked.includes(s.name)).reduce((n, s) => n + (s.memBytes ?? 0), 0)
  const fit = fits({ bytes: model?.bytes ?? 0 }, freeBytes + freed, null)
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await onConfirm({ kind: 'load', row, unload: ticked })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }
  return (
    <Modal
      title={COPY.label.notEnoughMemory}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!fit.ok} onClick={() => void submit()}>
            {COPY.action.load}
          </Button>
        </>
      }
    >
      <div className="slots-swap-slot">
        <SlotPill slot={row.name} kind={row.kind} />
        <span>{row.modelName ?? row.model}</span>
      </div>
      <p className="slots-fit-bad">{`${say('fitShort')} ${COPY.label.shortBy} ${bytes(Math.max(0, (model?.bytes ?? 0) - freeBytes - freed))}.`}</p>
      <RoomList slots={slots} skip={row.name} ticked={ticked} onTick={setTicked} />
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

interface TuneRead {
  tune_effective?: Record<string, unknown> | null
}

const CHANGE_KEYS: { key: string; label: string }[] = [
  { key: 'ctx_size', label: COPY.label.qtContext },
  { key: 'parallel', label: COPY.label.qtParallel },
  { key: 'batch_size', label: COPY.label.qtBatch },
  { key: 'ubatch_size', label: COPY.label.qtMicroBatch },
  { key: 'kv_cache_type', label: COPY.label.qtKvCache },
  { key: 'flash_attn', label: COPY.label.qtFlash },
]

/** The typed profile fields that differ between two profiles, shown as the form shows them. */
function typedChanges(a: ProfileTyped, b: ProfileTyped): { label: string; a: string; b: string }[] {
  const rows: [string, string, string][] = [
    [COPY.label.runtime, a.runner || COPY.tip.runtimeAuto, b.runner || COPY.tip.runtimeAuto],
    [COPY.label.thinking, a.thinking, b.thinking],
    [COPY.label.effort, a.effort, b.effort],
    [COPY.label.budget, a.budget || COPY.tip.budgetUnlimited, b.budget || COPY.tip.budgetUnlimited],
    [COPY.label.vision, a.vision, b.vision],
    [COPY.label.speculation, a.speculation, b.speculation],
  ]
  return rows.filter(([, x, y]) => x !== y).map(([label, x, y]) => ({ label, a: x, b: y }))
}

/** Whether two flag texts differ in what they set, not in how they are spaced or ordered. */
function flagsDiffer(a: string, b: string): boolean {
  const d = diffFlags(b, a) as { diverged: boolean }
  return d.diverged || JSON.stringify(envPairs(a)) !== JSON.stringify(envPairs(b))
}

const shown = (v: unknown) => (v === null || v === undefined ? '–' : String(v))

function ProfileModal({ row, profiles, onClose, onConfirm }: { row: SlotRow } & Pick<SlotModalsProps, 'profiles' | 'onClose' | 'onConfirm'>) {
  const [picked, setPicked] = useState(row.profile ?? '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const differs = picked !== '' && picked !== row.profile
  const now = useAreaQuery<TuneRead>(['slots', 'resolved', row.name, 'now', row.profile ?? ''], `${ROUTES.resolved(row.name)}?profile=${encodeURIComponent(row.profile ?? '')}`, { enabled: differs })
  const next = useAreaQuery<TuneRead>(['slots', 'resolved', row.name, 'next', picked], `${ROUTES.resolved(row.name)}?profile=${encodeURIComponent(picked)}`, { enabled: differs })
  const was = profiles.find((p) => p.name === row.profile)
  const will = profiles.find((p) => p.name === picked)
  const rows = [
    ...(was && will ? [{ label: COPY.label.backend, a: was.backend, b: will.backend }] : []),
    ...(was && will ? typedChanges(was.typed, will.typed) : []),
    ...(was && will && flagsDiffer(was.flags, will.flags) ? [{ label: COPY.label.flags, a: was.flags || '–', b: will.flags || '–' }] : []),
    ...(now.status === 'ok' && next.status === 'ok'
      ? CHANGE_KEYS.map((k) => ({ label: k.label, a: shown(now.data.tune_effective?.[k.key]), b: shown(next.data.tune_effective?.[k.key]) }))
      : []),
  ].filter((r) => r.a !== r.b)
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
      {differs && now.status === 'ok' && next.status === 'ok' ? (
        rows.length > 0 ? (
          <div className="slots-changes" role="group" aria-label={COPY.label.whatChanges}>
            <div className="slots-changes-row slots-changes-head">
              <b>{COPY.label.whatChanges}</b>
              <b>{COPY.label.current}</b>
              <b>{COPY.label.candidate}</b>
            </div>
            {rows.map((r) => (
              <div key={r.label} className="slots-changes-row">
                <span>{r.label}</span>
                <span>{r.a}</span>
                <span>{r.b}</span>
              </div>
            ))}
          </div>
        ) : (
          <p className="slots-note">{COPY.label.nothingChanges}</p>
        )
      ) : null}
      <p className="slots-note">{COPY.tip.setProfileNote}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

export function SlotModals({ modal, models, profiles, backends, slots, freeBytes, onClose, onConfirm }: SlotModalsProps) {
  if (!modal) return null
  if (modal.kind === 'create') return <CreateModal group={modal.group} freeBytes={freeBytes} models={models} profiles={profiles} backends={backends} slots={slots} onClose={onClose} onConfirm={onConfirm} />
  if (modal.kind === 'rename' && modal.row) {
    return <RenameModal row={modal.row} slots={slots} onClose={onClose} onConfirm={onConfirm} />
  }
  if (modal.kind === 'delete' && modal.row) {
    return <DeleteModal row={modal.row} onClose={onClose} onConfirm={onConfirm} />
  }
  if (modal.kind === 'load' && modal.row) return <LoadModal row={modal.row} models={models} slots={slots} freeBytes={freeBytes} onClose={onClose} onConfirm={onConfirm} />
  if (modal.kind === 'profile' && modal.row) return <ProfileModal row={modal.row} profiles={profiles} onClose={onClose} onConfirm={onConfirm} />
  if (modal.kind === 'swap' && modal.row) {
    return <SwapModal row={modal.row} models={models} slots={slots} freeBytes={freeBytes} onClose={onClose} onConfirm={onConfirm} />
  }
  return null
}
