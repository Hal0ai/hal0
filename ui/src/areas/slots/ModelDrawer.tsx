// The model drawer: where a model is, what uses it, its files, the facts about the file
// (engine, chat template, capability overrides, projector, draft model) and the one profile
// suggested for it. Tuning lives on the profile, so there is no Tune section.
import { useState } from 'react'
import { toHash } from '../../app/route'
import { useAreaQuery } from '../../api/v2'
import { Button, bytes, Chip, Drawer, Field, IconButton, Menu, Select, SlotPill, StateMark, TextInput, backendLabel, toast } from '../../ui'
import { COPY, say } from './copy'
import {
  CAPS, capLabel, capTip, engineBlurb, engineIds, factsBody, formOf, laneLabel, overrideSummary, overridden, remaining, saveError, templateOptions, withStored,
  type CapId, type FactsForm, type Tri,
} from './modelFacts'
import { ROUTES, ctxLabel, type ModelRow, type ProfileRow } from './rows'

export interface ModelDrawerProps {
  model: ModelRow | null
  profiles: ProfileRow[]
  onClose(): void
  /** PUT the changed fields: the suggestion (`suggested_profile`) and the file facts. A null clears one. */
  onSave(modelId: string, body: Record<string, unknown>): Promise<void>
}

interface FileRow {
  role: string
  name: string
  exists: boolean
  size_bytes: number
  format: string | null
  quant: string | null
  readable: boolean
}

interface FilesRead {
  ok: boolean
  files: FileRow[]
}

const openProfiles = () => {
  window.location.hash = toHash({ area: 'slots', tab: 'profiles', params: {} })
}

export function ModelDrawer({ model, profiles, onClose, onSave }: ModelDrawerProps) {
  const open = model !== null
  const files = useAreaQuery<FilesRead>(['models', 'files', model?.id ?? ''], model ? ROUTES.modelFiles(model.id) : '', { enabled: open })
  const templates = useAreaQuery<unknown>(['chat-templates'], '/api/chat-templates', { enabled: open })
  const enums = useAreaQuery<unknown>(['meta-enums'], '/api/meta/enums', { enabled: open, select: (raw) => (raw as { runtime_families?: unknown } | null)?.runtime_families })
  const [picked, setPicked] = useState<{ id: string; value: string } | null>(null)
  const [edited, setEdited] = useState<{ id: string; form: FactsForm } | null>(null)
  const [pending, setPending] = useState(false)
  const [unpairing, setUnpairing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [fieldError, setFieldError] = useState<{ field: 'draft' | 'projector'; text: string } | null>(null)
  const saved = model?.suggestedProfile ?? ''
  const value = picked && picked.id === model?.id ? picked.value : saved
  const profile = profiles.find((p) => p.name === value) ?? null
  const base = formOf(model?.facts)
  const form = edited && edited.id === model?.id ? edited.form : base
  const body = model ? { ...(value !== saved ? { suggested_profile: value === '' ? null : value } : {}), ...factsBody(base, form) } : {}
  const dirty = model !== null && Object.keys(body).length > 0
  const set = (patch: Partial<FactsForm>) => {
    if (!model) return
    setEdited({ id: model.id, form: { ...form, ...patch } })
    setFieldError(null)
  }
  const fail = (e: unknown, fallback: string) => {
    const r = saveError(e, fallback)
    if (r.field) setFieldError({ field: r.field, text: r.text })
    else setError(r.text)
  }
  const save = async () => {
    if (!model || !dirty) return
    setPending(true)
    setError(null)
    setFieldError(null)
    try {
      await onSave(model.id, body)
      setPicked(null)
      setEdited(null)
    } catch (e) {
      fail(e, say('modelSaveFailed'))
    } finally {
      setPending(false)
    }
  }
  // Unpairing keeps the file on disk: PUT draft null (src/hal0/api/routes/models.py:998).
  const unpair = async () => {
    if (!model) return
    setUnpairing(true)
    setError(null)
    setFieldError(null)
    try {
      await onSave(model.id, { draft: null })
      setEdited(null)
      toast(COPY.tip.draftKeptNote)
    } catch (e) {
      fail(e, say('unpairFailed'))
    } finally {
      setUnpairing(false)
    }
  }
  const options = model ? withStored(templateOptions(templates.status === 'ok' ? templates.data : null), form.chatTemplate) : []
  const picked_template = options.find((o) => o.id === form.chatTemplate)
  const engines = engineIds(enums.status === 'ok' ? enums.data : null, form.provider)
  const effective = model?.facts?.providerEffective ?? 'llama-server'
  const lanes = model?.facts?.runsOn
  const chosenEngine = form.provider === '' ? effective : form.provider
  const setCap = (id: CapId, v: Tri) => set({ [id]: v } as Partial<FactsForm>)
  return (
    <Drawer
      title={model?.name ?? ''}
      open={model !== null}
      onClose={onClose}
      footer={
        <Button variant="primary" icon="save" disabled={!dirty} pending={pending} onClick={() => void save()}>
          {COPY.action.save}
        </Button>
      }
    >
      {model ? (
        <div className="slots-drawer">
          <div className="slots-tiles">
            <span><i>{COPY.header.size}</i><b>{model.bytes === null ? '–' : bytes(model.bytes)}</b></span>
            <span><i>{COPY.label.context}</i><b>{model.ctx ? ctxLabel(model.ctx) : '–'}</b></span>
            <span><i>{COPY.label.quant}</i><b>{files.status === 'ok' ? (files.data.files[0]?.quant ?? '–') : '–'}</b></span>
          </div>
          <h3 className="slots-drawer-head">{COPY.label.usedBy}</h3>
          {model.slots.length > 0 ? (
            <div className="slots-drawer-pills">
              {model.slots.map((n) => (
                <SlotPill key={n} slot={n} kind="model" off={!model.loaded.includes(n)} />
              ))}
            </div>
          ) : (
            <p className="slots-drawer-note">{COPY.tip.unusedModel}</p>
          )}
          {model.slots.length > 0 ? <p className="slots-drawer-note slots-why" role="note">{COPY.tip.whyNoDelete} {model.slots.join(', ')}.</p> : null}
          <h3 className="slots-drawer-head" data-tip={COPY.tip.runsOnTip}>{COPY.label.runsOn}</h3>
          {lanes && lanes.length > 0 ? (
            <div className="slots-drawer-pills" data-testid="runs-on">
              {lanes.map((l) => <Chip key={l}>{laneLabel(l)}</Chip>)}
            </div>
          ) : (
            <p className="slots-drawer-note">{lanes ? COPY.tip.runsOnNone : COPY.label.runsOnNone}</p>
          )}
          <h3 className="slots-drawer-head">{COPY.label.files}</h3>
          {files.status === 'ok' ? (
            <div className="slots-files">
              {files.data.files.map((f) => (
                <div key={`${f.role}-${f.name}`} className="slots-files-row">
                  <StateMark tone={f.exists && f.readable ? 'ok' : 'err'} tip={f.exists && f.readable ? COPY.tip.fileOk : COPY.tip.fileBad} />
                  <span className="slots-files-name">{f.name}</span>
                  <span>{[f.role, f.format, f.quant].filter(Boolean).join(' · ')}</span>
                  <span>{f.exists ? bytes(f.size_bytes) : '–'}</span>
                </div>
              ))}
            </div>
          ) : null}
          <h3 className="slots-drawer-head">{COPY.label.factsHead}</h3>
          <Field label={COPY.label.engine} tip={COPY.tip.engineTip}>
            <Select
              label={COPY.label.engine}
              value={form.provider}
              onChange={(v) => set({ provider: v })}
              options={[{ value: '', label: `${COPY.label.engineAuto} · ${backendLabel(effective, '')}` }, ...engines.map((id) => ({ value: id, label: backendLabel(id, '') }))]}
            />
          </Field>
          {engineBlurb(chosenEngine) ? <p className="slots-drawer-note">{engineBlurb(chosenEngine)}</p> : null}
          <Field label={COPY.label.chatTemplate} tip={COPY.tip.templateTip}>
            <Select
              label={COPY.label.chatTemplate}
              value={form.chatTemplate}
              onChange={(v) => set({ chatTemplate: v })}
              options={options.map((o) => ({ value: o.id, label: o.id === 'auto' ? `${o.label} · ${COPY.label.templateEmbedded}` : o.broken ? `${o.label} · ${COPY.label.templateBroken}` : o.label }))}
            />
          </Field>
          {picked_template?.broken ? <p className="slots-drawer-note" role="alert">{picked_template.error ?? COPY.tip.templateBrokenTip}</p> : null}
          <div className="slots-quick-row" data-tip={COPY.tip.capTip}>
            <span className="slots-drawer-head">{COPY.label.capHead}</span>
            {overridden(form).map(({ id, value: on }) => (
              <span key={id} className="slots-cap" data-testid={`cap-${id}`}>
                <Chip tone={on ? 'ok' : 'warn'} tip={capTip(id)}>{`${capLabel(id)} ${on ? COPY.label.capOn : COPY.label.capOff}`}</Chip>
                <IconButton icon="x" label={`${COPY.action.removeOverride}: ${capLabel(id)}`} onClick={() => setCap(id, 'auto')} />
              </span>
            ))}
            {remaining(form).length > 0 ? (
              <Menu
                label={COPY.label.capAdd}
                items={remaining(form).flatMap((id) => [
                  { key: `${id}-on`, label: `${capLabel(id)}: ${COPY.label.capOn}`, tip: capTip(id), onSelect: () => setCap(id, 'on') },
                  { key: `${id}-off`, label: `${capLabel(id)}: ${COPY.label.capOff}`, tip: capTip(id), onSelect: () => setCap(id, 'off') },
                ])}
                trigger={<Button variant="ghost" size="sm" icon="plus">{COPY.label.capAdd}</Button>}
              />
            ) : null}
          </div>
          {CAPS.flatMap((id) => (form[id] !== 'auto' ? [<p key={id} className="slots-drawer-note">{overrideSummary(id, form[id] === 'on')}</p>] : []))}
          <Field label={COPY.label.projectorPath} tip={COPY.tip.projectorTip} error={fieldError?.field === 'projector' ? fieldError.text : undefined}>
            <TextInput value={form.mmproj} onChange={(v) => set({ mmproj: v })} mono label={COPY.label.projectorPath} invalid={fieldError?.field === 'projector'} />
          </Field>
          <Field label={COPY.label.draftPath} tip={COPY.tip.draftTip} error={fieldError?.field === 'draft' ? fieldError.text : undefined}>
            <TextInput value={form.draft} onChange={(v) => set({ draft: v })} mono label={COPY.label.draftPath} placeholder={COPY.label.draftNone} invalid={fieldError?.field === 'draft'} />
          </Field>
          {base.draft !== '' ? (
            <div className="slots-quick-row">
              <Button variant="ghost" size="sm" pending={unpairing} onClick={() => void unpair()}>{COPY.action.unpair}</Button>
              <span className="slots-drawer-note">{COPY.tip.draftKeptNote}</span>
            </div>
          ) : null}
          <p className="slots-drawer-note">{COPY.tip.factsSaveNote}</p>
          <h3 className="slots-drawer-head">{COPY.label.profile}</h3>
          <div className="slots-quick-row">
            <Select
              label={COPY.label.suggestedProfile}
              value={value}
              onChange={(v) => setPicked({ id: model.id, value: v })}
              options={[{ value: '', label: COPY.label.noSuggestion }, ...profiles.map((p) => ({ value: p.name, label: p.name }))]}
            />
            <IconButton icon="link" label={COPY.tip.openProfile} onClick={openProfiles} />
          </div>
          {profile ? (
            <dl className="slots-fold-body" aria-label={COPY.label.profileSets}>
              <dt>{COPY.label.backend}</dt>
              <dd>{profile.backend}</dd>
              <dt>{COPY.label.context}</dt>
              <dd>{profile.ctx ? ctxLabel(profile.ctx) : '–'}</dd>
              <dt>{COPY.label.flags}</dt>
              <dd><code>{profile.flags || '–'}</code></dd>
            </dl>
          ) : null}
          <p className="slots-drawer-note">{COPY.tip.suggestNote}</p>
          {error ? <p className="slots-drawer-note" role="alert">{error}</p> : null}
        </div>
      ) : null}
    </Drawer>
  )
}
