import { useEffect, useMemo, useState } from 'react'
import { useAgents, useGrantSlots, usePatchGrants } from '../../api/v2/agents'
import { AgentMark, Button, Chip, EmptyState, SlotPill, Unavailable } from '../../ui'
import type { Route } from '../../app/route'
import { AgentCardHost } from './AgentCard'
import { GrantsDrawer } from './GrantsDrawer'
import { COPY, KIND_LABEL } from './copy'
import { Installs } from './Installs'
import './agents.css'

/** The agents area: one card per agent, the grants of the selected agent, and its installs. */
export function AgentsView({ route }: { route: Route }) {
  const agents = useAgents()
  const slots = useGrantSlots()
  const [selected, setSelected] = useState<string | null>(route.id ?? null)
  const [grantsOpen, setGrantsOpen] = useState(false)
  const patch = usePatchGrants(selected ?? '')

  useEffect(() => {
    if (route.id) setSelected(route.id)
  }, [route.id])

  const groups = useMemo(() => {
    if (agents.status !== 'ok') return []
    const hermes = agents.data.filter((a) => a.kind === 'hermes-profile')
    const outside = agents.data.filter((a) => a.kind !== 'hermes-profile')
    return [
      { key: 'hermes', label: COPY.label.hermes, agents: hermes },
      { key: 'outside', label: COPY.label.outside, agents: outside },
    ].filter((g) => g.agents.length > 0)
  }, [agents])

  const selectedAgent = agents.status === 'ok' ? (agents.data.find((a) => a.name === selected) ?? null) : null

  return (
    <div className="agents">
      <header className="agents-head">
        <h1 className="agents-title">{COPY.header.agents}</h1>
      </header>

      {agents.status === 'unavailable' ? <Unavailable reason={agents.reason} retry={agents.retry} /> : null}
      {agents.status === 'loading' ? <EmptyState title={String(COPY.text.loading)} /> : null}
      {agents.status === 'ok' && agents.data.length === 0 ? <EmptyState title={String(COPY.text.noAgents)} /> : null}

      {groups.map((g) => (
        <section className="agents-group" key={g.key}>
          <h2 className="agents-group-label">{g.label}</h2>
          <div className="agents-cards">
            {g.agents.map((a) => (
              <AgentCardHost key={a.name} agent={a} onOpen={(name) => setSelected(name)} />
            ))}
          </div>
        </section>
      ))}

      {selectedAgent ? (
        <section className="agents-detail">
          <header className="agents-detail-head">
            <AgentMark name={selectedAgent.name} />
            <span className="agents-detail-name">{selectedAgent.name}</span>
            <Chip tone={selectedAgent.kind === 'hermes-profile' ? 'accent' : undefined} tip={COPY.tip.kind}>
              {KIND_LABEL[selectedAgent.kind]}
            </Chip>
            {selectedAgent.grants.default_slot ? (
              <SlotPill slot={selectedAgent.grants.default_slot} kind="model" />
            ) : null}
            <Button variant="ghost" size="sm" icon="edit" onClick={() => setGrantsOpen(true)}>
              {COPY.action.grants}
            </Button>
          </header>
          <Installs agent={selectedAgent} baseUrl={window.location.origin} />
        </section>
      ) : null}

      {selectedAgent ? (
        <GrantsDrawer
          key={selectedAgent.name}
          agent={selectedAgent}
          agents={agents.status === 'ok' ? agents.data : []}
          slots={slots.status === 'ok' ? slots.data : []}
          open={grantsOpen}
          onClose={() => setGrantsOpen(false)}
          onPatch={async (next) => {
            await patch.run(next)
          }}
        />
      ) : null}
    </div>
  )
}
