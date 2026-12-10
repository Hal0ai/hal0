import { useSyncExternalStore } from 'react'

/** A queued call the operator approved that then failed: the bell keeps it until cleared. */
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

let failed: FailedCall[] = []
const listeners = new Set<() => void>()
const emit = () => listeners.forEach((l) => l())

/** Note the answer of an approve call; only a failed call is kept. */
export function noteDecision(sent: { id: string; tool?: string; client_id?: string }, answer: unknown): void {
  const entry = (answer as { approval?: { state?: string; error?: string | null; tool?: string; client_id?: string } } | null)?.approval
  if (!entry || entry.state !== 'failed') return
  const call: FailedCall = { id: sent.id, tool: entry.tool ?? sent.tool ?? '', agent: agentOfClient(entry.client_id ?? sent.client_id), error: entry.error ?? '' }
  failed = [...failed.filter((f) => f.id !== call.id), call]
  emit()
}

export function clearFailedCall(id: string): void {
  failed = failed.filter((f) => f.id !== id)
  emit()
}

export function useFailedCalls(): FailedCall[] {
  return useSyncExternalStore(
    (cb) => {
      listeners.add(cb)
      return () => listeners.delete(cb)
    },
    () => failed,
  )
}
