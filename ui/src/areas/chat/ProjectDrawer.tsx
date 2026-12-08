// The panel of a project: what it is, how its runs reach the main branch, and what can be done
// with it.
import { useState } from 'react'
import type { Agent, Project, Session, SlotLike } from '../../api/v2/types'
import { Button, ConfirmModal, Drawer, Segmented, bytes } from '../../ui'
import { COPY, TEXT } from './copy'
import { MergingSettings } from './MergingSettings'
import { ProjectHome } from './ProjectHome'

export interface ProjectDrawerProps {
  project: Project
  agents: Agent[]
  sessions: Session[]
  slots: SlotLike[]
  /** The slot the agent of this project talks to. */
  leadSlot: string
  open: boolean
  onClose(): void
  /** The files of the folder, names and sizes; empty while they load or when the folder has none. */
  files?: { path: string; size: number }[]
  /** True when the box stopped the listing at its cap. */
  filesTruncated?: boolean
  onEdit(p: Project): void
  onDelete(body: { slug: string; keep_chats: boolean }): Promise<void>
  onChange(patch: Partial<Project>): Promise<void>
}

export function ProjectDrawer({
  project,
  agents,
  sessions,
  slots,
  leadSlot,
  open,
  files = [],
  filesTruncated = false,
  onClose,
  onEdit,
  onDelete,
  onChange,
}: ProjectDrawerProps) {
  const [confirming, setConfirming] = useState(false)
  const [keepChats, setKeepChats] = useState(true)

  return (
    <Drawer
      title={project.name}
      open={open}
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" size="sm" onClick={() => setConfirming(true)}>
            {COPY.action.delete}
          </Button>
          <span className="chat-spacer" />
          <Button variant="ghost" size="sm" onClick={() => onEdit(project)}>
            {COPY.action.edit}
          </Button>
        </>
      }
    >
      <ProjectHome project={project} agents={agents} sessions={sessions} />
      <section className="chat-files" aria-label={TEXT.folderFiles}>
        <h3 className="chat-files-title">
          {COPY.label.filesCount}
          <span className="chat-files-n">{filesTruncated ? `${files.length}+` : files.length}</span>
        </h3>
        {files.length === 0 ? (
          <p className="chat-confirm">{TEXT.noFiles}</p>
        ) : (
          <ul className="chat-files-list">
            {files.map((f) => (
              <li key={f.path} className="chat-file" data-tip={f.path}>
                <span className="chat-file-name">{f.path}</span>
                <span className="chat-file-size">{bytes(f.size)}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
      <MergingSettings project={project} slots={slots} leadSlot={leadSlot} onChange={onChange} />
      {confirming ? (
        <ConfirmModal
          title={COPY.action.delete}
          open
          onClose={() => setConfirming(false)}
          onConfirm={async () => {
            await onDelete({ slug: project.slug, keep_chats: keepChats })
          }}
          confirmLabel={COPY.action.delete}
          typeToConfirm={project.name}
        >
          <div className="chat-delete">
            <p className="chat-confirm">{project.name}</p>
            <Segmented
              label={COPY.tip.deleteProject}
              value={keepChats ? 'keep' : 'delete'}
              onChange={(v) => setKeepChats(v === 'keep')}
              options={[
                { value: 'keep', label: COPY.label.keepChatsOpt, tip: COPY.tip.keepChats },
                { value: 'delete', label: COPY.label.deleteChatsOpt, tip: COPY.tip.deleteChats },
              ]}
            />
            <p className="chat-confirm">{keepChats ? COPY.tip.keepChats : COPY.tip.deleteChats}</p>
            <p className="chat-confirm">{COPY.tip.folderStays}</p>
          </div>
        </ConfirmModal>
      ) : null}
    </Drawer>
  )
}
