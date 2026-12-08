// What this agent can reach: the slots it may use, the banks it may read and write, the tools
// it may call, the project folder and the agents it may hand work to.
import { canSee, chatSlots } from '../../api/v2/chat'
import type { ReactNode } from 'react'
import type { Agent, Grants, Project, SlotLike } from '../../api/v2/types'
import { BUNDLED_TOOLS, KIND_LABEL, TOOL_DETAIL, UTILITY_JOB } from '../agents/copy'
import { AgentMark, Button, Chip, Drawer, Icon, SlotPill, Switch } from '../../ui'
import type { IconName } from '../../ui/icons'
import { COPY } from './copy'
import { PTEXT } from './popoverCopy'
import './popovers.css'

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

const jobOf = (s: SlotLike) => UTILITY_JOB[s.type] ?? `${s.name.charAt(0).toUpperCase()}${s.name.slice(1)}`

/** A section: a heading with a tip, over one card of rows. */
function Section({ title, tip, children }: { title: string; tip: string; children: ReactNode }) {
  return (
    <section className="chat-reach-sec">
      <h3 className="chat-reach-head">
        {title}
        <span className="chat-reach-info" data-tip={tip} tabIndex={0} role="img" aria-label={tip}>
          <Icon name="info" />
        </span>
      </h3>
      <div className="chat-reach-card">{children}</div>
    </section>
  )
}

const Tile = ({ icon }: { icon: IconName }) => (
  <span className="chat-reach-tile">
    <Icon name={icon} />
  </span>
)

export function ReachDrawer({ agent, agents, slots, project, open, onClose, onPatchGrants, onOpenAgents }: ReachDrawerProps) {
  const grants = agent.grants
  const patch = (next: Partial<Grants>) => onPatchGrants({ ...grants, ...next })
  // Only names the box knows: the bundled tool servers and any tool an agent here holds.
  const toolIds = [...new Set([...BUNDLED_TOOLS, ...agents.flatMap((a) => a.grants.tools), ...grants.tools])]
  const others = agents.filter((a) => a.name !== agent.name)
  const talksTo = slots.find((s) => s.name === grants.default_slot)
  const voice = slots.filter((s) => s.type === 'transcription' || s.type === 'tts')

  return (
    <Drawer
      title={COPY.label.canReach}
      lead={<AgentMark name={agent.name} />}
      titleTip={`${agent.name} ${PTEXT.reachTip}`}
      className="chat-reach-drawer"
      sheet
      open={open}
      onClose={onClose}
      footer={
        <Button variant="ghost" size="sm" icon="agents" onClick={() => onOpenAgents(agent.name)}>
          {COPY.label.openInAgents}
        </Button>
      }
    >
      <div className="chat-reach">
        <Section title={PTEXT.thisProject} tip={PTEXT.projectTip}>
          <div className="chat-reach-row" data-project={project?.slug ?? ''}>
            <span className="chat-reach-lead">
              <Tile icon="folder" />
            </span>
            <span className="chat-reach-name">
              <b className="chat-reach-mono">{project ? project.path : COPY.label.noProject}</b>
              <span>{project ? PTEXT.projectKind : PTEXT.noProjectSub}</span>
            </span>
          </div>
        </Section>
        <Section title={COPY.label.slots} tip={PTEXT.slotsTip}>
          {chatSlots(slots).map((s) => {
            const on = grants.slots.includes(s.name)
            return (
              <div key={s.name} className="chat-reach-row" data-slot={s.name} data-off={on ? undefined : 'true'}>
                <span className="chat-reach-lead">
                  <SlotPill slot={s.name} kind="model" />
                </span>
                <span className="chat-reach-name">
                  <b>{s.name === grants.default_slot ? PTEXT.chatAndAgents : jobOf(s)}</b>
                  <span className="chat-reach-mono">{s.model ?? ''}</span>
                </span>
                {s.name === grants.default_slot ? (
                  <Chip tone="accent">{PTEXT.talksTo}</Chip>
                ) : (
                  <Switch
                    checked={on}
                    label={s.name}
                    onChange={(next) => void patch({ slots: toggled(grants.slots, s.name, next) })}
                  />
                )}
              </div>
            )
          })}
        </Section>
        {voice.length > 0 ? (
          <Section title={PTEXT.voice} tip={PTEXT.voiceTip}>
            {voice.map((s) => (
              <div key={s.name} className="chat-reach-row" data-voice-slot={s.name}>
                <Tile icon={s.type === 'tts' ? 'play' : 'chat'} />
                <span className="chat-reach-name">
                  <b>{s.type === 'tts' ? PTEXT.speak : PTEXT.listen}</b>
                  <span>{s.type === 'tts' ? PTEXT.speakSub : PTEXT.listenSub}</span>
                  <span className="chat-reach-tags">
                    <span className="chat-reach-tag">{`${COPY.label.slotWord} ${s.name}`}</span>
                    {s.model ? <span className="chat-reach-tag">{s.model}</span> : null}
                    {s.metrics?.voice ? <span className="chat-reach-tag">{`${PTEXT.voiceWord} ${s.metrics.voice}`}</span> : null}
                  </span>
                </span>
                <Switch
                  checked={grants.slots.includes(s.name)}
                  label={s.name}
                  onChange={(next) => void patch({ slots: toggled(grants.slots, s.name, next) })}
                />
              </div>
            ))}
          </Section>
        ) : null}
        {talksTo && canSee(talksTo) ? (
          <Section title={PTEXT.images} tip={PTEXT.imagesTip}>
            <div className="chat-reach-row">
              <Tile icon="eye" />
              <span className="chat-reach-name">
                <b>{PTEXT.seeImages}</b>
                <span>{`${PTEXT.seeSub} ${talksTo.name} ${PTEXT.seeSubTail}`}</span>
                <span className="chat-reach-tags">
                  <span className="chat-reach-tag">{PTEXT.builtIn}</span>
                </span>
              </span>
            </div>
          </Section>
        ) : null}
        <Section title={PTEXT.toolServers} tip={PTEXT.toolServersTip}>
          {toolIds.map((id) => (
            <div key={id} className="chat-reach-row" data-tool={id} data-off={grants.tools.includes(id) ? undefined : 'true'}>
              <span className="chat-reach-lead">
                <Tile icon="tool" />
              </span>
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
        </Section>
        <Section title={COPY.label.mayRun} tip={PTEXT.mayRunTip}>
          {others.length === 0 ? <div className="chat-reach-empty">{COPY.label.nothing}</div> : null}
          {others.map((a) => (
            <div key={a.name} className="chat-reach-row" data-agent={a.name} data-off={grants.may_run.includes(a.name) ? undefined : 'true'}>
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
        </Section>
        <Section title={COPY.label.banks} tip={PTEXT.banksTip}>
          <div className="chat-reach-row">
            <Tile icon="bank" />
            <span className="chat-reach-name">
              <b>{COPY.label.sharedRead}</b>
            </span>
            <Switch
              checked={grants.shared !== 'none'}
              label={COPY.label.sharedRead}
              onChange={(next) => void patch({ shared: next ? (grants.shared === 'write' ? 'write' : 'read') : 'none' })}
            />
          </div>
          <div className="chat-reach-row">
            <Tile icon="bank" />
            <span className="chat-reach-name">
              <b>{COPY.label.sharedWrite}</b>
            </span>
            <Switch
              checked={grants.shared === 'write'}
              label={COPY.label.sharedWrite}
              onChange={(next) => void patch({ shared: next ? 'write' : 'read' })}
            />
          </div>
          <div className="chat-reach-row">
            <Tile icon="lock" />
            <span className="chat-reach-name">
              <b>{COPY.label.privateRead}</b>
            </span>
            <Switch
              checked={grants.private_read}
              label={COPY.label.privateRead}
              onChange={(next) => void patch({ private_read: next })}
            />
          </div>
          <div className="chat-reach-row">
            <Tile icon="lock" />
            <span className="chat-reach-name">
              <b>{COPY.label.privateWrite}</b>
            </span>
            <Switch
              checked={grants.private_write}
              label={COPY.label.privateWrite}
              onChange={(next) => void patch({ private_write: next })}
            />
          </div>
        </Section>
      </div>
    </Drawer>
  )
}
