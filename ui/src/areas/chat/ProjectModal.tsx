// A project: its name, the agent that works in it, where its folder is and what it tells that
// agent. The name is required; the slug and the memory tag follow from it.
import { useState } from 'react'
import type { Agent, Project } from '../../api/v2/types'
import { Banner, Button, Field, Modal, Segmented, Select, TextInput } from '../../ui'
import { COPY, TEXT } from './copy'
import { TagChip } from './TagChip'
import { TextArea } from './TextArea'

export interface ProjectModalProps {
  project: Project | null
  agents: Agent[]
  onSave(p: Project): Promise<void>
  onClose(): void
}

/** The slug of a project name: lower case, dashes, at most forty characters. */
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
  const [agent, setAgent] = useState(project?.default_agent ?? agents[0]?.name ?? '')
  const [folder, setFolder] = useState(project?.path ?? '')
  const [mode, setMode] = useState<'new' | 'existing'>(project ? 'existing' : 'new')
  const [instructions, setInstructions] = useState(project?.instructions ?? '')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)

  const slug = project?.slug ?? slugify(name)
  const ready = name.trim().length > 0

  const save = async () => {
    if (!ready || pending) return
    setPending(true)
    setError(null)
    try {
      await onSave({
        slug,
        name: name.trim(),
        path: folder,
        default_agent: agent,
        instructions,
        merge_mode: project?.merge_mode ?? 'smart',
        judge_slot: project?.judge_slot ?? null,
        protected_paths: project?.protected_paths ?? [],
        test_command: project?.test_command ?? null,
        network_lockdown: project?.network_lockdown ?? false,
      })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      title={project ? COPY.action.save : COPY.label.newProject}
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
      <Field label={COPY.label.name} tip={COPY.tip.projectName}>
        <TextInput value={name} onChange={setName} label={COPY.label.name} placeholder={COPY.label.name} />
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
      <Field label={COPY.label.folder} tip={COPY.tip.projectFolder}>
        <Segmented
          label={COPY.label.folder}
          value={mode}
          onChange={(v) => setMode(v)}
          options={[
            { value: 'new', label: COPY.label.newFolder },
            { value: 'existing', label: COPY.label.existingFolder },
          ]}
        />
        <TextInput value={folder} onChange={setFolder} mono label={COPY.label.folder} placeholder={COPY.label.folder} />
      </Field>
      <Field label={COPY.label.instructions} tip={COPY.tip.projectInstructions}>
        <TextArea value={instructions} onChange={setInstructions} label={COPY.label.instructions} />
      </Field>
      {error ? <Banner tone="err" title={error} /> : null}
    </Modal>
  )
}
