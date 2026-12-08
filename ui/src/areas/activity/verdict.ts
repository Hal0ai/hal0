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
  disk: { freeBytes: number }
}

/** A slot in this state did not come up. */
export const FAILED_SLOT_STATES = new Set(['error'])

/** Below this the models disk cannot take a model pull. */
export const DISK_LOW_BYTES = 50 * 1024 * 1024 * 1024

/** What a degraded plugin piece costs, per piece. */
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

  if (input.engine.state === 'down') {
    out.push({
      tone: 'err',
      label: 'Engine',
      tip: 'The Hermes engine is not answering. Its log has the reason.',
      href: logHref('system'),
    })
  }

  if (input.disk.freeBytes > 0 && input.disk.freeBytes < DISK_LOW_BYTES) {
    out.push({
      tone: 'warn',
      label: 'Disk',
      tip: `The models disk has ${bytes(input.disk.freeBytes)} free. A model pull may fail.`,
      href: nowHref,
    })
  }

  return out
}
