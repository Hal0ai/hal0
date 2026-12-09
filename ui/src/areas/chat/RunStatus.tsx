// The one status line of a turn: always there while the turn is open, never blank, never a bare
// spinner. It reads the stream and says in words what the run is doing and for how long.
import { useEffect, useRef, useState } from 'react'
import type { RunState, RichState } from '../../api/v2/types'
import { Button, StateMark } from '../../ui'
import { COPY, STATUS } from './copy'
import { describeStatus } from './status'

/** What a thread item tells the line; the turn itself supplies the slot, the text and the rich state. */
export type ItemStatus = Pick<RunStatusProps, 'runState' | 'streamStatus' | 'startedAt' | 'queueReason' | 'onStop' | 'sending'>

export interface RunStatusProps {
  runState: RunState | null
  streamStatus: 'idle' | 'streaming' | 'done' | 'failed'
  slot: string
  text: string
  rich: RichState
  /** When the run began, as the box says; the clock starts when the line appears otherwise. */
  startedAt?: string | null
  queueReason?: string
  sending?: boolean
  onStop?(): Promise<void>
}

const TICK_MS = 1000

export function RunStatus({ sending, runState, streamStatus, slot, text, rich, startedAt, queueReason, onStop }: RunStatusProps) {
  const born = useRef(Date.now())
  const [now, setNow] = useState(Date.now())
  const toolSeen = useRef<Record<string, number>>({})
  const lastEvent = useRef({ sig: '', at: Date.now() })
  const frozen = useRef<number | null>(null)

  const running = rich.steps.find((s) => s.state === 'running' && !s.skipped) ?? null
  if (running && toolSeen.current[running.tool_id] === undefined) toolSeen.current[running.tool_id] = now
  // Anything the stream added since the last look counts as news.
  const sig = `${rich.lastSeq}|${text.length}|${runState}|${rich.steps.length}`
  if (lastEvent.current.sig !== sig) lastEvent.current = { sig, at: now }

  const over = runState === 'done' || runState === 'failed' || runState === 'cancelled' || streamStatus === 'done' || streamStatus === 'failed'
  if (over && frozen.current === null) frozen.current = now
  useEffect(() => {
    if (over) return
    const id = window.setInterval(() => setNow(Date.now()), TICK_MS)
    return () => window.clearInterval(id)
  }, [over])

  const parsed = startedAt ? Date.parse(startedAt) : NaN
  const origin = Number.isFinite(parsed) && parsed <= now ? parsed : born.current
  const at = frozen.current ?? now
  const status = describeStatus({
    runState,
    streamStatus,
    slot,
    hasText: text.length > 0,
    tool: running ? { name: running.name, seconds: Math.max(0, (at - (toolSeen.current[running.tool_id] ?? at)) / 1000) } : null,
    pendingApprovals: rich.approvals.filter((a) => a.state === 'pending').length,
    sinceSent: Math.max(0, (at - origin) / 1000),
    sinceEvent: Math.max(0, (at - lastEvent.current.at) / 1000),
    queueReason,
    sending,
  })
  return (
    <div className="chat-status" role="status" data-kind={status.kind} data-stalled={status.stalled ? 'true' : 'false'}>
      <StateMark tone={status.tone} tip={COPY.state[status.mark]} />
      <span className="chat-status-text" title={status.title}>{status.text}</span>
      {status.stalled && onStop ? (
        <Button variant="ghost" size="sm" icon="stop" onClick={() => void onStop()}>
          {STATUS.stop}
        </Button>
      ) : null}
    </div>
  )
}
