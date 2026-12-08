// What this agent can reach: the slots it may use, the banks it may read and write, the tools
// it may call, the project folder and the agents it may hand work to.
import { chatSlots } from '../../api/v2/chat'
import type { Agent, Grants, Project, SlotLike } from '../../api/v2/types'
import { Chip, Drawer, SlotPill, Switch } from '../../ui'
import { COPY } from './copy'

export interface ReachDrawerProps {
  agent: Agent
  slots: SlotLike[]
  project: Project | null
  open: boolean
  onClose(): void
  onPatchGrants(next: Grants): Promise<void>
}

export function ReachDrawer({ agent, slots, project, open, onClose, onPatchGrants }: ReachDrawerProps) {
  const grants = agent.grants
  const patch = (next: Partial<Grants>) => onPatchGrants({ ...grants, ...next })

  const toggleSlot = (name: string, next: boolean) => {
    const list = next ? [...grants.slots, name] : grants.slots.filter((s) => s !== name)
    void patch({ slots: list })
  }

  return (
    <Drawer title={COPY.label.canReach} open={open} onClose={onClose}>
      <div className="chat-reach">
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.slots}</h3>
          {chatSlots(slots).map((s) => (
            <div key={s.name} className="chat-reach-row" data-slot={s.name}>
              <SlotPill slot={s.name} kind="model" />
              <Switch
                checked={grants.slots.includes(s.name)}
                label={s.name}
                onChange={(next) => toggleSlot(s.name, next)}
              />
            </div>
          ))}
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.banks}</h3>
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
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.tools}</h3>
          <div className="chat-reach-chips">
            {grants.tools.length === 0 ? <span className="chat-reach-empty">{COPY.label.nothing}</span> : null}
            {grants.tools.map((t) => (
              <Chip key={t} tip={COPY.tip.tools}>
                {t}
              </Chip>
            ))}
          </div>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.folder}</h3>
          <span className="chat-reach-path">{project ? project.path : COPY.label.noProject}</span>
        </section>
        <section className="chat-reach-sec">
          <h3 className="chat-reach-head">{COPY.label.mayRun}</h3>
          <div className="chat-reach-chips">
            {grants.may_run.length === 0 ? <span className="chat-reach-empty">{COPY.label.nothing}</span> : null}
            {grants.may_run.map((a) => (
              <Chip key={a} tip={COPY.tip.mayRun}>
                {a}
              </Chip>
            ))}
          </div>
        </section>
      </div>
    </Drawer>
  )
}
