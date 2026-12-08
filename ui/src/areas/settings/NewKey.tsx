import { useState } from 'react'
import { useAddInstall } from '../../api/v2/agents'
import type { Agent } from '../../api/v2/types'
import { Banner, Button, CopyButton, Field, Modal, Select, TextInput } from '../../ui'
import { COPY, text } from './copy'

export interface NewKeyProps {
  open: boolean
  agents: Agent[]
  onClose(): void
}

/** Make a key for an agent. The key is shown once and kept nowhere. */
export function NewKey({ open, agents, onClose }: NewKeyProps) {
  const [agent, setAgent] = useState('')
  const [label, setLabel] = useState('')
  const [shown, setShown] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const chosen = agent || agents[0]?.name || ''
  const add = useAddInstall(chosen)

  const close = () => {
    setShown(null)
    setLabel('')
    setError(null)
    onClose()
  }
  const make = async () => {
    setError(null)
    try {
      const out = await add.run({ label: label.trim() || chosen, memory_mode: 'hooks' })
      setShown(out.key)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    }
  }

  if (shown !== null) {
    return (
      <Modal title={text('newKey')} open={open} onClose={close} footer={<Button variant="primary" onClick={close}>{COPY.action.close}</Button>}>
        <p>{text('keyShownOnce')}</p>
        <code className="se-key">{shown}</code>
        <CopyButton value={shown} label={COPY.action.copy} />
      </Modal>
    )
  }
  return (
    <Modal
      title={text('newKey')}
      open={open}
      onClose={close}
      footer={
        <>
          <Button variant="ghost" onClick={close}>{COPY.action.cancel}</Button>
          <Button variant="primary" pending={add.pending} disabled={!chosen} onClick={() => void make()}>{COPY.action.makeKey}</Button>
        </>
      }
    >
      {error ? <Banner tone="err" title={error} /> : null}
      <Field label={COPY.label.holder}>
        <Select label={COPY.label.holder} value={chosen} options={agents.map((a) => ({ value: a.name, label: a.name }))} onChange={setAgent} />
      </Field>
      <Field label={COPY.label.keyName}>
        <TextInput label={COPY.label.keyName} value={label} onChange={setLabel} />
      </Field>
    </Modal>
  )
}
