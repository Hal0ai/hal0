import { useState } from 'react'
import { useSecretDelete, useSecretSet, useSecrets, type SecretEntry } from '../../../api/hooks/useSecrets'
import { Banner, Button, Card, ConfirmModal, EmptyState, Field, IconButton, ListGrid, Modal, StateMark, type Column } from '../../../ui'
import { COPY, text } from '../copy'

/** A secret value is a password field. The shared text input has no password kind. */
function SecretValue({ value, onChange, label }: { value: string; onChange: (v: string) => void; label: string }) {
  return (
    <input
      className="u-input mono"
      type="password"
      value={value}
      aria-label={label}
      onChange={(e) => onChange(e.target.value)}
    />
  )
}

/** Who reads a secret the box stores: hal0, and nothing else. */
const readersOf = (_s: SecretEntry): string[] => [COPY.label.hal0]

/** Secrets: what the box stores, and nothing of what it stores. */
export function Secrets() {
  const secrets = useSecrets()
  const setSecret = useSecretSet()
  const removeSecret = useSecretDelete()
  const [adding, setAdding] = useState(false)
  const [replacing, setReplacing] = useState<SecretEntry | null>(null)
  const [removing, setRemoving] = useState<SecretEntry | null>(null)
  const [name, setName] = useState('')
  const [value, setValue] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const rows = secrets.data ?? []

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
      key: 'readers',
      header: COPY.header.readers,
      kind: 'text',
      cell: (s) => readersOf(s).join(', '),
      tip: (s) => readersOf(s).join(', '),
      phone: 1,
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      cell: (s) => (
        <>
          <IconButton icon="edit" label={COPY.action.replace} onClick={() => { setReplacing(s); setValue('') }} />
          {s.protected ? null : (
            <IconButton icon="trash" label={COPY.action.remove} onClick={() => setRemoving(s)} />
          )}
        </>
      ),
      tip: (s) => s.name,
      phone: 'drop',
    },
  ]

  const save = async (secretName: string, secretValue: string) => {
    setBusy(true)
    setError(null)
    try {
      await setSecret.mutateAsync({ name: secretName, value: secretValue })
      setValue('')
      setAdding(false)
      setReplacing(null)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    } finally {
      setBusy(false)
    }
  }

  const closeAdd = () => {
    setValue('')
    setName('')
    setAdding(false)
  }
  const closeReplace = () => {
    setValue('')
    setReplacing(null)
  }

  return (
    <>
      <Card title={COPY.label.stored} tip={COPY.tip.stored}>
        <div id="se-stored" tabIndex={-1}>
          <ListGrid
            id="secrets"
            columns={columns}
            groups={[{ key: 'secrets', rows }]}
            rowKey={(s) => s.name}
            empty={<EmptyState title={text('noSecrets')} />}
          />
        </div>
        <Button variant="primary" size="sm" icon="plus" onClick={() => setAdding(true)}>
          {COPY.action.add}
        </Button>
      </Card>

      <Modal
        title={text('addSecretTitle')}
        open={adding}
        onClose={closeAdd}
        footer={
          <>
            <Button variant="ghost" onClick={closeAdd}>
              {COPY.action.cancel}
            </Button>
            <Button variant="primary" pending={busy} disabled={name.trim() === '' || value === ''} onClick={() => void save(name.trim(), value)}>
              {COPY.action.add}
            </Button>
          </>
        }
      >
        {error ? <Banner tone="err" title={error} /> : null}
        <Field label={COPY.label.secretName}>
          <input className="u-input" value={name} aria-label={COPY.label.secretName} onChange={(e) => setName(e.target.value)} />
        </Field>
        <Field label={COPY.label.secretValue} tip={COPY.tip.secretValue}>
          <SecretValue value={value} onChange={setValue} label={COPY.label.secretValue} />
        </Field>
      </Modal>

      <Modal
        title={text('replaceSecretTitle')}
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
              disabled={value === ''}
              onClick={() => void save(replacing?.name ?? '', value)}
            >
              {COPY.action.replace}
            </Button>
          </>
        }
      >
        {error ? <Banner tone="err" title={error} /> : null}
        <Field label={COPY.label.secretValue} tip={COPY.tip.secretValue}>
          <SecretValue value={value} onChange={setValue} label={COPY.label.secretValue} />
        </Field>
      </Modal>

      <ConfirmModal
        title={text('removeSecretTitle')}
        open={removing !== null}
        onClose={() => setRemoving(null)}
        onConfirm={async () => {
          if (!removing) return
          await removeSecret.mutateAsync(removing.name)
          setRemoving(null)
        }}
        confirmLabel={COPY.action.remove}
      >
        <p>{text('removeSecretAsk')}</p>
        {removing && readersOf(removing).length > 0 ? (
          <p>{text('secretReaders').replace('{reader}', readersOf(removing).join(', '))}</p>
        ) : null}
      </ConfirmModal>
    </>
  )
}
