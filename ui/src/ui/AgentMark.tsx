import { agentLane } from './lane'
import './AgentMark.css'

/** First letter of the name plus the first letter after a dash: claude-code gives CC, hal0 gives H. */
export function monogram(name: string): string {
  const parts = name.split('-').filter(Boolean)
  const head = parts[0]?.[0] ?? '?'
  const tail = parts[1]?.[0] ?? ''
  return (head + tail).toUpperCase()
}

export interface AgentMarkProps {
  name: string
  tip?: string
  /** `tile` is a solid square with a lowercase letter; only the chat area uses it. */
  variant?: 'tile'
}

export function AgentMark({ name, tip, variant }: AgentMarkProps) {
  const text = tip ?? name
  return (
    <span className="u-agent" data-lane={agentLane(name)} data-variant={variant} role="img" aria-label={text} data-tip={text} tabIndex={0}>
      {monogram(name)}
    </span>
  )
}

export interface AgentMarksProps {
  names: string[]
  max?: number
}

export function AgentMarks({ names, max = 3 }: AgentMarksProps) {
  if (names.length === 0) return null
  const shown = names.slice(0, max)
  const rest = names.slice(max)
  return (
    <span className="u-agents">
      {shown.map((n) => (
        <AgentMark key={n} name={n} />
      ))}
      {rest.length > 0 ? (
        <span className="u-agent u-agent-more" data-tip={rest.join(', ')} tabIndex={0}>
          {`+${rest.length}`}
        </span>
      ) : null}
    </span>
  )
}
