import { useEffect, useState } from 'react'
import { useAgentInstructions, useSaveAgentInstructions } from '../../api/v2/agents'
import { Banner, Button, Field } from '../../ui'
import { COPY } from './copy'

/** One agent's standing instructions: the text its profile starts every chat from. */
export function InstructionsBox({ name }: { name: string }) {
  const current = useAgentInstructions(name)
  const save = useSaveAgentInstructions(name)
  const [draft, setDraft] = useState('')
  const [note, setNote] = useState<string | null>(null)
  const loaded = current.status === 'ok' ? current.data.text : null
  const cap = current.status === 'ok' ? current.data.cap_bytes : 0
  useEffect(() => {
    if (loaded !== null) setDraft(loaded)
    setNote(null)
  }, [loaded, name])
  if (loaded === null) return null

  const tooLong = cap > 0 && new TextEncoder().encode(draft).length > cap
  const onSave = async () => {
    setNote(null)
    try {
      await save.run({ text: draft })
      setNote(String(COPY.text.instructionsSaved))
    } catch {
      setNote(null)
    }
  }
  return (
    <section className="agents-section agents-instructions" data-testid="agent-instructions">
      <h3 className="agents-section-title">{String(COPY.text.instructionsTitle)}</h3>
      <p className="agents-note">{String(COPY.text.instructionsNote)}</p>
      <Field label={String(COPY.text.instructionsTitle)} error={tooLong ? String(COPY.text.instructionsTooLong) : undefined}>
        <textarea className="u-input" rows={8} value={draft} onChange={(e) => setDraft(e.target.value)} />
      </Field>
      <Button variant="primary" size="sm" pending={save.pending} disabled={draft === loaded || tooLong} onClick={() => void onSave()}>
        {String(COPY.action.saveInstructions)}
      </Button>
      {save.error ? <Banner tone="err" title={String(COPY.text.instructionsFailed)} tip={save.error} /> : null}
      {note ? <p className="agents-note">{note}</p> : null}
    </section>
  )
}
