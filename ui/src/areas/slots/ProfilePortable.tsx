// Export a profile to a file, and import one back: how a tuned profile moves to another box.
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import { Banner, Button, Field, Modal, Switch, TextInput, toast } from '../../ui'
import { COPY, say } from './copy'

const fill = (t: string, v: Record<string, string>) => t.replace(/\{(\w+)\}/g, (_, k: string) => v[k] ?? '')

export const PROFILE_ROUTES = {
  export: (name: string) => `/api/profiles/${encodeURIComponent(name)}/export`,
  import: '/api/profiles/import',
}

/** What the import route answers to a dry run. */
export interface ImportCheck {
  valid: boolean
  checksum_ok: boolean
  name: string
  collides: boolean
  runner_stripped?: boolean
  runner?: string | null
  runtime_family?: string
}

const reason = (e: unknown, fallback: string) => (e instanceof Error && e.message ? e.message : fallback)

/** Ask for the profile's export and hand it to the browser as a `<name>.hal0profile.json` download. */
export async function exportProfile(name: string): Promise<void> {
  try {
    const envelope = await api<unknown>(PROFILE_ROUTES.export(name), { method: 'POST' })
    const url = URL.createObjectURL(new Blob([JSON.stringify(envelope, null, 2)], { type: 'application/json' }))
    const a = document.createElement('a')
    a.href = url
    a.download = `${name}.hal0profile.json`
    a.click()
    URL.revokeObjectURL(url)
    toast(say('profileExported'))
  } catch (e) {
    toast(reason(e, say('exportFailed')))
  }
}

function ImportModal({ onClose, onDone }: { onClose(): void; onDone(): void }) {
  const [envelope, setEnvelope] = useState<Record<string, unknown> | null>(null)
  const [check, setCheck] = useState<ImportCheck | null>(null)
  const [name, setName] = useState('')
  const [force, setForce] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)

  const pick = async (file: File | undefined) => {
    setError(null)
    setCheck(null)
    if (!file) return
    try {
      const parsed = JSON.parse(await file.text()) as Record<string, unknown>
      const result = await api<ImportCheck>(PROFILE_ROUTES.import, { method: 'POST', body: { envelope: parsed, dry_run: true } })
      setEnvelope(parsed)
      setCheck(result)
      setName(result.name)
      setForce(false)
      if (!result.checksum_ok) setError(say('importChecksum'))
    } catch (e) {
      setEnvelope(null)
      setError(e instanceof SyntaxError ? say('importBad') : reason(e, say('importBad')))
    }
  }

  const collides = check !== null && check.collides && name === check.name
  const ready = check !== null && check.valid && check.checksum_ok && name.trim() !== '' && (!collides || force)

  const submit = async () => {
    if (!ready || !envelope || pending) return
    setPending(true)
    setError(null)
    try {
      await api(PROFILE_ROUTES.import, { method: 'POST', body: { envelope, name: name.trim(), force } })
      toast(say('profileImported'))
      onDone()
    } catch (e) {
      setError(reason(e, say('importBad')))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={COPY.label.importProfile}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={pending} disabled={!ready} onClick={() => void submit()}>{COPY.label.importProfile}</Button>
        </>
      }
    >
      {error ? <Banner tone="err" title={error} /> : null}
      <Field label={COPY.label.importFile}>
        <input type="file" accept=".json,application/json" aria-label={COPY.label.importFile} onChange={(e) => void pick(e.target.files?.[0])} />
      </Field>
      {check ? (
        <>
          <dl className="slots-import-sum">
            <dt>{COPY.label.importWill}</dt>
            <dd>{check.name}</dd>
            <dt>{COPY.label.importRuntime}</dt>
            <dd>{check.runner_stripped ? COPY.label.importNoRuntime : (check.runner ?? check.runtime_family ?? COPY.label.importNoRuntime)}</dd>
          </dl>
          {check.runner_stripped ? <Banner tone="warn" title={say('importRuntimeNote')} /> : null}
          <Field label={COPY.label.importName}>
            <TextInput value={name} onChange={setName} mono label={COPY.label.importName} />
          </Field>
          {collides ? (
            <>
              <p className="slots-note" role="status">{fill(say('importExists'), { name })}</p>
              <Field label={COPY.label.importOverwrite}>
                <Switch checked={force} label={COPY.label.importOverwrite} onChange={setForce} />
              </Field>
              <p className="slots-note">{COPY.tip.importOverwrite}</p>
            </>
          ) : null}
        </>
      ) : null}
    </Modal>
  )
}

/** The Import button above the profile list. */
export function ImportProfile() {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  return (
    <>
      <Button variant="ghost" size="sm" icon="file" onClick={() => setOpen(true)}>{COPY.label.importProfile}</Button>
      {open ? <ImportModal onClose={() => setOpen(false)} onDone={() => { setOpen(false); void qc.invalidateQueries({ queryKey: ['profiles'] }) }} /> : null}
    </>
  )
}
