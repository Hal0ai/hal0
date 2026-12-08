import { useInstalls, usePluginHealth } from '../../api/v2/agents'
import type { Agent, Install, PluginHealth } from '../../api/v2/types'
import { AgentMark, Chip, SlotPill, StateMark, count } from '../../ui'
import { COPY, KIND_LABEL, fill } from './copy'

export interface AgentCardProps {
  agent: Agent
  installs: Install[]
  health: PluginHealth | null
  onOpen(name: string): void
}

/** The first plugin piece that is not ok, or null when every piece is ok. */
export function degradedPiece(health: PluginHealth | null): string | null {
  if (!health) return null
  const bad = Object.entries(health.pieces).find(([, v]) => v !== 'ok')
  return bad ? bad[0] : null
}

/** One agent: a monogram, its name, its kind, the slot it talks to. */
export function AgentCard({ agent, installs, health, onOpen }: AgentCardProps) {
  const piece = degradedPiece(health)
  return (
    <button type="button" className="agents-card" onClick={() => onOpen(agent.name)}>
      <AgentMark name={agent.name} />
      <span className="agents-card-name">{agent.name}</span>
      <Chip tone={agent.kind === 'hermes-profile' ? 'accent' : undefined} tip={COPY.tip.kind}>
        {KIND_LABEL[agent.kind]}
      </Chip>
      {agent.grants.default_slot ? <SlotPill slot={agent.grants.default_slot} kind="model" /> : null}
      <span className="agents-card-count">{count(installs.length)}</span>
      {piece ? <StateMark tone="warn" tip={fill(COPY.tip.degraded, { piece })} /> : null}
    </button>
  )
}

/** The card with the data it needs: the installs of the agent and its plugin health. */
export function AgentCardHost({ agent, onOpen }: { agent: Agent; onOpen(name: string): void }) {
  const installs = useInstalls(agent.name)
  const health = usePluginHealth(agent.name)
  return (
    <AgentCard
      agent={agent}
      installs={installs.status === 'ok' ? installs.data : []}
      health={health.status === 'ok' ? health.data : null}
      onOpen={onOpen}
    />
  )
}
