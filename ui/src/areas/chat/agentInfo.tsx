// What the route line needs to open the agent popover: the agent records and the actions on one.
import { createContext, useContext } from 'react'
import type { Agent, SlotLike } from '../../api/v2/types'

export interface AgentInfo {
  agents: Agent[]
  slots: SlotLike[]
  onReach(name: string): void
  onEdit(name: string): void
}

export const AgentInfoContext = createContext<AgentInfo | null>(null)
export const useAgentInfo = () => useContext(AgentInfoContext)

/** How many things an agent can reach: slots, tools and agents it may run. */
export const reachOf = (a: Agent) => a.grants.slots.length + a.grants.tools.length + a.grants.may_run.length

/** True when the slot holds a model in memory. */
export const slotLoaded = (s: SlotLike | undefined) => !!s && ['ready', 'serving', 'idle', 'warming', 'loaded'].includes(String(s.state))
