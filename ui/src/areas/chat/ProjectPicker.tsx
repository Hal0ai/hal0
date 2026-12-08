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
      className="chat-mpop"
      up
      title={inChat ? TEXT.moveTo : TEXT.startIn}
      items={[
        ...projects.map((p) => ({
          key: p.slug,
          label: p.name,
          sub: p.path,
          lead: (
            <span className="chat-mpop-folder">
              <Icon name="folder" />
            </span>
          ),
          checked: project?.slug === p.slug,
          onSelect: () => onPick(p.slug),
        })),
        {
          key: '',
          label: COPY.label.noProject,
          lead: <span className="chat-mpop-blank" />,
          checked: project === null,
          onSelect: () => onPick(null),
        },
        { key: '+new', label: COPY.label.newProjectMore, rule: true, onSelect: onNewProject },
      ]}
    />
  )
}
