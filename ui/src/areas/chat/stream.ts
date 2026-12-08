// The chat's view of a running turn.
//
// Task C6 replaces the body of `useChatStream` with `useRunStream` from ui/src/features/runs and
// the fold below with lane R's reducers. Nothing else in the chat area names lane R before then,
// so the two can land in any order.
import { useMemo } from 'react'
import { V2, useAreaQuery } from '../../api/v2'
import type { RichState, Run, RunEvent, RunStream } from '../../api/v2/types'
import { RUN_EVENTS } from '../../mocks/v2/chat'

/** The rich state of a turn that has nothing to show yet. */
export const EMPTY_RICH: RichState = {
  steps: [],
  recalled: [],
  saved: [],
  saveBlocked: null,
  approvals: [],
  children: [],
  images: [],
  merge: null,
  lastSeq: 0,
}

/** Folds the events of a run into the text and the rich state of its turn. */
export function foldEvents(events: RunEvent[]): { text: string; rich: RichState } {
  let text = ''
  const rich: RichState = {
    ...EMPTY_RICH,
    steps: [],
    recalled: [],
    saved: [],
    approvals: [],
    children: [],
    images: [],
  }
  for (const ev of events) {
    switch (ev.type) {
      case 'text.delta':
        text += ev.text
        break
      case 'run.completed':
        text = ev.output || text
        break
      case 'tool.started':
        rich.steps = [...rich.steps, { tool_id: ev.tool_id, name: ev.name, summary: ev.summary, state: 'running', duration_ms: null }]
        break
      case 'tool.completed':
        rich.steps = rich.steps.map((s) => (s.tool_id === ev.tool_id ? { ...s, state: ev.ok ? 'ok' : 'failed', duration_ms: ev.duration_ms } : s))
        break
      case 'memory.recalled':
        rich.recalled = ev.items
        break
      case 'memory.saved':
        rich.saved = ev.items
        break
      case 'memory.save_blocked':
        rich.saveBlocked = ev.reason
        break
      case 'image.generated':
        rich.images = [...rich.images, { url: ev.url, alt: ev.alt }]
        break
      default:
        break
    }
    rich.lastSeq = ev.seq
  }
  return { text, rich }
}

/**
 * The running turn of a conversation. Until lane R lands, the thread replays the events of the
 * sample run; the shape of the answer stays the one lane R returns.
 */
export function useChatStream(runId: string): RunStream {
  const run = useAreaQuery<Run>(['chat', 'run', runId], V2.run(runId))
  const folded = useMemo(() => foldEvents(RUN_EVENTS), [])
  return useMemo(
    () => ({
      text: folded.text,
      rich: folded.rich,
      mode: 'rich' as const,
      run: run.status === 'ok' ? run.data : null,
      status: 'done' as const,
    }),
    [folded, run],
  )
}
