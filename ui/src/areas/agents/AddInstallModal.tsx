import { useEffect, useState } from 'react'
import { useAddInstall, useCreateAgent } from '../../api/v2/agents'
import type { Agent, AgentKind, Install } from '../../api/v2/types'
import { Banner, Button, CopyButton, Field, Modal, Segmented, TextInput, copyWithToast } from '../../ui'
import { COPY, HOOK_COMMAND, KIND_LABEL, MCP_COMMAND, fill, isReservedName } from './copy'
import { KeyShown, useDropKeyResults } from './KeyShown'
import './agents.css'

export interface AddInstallModalProps {
  /** The agent that gets the install. Null creates a new agent. */
  agent: Agent | null
  /** The install to offer automatic memory for. Set when a row turns it on. */
  install?: Install | null
  open: boolean
  onClose(): void
  /** Where the agent reaches hal0. The command names it. */
  baseUrl: string
}

type Step = 'kind' | 'command' | 'key' | 'keyshown' | 'memory'

const KINDS: AgentKind[] = ['claude-code', 'codex', 'oh-my-pi', 'generic-mcp']

/** Add an install: the command the agent runs, the generic key, and the automatic memory offer. */
export function AddInstallModal({ agent, install, open, onClose, baseUrl }: AddInstallModalProps) {
  const createAgent = useCreateAgent()
  const [step, setStep] = useState<Step>('kind')
  const [kind, setKind] = useState<AgentKind>('claude-code')
  const [name, setName] = useState('')
  const [label, setLabel] = useState('')
  const [key, setKey] = useState<string | null>(null)
  const [warning, setWarning] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const dropKeyResults = useDropKeyResults()
  const addInstall = useAddInstall(agent?.name ?? name.trim())

  const agentName = agent?.name ?? ''
  const agentKind = agent?.kind ?? kind
  const command = MCP_COMMAND[agentKind] ? fill(MCP_COMMAND[agentKind], { url: baseUrl }) : ''
  const hook = HOOK_COMMAND[agentKind] ? fill(HOOK_COMMAND[agentKind], { url: baseUrl }) : ''

  // Every open starts at the first step; the key of a past open is gone.
  useEffect(() => {
    if (!open) return
    setStep(install ? 'memory' : agent ? (agent.kind === 'generic-mcp' ? 'key' : 'command') : 'kind')
    setKind('claude-code')
    setName('')
    setLabel('')
    setKey(null)
    setWarning('')
    setError(null)
    setBusy(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, agent?.name, install?.id])

  const nameShape = agent !== null || /^[a-z][a-z0-9-]{0,31}$/.test(name)
  const nameKept = agent === null && isReservedName(name)
  const nameValid = nameShape && !nameKept
  const labelOk = label.trim().length > 0
  const canShowKey = nameValid && labelOk

  const showKey = async () => {
    if (!canShowKey || busy) return
    setBusy(true)
    setError(null)
    try {
      if (!agent) await createAgent.run({ name: name.trim(), kind: 'generic-mcp' })
      const out = await addInstall.run({ label: label.trim(), memory_mode: 'tools-only' })
      setKey(out.key)
      dropKeyResults()
      setWarning(out.warning)
      setStep('keyshown')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(COPY.text.addFailed))
    } finally {
      setBusy(false)
    }
  }

  const supportsMemory = agentKind !== 'generic-mcp'

  const body = () => {
    if (step === 'kind') {
      return (
        <>
          <Field label={COPY.label.kind} tip={COPY.tip.kindPick}>
            <Segmented
              label={COPY.label.kind}
              value={kind}
              options={KINDS.map((k) => ({ value: k, label: KIND_LABEL[k] }))}
              onChange={(v) => setKind(v)}
            />
          </Field>
          <div className="agents-modal-actions">
            <Button variant="ghost" onClick={onClose}>
              {COPY.action.cancel}
            </Button>
            <Button
              variant="primary"
              onClick={() => setStep(kind === 'generic-mcp' ? 'key' : 'command')}
            >
              {COPY.action.continue}
            </Button>
          </div>
        </>
      )
    }

    if (step === 'command') {
      return (
        <>
          <p className="agents-note">{String(COPY.text.cmdNote)}</p>
          <pre className="agents-command mono">{command}</pre>
          <div className="agents-modal-actions">
            <CopyButton value={command} label={COPY.action.copy} />
          </div>
          <div className="agents-modal-actions">
            <Button variant="ghost" onClick={() => setStep('key')}>
              {COPY.action.cantSignIn}
            </Button>
            <Button variant="primary" onClick={() => setStep(supportsMemory ? 'memory' : 'keyshown')}>
              {COPY.action.signedIn}
            </Button>
          </div>
        </>
      )
    }

    if (step === 'key') {
      return (
        <>
          <p className="agents-note">{String(COPY.text.keyNote)}</p>
          {agent ? null : (
            <Field label={COPY.label.name} tip={COPY.tip.nameHint} error={nameValid ? undefined : String(nameShape ? COPY.text.nameReserved : COPY.text.nameInvalid)}>
              <TextInput value={name} onChange={setName} label={COPY.label.name} />
            </Field>
          )}
          <Field label={COPY.label.installLabel} tip={COPY.tip.labelHint} error={labelOk ? undefined : String(COPY.text.labelRequired)}>
            <TextInput value={label} onChange={setLabel} label={COPY.label.installLabel} />
          </Field>
          <div className="agents-modal-actions">
            <Button variant="ghost" onClick={onClose}>
              {COPY.action.cancel}
            </Button>
            <Button variant="primary" pending={busy} disabled={!canShowKey} onClick={() => void showKey()}>
              {COPY.action.showKey}
            </Button>
          </div>
        </>
      )
    }

    if (step === 'keyshown') {
      return (
        <>
          {key ? <KeyShown value={key} warning={warning} /> : null}
          <div className="agents-modal-actions">
            <Button variant="primary" onClick={onClose}>
              {COPY.action.done}
            </Button>
          </div>
        </>
      )
    }

    return (
      <>
        <p className="agents-note">{String(COPY.text.memoryNote)}</p>
        <pre className="agents-command mono">{hook}</pre>
        <div className="agents-modal-actions">
          <Button
            variant="primary"
            icon="copy"
            onClick={() => {
              void copyWithToast(hook)
              onClose()
            }}
          >
            {COPY.action.copy}
          </Button>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.skip}
          </Button>
        </div>
      </>
    )
  }

  return (
    <Modal title={COPY.action.add} open={open} onClose={onClose}>
      {error ? <Banner tone="err" title={error} /> : null}
      {body()}
    </Modal>
  )
}
