import { useRef, useState } from 'react'
import { useHardware } from '../../../api/hooks/useHardware'
import { Banner, Button, Card, ConfirmModal, Modal, Switch, toast } from '../../../ui'
import { COPY, text } from '../copy'
import { request } from '../request'
import { Row } from '../Row'

/** What a backup file holds: the settings that would change, one line each. */
export interface RestoreChange {
  key: string
  from: string | null
  to: string | null
}

/** The envelope hal0 builds for a backup and takes back for a restore. */
type Backup = Record<string, unknown>

const BACKUP = '/api/backup'
const RESTORE = '/api/backup/restore'
const RESET = '/api/settings/reset'

function save(name: string, data: Backup): void {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.click()
  URL.revokeObjectURL(url)
}

const errText = (e: unknown, key: string) => (e instanceof Error && e.message ? e.message : text(key))

/** Backup and reset: a backup leaves keys and secrets out unless the operator switches them in. */
export function BackupReset() {
  const hardware = useHardware()
  const boxName = hardware.data?.name ?? ''
  const file = useRef<HTMLInputElement>(null)

  const [withKeys, setWithKeys] = useState(false)
  const [building, setBuilding] = useState(false)
  const [backupNote, setBackupNote] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const [step, setStep] = useState<0 | 1 | 2 | 3>(0)
  const [picked, setPicked] = useState<Backup | null>(null)
  const [changes, setChanges] = useState<RestoreChange[]>([])
  const [restoring, setRestoring] = useState(false)
  const [restoreError, setRestoreError] = useState<string | null>(null)

  const makeBackup = async () => {
    setBuilding(true)
    setError(null)
    try {
      const data = await request<Backup>(BACKUP, { method: 'POST', body: { include_keys: withKeys } })
      save(withKeys ? 'hal0-backup-with-keys.json' : 'hal0-backup.json', data)
      setBackupNote(withKeys ? text('backupIncluded') : text('backupExcluded'))
      toast(text('backupReady'))
    } catch (e) {
      setError(errText(e, 'failed'))
    } finally {
      setBuilding(false)
    }
  }

  const closeRestore = () => {
    setStep(0)
    setPicked(null)
    setChanges([])
    setRestoreError(null)
  }

  const pick = async (f: File | undefined) => {
    if (!f) return
    setRestoreError(null)
    try {
      const data = JSON.parse(await f.text()) as Backup
      const out = await request<{ changes: RestoreChange[] }>(RESTORE, { method: 'POST', body: { backup: data, dry_run: true } })
      setPicked(data)
      setChanges(out.changes ?? [])
      setStep(2)
    } catch (e) {
      setRestoreError(errText(e, 'failed'))
    }
  }

  const restore = async () => {
    setRestoring(true)
    setRestoreError(null)
    try {
      await request(RESTORE, { method: 'POST', body: { backup: picked, dry_run: false } })
      toast(text('restoreDone'))
      closeRestore()
    } catch (e) {
      setRestoreError(errText(e, 'failed'))
    } finally {
      setRestoring(false)
    }
  }

  const n = changes.length

  return (
    <>
      <Card title={COPY.label.backUp}>
        <Row id="se-backup" label={text('backupRow')} desc={COPY.tip.backUp}>
          <Button variant="primary" size="sm" pending={building} onClick={() => void makeBackup()}>
            {COPY.action.backUp}
          </Button>
        </Row>
        <Row id="se-bkkeys" label={COPY.label.keysInBackup} desc={COPY.tip.backUpKeys}>
          <Switch checked={withKeys} label={COPY.label.keysInBackup} onChange={setWithKeys} />
        </Row>
        {backupNote ? <Banner tone="ok" title={backupNote} /> : null}
        {error ? <Banner tone="err" title={error} /> : null}
 </Card>
      <Card title={COPY.label.restore}>
        <Row id="se-restore" label={text('restoreRow')} desc={COPY.tip.restore}>
          <Button variant="ghost" size="sm" onClick={() => setStep(1)}>
            {COPY.action.restore}
          </Button>
        </Row>
      </Card>
      <Card title={COPY.label.reset}>
        <Row id="se-reset" label={text('resetRow')} desc={COPY.tip.reset}>
          <span id="se-reset-btn">
            <Button variant="danger" size="sm" onClick={() => setStep(3)}>
              {COPY.action.reset}
            </Button>
          </span>
        </Row>
      </Card>

      <Modal
        title={COPY.label.restore}
        open={step === 1 || step === 2}
        onClose={closeRestore}
        footer={
          <>
            <Button variant="ghost" onClick={closeRestore}>
              {COPY.action.cancel}
            </Button>
            {step === 1 ? (
              <span id="se-restore-next">
                <Button variant="primary" onClick={() => file.current?.click()}>
                  {text('pickFile')}
                </Button>
              </span>
            ) : (
              <span id="se-restore-ok">
                <Button variant="danger" pending={restoring} disabled={picked === null} onClick={() => void restore()}>
                  {COPY.action.restore}
                </Button>
              </span>
            )}
          </>
        }
      >
        {restoreError ? <Banner tone="err" title={restoreError} /> : null}
        {step === 1 ? (
          <>
            <p>{COPY.tip.restore}</p>
            <input
              ref={file}
              type="file"
              accept="application/json,.json"
              aria-label={COPY.label.restore}
              hidden
              onChange={(e) => void pick(e.target.files?.[0])}
            />
          </>
        ) : (
          <>
            <p>{text('restoreReview').replace('{n}', String(n)).replace('{s}', n === 1 ? '' : 's')}</p>
            <ul className="se-changes">
              {changes.map((c) => (
                <li key={c.key}>
                  <span className="se-mono">{c.key}</span> {c.from ?? ''} → {c.to ?? ''}
                </li>
              ))}
            </ul>
          </>
        )}
      </Modal>

      <ConfirmModal
        title={COPY.label.reset}
        open={step === 3}
        onClose={() => setStep(0)}
        confirmLabel={COPY.action.reset}
        typeToConfirm={boxName}
        onConfirm={async () => {
          await request(RESET, { method: 'POST', body: {} })
          toast(text('resetDone'))
        }}
      >
        <p>{text('resetNeedsName')}</p>
      </ConfirmModal>
    </>
  )
}
