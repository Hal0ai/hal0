// What a turn is doing, in words. One pure function so every state is testable without a stream:
// ChatView and RunStatus feed it, and COPY holds every word.
import type { RunState } from '../../api/v2/types'
import type { Tone } from '../../ui'
import { duration } from '../../ui'
import { COPY, STATUS } from './copy'

/** Seconds without a new event, while a run is going, before the line says it is quiet and offers Stop. */
export const STALL_AFTER_S = 45

export interface StatusInput {
  /** The run's state from the stream, or from the start reply before the first event. */
  runState: RunState | null
  /** The stream's own verdict: it can end in 'failed' when the connection broke. */
  streamStatus: 'idle' | 'streaming' | 'done' | 'failed'
  slot: string
  hasText: boolean
  /** The tool that is running now, with seconds since it began. */
  tool: { name: string; seconds: number } | null
  pendingApprovals: number
  /** Seconds since the message was sent. */
  sinceSent: number
  /** Seconds since the last event of the run. */
  sinceEvent: number
  /** Why the run waits, when the box says. */
  queueReason?: string
  /** True from the moment the message leaves the composer until the box has made a run of it. */
  sending?: boolean
}

/** "mcp__hal0_admin__slot_list" reads "Slot list": no server prefix, spaces for underscores, sentence case. */
export function toolLabel(id: string): string {
  const bare = id.replace(/^mcp__.+?__/, '').replace(/[_\s]+/g, ' ').trim()
  if (bare === '') return id
  return bare.charAt(0).toUpperCase() + bare.slice(1)
}

export type StatusKind = 'sent' | 'waiting' | 'swapping' | 'thinking' | 'tool' | 'writing' | 'approval' | 'finished' | 'stopped' | 'failed'

export interface Status {
  kind: StatusKind
  tone: Tone
  /** The COPY.state word for the mark's tip. */
  mark: 'running' | 'done' | 'failed' | 'waiting' | 'queued' | 'swap' | 'cancelled'
  text: string
  /** The raw id behind the words, for the tooltip. */
  title?: string
  /** True when the run has been quiet past STALL_AFTER_S: the line offers Stop. */
  stalled: boolean
  /** True while the run can still be stopped. */
  open: boolean
}

export function describeStatus(i: StatusInput): Status {
  const MARKS: Record<StatusKind, Status['mark']> = {
    sent: 'running', waiting: 'queued', swapping: 'swap', thinking: 'running', tool: 'running', writing: 'running',
    approval: 'waiting', finished: 'done', stopped: 'cancelled', failed: 'failed',
  }
  const mk = (kind: StatusKind, tone: Tone, text: string, open: boolean, stalled = false): Status => ({ kind, tone, mark: MARKS[kind], text, stalled, open })
  const wait = duration(i.sinceSent)
  if (i.sending) return mk('sent', 'live', STATUS.sending, true)
  if (i.runState === 'cancelled') return mk('stopped', 'idle', STATUS.stopped, false)
  if (i.runState === 'failed' || (i.streamStatus === 'failed' && i.runState !== 'done')) return mk('failed', 'err', STATUS.failed, false)
  if (i.runState === 'done' || i.streamStatus === 'done') return mk('finished', 'ok', STATUS.finished(duration(i.sinceSent)), false)
  if (i.runState === 'queued') {
    const text = i.queueReason ? STATUS.waitSlotWhy(i.queueReason, wait) : STATUS.waitSlot(i.slot, wait)
    return mk('waiting', 'warn', text, true)
  }
  if (i.runState === 'queued-for-swap') return mk('swapping', 'warn', STATUS.swap(i.slot, wait), true)
  if (i.runState === 'waiting-approval' || i.pendingApprovals > 0) return mk('approval', 'warn', STATUS.approval, true)
  if (i.runState === null && i.streamStatus === 'idle') return mk('sent', 'live', STATUS.sent, true)
  const stalled = i.sinceEvent >= STALL_AFTER_S
  // A running tool is known work, so its line stays; a quiet run with no tool says it is quiet.
  if (i.tool) return { ...mk('tool', 'live', STATUS.tool(toolLabel(i.tool.name), duration(i.tool.seconds)), true, stalled), title: STATUS.toolTip(i.tool.name) }
  if (stalled) return mk('thinking', 'warn', STATUS.stalled(duration(i.sinceEvent)), true, true)
  if (i.hasText) return mk('writing', 'live', STATUS.writing, true)
  return mk('thinking', 'live', STATUS.thinking(duration(i.sinceSent)), true)
}
