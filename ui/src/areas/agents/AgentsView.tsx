import { useEffect, useMemo, useState } from 'react'
import { useAgents, useGrantSlots, usePatchGrants, isUtilitySlot } from '../../api/v2/agents'
import type { Agent, SlotLike } from '../../api/v2/types'
import { Banner, Button, Chip, EmptyState, Icon, Unavailable } from '../../ui'
import { toHash, type Route } from '../../app/route'
import { GrantsDrawer } from './GrantsDrawer'
import { AddInstallModal } from './AddInstallModal'
import { COPY, KIND_LABEL, fill } from './copy'
import { HealthMarkHost } from './AgentCard'
import { Installs } from './Installs'
import './agents.css'

const LANES = ['info', 'mem', 'ok', 'warn', 'err'] as const
const SECTION = COPY.section ?? {}

const FIXED_LANE: Record<string, (typeof LANES)[number]> = { agent: 'mem', code: 'info', fast: 'warn', scratch: 'ok', img: 'err' }

/** One lane tone name per slot name, the same every time; agents.css maps it to a colour (data-tone). */
export function laneTone(slot: string): string {
  if (FIXED_LANE[slot]) return FIXED_LANE[slot]
  let h = 0
  for (const c of slot) h = (h * 31 + c.charCodeAt(0)) % LANES.length
  return LANES[h]
}

const GLYPH_TONES = ['info', 'warn', 'mem', 'ok'] as const

/** The square mark of an agent: the first letter, or two for an outside agent. */
function Glyph({ agent, large }: { agent: Agent; large?: boolean }) {
  const hermes = agent.kind === 'hermes-profile'
  const letters = hermes ? agent.name.slice(0, 1) : agent.name.split('-').map((p) => p[0]).join('').slice(0, 2)
  let h = 0
  for (const c of agent.name) h = (h * 31 + c.charCodeAt(0)) % GLYPH_TONES.length
  const tone = agent.name === 'hal0' ? 'accent' : hermes ? GLYPH_TONES[h] : undefined
  return (
    <span className={`agents-glyph${large ? ' lg' : ''}${hermes ? '' : ' ext'}`} data-tone={tone} aria-hidden="true">
      {letters}
    </span>
  )
}

const isLoaded = (s: SlotLike | undefined) => Boolean(s) && ['ready', 'serving', 'idle', 'loaded'].includes(String(s?.state))

function SlotDot({ slot }: { slot: string }) {
  return <span className="agents-dot" data-tone={laneTone(slot)} />
}

/** The agents area: a list of agents beside the selected agent's page. */
export function AgentsView({ route }: { route: Route }) {
  const agents = useAgents()
  const slots = useGrantSlots()
  const [selected, setSelected] = useState<string | null>(route.id ?? null)
  const [detail, setDetail] = useState<boolean>(Boolean(route.id))
  const [adding, setAdding] = useState(false)
  const patch = usePatchGrants(selected ?? '')

  useEffect(() => {
    if (route.id) {
      setSelected(route.id)
      setDetail(true)
    }
  }, [route.id])

  const list: Agent[] = agents.status === 'ok' ? agents.data : []
  const slotList: SlotLike[] = slots.status === 'ok' ? slots.data : []
  const slotOf = (name: string) => slotList.find((s) => s.name === name)

  // The first agent is open when none is picked, so the wide page is never empty.
  const current = list.find((a) => a.name === selected) ?? list[0] ?? null

  const groups = useMemo(
    () =>
      [
        { key: 'hermes', label: SECTION.hermesGroup, agents: list.filter((a) => a.kind === 'hermes-profile') },
        { key: 'outside', label: SECTION.externalGroup, agents: list.filter((a) => a.kind !== 'hermes-profile') },
      ].filter((g) => g.agents.length > 0),
    [list],
  )

  const row = (a: Agent) => {
    const slot = a.grants.default_slot
    const st = slotOf(slot)
    const hermes = a.kind === 'hermes-profile'
    return (
      <button
        key={a.name}
        type="button"
        className={`agents-row${current?.name === a.name ? ' on' : ''}`}
        onClick={() => {
          setSelected(a.name)
          setDetail(true)
        }}
      >
        <Glyph agent={a} />
        <span className="agents-row-x">
          <b>
            {a.name}
            {a.name === 'hal0' ? <Chip tip={String(COPY.tip.defaultAgent)}>{String(COPY.label.default)}</Chip> : null}
          </b>
          {slot ? (
            <span className="agents-row-sub">
              <SlotDot slot={slot} />
              slot {slot}
              {hermes && st && !isLoaded(st) ? <Chip tone="warn">{String(COPY.text.unloaded)}</Chip> : null}
            </span>
          ) : null}
        </span>
        <HealthMarkHost name={a.name} />
        <Icon name="right" />
      </button>
    )
  }

  const pickable = slotList.filter((s) => !isUtilitySlot(s) && s.type !== 'image')

  return (
    <div className="agents">
      <header className="agents-head">
        <h1 className="agents-title">{String(COPY.header.agents)}</h1>
        <span className="agents-tip" data-tip={String(COPY.text.pageTip)} tabIndex={0}>
          <Icon name="info" />
        </span>
        <span className="agents-sp" />
        <Button variant="primary" icon="plus" onClick={() => setAdding(true)}>
          {String(COPY.text.newAgent)}
        </Button>
      </header>

      <div className={`agents-split${detail ? ' detail' : ''}`}>
        <nav className="agents-list" aria-label={String(COPY.header.agents)}>
          {agents.status === 'unavailable' ? <Unavailable reason={agents.reason} retry={agents.retry} /> : null}
          {agents.status === 'loading' ? <EmptyState title={String(COPY.text.loading)} /> : null}
          {agents.status === 'ok' && list.length === 0 ? <EmptyState title={String(COPY.text.noAgents)} /> : null}
          {groups.map((g) => (
            <section key={g.key}>
              <h2 className="agents-group-label">{g.label}</h2>
              {g.agents.map(row)}
            </section>
          ))}
        </nav>

        <div className="agents-page">
          {current ? <AgentPage key={current.name} agent={current} list={list} slots={slotList} pickable={pickable} patch={patch.run} onBack={() => setDetail(false)} /> : null}
        </div>
      </div>

      <AddInstallModal agent={null} open={adding} onClose={() => setAdding(false)} baseUrl={window.location.origin} />
    </div>
  )
}

type PatchResult = Promise<unknown>

interface PageProps {
  agent: Agent
  list: Agent[]
  slots: SlotLike[]
  pickable: SlotLike[]
  patch: (next: Agent['grants']) => PatchResult
  onBack(): void
}

function AgentPage({ agent, list, slots, pickable, patch, onBack }: PageProps) {
  const hermes = agent.kind === 'hermes-profile'
  const slot = agent.grants.default_slot
  const st = slots.find((s) => s.name === slot)
  const chat: Route = { area: 'chat', params: { agent: agent.name } }
  const pick = async (name: string) => {
    const g = agent.grants
    const granted = g.slots.includes(name) ? g.slots : [...g.slots, name]
    await patch({ ...g, slots: granted, default_slot: name })
  }
  return (
    <div className="agents-page-in">
      <div className="agents-hero">
        <button type="button" className="agents-back" aria-label={String(COPY.label.backToAgents)} onClick={onBack}>
          <Icon name="left" />
        </button>
        <Glyph agent={agent} large />
        <div className="agents-hero-name">
          <h2>{agent.name}</h2>
          <span className="agents-hero-sub">{KIND_LABEL[agent.kind]}</span>
        </div>
        <span className="agents-sp" />
        {hermes ? (
          <a className="agents-chatlink" href={toHash(chat)}>
            <Icon name="chat" />
            {fill(String(COPY.text.chatWith), { name: agent.name })}
          </a>
        ) : null}
      </div>

      <section className="agents-section">
        <h3 className="agents-section-title">{String(SECTION.talksTo)}</h3>
        <div className="agents-slotpick" role="radiogroup" aria-label={String(COPY.label.slot)}>
          {pickable.length === 0 ? <p className="agents-note">{String(COPY.text.noSlotPick)}</p> : null}
          {pickable.map((s) => (
            <button
              key={s.name}
              type="button"
              role="radio"
              aria-checked={s.name === slot}
              className={s.name === slot ? 'on' : ''}
              data-tone={laneTone(s.name)}
              onClick={() => void pick(s.name)}
            >
              <b>
                <SlotDot slot={s.name} />
                {s.name}
              </b>
              <span>{s.model}</span>
              <span>{isLoaded(s) ? String(COPY.text.loaded) : String(COPY.text.notLoaded)}</span>
            </button>
          ))}
        </div>
        {hermes && slot && st && !isLoaded(st) ? (
          <Banner tone="warn" title={fill(String(COPY.text.slotNotLoaded), { slot })} />
        ) : null}
      </section>

      <div className="agents-same">
        <Icon name="map" />
        <span>{String(SECTION.canReach)}</span>
        <span className="agents-tip" data-tip={fill(String(COPY.text.reachTip), { name: agent.name })} tabIndex={0}>
          <Icon name="info" />
        </span>
      </div>

      <GrantsDrawer inline agent={agent} agents={list} slots={slots} onPatch={async (next) => void (await patch(next))} />

      <Installs agent={agent} baseUrl={window.location.origin} />
    </div>
  )
}
