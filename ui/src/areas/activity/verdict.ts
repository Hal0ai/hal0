import type { PluginHealth } from '../../api/v2/types'
import { toSlotLog } from '../../app/links'
import { toHash } from '../../app/route'
import { bytes, type Tone } from '../../ui'
import { pieceTip } from './copy'

/** The slot facts the verdict needs; the shape the adapter hands over. */
export interface VerdictSlot {
  name: string
  state: string
}

export interface VerdictProblem {
  tone: Tone
  /** A short name, never a sentence. The full sentence is the tip. */
  label: string
  tip: string
  /** Where the operator goes to see the reason. */
  href: string
  /** Set when the problem is about one slot, so the strip can link to it. */
  slot?: string
}

export interface VerdictInput {
  slots: VerdictSlot[]
  health: PluginHealth[]
  engine: { state: string }
  disk: { freeBytes: number; totalBytes?: number }
  /** Optional: absent in a caller that does not read them. */
  /** Hottest chip, degrees C; null when no sensor answers. */
  tempC?: number | null
  /** Error counts per slot over the last hour and the last 7 days. */
  errors?: { slot: string; hourRequests: number; hourErrors: number; weekRequests: number; weekErrors: number }[]
}

/** A slot in this state did not come up. */
export const FAILED_SLOT_STATES = new Set(['error'])

/** Below this share free the models disk is nearly full. */
export const DISK_LOW_SHARE = 0.1
/** With no total known, below this the disk cannot take a model pull. */
export const DISK_LOW_BYTES = 50 * 1024 * 1024 * 1024

/** At or above this the box is running hot. */
export const HOT_C = 80
/** A slot fails more often when its last hour is at least this share and this many times its week. */
export const FAIL_MIN_RATE = 0.03
export const FAIL_MIN_FACTOR = 2
/** Too few requests to say anything about a rate. */
export const FAIL_MIN_REQUESTS = 20

const pctOf = (n: number) => `${(n * 100).toFixed(1)}%`

const logHref = (source: string) => toHash({ area: 'activity', tab: 'logs', params: { source } })
const nowHref = toHash({ area: 'activity', tab: 'now', params: {} })

/** The problems worth a look, worst first. An empty list means all quiet. */
export function verdict(input: VerdictInput): VerdictProblem[] {
  const out: VerdictProblem[] = []

  for (const slot of input.slots) {
    if (!FAILED_SLOT_STATES.has(slot.state)) continue
    out.push({
      tone: 'err',
      label: slot.name,
      tip: `Slot ${slot.name} did not load. Its log has the reason.`,
      href: toHash(toSlotLog(slot.name)),
      slot: slot.name,
    })
  }

  for (const health of input.health) {
    for (const [piece, state] of Object.entries(health.pieces)) {
      if (state !== 'degraded') continue
      out.push({
        tone: 'warn',
        label: health.agent,
        tip: pieceTip(piece, true),
        href: nowHref,
      })
    }
  }

  for (const health of input.health) {
    if (health.granted_tools !== 'not_listed') continue
    out.push({
      tone: 'warn',
      label: health.agent,
      tip: 'Its operator tools are not listed yet. It retries until hal0 answers.',
      href: nowHref,
    })
  }

  if (input.engine.state === 'down') {
    out.push({
      tone: 'err',
      label: 'Engine',
      tip: 'The Hermes engine is not answering. Its log has the reason.',
      href: logHref('system'),
    })
  }

  const total = input.disk.totalBytes ?? 0
  const diskLow = total > 0 ? input.disk.freeBytes / total <= DISK_LOW_SHARE : input.disk.freeBytes > 0 && input.disk.freeBytes < DISK_LOW_BYTES
  if (input.disk.freeBytes > 0 && diskLow) {
    out.push({
      tone: 'warn',
      label: 'Disk',
      tip: `The models disk has ${bytes(input.disk.freeBytes)} free. A model pull may fail.`,
      href: nowHref,
    })
  }

  for (const e of input.errors ?? []) {
    if (e.hourRequests < FAIL_MIN_REQUESTS) continue
    const hour = e.hourErrors / e.hourRequests
    const week = e.weekRequests > 0 ? e.weekErrors / e.weekRequests : 0
    if (hour < FAIL_MIN_RATE || hour < week * FAIL_MIN_FACTOR) continue
    out.push({
      tone: 'warn',
      label: e.slot,
      tip: `${pctOf(hour)} of its requests failed in the last hour, up from ${pctOf(week)} over the week.`,
      href: toHash({ area: 'activity', tab: 'events', params: {} }),
      slot: e.slot,
    })
  }

  if (input.tempC != null && input.tempC >= HOT_C) {
    out.push({
      tone: 'warn',
      label: 'Temperature',
      tip: `The box is at ${Math.round(input.tempC)} C. Sustained heat slows every slot.`,
      href: nowHref,
    })
  }

  return out
}
