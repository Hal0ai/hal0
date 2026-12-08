// What this agent can reach: the slots it may use, the banks it may read and write, the tools
// it may call, the project folder and the agents it may hand work to.
import { chatSlots } from '../../api/v2/chat'
import type { Agent, Grants, Project, SlotLike } from '../../api/v2/types'
import { BUNDLED_TOOLS, KIND_LABEL, TOOL_DETAIL } from '../agents/copy'
import { AgentMark, Button, Drawer, Icon, SlotPill, Switch } from '../../ui'
import { COPY } from './copy'

export interface ReachDrawerProps {
  agent: Agent
  /** Every agent on the box: the ones this agent may hand work to. */
  agents: Agent[]
  slots: SlotLike[]
  project: Project | null
  open: boolean
  onClose(): void
  onPatchGrants(next: Grants): Promise<void>
  onOpenAgents(name: string): void
}

const toggled = (list: string[], name: string, on: boolean) =>
  on ? [...new Set([...list, name])] : list.filter((x) => x !== name)

export function ReachDrawer({ agent, agents, slots, project, open, onClose, onPatchGrants, onOpenAgents }: ReachDrawerProps) {
  const grants = agent.grants
  const patch = (next: Partial<Grants>) => onPatchGrants({ ...grants, ...next })
  // Only names the box knows: the bundled tool servers and any tool an agent here holds.
  const toolIds = [...new Set([...BUNDLED_TOOLS, ...agents.flatMap((a) => a.grants.tools), ...grants.tools])]
  const others = agents.filter((a) => a.name !== agent.name)

  return (
    <Drawer
      title={COPY.label.canReach}
      open={open}
      onClose={onClose}
      footer={
        <Button variant="ghost" size="sm" icon="agents" onClick={() => onOpenAgents(agent.name)}>
          {COPY.label.openInAgents}
        </Button>
      }
    >
      <div className="chat-reach">
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.slots}</h3>
          <div className="chat-reach-grid">
            {chatSlots(slots).map((s) => (
              <div key={s.name} className="chat-reach-row" data-slot={s.name}>
                <SlotPill slot={s.name} kind="model" />
                <span className="chat-reach-label">{s.model ?? ''}</span>
                <Switch
                  checked={grants.slots.includes(s.name)}
                  label={s.name}
                  onChange={(next) => void patch({ slots: toggled(grants.slots, s.name, next) })}
                />
              </div>
            ))}
          </div>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.tools}</h3>
          <div className="chat-reach-grid">
            {toolIds.map((id) => (
              <div key={id} className="chat-reach-row" data-tool={id}>
                <Icon name="tool" />
                <span className="chat-reach-name" data-tip={COPY.tip.tools}>
                  <b>{id}</b>
                  <span>{TOOL_DETAIL[id] ?? ''}</span>
                </span>
                <Switch
                  checked={grants.tools.includes(id)}
                  label={id}
                  onChange={(next) => void patch({ tools: toggled(grants.tools, id, next) })}
                />
              </div>
            ))}
          </div>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.mayRun}</h3>
          <div className="chat-reach-grid">
            {others.length === 0 ? <span className="chat-reach-empty">{COPY.label.nothing}</span> : null}
            {others.map((a) => (
              <div key={a.name} className="chat-reach-row" data-agent={a.name}>
                <AgentMark name={a.name} />
                <span className="chat-reach-name" data-tip={COPY.tip.mayRun}>
                  <b>{a.name}</b>
                  <span>{KIND_LABEL[a.kind]}</span>
                </span>
                <Switch
                  checked={grants.may_run.includes(a.name)}
                  label={a.name}
                  onChange={(next) => void patch({ may_run: toggled(grants.may_run, a.name, next) })}
                />
              </div>
            ))}
          </div>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.banks}</h3>
          <div className="chat-reach-grid">
              <div className="chat-reach-row">
                <span className="chat-reach-label">{COPY.label.sharedRead}</span>
                <Switch
                  checked={grants.shared !== 'none'}
                  label={COPY.label.sharedRead}
                  onChange={(next) => void patch({ shared: next ? (grants.shared === 'write' ? 'write' : 'read') : 'none' })}
                />
              </div>
              <div className="chat-reach-row">
                <span className="chat-reach-label">{COPY.label.sharedWrite}</span>
                <Switch
                  checked={grants.shared === 'write'}
                  label={COPY.label.sharedWrite}
                  onChange={(next) => void patch({ shared: next ? 'write' : 'read' })}
                />
              </div>
              <div className="chat-reach-row">
                <span className="chat-reach-label">{COPY.label.privateRead}</span>
                <Switch
                  checked={grants.private_read}
                  label={COPY.label.privateRead}
                  onChange={(next) => void patch({ private_read: next })}
                />
              </div>
              <div className="chat-reach-row">
                <span className="chat-reach-label">{COPY.label.privateWrite}</span>
                <Switch
                  checked={grants.private_write}
                  label={COPY.label.privateWrite}
                  onChange={(next) => void patch({ private_write: next })}
                />
              </div>
          </div>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.folder}</h3>
          <span className="chat-reach-path">{project ? project.path : COPY.label.noProject}</span>
        </section>
      </div>
    </Drawer>
  )
}
