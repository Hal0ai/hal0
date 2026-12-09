import { useState, type ReactNode } from 'react'
import { Button } from './Button'
import { Banner } from './Banner'
import { Field, TextInput } from './Field'
import { Modal } from './Modal'

export interface ConfirmModalProps {
  title: string
  open: boolean
  onClose: () => void
  onConfirm: () => Promise<void>
  confirmLabel: string
  typeToConfirm?: string
  cancelLabel?: string
  /** One line under the title. */
  purpose?: string
  /** What this affects: one line each, shown as a list. */
  affects?: string[]
  /** Why the action cannot run yet, when it cannot. */
  why?: string
  children?: ReactNode
}

export function ConfirmModal({ title, open, onClose, onConfirm, confirmLabel, typeToConfirm, cancelLabel = 'Cancel', purpose, affects, why, children }: ConfirmModalProps) {
  const [typed, setTyped] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // A name that is not known yet (empty) can never be typed, so the action stays locked.
  const matches = typeToConfirm === undefined || (typeToConfirm !== '' && typed === typeToConfirm)

  const run = async () => {
    if (pending || !matches) return
    setPending(true)
    setError(null)
    try {
      await onConfirm()
      setTyped('')
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={title}
      purpose={purpose}
      size="sm"
      open={open}
      pending={pending}
      onClose={onClose}
      onSubmit={typeToConfirm !== undefined ? () => void run() : undefined}
      notice={error ? <Banner tone="err" title={error} /> : null}
      why={!matches ? (why ?? (typeToConfirm ? `Type ${typeToConfirm} to continue` : undefined)) : undefined}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {cancelLabel}
          </Button>
          <Button variant="danger" pending={pending} disabled={!matches} tip={!matches ? why : undefined} onClick={() => void run()}>
            {confirmLabel}
          </Button>
        </>
      }
    >
      {children}
      {affects && affects.length > 0 ? (
        <ul className="u-ov-affects">
          {affects.map((a) => (
            <li key={a}>{a}</li>
          ))}
        </ul>
      ) : null}
      {typeToConfirm !== undefined ? (
        <Field label={typeToConfirm}>
          <TextInput value={typed} onChange={setTyped} mono label={typeToConfirm} />
        </Field>
      ) : null}
    </Modal>
  )
}
