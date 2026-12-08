// The project of the open chat, in the header: one button that opens what can be done with it.
import { Icon, Menu } from '../../ui'
import type { Project } from '../../api/v2/types'
import { COPY, TEXT } from './copy'

export interface ProjectCrumbProps {
  project: Project
  /** True when a conversation is open, so it can be taken out of the project. */
  inChat: boolean
  onNewChat(): void
  onEdit(): void
  onDetails(): void
  onReach(): void
  onRemoveChat(): void
}

export function ProjectCrumb({ project, inChat, onNewChat, onEdit, onDetails, onReach, onRemoveChat }: ProjectCrumbProps) {
  return (
    <>
      <Menu
        label={`${COPY.label.project} ${project.name}`}
        trigger={
          <button type="button" className="chat-projtop" data-tip={`${project.name} · ${project.path}`} aria-label={`${COPY.label.project} ${project.name}`}>
            <Icon name="folder" />
            <span className="chat-projtop-name">{project.name}</span>
            <Icon name="down" />
          </button>
        }
        className="chat-mpop"
        start
        title={project.name}
        titleAside={project.path}
        items={[
          { key: 'new', label: COPY.action.newChat, icon: 'plus', onSelect: onNewChat },
          { key: 'edit', label: COPY.action.edit, icon: 'edit', onSelect: onEdit },
          { key: 'details', label: COPY.action.detailsFiles, icon: 'folder', onSelect: onDetails },
          { key: 'reach', label: COPY.label.canReach, icon: 'map', onSelect: onReach },
          ...(inChat ? [{ key: 'remove', label: TEXT.removeFromProject, icon: 'close' as const, rule: true, onSelect: onRemoveChat }] : []),
        ]}
      />
      <span className="chat-slash" aria-hidden="true">
        /
      </span>
    </>
  )
}
