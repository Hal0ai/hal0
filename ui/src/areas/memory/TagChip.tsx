import { Chip, Icon, type IconName } from '../../ui'
import { COPY } from './copy'

/** The known tag kinds. A tag with one of these is an icon plus its string, never "kind:string". */
const TAG_ICONS: Record<string, IconName> = {
  agent: 'agents',
  slot: 'slots',
  plan: 'map',
  topic: 'hash',
}

const TAG_NAMES: Record<string, string> = {
  agent: COPY.label.tagAgent,
  slot: COPY.label.tagSlot,
  plan: COPY.label.tagPlan,
  topic: COPY.label.tagTopic,
  project: COPY.label.tagProject,
}

/** One tag. The raw tag rides in the tip. */
export function TagChip({ tag }: { tag: string }) {
  const at = tag.indexOf(':')
  const kind = at > 0 ? tag.slice(0, at) : ''
  const value = at > 0 ? tag.slice(at + 1) : tag
  if (kind === 'project') {
    return (
      <Chip tone="accent" tip={`${TAG_NAMES.project} ${value} · ${tag}`}>
        <Icon name="folder" />
        {value}
      </Chip>
    )
  }
  const icon = TAG_ICONS[kind]
  if (!icon) return <Chip tip={tag}>{tag}</Chip>
  const name = TAG_NAMES[kind] ?? kind
  return (
    <Chip tip={`${name} ${value} · ${tag}`}>
      <Icon name={icon} />
      {value}
    </Chip>
  )
}
