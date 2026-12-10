import { CopyButton } from '../../ui'
import { COPY } from './copy'

/** A command to read and copy, with what running it does. The page never runs it. */
export function CommandBox({ command, note, more }: { command: string; note: string; more?: string }) {
  return (
    <div className="mm-hp-extra">
      <span className="mm-hp-eyebrow">{COPY.label.commandToReview}</span>
      <div className="mm-hp-cmd">
        <code>{command}</code>
        <CopyButton value={command} label={COPY.label.copyCommand} />
      </div>
      <span className="mm-hp-note">{note}</span>
      {more ? <span className="mm-hp-note">{more}</span> : null}
    </div>
  )
}
