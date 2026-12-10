import { useState } from 'react'
import { Banner, Button, Field, Modal, Select, TextInput, toast } from '../../ui'
import { useMemorySettings, useSaveMemoryModels, type DecisionModel } from '../../api/v2/memory'
import { CommandBox } from './CommandBox'
import { COPY, text } from './copy'
import {
  DECISION_INSTALL_COMMAND,
  DECISION_KEYS,
  DECISION_PROVIDERS,
  DECISION_PROVIDER_KEY,
  RERANKER_API_MODEL_KEY,
  RERANKER_CANDIDATES_KEY,
  RERANKER_MODEL_KEY,
  RERANKER_PROVIDERS,
  RERANKER_PROVIDER_KEY,
  RERANKER_URL_KEY,
  decisionServerNote,
  effective,
  formState,
  remoteMissing,
  rerankerKeys,
  saveErrors,
  shown,
  type Buffer,
} from './own-models'

export interface ModelSettingsProps {
  kind: 'reranker' | 'decision' | null
  /** The decision lane as the models read reports it; the note under the provider reads it. */
  decision: DecisionModel | undefined
  onClose: () => void
}

const options = (values: readonly string[]) => values.map((v) => ({ value: v, label: v }))

/** The reranker and the decision model: one small form each, saved as a partial of the settings. */
export function ModelSettings({ kind, decision, onClose }: ModelSettingsProps) {
  const settingsQ = useMemorySettings()
  const save = useSaveMemoryModels()
  const [buf, setBuf] = useState<Buffer>({})
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [failure, setFailure] = useState<string | null>(null)
  const live = settingsQ.status === 'ok' ? settingsQ.data : null

  const reranker = kind === 'reranker'
  const rerankerProvider = effective(buf, live, RERANKER_PROVIDER_KEY, 'local')
  const decisionProvider = effective(buf, live, DECISION_PROVIDER_KEY, 'local')
  const keys = reranker ? rerankerKeys(rerankerProvider) : DECISION_KEYS
  const state = formState(keys, buf, live)
  const missing = reranker ? remoteMissing(rerankerProvider, buf, live) : {}
  const problems = { ...missing, ...state.invalid, ...fieldErrors }
  const canSave = live !== null && state.dirty.length > 0 && Object.keys({ ...missing, ...state.invalid }).length === 0 && !save.pending

  const set = (key: string, value: string) => {
    setBuf((b) => ({ ...b, [key]: value }))
    setFieldErrors(({ [key]: _gone, ...rest }) => rest)
    setFailure(null)
  }
  const close = () => {
    setBuf({})
    setFieldErrors({})
    setFailure(null)
    onClose()
  }
  const onSave = async () => {
    try {
      const out = await save.run({ patch: state.patch })
      if (out.dropinError) toast(text.savedNoRestart(out.dropinError))
      else toast(String(COPY.text.settingsSaved))
      close()
    } catch (e) {
      const { fields, other, message } = saveErrors(e, keys.map((k) => k.key))
      setFieldErrors(fields)
      setFailure(text.notSaved([message, ...other].join('; ')))
    }
  }

  const input = (key: string, label: string, opts: { placeholder?: string } = {}) => (
    <Field label={label} error={problems[key]}>
      <TextInput value={shown(buf, live, key)} onChange={(v) => set(key, v)} label={label} invalid={Boolean(problems[key])} placeholder={opts.placeholder} />
    </Field>
  )

  const dStatus = decision ? { provider: decision.provider, reachable: decision.reachable, installed: decision.installed, unitActive: decision.unitActive } : null
  const note = decisionServerNote(dStatus)
  // The note describes the saved provider; while the form holds an unsaved one it would mislead.
  const noteShown = note !== null && decisionProvider === decision?.provider

  return (
    <Modal
      title={reranker ? COPY.label.reranking : COPY.label.decision}
      open={kind !== null}
      onClose={close}
      pending={save.pending}
      footer={
        <>
          <Button variant="primary" size="sm" disabled={!canSave} pending={save.pending} onClick={() => void onSave()}>
            {COPY.action.saveModel}
          </Button>
          <Button variant="ghost" size="sm" onClick={close}>
            {COPY.action.cancel}
          </Button>
        </>
      }
    >
      {settingsQ.status === 'unavailable' ? <Banner tone="warn" title={settingsQ.reason} /> : null}
      {failure ? <Banner tone="err" title={failure} /> : null}
      {reranker ? (
        <>
          <p className="mm-note">{COPY.tip.rerankerOwn}</p>
          <Field label={COPY.label.provider}>
            <Select label={COPY.label.provider} value={rerankerProvider} options={options(RERANKER_PROVIDERS)} onChange={(v) => set(RERANKER_PROVIDER_KEY, v)} />
          </Field>
          {input(RERANKER_MODEL_KEY, COPY.label.modelId)}
          {input(RERANKER_CANDIDATES_KEY, COPY.label.candidates)}
          {rerankerProvider === 'litellm' || rerankerProvider === 'tei' ? input(RERANKER_URL_KEY, COPY.label.endpoint) : null}
          {rerankerProvider === 'litellm' ? input(RERANKER_API_MODEL_KEY, COPY.label.apiModel) : null}
        </>
      ) : (
        <>
          <p className="mm-note">{COPY.tip.decisionOff}</p>
          <Field label={COPY.label.provider}>
            <Select label={COPY.label.provider} value={decisionProvider} options={options(DECISION_PROVIDERS)} onChange={(v) => set(DECISION_PROVIDER_KEY, v)} />
          </Field>
          {decisionProvider === 'hindsight-cloud' ? <Banner tone="warn" title={COPY.tip.decisionCloud} /> : null}
          {noteShown ? (
            <>
              <Banner tone={note.tone} title={note.text} />
              {note.install ? <CommandBox command={DECISION_INSTALL_COMMAND} note={COPY.tip.decisionInstall} /> : null}
            </>
          ) : null}
        </>
      )}
    </Modal>
  )
}
