// The project of the chat being written, picked from the composer: where a new chat starts, or
// where the open chat moves to. "New project" opens the project form.
import { Icon, Menu } from '../../ui'
import type { Project } from '../../api/v2/types'
import { COPY, TEXT } from './copy'

export interface ProjectPickerProps {
  project: Project | null
  projects: Project[]
  /** True when a conversation is open: the list then moves it instead of choosing where one starts. */
  inChat: boolean
  /** The slug picked; null is no project. */
  onPick(slug: string | null): void
  onNewProject(): void
}

export function ProjectPicker({ project, projects, inChat, onPick, onNewProject }: ProjectPickerProps) {
  return (
    <Menu
      label={TEXT.projectFor}
      trigger={
        <button type="button" className="chat-pchip" data-on={project ? 'true' : undefined} data-tip={COPY.tip.project}>
          <Icon name="folder" />
          {project ? project.name : COPY.label.noProject}
        </button>
      }
      items={[
        ...projects.map((p, i) => ({
          key: p.slug,
          label: p.name,
          icon: 'folder' as const,
          checked: project?.slug === p.slug,
          tip: p.path,
          heading: i === 0 ? (inChat ? TEXT.moveTo : TEXT.startIn) : undefined,
          onSelect: () => onPick(p.slug),
        })),
        {
          key: '',
          label: COPY.label.noProject,
          checked: project === null,
          heading: projects.length === 0 ? (inChat ? TEXT.moveTo : TEXT.startIn) : undefined,
          onSelect: () => onPick(null),
        },
        { key: '+new', label: COPY.label.newProjectMore, icon: 'plus' as const, heading: COPY.label.projects, onSelect: onNewProject },
      ]}
    />
  )
}
