// A project: the folder it works in, its name, the agent that starts its chats and what it tells
// that agent. The box registers the folder (an existing git repository); the name, agent and
// instructions are kept in this browser until the box stores them (projectMeta.ts).
import { useState } from 'react'
import type { Agent, Project } from '../../api/v2/types'
import { Banner, Button, Field, Modal, Select, TextInput } from '../../ui'
import { COPY, TEXT } from './copy'
import { folderName } from './projects'
import { TagChip } from './TagChip'
import { TextArea } from './TextArea'

/** What the form hands over. The slug is the box's to name for a new project. */
export interface ProjectForm {
  path: string
  name: string
  default_agent: string
  instructions: string
}

export interface ProjectModalProps {
  project: Project | null
  agents: Agent[]
  onSave(form: ProjectForm): Promise<void>
  onClose(): void
}

/** The slug of a folder name: lower case, dashes (the box spells it the same way from the folder). */
export function slugify(name: string): string {
  return (
    name
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-|-$/g, '')
      .slice(0, 40) || 'new-project'
  )
}

export function ProjectModal({ project, agents, onSave, onClose }: ProjectModalProps) {
  const [name, setName] = useState(project?.name ?? '')
  const [named, setNamed] = useState(Boolean(project))
  const [agent, setAgent] = useState(project?.default_agent || agents[0]?.name || '')
  const [folder, setFolder] = useState(project?.path ?? '')
  const [instructions, setInstructions] = useState(project?.instructions ?? '')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)

  const slug = project?.slug ?? slugify(folderName(folder))
  const ready = name.trim().length > 0 && folder.trim().length > 0

  // Until the name is typed, it follows the folder.
  const setFolderPath = (v: string) => {
    setFolder(v)
    if (!named) setName(v.trim() ? folderName(v.trim()) : '')
  }

  const save = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      await onSave({ path: folder.trim(), name: name.trim(), default_agent: agent, instructions })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={project ? COPY.action.editProject : COPY.label.newProject}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" pending={pending} disabled={!ready} onClick={() => void save()}>
            {project ? COPY.action.save : COPY.action.create}
          </Button>
        </>
      }
    >
      <Field label={COPY.label.folder} tip={project ? COPY.tip.folderLocked : COPY.tip.folderGit}>
        {project ? (
          <span className="chat-path">{folder}</span>
        ) : (
          <TextInput value={folder} onChange={setFolderPath} mono label={COPY.label.folder} placeholder={TEXT.gitFolder} />
        )}
      </Field>
      <Field label={COPY.label.name} tip={COPY.tip.projectName}>
        <TextInput
          value={name}
          onChange={(v) => {
            setName(v)
            setNamed(true)
          }}
          label={COPY.label.name}
          placeholder={COPY.label.name}
        />
      </Field>
      <div className="chat-tag-preview">
        <TagChip tag={`project:${slug}`} names={{ [slug]: name.trim() || slug }} />
      </div>
      <Field label={COPY.label.defaultAgent} tip={COPY.tip.defaultAgent}>
        <Select
          label={COPY.label.defaultAgent}
          value={agent}
          onChange={setAgent}
          options={agents.map((a) => ({ value: a.name, label: a.name }))}
        />
      </Field>
      <Field label={COPY.label.instructions} tip={COPY.tip.projectInstructions}>
        <TextArea value={instructions} onChange={setInstructions} label={COPY.label.instructions} />
      </Field>
      <p className="chat-confirm">{COPY.tip.projectMeta}</p>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}
