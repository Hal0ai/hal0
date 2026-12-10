// What a lane card shows of a slot (#4628): the mark of its state and the throughput line.
import type { Tone } from '../../ui'
import { COPY } from './copy'
import { lanePhase, type NpuSlot } from './npuSlots'

export interface LaneMark { tone: Tone; tip: string }

/** The state mark of a lane: running, starting, failed or stopped. */
export function laneMark(s: Pick<NpuSlot, 'status'>): LaneMark {
  const phase = lanePhase(s)
  if (phase === 'up') return { tone: 'ok', tip: COPY.state.running }
  if (phase === 'busy') return { tone: 'live', tip: COPY.state.loading }
  if (s.status === 'failed' || s.status === 'error') return { tone: 'err', tip: COPY.state.failed }
  return { tone: 'idle', tip: COPY.state.stopped }
}

/** A role card's mark: a role that is off is idle whatever FLM does; one that is on follows the process. */
export function roleMark(s: Pick<NpuSlot, 'status'>, on: boolean): LaneMark {
  return on ? laneMark(s) : { tone: 'idle', tip: COPY.state.stopped }
}

const whole = (v: number | null): string | null => (v !== null && v > 0 ? String(Math.round(v)) : null)

/** The throughput readout: "18 tok/s · 300 ms to first token · 4.1 GB", or null when nothing is known. */
export function laneReadout(s: Pick<NpuSlot, 'toks' | 'ttft' | 'memGb'>): string | null {
  const parts: string[] = []
  const tps = whole(s.toks)
  const ttft = whole(s.ttft)
  if (tps) parts.push(`${tps} ${COPY.label.tokPerS}`)
  if (ttft) parts.push(`${ttft} ms ${COPY.label.ttft}`)
  if (s.memGb !== null && s.memGb > 0) parts.push(`${Math.round(s.memGb * 10) / 10} GB`)
  return parts.length ? parts.join(' · ') : null
}
