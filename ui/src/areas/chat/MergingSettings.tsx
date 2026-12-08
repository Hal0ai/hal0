// How a finished run of this project reaches the main branch: the merge mode, the judge, the
// test command, the protected paths and the network of the outside agents.
import { useState } from 'react'
import { chatSlots } from '../../api/v2/chat'
import type { MergeMode, Project, SlotLike } from '../../api/v2/types'
import { Button, Chip, Field, IconButton, Segmented, Select, Switch, TextInput } from '../../ui'
import { COPY, TEXT } from './copy'

export interface MergingSettingsProps {
  project: Project
  slots: SlotLike[]
  /** The slot the agent of this project talks to; the judge never runs on it. */
  leadSlot: string
  onChange(patch: Partial<Project>): Promise<void>
}

/** The paths that always ask, in every merge mode. They cannot be removed. */
const FLOORS: { path: string; tip: string }[] = [
  { path: '.github/**', tip: COPY.tip.floorCi },
  { path: '.env*', tip: COPY.tip.floorEnv },
  { path: 'lockfiles', tip: COPY.tip.floorLock },
  { path: 'credentials', tip: COPY.tip.floorCred },
]

const LOCK_RE = /(^|\/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|Cargo\.lock|poetry\.lock|uv\.lock)$/
const CRED_RE = /(^|\/)(credentials[^/]*|secrets?(\.[^/]*)?|id_rsa[^/]*|[^/]*\.pem|[^/]*\.key)$/

/** A path the built-in floors already cover. */
export function isFloor(path: string): boolean {
  return path === '.github/**' || path.startsWith('.env') || LOCK_RE.test(path) || CRED_RE.test(path)
}

export function MergingSettings({ project, slots, leadSlot, onChange }: MergingSettingsProps) {
  const [path, setPath] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [test, setTest] = useState(project.test_command ?? '')

  const judgeSlots = chatSlots(slots).filter((s) => s.name !== leadSlot)
  const custom = project.protected_paths.filter((p) => !isFloor(p))
  const willAsk = project.merge_mode !== 'manual' && (!project.judge_slot || !(project.test_command ?? '').trim())

  const addPath = async () => {
    const value = path.trim()
    if (!value) {
      setError(TEXT.pathEmpty)
      return
    }
    if (isFloor(value) || project.protected_paths.includes(value)) {
      setError(TEXT.pathDuplicate)
      return
    }
    setError(null)
    await onChange({ protected_paths: [...project.protected_paths, value] })
    setPath('')
  }

  return (
    <div className="chat-merging">
      <h3 className="chat-merging-head">{COPY.label.merging}</h3>
      <Field label={COPY.label.mergeMode} tip={COPY.tip.mergeMode}>
        <Segmented
          label={COPY.label.mergeMode}
          value={project.merge_mode}
          onChange={(v: MergeMode) => void onChange({ merge_mode: v })}
          options={[
            { value: 'manual', label: COPY.label.manual, tip: COPY.tip.manualMode },
            { value: 'smart', label: COPY.label.smart, tip: `${COPY.tip.smartMode} ${COPY.label.default}.` },
            { value: 'auto', label: COPY.label.auto, tip: COPY.tip.autoMode },
          ]}
        />
      </Field>
      {project.merge_mode === 'smart' ? (
        <Field label={COPY.label.judgeSlot} tip={COPY.tip.judge}>
          <Select
            label={COPY.label.judgeSlot}
            value={project.judge_slot ?? ''}
            onChange={(v) => void onChange({ judge_slot: v === '' ? null : v })}
            options={[{ value: '', label: COPY.label.none }, ...judgeSlots.map((s) => ({ value: s.name, label: s.name }))]}
          />
        </Field>
      ) : null}
      {willAsk ? (
        <p className="chat-note" role="note">
          {TEXT.asksYou}
        </p>
      ) : null}
      <Field label={COPY.label.testCommand} tip={COPY.tip.testCommand}>
        <span
          className="chat-field"
          onBlur={() => {
            if (test !== (project.test_command ?? '')) void onChange({ test_command: test })
          }}
        >
          <TextInput value={test} onChange={setTest} mono label={COPY.label.testCommand} />
        </span>
      </Field>
      <div className="chat-protected">
        <span className="chat-protected-label">{COPY.label.protectedPaths}</span>
        <div className="chat-protected-chips">
          {FLOORS.map((f) => (
            <Chip key={f.path} tone="warn" tip={f.tip}>
              <span className="chat-protected-chip">
                {f.path}
              </span>
            </Chip>
          ))}
          {custom.map((p) => (
            <Chip key={p} tip={COPY.tip.protected}>
              <span className="chat-protected-chip">
                {p}
                <IconButton
                  icon="close"
                  label={COPY.tip.removePath}
                  onClick={() => void onChange({ protected_paths: project.protected_paths.filter((x) => x !== p) })}
                />
              </span>
            </Chip>
          ))}
        </div>
        <div className="chat-protected-add">
          <TextInput value={path} onChange={setPath} mono label={COPY.tip.newPath} placeholder={COPY.tip.newPath} />
          <Button variant="ghost" size="sm" onClick={() => void addPath()}>
            {COPY.action.add}
          </Button>
        </div>
        {error ? (
          <p className="chat-error" role="alert">
            {error}
          </p>
        ) : null}
      </div>
      <div className="chat-lockdown">
        <Switch checked={project.network_lockdown} label={COPY.label.lockdown} onChange={() => {}} disabled />
        <span className="chat-lockdown-label">{COPY.label.lockdown}</span>
        <Chip tip={COPY.tip.laterChip}>{COPY.label.later}</Chip>
      </div>
    </div>
  )
}
