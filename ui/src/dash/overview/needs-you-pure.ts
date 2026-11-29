// hal0 Overview v2 — Needs you: the pure merge of every attention source into one ordered inbox,
// plus the all-clear line. The component (needs-you.jsx) supplies the handlers; nothing here
// touches a hook.

import type { Diagnosis, NextStep } from '@/api/hooks/useDiagnoses'
import { actionForNextStep } from '../diagnostics/next-step-actions'
import type { HealthView } from '../memory-area/area-pure'
import { healthVerdict } from '../memory-area/health-pure'
import { freeGb } from './overview-pure'

export type InboxTone = 'accent' | 'warn' | 'err' | 'info'

/** One row of `useNotifications().actionableItems`. */
export interface NotificationItem {
  key: string
  kind?: string
  tone: 'accent' | 'warn' | 'err'
  eyebrow: string
  body: unknown
  actions: Array<{ label: string; onClick: () => void; primary?: boolean; disabled?: boolean }>
}

export interface InboxAction {
  label: string
  primary?: boolean
  danger?: boolean
  disabled?: boolean
  run: () => void
}

export interface InboxItem {
  key: string
  tone: InboxTone
  eyebrow: string
  body: unknown
  actions: InboxAction[]
}

/** The slice of a Diagnosis the inbox reads; confidence and evidence stay with the doctor page. */
export type DiagnosisRow = Pick<Diagnosis, 'id' | 'severity' | 'summary' | 'next_steps'> & Partial<Diagnosis>

export interface AttentionHandlers {
  runStep?: (step: NextStep) => void
  restartDrift?: () => void
  /** The drift restart mutation is in flight: the action shows `restarting…` and is disabled. */
  driftPending?: boolean
  openDoctor?: () => void
  openAgents?: () => void
  openMemoryHealth?: () => void
}

/** What the Memory page's Health tab says, cut down to one inbox row. */
export interface MemoryAttention {
  tone: 'warn' | 'err'
  body: string
}

export interface AttentionInput {
  notifications: NotificationItem[]
  diagnoses: DiagnosisRow[]
  failing: string[]
  drift: { count: number; slots: string[]; renderErrors?: Array<{ slot: string; error: string }> } | null
  /** What stops Hermes serving (`hermesOutage`); `null` when nothing does. */
  hermesOutage?: string | null
  /** Configured Hermes profiles whose server is not answering (`downProfiles`). */
  profilesDown?: string[]
  /** `memoryAttention` of the memory health answer; `null` when memory needs nothing. */
  memory?: MemoryAttention | null
  handlers?: AttentionHandlers
}

const TONE_RANK: Record<InboxTone, number> = { err: 0, warn: 1, accent: 2, info: 3 }
const noop = () => {}

function diagnosisItem(d: DiagnosisRow, h: AttentionHandlers): InboxItem | null {
  if (d.severity === 'info') return null
  const actions: InboxAction[] = d.next_steps
    .filter((s) => s.kind === 'command' && actionForNextStep(s) !== null)
    .map((s) => ({ label: s.label, run: () => (h.runStep ?? noop)(s) }))
  if (actions.length === 0) actions.push({ label: 'open doctor', run: h.openDoctor ?? noop })
  return {
    key: `doctor:${d.id}`,
    tone: d.severity === 'warn' ? 'warn' : 'err',
    eyebrow: `doctor · ${d.id}`,
    body: d.detail ? `${d.summary} — ${d.detail}` : d.summary,
    actions,
  }
}

function driftItem(drift: NonNullable<AttentionInput['drift']>, h: AttentionHandlers): InboxItem {
  const names = drift.slots.filter(Boolean).join(', ')
  return {
    key: 'drift',
    tone: 'warn',
    eyebrow: 'update · slots need restart',
    body:
      `${drift.count} slot${drift.count === 1 ? ' needs' : 's need'} restart` +
      (names ? ` — ${names}` : '') +
      ', still running the pre-update launch command. Restarting briefly interrupts any in-flight request on those slots.' +
      (drift.renderErrors?.length ? ` Cannot render launch configuration: ${drift.renderErrors.map(({ slot, error }) => `${slot}: ${error}`).join('; ')}. Fix the configuration before restarting.` : ''),
    actions: [
      h.driftPending
        ? { label: 'restarting…', disabled: true, run: noop }
        : { label: 'restart drifted slots', run: h.restartDrift ?? noop },
    ],
  }
}

/**
 * The Memory page's own verdict as one row (#4134), so the banner cannot say "All clear" while
 * that page says something needs the operator. It is `healthVerdict`, not a second rule. Memory
 * switched off, another engine, a read still loading or a failed read give no row: the last two
 * are the banner's `checking` and `unknown`, said by `clearState`.
 */
export function memoryAttention(view: HealthView): MemoryAttention | null {
  if (view.kind === 'unreachable') return { tone: 'err', body: 'The memory engine is not answering.' }
  if (view.kind !== 'ready') return null
  const verdict = healthVerdict(view.report)
  if (verdict.kind !== 'attention') return null
  return { tone: 'warn', body: `${verdict.lead}. ${verdict.detail}` }
}

function profilesItem(down: string[], h: AttentionHandlers): InboxItem {
  return {
    key: 'agents:hermes:profiles',
    tone: 'err',
    eyebrow: 'agents · hermes',
    body:
      down.length === 1
        ? `Profile ${down[0]} is not answering.`
        : `${down.length} profiles are not answering: ${down.join(', ')}.`,
    actions: [{ label: 'open agents', run: h.openAgents ?? noop }],
  }
}

/**
 * Merge notifications, doctor diagnoses, failing health checks, a Hermes outage, agent profiles
 * that are down, the memory verdict and slot drift into one inbox.
 */
export function mergeAttention(input: AttentionInput): InboxItem[] {
  const h = input.handlers ?? {}
  const hasDrift = !!input.drift && input.drift.count > 0
  const items: InboxItem[] = []

  for (const n of input.notifications) {
    // The notification source carries its own drift row; the dedicated drift item replaces it.
    if (hasDrift && (n.key === 'update:drift' || n.kind === 'drift')) continue
    items.push({
      key: n.key,
      tone: n.tone,
      eyebrow: n.eyebrow,
      body: n.body,
      actions: n.actions.map((a) => ({ label: a.label, primary: a.primary, disabled: a.disabled, run: a.onClick })),
    })
  }
  for (const d of input.diagnoses) {
    const it = diagnosisItem(d, h)
    if (it) items.push(it)
  }
  for (const f of input.failing) {
    const name = f.split(':')[0].trim()
    items.push({
      key: `health:${name}`,
      tone: 'err',
      eyebrow: 'health check',
      body: f,
      actions: [{ label: 'open doctor', run: h.openDoctor ?? noop }],
    })
  }
  if (input.hermesOutage) {
    items.push({
      key: 'agents:hermes:outage',
      tone: 'err',
      eyebrow: 'agents · hermes',
      body: `Hermes is not serving: ${input.hermesOutage}.`,
      actions: [{ label: 'open agents', run: h.openAgents ?? noop }],
    })
  }
  if (input.profilesDown && input.profilesDown.length > 0) items.push(profilesItem(input.profilesDown, h))
  if (input.memory) {
    items.push({
      key: 'memory:health',
      tone: input.memory.tone,
      eyebrow: 'memory',
      body: input.memory.body,
      actions: [{ label: 'open memory health', run: h.openMemoryHealth ?? noop }],
    })
  }
  if (hasDrift && input.drift) items.push(driftItem(input.drift, h))

  // Array.prototype.sort is stable: sources keep their relative order inside a tone.
  return items.sort((a, b) => TONE_RANK[a.tone] - TONE_RANK[b.tone])
}

/**
 * Whether the banner may say "All clear" (#4124, #4134).
 *
 * `checking`: a source has not answered yet. An empty list then means "nothing loaded", not
 * "nothing wrong". `unknown`: a source failed, so part of the box was not measured. `known`:
 * every source answered.
 */
export type ClearState = 'checking' | 'known' | 'unknown'

/** One thing the banner's statement rests on, by the name the operator reads. */
export interface ClearSource {
  name: string
  /** Asked, and no answer yet. */
  loading: boolean
  /** The request failed and there is no earlier answer to read. */
  failed: boolean
}

/**
 * The banner's state and the sources that could not be read. A failed source outranks one
 * still loading: "Status unknown" is already true and will stay true when the other answers.
 */
export function clearState(sources: ClearSource[]): { state: ClearState; unread: string[] } {
  const unread = sources.filter((s) => s.failed).map((s) => s.name)
  if (unread.length > 0) return { state: 'unknown', unread }
  return { state: sources.some((s) => s.loading) ? 'checking' : 'known', unread }
}

const CLEAR_LEAD: Record<ClearState, string> = {
  checking: 'Checking…',
  known: 'All clear',
  unknown: 'Status unknown',
}

export interface AllClearInput {
  /** Defaults to `known`. */
  state?: ClearState
  /** Sources that could not be read, named after the lead. */
  unread?: string[]
  /** True only when the doctor feed answered; otherwise the line must not claim `doctor ok`. */
  doctorKnown: boolean
  slotsHealthy: [number, number]
  diskFreeMb: number | null
  channel: string | null
  available: string | null
  checkedAt: Date
}

const pad2 = (n: number) => String(n).padStart(2, '0')

export function allClearLine(i: AllClearInput): string {
  const disk =
    typeof i.diskFreeMb === 'number' && Number.isFinite(i.diskFreeMb)
      ? `${freeGb(i.diskFreeMb)} GB`
      : '—'
  const state = i.state ?? 'known'
  // While checking, the doctor feed is simply not in yet: saying "unavailable" would be a guess.
  const doctor = i.doctorKnown ? 'doctor ok' : state === 'checking' ? 'doctor pending' : 'doctor unavailable'
  const parts = [CLEAR_LEAD[state]]
  if (i.unread && i.unread.length > 0) parts.push(`could not read ${i.unread.join(', ')}`)
  parts.push(doctor)
  // No slot list yet (still loading, or none configured): say nothing rather than "0/0".
  if (i.slotsHealthy[1] > 0) parts.push(`${i.slotsHealthy[0]}/${i.slotsHealthy[1]} slots healthy`)
  parts.push(`disk ${disk} free`)
  if (i.channel) parts.push(i.available ? `${i.available} available on ${i.channel}` : `up to date on ${i.channel}`)
  parts.push(`checked ${pad2(i.checkedAt.getHours())}:${pad2(i.checkedAt.getMinutes())}`)
  return parts.join(' · ')
}
