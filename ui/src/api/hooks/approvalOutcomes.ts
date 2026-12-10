import { useEffect, useState } from 'react'

/** A queued call the operator approved that then failed, as the approvals stream reports it. */
export interface FailedCall {
  id: string
  tool: string
  /** The agent that asked, as its name ("hermes"), not the raw client id. */
  agent: string
  error: string
}

/** "agent:hermes" -> "hermes". The queue labels who asked with the agent's client id. */
export function agentOfClient(clientId: string | undefined): string {
  const name = (clientId ?? '').replace(/^agent:/, '')
  return name || 'hermes'
}

const STREAM = '/api/agent/approvals/events'
const DISMISSED = 'hal0.bell.dismissed-calls'
const RETRY_MS = 5000

const dismissed = (): string[] => {
  try {
    return JSON.parse(localStorage.getItem(DISMISSED) ?? '[]') as string[]
  } catch {
    return []
  }
}

/** Frames of the stream: `{ kind, entry }` with the entry as the queue lists it. */
function failedOf(data: string): FailedCall | null {
  let frame: { kind?: string; entry?: { id?: string; tool?: string; client_id?: string; state?: string; error?: string | null; withdrawn?: boolean } }
  try {
    frame = JSON.parse(data)
  } catch {
    return null
  }
  const e = frame.entry
  // A withdrawn entry was settled elsewhere and never approved here: not a call that failed.
  if (!e?.id || e.state !== 'failed' || e.withdrawn) return null
  return { id: e.id, tool: e.tool ?? '', agent: agentOfClient(e.client_id), error: e.error ?? '' }
}

/**
 * Calls that failed after they were approved, from the approvals stream: the box replays the last hour's
 * on connect, so a reload, another tab or an answer given on the command line is covered. A row stays until
 * it is cleared; clearing is remembered in this browser.
 */
export function useFailedCalls(): { calls: FailedCall[]; clear(id: string): void } {
  const [calls, setCalls] = useState<FailedCall[]>([])
  useEffect(() => {
    if (typeof EventSource === 'undefined') return
    let source: EventSource | null = null
    let timer: ReturnType<typeof setTimeout> | undefined
    let closed = false
    const open = () => {
      source = new EventSource(STREAM)
      source.onmessage = (e: MessageEvent<string>) => {
        const call = failedOf(e.data)
        if (!call || dismissed().includes(call.id)) return
        setCalls((prev) => [...prev.filter((c) => c.id !== call.id), call])
      }
      source.onerror = () => {
        source?.close()
        if (!closed) timer = setTimeout(open, RETRY_MS)
      }
    }
    open()
    return () => {
      closed = true
      clearTimeout(timer)
      source?.close()
    }
  }, [])
  const clear = (id: string) => {
    try {
      localStorage.setItem(DISMISSED, JSON.stringify([...dismissed(), id].slice(-100)))
    } catch {
      /* a browser with no storage forgets on reload */
    }
    setCalls((prev) => prev.filter((c) => c.id !== id))
  }
  return { calls, clear }
}
