// The panel of a project: what it is, how its runs reach the main branch, and what can be done
// with it.
import { useState } from 'react'
import type { Agent, Project, Session, SlotLike } from '../../api/v2/types'
import { Button, ConfirmModal, Drawer, Switch } from '../../ui'
import { COPY } from './copy'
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
  onEdit(p: Project): Promise<void>
  onDelete(body: { slug: string; keep_chats: boolean; delete_folder: boolean }): Promise<void>
  onChange(patch: Partial<Project>): Promise<void>
}

export function ProjectDrawer({
  project,
  agents,
  sessions,
  slots,
  leadSlot,
  open,
  onClose,
  onEdit,
  onDelete,
  onChange,
}: ProjectDrawerProps) {
  const [confirming, setConfirming] = useState(false)
  const [deleteFolder, setDeleteFolder] = useState(false)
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
          <Button variant="ghost" size="sm" onClick={() => void onEdit(project)}>
            {COPY.action.save}
          </Button>
        </>
      }
    >
      <ProjectHome project={project} agents={agents} sessions={sessions} />
      <MergingSettings project={project} slots={slots} leadSlot={leadSlot} onChange={onChange} />
      {confirming ? (
        <ConfirmModal
          title={COPY.action.delete}
          open
          onClose={() => setConfirming(false)}
          onConfirm={async () => {
            await onDelete({ slug: project.slug, keep_chats: keepChats, delete_folder: deleteFolder })
          }}
          confirmLabel={COPY.action.delete}
          typeToConfirm={project.name}
        >
          <div className="chat-delete">
            <p className="chat-confirm">{project.name}</p>
            <div className="chat-delete-row">
              <Switch checked={keepChats} label={COPY.tip.keepChats} onChange={setKeepChats} />
              <span className="chat-reach-label">{COPY.tip.keepChats}</span>
            </div>
            <div className="chat-delete-row">
              <Switch checked={deleteFolder} label={COPY.tip.deleteFolder} onChange={setDeleteFolder} />
              <span className="chat-reach-label">{COPY.tip.deleteFolder}</span>
            </div>
          </div>
        </ConfirmModal>
      ) : null}
    </Drawer>
  )
}
