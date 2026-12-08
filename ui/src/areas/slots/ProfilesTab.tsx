// The Profiles tab: how a slot launches its model.
import { useState } from 'react'
import { Banner, Button, Chip, ConfirmModal, EmptyState, Field, IconButton, ListGrid, Menu, Modal, SlotPill, StateMark, TextInput, type Column } from '../../ui'
import { COPY, say } from './copy'
import { ctxLabel, isValidProfileName, profileMark, type ProfileRow } from './rows'

export type ProfileActionKind = 'clone' | 'edit' | 'delete' | 'save'

export interface ProfileAction {
  kind: ProfileActionKind
  profile?: ProfileRow
  name?: string
  ctx?: number | null
  parallel?: number | null
  flags?: string
}

export interface ProfilesTabProps {
  profiles: ProfileRow[]
  pending: string | null
  onAction(action: ProfileAction): void
}

interface ProfileForm {
  kind: 'clone' | 'edit'
  profile: ProfileRow
}

function ProfileActions({ profile, pending, onAction }: { profile: ProfileRow; pending: boolean; onAction(action: ProfileAction): void }) {
  const reason = profile.slots.length > 0 ? `${COPY.tip.usedBySlot} ${profile.slots.join(', ')}` : undefined
  const items = [
    profile.builtIn
      ? { key: 'view', label: COPY.action.view, icon: 'eye' as const, onSelect: () => onAction({ kind: 'edit', profile }) }
      : { key: 'edit', label: COPY.action.edit, icon: 'edit' as const, onSelect: () => onAction({ kind: 'edit', profile }) },
    { key: 'clone', label: COPY.action.duplicate, icon: 'copy' as const, onSelect: () => onAction({ kind: 'clone', profile }) },
    ...(profile.builtIn
      ? []
      : [{ key: 'delete', label: COPY.action.delete, icon: 'trash' as const, danger: true, disabled: profile.slots.length > 0, tip: reason, onSelect: () => onAction({ kind: 'delete', profile }) }]),
  ]
  return (
    <span className="slots-acts" onClick={(e) => e.stopPropagation()}>
      {profile.builtIn ? (
        <IconButton icon="eye" label={COPY.action.view} pending={pending} onClick={() => onAction({ kind: 'edit', profile })} />
      ) : (
        <IconButton icon="edit" label={COPY.action.edit} pending={pending} onClick={() => onAction({ kind: 'edit', profile })} />
      )}
      <IconButton icon="copy" label={COPY.action.duplicate} pending={pending} onClick={() => onAction({ kind: 'clone', profile })} />
      {profile.builtIn ? (
        <span className="slots-sp" aria-hidden="true" />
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
function ProfileModal({ form, profiles, onClose, onAction }: { form: ProfileForm; profiles: ProfileRow[]; onClose(): void; onAction(action: ProfileAction): void }) {
  const [name, setName] = useState(form.kind === 'clone' ? `${form.profile.name}-copy` : form.profile.name)
  const [ctx, setCtx] = useState(form.profile.ctx === null ? '' : String(form.profile.ctx))
  const [parallel, setParallel] = useState(form.profile.parallel === null ? '' : String(form.profile.parallel))
  const [flags, setFlags] = useState(form.profile.flags)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // A built-in profile is shown, not edited: Duplicate makes one that can change.
  const viewOnly = form.kind === 'edit' && form.profile.builtIn
  // An edit keeps its own name; a duplicate needs a name of its own.
  const duplicate = profiles.some((p) => p.name === name && !(form.kind === 'edit' && p.name === form.profile.name))
  const ready = isValidProfileName(name) && !duplicate && (form.kind === 'clone' ? name !== form.profile.name : true)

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
      title={form.kind === 'clone' ? COPY.label.duplicateProfile : COPY.label.editProfile}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          {viewOnly ? null : (
            <Button variant="primary" pending={pending} disabled={!ready} onClick={() => void submit()}>
              {COPY.action.save}
            </Button>
          )}
        </>
      }
    >
      <Field label={COPY.label.name} error={duplicate ? say('createRefused') : undefined}>
        <TextInput value={name} onChange={setName} mono readOnly={viewOnly} invalid={duplicate || !isValidProfileName(name)} label={COPY.label.name} />
      </Field>
      <Field label={COPY.label.backend}>
        <TextInput value={form.profile.backend} onChange={() => undefined} readOnly label={COPY.label.backend} />
      </Field>
      <Field label={COPY.label.context}>
        <TextInput value={ctx} onChange={setCtx} mono readOnly={viewOnly} label={COPY.label.context} />
      </Field>
      <Field label={COPY.label.parallel}>
        <TextInput value={parallel} onChange={setParallel} mono readOnly={viewOnly} label={COPY.label.parallel} />
      </Field>
      <Field label={COPY.label.flags}>
        <TextInput value={flags} onChange={setFlags} mono readOnly={viewOnly} label={COPY.label.flags} />
      </Field>
      {viewOnly ? <p className="slots-note">{COPY.tip.builtInView}</p> : null}
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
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
        onAction({ kind: 'delete', profile })
      }}
    >
      <p className="slots-note">{profile.slots.length > 0 ? `${COPY.tip.usedBySlot} ${profile.slots.join(', ')}` : COPY.tip.deleteProfile}</p>
    </ConfirmModal>
  )
}

export function ProfilesTab({ profiles, pending, onAction }: ProfilesTabProps) {
  const [form, setForm] = useState<ProfileForm | null>(null)
  const [removing, setRemoving] = useState<ProfileRow | null>(null)

  const onProfileAction = (action: ProfileAction) => {
    if (action.kind === 'clone' && action.profile) setForm({ kind: 'clone', profile: action.profile })
    else if (action.kind === 'edit' && action.profile) setForm({ kind: 'edit', profile: action.profile })
    else if (action.kind === 'delete' && action.profile) setRemoving(action.profile)
    else onAction(action)
  }

  return (
    <div className="slots-tab">
      <ListGrid<ProfileRow>
        id="profiles"
        columns={profileColumns(pending, onProfileAction)}
        groups={[{ key: 'profiles', rows: profiles }]}
        rowKey={(p) => p.name}
        empty={<EmptyState title={say('noProfiles')} />}
      />
      {form ? <ProfileModal form={form} profiles={profiles} onClose={() => setForm(null)} onAction={onProfileAction} /> : null}
      {removing ? <DeleteProfileModal profile={removing} onClose={() => setRemoving(null)} onAction={onProfileAction} /> : null}
    </div>
  )
}
