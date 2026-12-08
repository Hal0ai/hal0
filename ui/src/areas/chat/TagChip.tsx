// A tag as people read it: a known kind shows its icon and the string, never "kind:string".
// The raw tag stays in the tip.
import { Chip, Icon, type IconName } from '../../ui'
import { COPY } from './copy'

/** The glyph of each known kind of tag. */
const KIND_ICON: Record<string, IconName> = {
  agent: 'agents',
  slot: 'slots',
  plan: 'map',
}

/** The name of each known kind of tag, for the tip. */
const KIND_NAME: Record<string, string> = {
  project: COPY.label.projectKind,
  agent: COPY.label.agentKind,
  slot: COPY.label.slotKind,
  plan: COPY.label.planKind,
  topic: COPY.label.topicKind,
}

/**
 * The hash glyph of a topic tag. The shared icon set has no hash yet, so the chat area draws
 * it here; a follow-up on the foundation should move it into the shared set.
 */
function HashGlyph() {
  return (
    <svg
      className="chat-tag-glyph"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M9 4 7 20M17 4l-2 16M4 9h17M3 15h17" />
    </svg>
  )
}

export interface TagChipProps {
  tag: string
  /** The name of a project, when the area knows it. */
  names?: Record<string, string>
}

export function TagChip({ tag, names = {} }: TagChipProps) {
  const raw = tag.trim()
  const colon = raw.indexOf(':')
  const kind = colon > 0 ? raw.slice(0, colon) : ''
  const value = colon > 0 ? raw.slice(colon + 1) : raw
  const project = kind === 'project'
  const label = project ? names[value] ?? value : value
  const icon = project ? 'folder' : KIND_ICON[kind]
  const tip = project
    ? `${KIND_NAME.project} ${label} · tag ${raw}`
    : kind
      ? `${KIND_NAME[kind] ?? kind} ${value} · tag ${raw}`
      : `tag ${raw}`
  const glyph = project ? (
    <Icon name="folder" />
  ) : icon ? (
    <Icon name={icon} />
  ) : kind === 'topic' ? (
    <HashGlyph />
  ) : null
  return (
    <Chip tone={project ? 'accent' : undefined} tip={tip}>
      <span className="chat-tag">
        {glyph}
        <span className="chat-tag-label">{label}</span>
      </span>
    </Chip>
  )
}
