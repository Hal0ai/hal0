import { useRef, useState, type Ref } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useSecretDelete, useSecrets, writeSecret, type SecretEntry } from '../../../api/v2/secrets'
import { Row } from '../Row'
import { Banner, Button, Card, ConfirmModal, EmptyState, Field, IconButton, ListGrid, Modal, Section, Select, StateMark, toast, type Column } from '../../../ui'
import { COPY, text } from '../copy'
import { CUSTOM, NAME_SHAPE, SECRET_PRESETS, presetFor, shapeOf, type Shape } from '../secretPresets'

const HF_TOKEN = 'HF_TOKEN'

/** A secret value is a password field. The shared text input has no password kind. */
function SecretValue({ inputRef, onInput, label, disabled }: { inputRef: Ref<HTMLInputElement>; onInput: (value: string) => void; label: string; disabled: boolean }) {
  return (
    <input
      className="u-input mono"
      type="password"
      name="secret-entry"
      autoComplete="off"
      ref={inputRef}
      disabled={disabled}
      aria-label={label}
      onInput={(e) => onInput(e.currentTarget.value)}
    />
  )
}

/** Secrets: what the box stores, and nothing of what it stores. */
export function Secrets() {
  const secrets = useSecrets()
  const qc = useQueryClient()
  const removeSecret = useSecretDelete()
  const [adding, setAdding] = useState(false)
  const [replacing, setReplacing] = useState<SecretEntry | null>(null)
  const [removing, setRemoving] = useState<SecretEntry | null>(null)
  const [name, setName] = useState('')
  const [kind, setKind] = useState(SECRET_PRESETS[0].id)
  const [shape, setShape] = useState<Shape>('empty')
  const [touched, setTouched] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const [filled, setFilled] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const rows = (secrets.data ?? []).filter((s) => s.name !== HF_TOKEN)
  const hf = secrets.data?.find((s) => s.name === HF_TOKEN)
  const clearInput = () => {
    if (input.current) input.current.value = ''
    setFilled(false)
    setShape('empty')
  }
  const preset = SECRET_PRESETS.find((p) => p.id === kind) ?? SECRET_PRESETS[0]
  const custom = kind === CUSTOM
  const finalName = custom ? name.trim() : kind
  const taken = (secrets.data ?? []).some((x) => x.name === finalName && x.set)
  const nameMsg = custom && touched && name.trim() !== '' && !NAME_SHAPE.test(name.trim()) ? text('secretNameBad') : taken ? text('secretNameTaken') : undefined
  const onValue = (v: string) => {
    setFilled(v !== '')
    // A pasted value that starts like a known key moves the picker to it. The value is not kept.
    const hit = adding ? presetFor(v) : undefined
    const next = hit && hit.id !== kind ? hit : preset
    if (hit && hit.id !== kind) setKind(hit.id)
    setShape(shapeOf(next, v))
  }
  const addWhy = finalName === '' ? text('secretNeedName') : nameMsg ? nameMsg : !filled ? text('secretNeedValue') : undefined
  const valueMsg = shape === 'wrong' ? text('secretWrong').replace('{prefix}', preset.prefix) : shape === 'short' ? text('secretShort') : undefined
  const openReplace = (secret: SecretEntry) => {
    setError(null)
    setReplacing(secret)
  }

  const columns: Column<SecretEntry>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (s) => <StateMark tone={s.set ? 'ok' : 'warn'} tip={s.set ? COPY.state.set : COPY.state.missing} />,
      phone: 'line',
    },
    {
      key: 'name',
      header: COPY.header.name,
      kind: 'text',
      cell: (s) => s.name,
      tip: (s) => (s.updated_at ? `${s.name} · ${s.updated_at}` : s.name),
      phone: 'line',
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (s) => (
        <>
          {s.protected ? null : (
            <IconButton icon="edit" label={COPY.action.replace} onClick={() => openReplace(s)} />
          )}
          {s.protected ? null : (
            <IconButton icon="trash" label={COPY.action.remove} onClick={() => setRemoving(s)} />
          )}
        </>
      ),
      tip: (s) => s.name,
      phone: 'line',
    },
  ]

  const save = async (secretName: string) => {
    const value = input.current?.value
    if (!value || busy) return
    clearInput()
    setBusy(true)
    setError(null)
    try {
      await writeSecret(secretName, value)
      await qc.invalidateQueries({ queryKey: ['secrets'] })
      setAdding(false)
      setReplacing(null)
      toast(text('secretSaved'))
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    } finally {
      setBusy(false)
    }
  }

  const closeAdd = () => {
    if (busy) return
    clearInput()
    setError(null)
    setName('')
    setAdding(false)
  }
  const closeReplace = () => {
    if (busy) return
    clearInput()
    setError(null)
    setReplacing(null)
  }

  return (
    <>
      <Card
        title={COPY.label.stored}
        tip={COPY.tip.stored}
        actions={
          <Button variant="primary" size="sm" icon="plus" onClick={() => setAdding(true)}>
            {COPY.action.add}
          </Button>
        }
      >
        <Row id="se-hugging-face-token" label={COPY.label.hfToken} desc={text('hfTokenDesc')}>
          {secrets.isError ? text('hfTokenUnavailable') : secrets.data === undefined ? text('hfTokenLoading') : (
            <>
              <span>{hf?.set ? hf.masked || text('hfTokenSet') : text('hfTokenUnset')}</span>
              <Button variant="ghost" size="sm" onClick={() => openReplace(hf?.set ? hf : { name: HF_TOKEN, set: false })}>
                {hf?.set ? COPY.action.replace : COPY.action.setHfToken}
              </Button>
              {hf?.set ? (
                <Button variant="ghost" size="sm" onClick={() => setRemoving(hf)}>{COPY.action.clearHfToken}</Button>
              ) : null}
            </>
          )}
        </Row>
        <div id="se-stored" tabIndex={-1}>
          <ListGrid
            id="secrets"
            columns={columns}
            groups={[{ key: 'secrets', rows }]}
            rowKey={(s) => s.name}
            empty={<EmptyState title={text('noSecrets')} />}
          />
        </div>
      </Card>

      <Modal
        title={text('addSecretTitle')}
        purpose={text('addSecretPurpose')}
        open={adding}
        pending={busy}
        onClose={closeAdd}
        onSubmit={() => addWhy === undefined && void save(finalName)}
        notice={error ? <Banner tone="err" title={error} /> : null}
        why={addWhy}
        footer={
          <>
            <Button variant="ghost" onClick={closeAdd}>
              {COPY.action.cancel}
            </Button>
            <Button variant="primary" pending={busy} disabled={addWhy !== undefined} tip={addWhy} onClick={() => void save(finalName)}>
              {COPY.action.add}
            </Button>
          </>
        }
      >
        <Section>
          <Field label={COPY.label.secretKind} tip={text(preset.about)}>
            <Select label={COPY.label.secretKind} value={kind} options={SECRET_PRESETS.map((p) => ({ value: p.id, label: p.id === CUSTOM ? COPY.label.secretCustom : p.id }))} onChange={(v) => { setKind(v); setShape(shapeOf(SECRET_PRESETS.find((p) => p.id === v) ?? preset, input.current?.value ?? '')) }} />
          </Field>
          {custom ? (
            <Field label={COPY.label.secretName} error={nameMsg}>
              <input className="u-input mono" value={name} aria-label={COPY.label.secretName} onBlur={() => setTouched(true)} onChange={(e) => setName(e.target.value.toUpperCase())} />
            </Field>
          ) : null}
          <Field label={COPY.label.secretValue} tip={COPY.tip.secretValue} error={valueMsg}>
            <SecretValue inputRef={input} onInput={onValue} disabled={busy} label={COPY.label.secretValue} />
          </Field>
          <p className="u-ov-note">{shape === 'ok' ? text('secretOk') : text('secretFilled')}</p>
        </Section>
      </Modal>

      <Modal
        title={replacing?.name === HF_TOKEN ? COPY.label.hfToken : text('replaceSecretTitle')}
        open={replacing !== null}
        onClose={closeReplace}
        footer={
          <>
            <Button variant="ghost" onClick={closeReplace}>
              {COPY.action.cancel}
            </Button>
            <Button
              variant="primary"
              pending={busy}
              disabled={!filled}
              onClick={() => { if (replacing) void save(replacing.name) }}
            >
              {replacing?.set === false ? COPY.action.setHfToken : COPY.action.replace}
            </Button>
          </>
        }
      >
        {error ? <Banner tone="err" title={error} /> : null}
        <Field label={COPY.label.secretValue} tip={COPY.tip.secretValue}>
          <SecretValue inputRef={input} onInput={(v) => setFilled(v !== '')} disabled={busy} label={COPY.label.secretValue} />
        </Field>
      </Modal>

      <ConfirmModal
        title={removing?.name === HF_TOKEN ? text('clearHfTokenTitle') : text('removeSecretTitle')}
        open={removing !== null}
        onClose={() => setRemoving(null)}
        onConfirm={async () => {
          if (!removing) return
          await removeSecret.mutateAsync(removing.name)
          setRemoving(null)
        }}
        confirmLabel={removing?.name === HF_TOKEN ? COPY.action.clearHfToken : COPY.action.remove}
        purpose={removing?.name}
        affects={[text('removeAffects')]}
      >
        <p>{text('removeSecretAsk')}</p>
      </ConfirmModal>
    </>
  )
}
