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
  children?: ReactNode
}

export function ConfirmModal({ title, open, onClose, onConfirm, confirmLabel, typeToConfirm, cancelLabel = 'Cancel', children }: ConfirmModalProps) {
  const [typed, setTyped] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const matches = typeToConfirm === undefined || typed === typeToConfirm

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
      open={open}
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {cancelLabel}
          </Button>
          <Button variant="danger" pending={pending} disabled={!matches} onClick={() => void run()}>
            {confirmLabel}
          </Button>
        </>
      }
    >
      {children}
      {typeToConfirm !== undefined ? (
        <Field label={typeToConfirm}>
          <TextInput value={typed} onChange={setTyped} mono label={typeToConfirm} />
        </Field>
      ) : null}
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}
