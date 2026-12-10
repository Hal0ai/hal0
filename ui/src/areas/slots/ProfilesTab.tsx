// The Profiles tab: how a slot launches its model.
import { useState } from 'react'
import { Banner, Button, Chip, ConfirmModal, EmptyState, Field, Icon, IconButton, ListGrid, Menu, Modal, Select, SlotPill, StateMark, TextInput, type Column } from '../../ui'
import { COPY, say } from './copy'
import { exportProfile, ImportProfile } from './ProfilePortable'
import { flagsError } from './profileFlags'
import { budgetError, envValue, isHalogen, REASONING_EFFORTS, setEnv, type ProfileTyped, type RuntimeOption } from './profileTyped'
import { ctxLabel, isValidProfileName, profileMark, type ProfileRow } from './rows'

export type ProfileActionKind = 'clone' | 'edit' | 'delete' | 'save' | 'restore'

export interface ProfileAction {
  kind: ProfileActionKind
  profile?: ProfileRow
  name?: string
  ctx?: number | null
  parallel?: number | null
  flags?: string
  /** The typed rows of the form: thinking, effort, budget, vision, speculation, runtime, intent. */
  typed?: ProfileTyped
  /** A restore the person has confirmed in its dialog. */
  confirmed?: boolean
}

export interface ProfilesTabProps {
  profiles: ProfileRow[]
  /** The runtimes the box knows, for the Runtime row and the engine controls. */
  runtimes?: RuntimeOption[]
  pending: string | null
  onAction(action: ProfileAction): void
}

export interface ProfileForm {
  kind: 'clone' | 'edit' | 'new'
  profile: ProfileRow
  /** The name the form opens with, when it is not `<profile>-copy`. */
  name?: string
}

function ProfileActions({ profile, pending, onAction }: { profile: ProfileRow; pending: boolean; onAction(action: ProfileAction): void }) {
  const reason = profile.slots.length > 0 ? `${COPY.tip.usedBySlot} ${profile.slots.join(', ')}` : undefined
  const items = [
    { key: 'edit', label: COPY.action.edit, icon: 'edit' as const, onSelect: () => onAction({ kind: 'edit', profile }) },
    { key: 'clone', label: COPY.action.duplicate, icon: 'copy' as const, onSelect: () => onAction({ kind: 'clone', profile }) },
    { key: 'export', label: COPY.label.exportProfile, icon: 'export' as const, onSelect: () => void exportProfile(profile.name) },
    ...(profile.builtIn && profile.edited ? [{ key: 'restore', label: COPY.label.restoreDefault, icon: 'refresh' as const, onSelect: () => onAction({ kind: 'restore', profile }) }] : []),
    ...(profile.builtIn
      ? []
      : [{ key: 'delete', label: COPY.action.delete, icon: 'trash' as const, danger: true, disabled: profile.slots.length > 0, tip: reason, onSelect: () => onAction({ kind: 'delete', profile }) }]),
  ]
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      <IconButton icon="edit" label={COPY.action.edit} pending={pending} onClick={() => onAction({ kind: 'edit', profile })} />
      <IconButton icon="copy" label={COPY.action.duplicate} pending={pending} onClick={() => onAction({ kind: 'clone', profile })} />
      {profile.builtIn ? (
        profile.edited ? (
          <IconButton icon="refresh" label={COPY.label.restoreDefault} pending={pending} onClick={() => onAction({ kind: 'restore', profile })} />
        ) : (
          <span className="slots-sp" aria-hidden="true" />
        )
      ) : (
        <IconButton icon="trash" label={COPY.action.delete} pending={pending} disabledReason={reason} onClick={() => onAction({ kind: 'delete', profile })} />
      )}
      <Menu label={COPY.action.more} items={items} trigger={<IconButton icon="dots" label={COPY.action.more} pending={pending} />} />
    </span>
  )
}

function profileColumns(pending: string | null, onAction: (action: ProfileAction) => void): Column<ProfileRow>[] {
  return [
    {
      key: 'kind',
      header: '',
      kind: 'mark',
      cell: (p) => {
        const mark = profileMark(p)
        return <StateMark tone={mark.tone} tip={mark.tip} />
      },
      phone: 'line',
    },
    {
      key: 'profile',
      header: COPY.header.profile,
      kind: 'text',
      cell: (p) => (
        <span className="slots-profile">
          <span className="slots-profile-name">
            {p.name}
            <Chip tone={p.builtIn ? undefined : 'accent'} tip={p.builtIn ? COPY.tip.builtIn : COPY.tip.yours}>
              {p.builtIn ? COPY.label.builtIn : COPY.label.yours}
            </Chip>
            {p.builtIn && p.edited ? (
              <Chip tone="warn" tip={COPY.tip.builtInEdited}>
                {COPY.label.edited}
              </Chip>
            ) : null}
            {p.builtIn && p.defaultUpdated ? (
              <span className="slots-upd" data-tip={COPY.tip.defaultUpdated} tabIndex={0} aria-label={COPY.tip.defaultUpdated}>
                <Icon name="update" />
              </span>
            ) : null}
          </span>
          <span className="slots-profile-desc">{p.description}</span>
        </span>
      ),
      tip: (p) => p.description,
      phone: 'line',
    },
    { key: 'backend', header: COPY.header.backend, kind: 'text', cell: (p) => p.backend, tip: (p) => p.backend, phone: 1 },
    { key: 'ctx', header: COPY.header.ctx, kind: 'num', cell: (p) => ctxLabel(p.ctx), tip: (p) => ctxLabel(p.ctx), phone: 2 },
    { key: 'parallel', header: COPY.header.parallel, kind: 'num', cell: (p) => (p.parallel === null ? '–' : String(p.parallel)), tip: (p) => (p.parallel === null ? '–' : String(p.parallel)), phone: 3 },
    { key: 'slots', header: COPY.header.slots, kind: 'pill', cell: (p) => p.slots.map((s) => <SlotPill key={s} slot={s} kind="model" />), tip: (p) => p.slots.join(', '), phone: 4 },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (p) => <ProfileActions profile={p} pending={pending === p.name} onAction={onAction} />,
      phone: 5,
    },
  ]
}

/** The profile form: the name, the context and how many requests it answers at once. */
export function ProfileModal({ form: opened, profiles, runtimes, onClose, onAction }: { form: ProfileForm; profiles: ProfileRow[]; runtimes: RuntimeOption[]; onClose(): void; onAction(action: ProfileAction): void }) {
  // A new profile starts from one that exists; the row picks which, and refills the fields.
  const [base, setBase] = useState(opened.profile)
  const form: ProfileForm = { ...opened, profile: base }
  const [name, setName] = useState(opened.name ?? (opened.kind === 'clone' ? `${opened.profile.name}-copy` : opened.kind === 'new' ? '' : opened.profile.name))
  const [ctx, setCtx] = useState(base.ctx === null ? '' : String(base.ctx))
  const [parallel, setParallel] = useState(base.parallel === null ? '' : String(base.parallel))
  const [flags, setFlags] = useState(base.flags)
  const [typed, setTyped] = useState<ProfileTyped>(base.typed)
  const setT = <K extends keyof ProfileTyped>(key: K, value: ProfileTyped[K]) => setTyped((t) => ({ ...t, [key]: value }))
  const runtime = runtimes.find((r) => r.key === typed.runner)
  const halogen = isHalogen(runtime)
  const budgetProblem = budgetError(typed.budget)
  const flagsProblem = flagsError(flags, halogen && runtime ? { knobs: runtime.knobs, denied: runtime.denied } : null)
  const startFrom = (value: string) => {
    const next = profiles.find((p) => p.name === value)
    if (!next) return
    setBase(next)
    setCtx(next.ctx === null ? '' : String(next.ctx))
    setParallel(next.parallel === null ? '' : String(next.parallel))
    setFlags(next.flags)
    setTyped(next.typed)
  }
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // A built-in profile is edited in place and keeps its name; Restore default undoes the edits.
  const builtInEdit = form.kind === 'edit' && form.profile.builtIn
  // An edit keeps its own name; a duplicate needs a name of its own.
  const duplicate = profiles.some((p) => p.name === name && !(form.kind === 'edit' && p.name === form.profile.name))
  const ready = budgetProblem === null && flagsProblem === null && isValidProfileName(name) && !duplicate && (form.kind !== 'edit' ? name !== form.profile.name : true)
  const why = ready ? null : flagsProblem !== null ? COPY.tip.whyFlags : budgetProblem !== null ? COPY.tip.whyBudget : duplicate ? COPY.tip.whyNameTaken : name === '' ? COPY.tip.whyNeedName : !isValidProfileName(name) ? COPY.tip.whyNameBad : COPY.tip.whyNameSame

  const submit = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      onAction({
        kind: 'save',
        profile: form.profile,
        name,
        ctx: ctx === '' ? null : Number(ctx),
        parallel: parallel === '' ? null : Number(parallel),
        flags,
        typed,
      })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={form.kind === 'new' ? COPY.label.newProfile : form.kind === 'clone' ? COPY.label.duplicateProfile : COPY.label.editProfile}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          {builtInEdit && form.profile.edited ? (
            <Button variant="ghost" onClick={() => onAction({ kind: 'restore', profile: form.profile })}>
              {COPY.label.restoreDefault}
            </Button>
          ) : null}
          {why ? <span className="slots-why" role="note">{why}</span> : null}
          <Button variant="primary" pending={pending} disabled={!ready} tip={why ?? undefined} onClick={() => void submit()}>
            {COPY.action.save}
          </Button>
        </>
      }
    >
      {form.kind === 'new' ? (
        <Field label={COPY.label.startFrom}>
          <Select label={COPY.label.startFrom} value={base.name} onChange={startFrom} options={profiles.map((p) => ({ value: p.name, label: p.name }))} />
        </Field>
      ) : null}
      <Field label={COPY.label.name} error={duplicate ? say('createRefused') : undefined}>
        <TextInput value={name} onChange={setName} mono readOnly={builtInEdit} invalid={duplicate || !isValidProfileName(name)} label={COPY.label.name} />
      </Field>
      <Field label={COPY.label.backend}>
        <TextInput value={form.profile.backend} onChange={() => undefined} readOnly label={COPY.label.backend} />
      </Field>
      <Field label={COPY.label.intent}>
        <TextInput value={typed.intent} onChange={(v) => setT('intent', v)} label={COPY.label.intent} />
      </Field>
      <Field label={COPY.label.runtime}>
        <Select
          label={COPY.label.runtime}
          value={typed.runner}
          onChange={(v) => setT('runner', v)}
          options={[
            { value: '', label: COPY.tip.runtimeAuto },
            // A stored key this box no longer carries keeps its own option; the form never rewrites stored state.
            ...(typed.runner !== '' && !runtime ? [{ value: typed.runner, label: `${typed.runner} · ${COPY.tip.runtimeUnknown}` }] : []),
            ...runtimes.map((r) => ({ value: r.key, label: `${r.title}${r.state === 'installable' ? ` · ${COPY.tip.notPulled}` : ''}` })),
          ]}
        />
      </Field>
      {runtime?.blurb ? <p className="slots-note">{runtime.blurb}</p> : null}
      <Field label={COPY.label.thinking}>
        <Select label={COPY.label.thinking} value={typed.thinking} onChange={(v) => setT('thinking', v)} options={[
          { value: 'auto', label: COPY.tip.thinkingAuto },
          { value: 'on', label: COPY.tip.thinkingOn },
          { value: 'off', label: COPY.tip.thinkingOff },
        ]} />
      </Field>
      <p className="slots-note">{COPY.tip.thinkingSub} {COPY.tip.effortSub}</p>
      <Field label={COPY.label.effort}>
        <Select label={COPY.label.effort} value={typed.effort} onChange={(v) => setT('effort', v)} options={REASONING_EFFORTS.map((v) => ({ value: v, label: v }))} />
      </Field>
      <Field label={COPY.label.budget} error={budgetProblem ?? undefined}>
        <TextInput value={typed.budget} onChange={(v) => setT('budget', v)} mono invalid={budgetProblem !== null} label={COPY.label.budget} />
      </Field>
      <p className="slots-note">{COPY.tip.budgetSub}</p>
      <Field label={COPY.label.vision}>
        <Select label={COPY.label.vision} value={typed.vision} onChange={(v) => setT('vision', v)} options={[
          { value: 'auto', label: COPY.tip.visionAuto },
          { value: 'off', label: COPY.tip.visionOff },
        ]} />
      </Field>
      <Field label={COPY.label.speculation}>
        <Select label={COPY.label.speculation} value={typed.speculation} onChange={(v) => setT('speculation', v)} options={[
          { value: 'auto', label: COPY.tip.specAuto },
          { value: 'off', label: COPY.tip.specOff },
          // The halogen engine has no n-gram drafter and the server refuses it there; a stored choice stays listed, marked.
          ...(!halogen || typed.speculation === 'ngram' ? [{ value: 'ngram' as const, label: halogen ? COPY.tip.specNgramHalogen : COPY.tip.specNgram }] : []),
        ]} />
      </Field>
      {halogen && runtime && runtime.knobs.length > 0 ? (
        <Field label={COPY.label.engine}>
          <div className="slots-engine" data-testid="engine-knobs">
            {runtime.knobs.map((k) => {
              const value = envValue(flags, k.env)
              const set = (v: string | null) => setFlags((f) => setEnv(f, k.env, v))
              return (
                <label key={k.env} className="slots-engine-row" title={k.help}>
                  <span>{k.label}{k.memory ? ` · ${COPY.tip.engineMemory}` : ''}</span>
                  {k.kind === 'enum' ? (
                    <select className="u-input" aria-label={k.label} value={value ?? ''} onChange={(e) => set(e.target.value === '' ? null : e.target.value)}>
                      <option value="">{COPY.tip.engineDefault}{k.default ? ` (${k.default})` : ''}</option>
                      {(k.choices ?? []).map((c) => <option key={c} value={c}>{c}</option>)}
                    </select>
                  ) : k.kind === 'bool' ? (
                    <select className="u-input" aria-label={k.label} value={value ?? ''} onChange={(e) => set(e.target.value === '' ? null : e.target.value)}>
                      <option value="">{COPY.tip.engineDefault}{k.default ? ` (${k.default === '1' ? 'on' : 'off'})` : ''}</option>
                      <option value="1">{COPY.tip.on}</option>
                      <option value="0">{COPY.tip.off}</option>
                    </select>
                  ) : (
                    <input className="u-input mono" aria-label={k.label} inputMode="numeric" min={k.minimum ?? undefined} max={k.maximum ?? undefined} value={value ?? ''} placeholder={k.default ?? COPY.tip.engineDefault} onChange={(e) => set(e.target.value.trim() === '' ? null : e.target.value.trim())} />
                  )}
                </label>
              )
            })}
          </div>
        </Field>
      ) : null}
      <Field label={COPY.label.context}>
        <TextInput value={ctx} onChange={setCtx} mono label={COPY.label.context} />
      </Field>
      <Field label={COPY.label.parallel}>
        <TextInput value={parallel} onChange={setParallel} mono label={COPY.label.parallel} />
      </Field>
      <Field label={COPY.label.flags} error={flagsProblem ?? undefined}>
        <TextInput value={flags} onChange={setFlags} mono invalid={flagsProblem !== null} label={COPY.label.flags} />
      </Field>
      {builtInEdit ? <p className="slots-note">{COPY.tip.builtInName}</p> : null}
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}

/** What differs between the profile and its shipped default, field by field. */
function differences(p: ProfileRow): { field: string; yours: string; shipped: string }[] {
  if (!p.shipped) return []
  const rows = [
    { field: COPY.label.context, yours: ctxLabel(p.ctx), shipped: ctxLabel(p.shipped.ctx) },
    { field: COPY.label.flags, yours: p.flags || '–', shipped: p.shipped.flags || '–' },
  ]
  return rows.filter((r) => r.yours !== r.shipped)
}

function RestoreProfileModal({ profile, onClose, onAction }: { profile: ProfileRow; onClose(): void; onAction(action: ProfileAction): void }) {
  const diff = differences(profile)
  return (
    <ConfirmModal
      title={COPY.label.restoreDefault}
      open
      onClose={onClose}
      confirmLabel={COPY.label.restoreDefault}
      onConfirm={async () => {
        onAction({ kind: 'restore', profile, confirmed: true })
      }}
    >
      <div className="slots-diff" role="table" aria-label={COPY.label.fieldCol}>
        <div className="slots-diff-head">
          <span>{COPY.label.fieldCol}</span>
          <span>{COPY.label.yoursCol}</span>
          <span data-tip={COPY.tip.restoreBody}>{COPY.label.defaultCol}</span>
        </div>
        {diff.map((r) => (
          <div key={r.field} className="slots-diff-row">
            <span>{r.field}</span>
            <span data-tip={r.yours}>{r.yours}</span>
            <span data-tip={r.shipped}>{r.shipped}</span>
          </div>
        ))}
      </div>
      <p className="slots-note">
        {profile.loaded.length > 0 ? (
          <>
            {profile.loaded.map((n) => (
              <SlotPill key={n} slot={n} kind="model" />
            ))}{' '}
          </>
        ) : null}
        {profile.loaded.length > 0 ? COPY.tip.restartsFor : COPY.tip.restoreBody}
      </p>
    </ConfirmModal>
  )
}

function DeleteProfileModal({ profile, onClose, onAction }: { profile: ProfileRow; onClose(): void; onAction(action: ProfileAction): void }) {
  return (
    <ConfirmModal
      title={COPY.label.deleteProfile}
      open
      onClose={onClose}
      confirmLabel={COPY.action.delete}
      typeToConfirm={profile.slots.length > 0 ? profile.name : undefined}
      onConfirm={async () => {
        onAction({ kind: 'delete', profile, confirmed: true })
      }}
    >
      <p className="slots-note">{profile.slots.length > 0 ? `${COPY.tip.usedBySlot} ${profile.slots.join(', ')}` : COPY.tip.deleteProfile}</p>
    </ConfirmModal>
  )
}

export function ProfilesTab({ profiles, runtimes = [], pending, onAction }: ProfilesTabProps) {
  const [form, setForm] = useState<ProfileForm | null>(null)
  const [removing, setRemoving] = useState<ProfileRow | null>(null)
  const [restoring, setRestoring] = useState<ProfileRow | null>(null)

  const onProfileAction = (action: ProfileAction) => {
    if (action.kind === 'clone' && action.profile) setForm({ kind: 'clone', profile: action.profile })
    else if (action.kind === 'edit' && action.profile) setForm({ kind: 'edit', profile: action.profile })
    else if (action.kind === 'delete' && action.profile && !action.confirmed) setRemoving(action.profile)
    else if (action.kind === 'restore' && action.profile && !action.confirmed) {
      setForm(null)
      setRestoring(action.profile)
    }
    else onAction(action)
  }

  return (
    <div className="slots-tab">
      <div className="slots-limits">
        <Button variant="ghost" icon="plus" disabled={profiles.length === 0} onClick={() => profiles[0] && setForm({ kind: 'new', profile: profiles[0] })}>{COPY.label.newProfile}</Button>
        <ImportProfile />
      </div>
      <ListGrid<ProfileRow>
        id="profiles"
        columns={profileColumns(pending, onProfileAction)}
        groups={[{ key: 'profiles', rows: profiles }]}
        rowKey={(p) => p.name}
        empty={<EmptyState title={say('noProfiles')} />}
      />
      {form ? <ProfileModal form={form} profiles={profiles} runtimes={runtimes} onClose={() => setForm(null)} onAction={onProfileAction} /> : null}
      {restoring ? <RestoreProfileModal profile={restoring} onClose={() => setRestoring(null)} onAction={onProfileAction} /> : null}
      {removing ? <DeleteProfileModal profile={removing} onClose={() => setRemoving(null)} onAction={onProfileAction} /> : null}
    </div>
  )
}
