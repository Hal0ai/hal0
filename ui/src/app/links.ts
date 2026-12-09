import { SHARED_BANK } from '../api/v2/memory'
import type { Route } from './route'

/**
 * The one place that builds a route from one area into another. An area never
 * writes a `#...` string for a place outside itself; it calls one of these and
 * hands the result to `toHash`.
 */

export const toAgentGrants = (name: string): Route => ({ area: 'agents', id: name, params: {} })

export const toRunInActivity = (runId: string): Route => ({ area: 'activity', tab: 'runs', id: runId, params: {} })

/** The runs tab of Activity, with nothing opened. */
export const toActivityRuns = (): Route => ({ area: 'activity', tab: 'runs', params: {} })

export const toRunInChat = (sessionId: string, runId: string): Route => ({
  area: 'chat',
  params: { id: sessionId, run: runId },
})

export const toSlot = (name: string): Route => ({ area: 'slots', tab: 'slots', id: name, params: {} })

export const toSlotLog = (name: string): Route => ({
  area: 'activity',
  tab: 'logs',
  params: { source: `slot:${name}` },
})

export const toHuggingFaceToken = (): Route => ({ area: 'settings', tab: 'secrets', id: 'hugging-face-token', params: {} })

export const toBackends = (): Route => ({ area: 'slots', tab: 'backends', params: {} })

export const toMemory = (id: string): Route => ({ area: 'memory', tab: 'memories', id, params: {} })

export const toPromotedMemories = (project: string): Route => ({
  area: 'memory',
  tab: 'memories',
  params: { bank: SHARED_BANK, promoted: '1', tag: `project:${project}` },
})
