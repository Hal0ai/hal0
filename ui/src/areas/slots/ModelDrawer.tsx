// The model drawer: where a model is, what uses it, its files, and the one profile
// suggested for it. Tuning lives on the profile, so there is no Tune section.
import { useState } from 'react'
import { toHash } from '../../app/route'
import { useAreaQuery } from '../../api/v2'
import { Button, bytes, Drawer, IconButton, Select, SlotPill, StateMark } from '../../ui'
import { COPY } from './copy'
import { ROUTES, ctxLabel, type ModelRow, type ProfileRow } from './rows'

export interface ModelDrawerProps {
  model: ModelRow | null
  profiles: ProfileRow[]
  onClose(): void
  /** Store the suggestion; '' clears it. */
  onSuggest(modelId: string, profile: string): Promise<void>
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

export function ModelDrawer({ model, profiles, onClose, onSuggest }: ModelDrawerProps) {
  const files = useAreaQuery<FilesRead>(['models', 'files', model?.id ?? ''], model ? ROUTES.modelFiles(model.id) : '', { enabled: model !== null })
  const [picked, setPicked] = useState<{ id: string; value: string } | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const saved = model?.suggestedProfile ?? ''
  const value = picked && picked.id === model?.id ? picked.value : saved
  const profile = profiles.find((p) => p.name === value) ?? null
  const dirty = model !== null && value !== saved
  const save = async () => {
    if (!model || !dirty) return
    setPending(true)
    setError(null)
    try {
      await onSuggest(model.id, value)
      setPicked(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }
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
