// The run stream hook: it opens the event stream of one run, reduces every event into
// text and rich state, and falls back to plain text when the stream or the rich view breaks.
import { useEffect, useRef, useState } from 'react'
import { api } from '../../api/client'
import { V2 } from '../../api/v2/endpoints'
import type { Run, RunStream } from '../../api/v2/types'
import { EMPTY_RICH, RUN_EVENT_TYPES, parseRunEvent, reduceRich, reduceText } from './events'

const ENDED = new Set(['done', 'failed', 'cancelled'])
const IDLE: RunStream = { text: '', rich: EMPTY_RICH, mode: 'rich', run: null, status: 'idle' }

/** Three events this build cannot read turn the turn into plain text. */
const MAX_REJECTS = 3

/**
 * The stream of one run. `mode` is 'plain' when the rich view cannot be trusted: the run
 * says its rich piece is degraded, three events could not be read, the rich reduction threw,
 * or the stream died. It never returns to rich inside one turn.
 */
export function useRunStream(runId: string | null): RunStream {
  const [stream, setStream] = useState<RunStream>(IDLE)
  const current = useRef<RunStream>(IDLE)
  const rejects = useRef(0)
  const plain = useRef(false)

  useEffect(() => {
    current.current = IDLE
    rejects.current = 0
    plain.current = false
    setStream(IDLE)
    if (!runId) return

    let closed = false
    let fetched = false
    let finished = false

    const publish = (next: RunStream) => {
      current.current = next
      setStream(next)
    }

    /** The stream died before the run ended: ask the server for the final output, once. */
    const recover = () => {
      if (fetched) return
      fetched = true
      void api<Run & { output?: string }>(V2.run(runId))
        .then((run) => {
          if (closed) return
          const output = typeof run?.output === 'string' ? run.output : ''
          publish({
            ...current.current,
            text: output.length > 0 ? output : current.current.text,
            run: run ?? current.current.run,
            mode: 'plain',
          })
        })
        .catch(() => {
          /* the text stays as it was */
        })
    }

    const onEvent = (event: MessageEvent) => {
      if (closed) return
      let raw: unknown = null
      try {
        raw = JSON.parse(String(event.data))
      } catch {
        raw = null
      }
      const parsed = parseRunEvent(raw)
      if (!parsed) {
        rejects.current += 1
        if (rejects.current >= MAX_REJECTS) {
          plain.current = true
          publish({ ...current.current, mode: 'plain' })
        }
        return
      }
      rejects.current = 0
      const state = current.current
      let rich
      try {
        rich = reduceRich(state.rich, parsed)
      } catch {
        plain.current = true
        rich = { ...state.rich, lastSeq: parsed.seq }
      }
      if (rich === state.rich) return // a replayed event changes nothing
      let text = state.text
      try {
        text = reduceText(state.text, parsed)
      } catch {
        /* the text stays as it was */
      }
      if (parsed.type === 'run.state' && parsed.run.rich === false) plain.current = true
      // A run that is over ends its stream: the server closes the connection, and that is no failure.
      const ended = parsed.type === 'run.completed' || (parsed.type === 'run.state' && ENDED.has(parsed.run.state))
      const status = ended
        ? parsed.type === 'run.state' && parsed.run.state !== 'done' && state.status !== 'done'
          ? 'failed'
          : 'done'
        : state.status === 'idle'
          ? 'streaming'
          : state.status
      publish({
        ...state,
        text,
        rich,
        mode: plain.current ? 'plain' : state.mode,
        run: parsed.type === 'run.state' ? parsed.run : state.run,
        status: state.status === 'done' ? 'done' : status,
      })
      if (ended && parsed.type === 'run.state') finish()
    }

    const source = new EventSource(V2.runEvents(runId))
    const finish = () => {
      finished = true
      source.close()
    }
    for (const type of RUN_EVENT_TYPES) source.addEventListener(type, onEvent as EventListener)
    source.onerror = () => {
      if (closed || finished || current.current.status === 'done') {
        source.close()
        return
      }
      plain.current = true
      publish({ ...current.current, mode: 'plain', status: 'failed' })
      recover()
    }

    return () => {
      closed = true
      source.close()
    }
  }, [runId])

  return stream
}
