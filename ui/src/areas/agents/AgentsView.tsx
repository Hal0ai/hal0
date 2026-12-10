import { useEffect, useMemo, useState } from 'react'
import { useAgents, useCreateHermesProfile, useGrantSlots, usePatchGrants, usePluginHealth, isUtilitySlot } from '../../api/v2/agents'
import { useSlotModelLabel } from '../slots/useSlotModelLabel'
import { useSlotLoad } from '../../api/hooks/useSlots'
import type { Agent, SlotLike } from '../../api/v2/types'
import { agentLane, Banner, Button, Chip, EmptyState, Field, Icon, IconButton, laneOf, Menu, Modal, PageHeader, Select, SlotPill, StateMark, TextInput, Unavailable } from '../../ui'
import { toHash, type Route } from '../../app/route'
import { GrantsDrawer } from './GrantsDrawer'
import { ServiceSection } from './ServiceSection'
import { InstructionsBox } from './InstructionsBox'
import { AddInstallModal } from './AddInstallModal'
import { COPY, KIND_LABEL, fill } from './copy'
import { degradedPiece } from './AgentCard'
import { HelperSlot } from './HelperSlot'
import { Installs } from './Installs'
import './agents.css'

const SECTION = COPY.section ?? {}

/** The square mark of an agent: the first letter, or two for an outside agent. */
function Glyph({ agent, large }: { agent: Agent; large?: boolean }) {
  const hermes = agent.kind === 'hermes-profile'
  const letters = hermes ? agent.name.slice(0, 1) : agent.name.split('-').map((p) => p[0]).join('').slice(0, 2)
  return (
    <span className={`agents-glyph${large ? ' lg' : ''}${hermes ? '' : ' ext'}`} data-lane={agentLane(agent.name)} aria-hidden="true">
      {letters}
    </span>
  )
}

const isLoaded = (s: SlotLike | undefined) => Boolean(s) && ['ready', 'serving', 'idle', 'loaded'].includes(String(s?.state))

/** The state mark of a list row. A word never shows; the tip carries it. A degraded Hermes plugin outranks the slot. */
function SlotDot({ slot }: { slot: string }) {
  return <span className="agents-dot" data-lane={laneOf(slot)} />
}

function SlotMark({ slot, state }: { slot: string; state: SlotLike | undefined }) {
  if (!slot) return <StateMark tone="idle" tip={String(COPY.tip.noSlot)} />
  return state?.state === 'ready' ? (
    <StateMark tone="ok" tip={fill(String(COPY.tip.slotReady), { slot })} />
  ) : (
    <StateMark tone="idle" tip={fill(String(COPY.tip.slotNotReady), { slot })} />
  )
}

function HermesMark({ name, slot, state }: { name: string; slot: string; state: SlotLike | undefined }) {
  const health = usePluginHealth(name)
  const piece = health.status === 'ok' ? degradedPiece(health.data) : null
  if (piece) return <StateMark tone="warn" tip={fill(String(COPY.tip.degraded), { piece })} />
  return <SlotMark slot={slot} state={state} />
}

function RowMark({ agent, slot, state }: { agent: Agent; slot: string; state: SlotLike | undefined }) {
  return agent.kind === 'hermes-profile' ? <HermesMark name={agent.name} slot={slot} state={state} /> : <SlotMark slot={slot} state={state} />
}

/** The New agent control: a popover that offers a Hermes profile or an outside agent. */
function NewHermesModal({ open, onClose, slots, onCreated }: { open: boolean; onClose: () => void; slots: SlotLike[]; onCreated: (name: string) => void }) {
  const create = useCreateHermesProfile()
  const [name, setName] = useState('')
  const [slot, setSlot] = useState('')
  const [error, setError] = useState<string | null>(null)
  const valid = /^[a-z][a-z0-9-]{0,31}$/.test(name)
  const chosen = slots.some((s) => s.name === slot) ? slot : (slots.find((s) => s.name === 'agent') ?? slots[0])?.name ?? ''
  useEffect(() => {
    if (open) {
      setName('')
      setSlot('')
      setError(null)
    }
  }, [open])
  const submit = async () => {
    if (!valid || !chosen) return
    try {
      const made = await create.run({ name, slot: chosen })
      onCreated(made.name)
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(COPY.text.newHermesFailed))
    }
  }
  return (
    <Modal
      title={String(COPY.text.newHermesTitle)}
      open={open}
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {COPY.action.cancel}
          </Button>
          <Button variant="primary" disabled={!valid || !chosen} pending={create.pending} onClick={() => void submit()}>
            {String(COPY.text.newAgent)}
          </Button>
        </>
      }
    >
      <Field label={String(COPY.text.newHermesName)} error={error ?? undefined}>
        <TextInput value={name} onChange={setName} mono label={String(COPY.text.newHermesName)} onCommit={() => void submit()} />
      </Field>
      <Field label={String(COPY.text.newHermesSlot)}>
        <Select label={String(COPY.text.newHermesSlot)} value={chosen} options={slots.map((s) => ({ value: s.name, label: s.name }))} onChange={setSlot} />
      </Field>
    </Modal>
  )
}

/** The agents area: a list of agents beside the selected agent's page. */
export function AgentsView({ route }: { route: Route }) {
  const agents = useAgents()
  const slots = useGrantSlots()
  const [selected, setSelected] = useState<string | null>(route.id ?? null)
  const [detail, setDetail] = useState<boolean>(Boolean(route.id))
  const [adding, setAdding] = useState(false)
  const [addingHermes, setAddingHermes] = useState(false)
  const patch = usePatchGrants(selected ?? '')

  useEffect(() => {
    if (route.id) {
      setSelected(route.id)
      setDetail(true)
    }
  }, [route.id])

  const list: Agent[] = agents.status === 'ok' ? agents.data : []
  const slotList: SlotLike[] = slots.status === 'ok' ? slots.data : []
  // No box setting names the default agent yet: it is hal0 when present, else the first Hermes profile.
  const defaultName = (list.find((a) => a.name === 'hal0') ?? list.find((a) => a.kind === 'hermes-profile'))?.name
  const slotOf = (name: string) => slotList.find((s) => s.name === name)

  // The first agent is open when none is picked, so the wide page is never empty.
  const current = list.find((a) => a.name === selected) ?? list[0] ?? null

  const groups = useMemo(
    () =>
      [
        { key: 'hermes', label: SECTION.hermesGroup, tip: String(COPY.tip.hermesGroup), agents: list.filter((a) => a.kind === 'hermes-profile') },
        { key: 'outside', label: SECTION.externalGroup, tip: String(COPY.tip.outsideGroup), agents: list.filter((a) => a.kind !== 'hermes-profile') },
      ].filter((g) => g.agents.length > 0),
    [list],
  )

  const row = (a: Agent) => {
    const slot = a.grants.default_slot
    const st = slotOf(slot)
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
            {a.name === defaultName ? <Chip tip={String(COPY.tip.defaultAgent)}>{String(COPY.label.default)}</Chip> : null}
          </b>
          <span className="agents-row-sub">
            <RowMark agent={a} slot={slot} state={st} />
            {slot ? (
              <span className="agents-pillcell">
                <SlotPill slot={slot} kind="model" off={st?.state !== 'ready'} />
              </span>
            ) : null}
          </span>
        </span>
        <Icon name="right" />
      </button>
    )
  }

  const pickable = slotList.filter((s) => !isUtilitySlot(s) && s.type !== 'image')

  return (
    <div className="agents">
      <PageHeader
        title={String(COPY.header.agents)}
        tip={String(COPY.text.pageTip)}
        actions={
          <Menu
            label={String(COPY.text.newAgent)}
            items={[
              { key: 'hermes', label: String(COPY.label.hermesProfile), icon: 'plus', tip: String(COPY.tip.newHermes), onSelect: () => setAddingHermes(true) },
              { key: 'outside', label: String(COPY.label.outsideAgent), icon: 'plus', tip: String(COPY.tip.newOutside), onSelect: () => setAdding(true) },
            ]}
            trigger={
              <Button variant="primary" icon="plus">
                {String(COPY.text.newAgent)}
              </Button>
            }
          />
        }
      />

      <div className={`agents-split${detail ? ' detail' : ''}`}>
        <nav className="agents-list" aria-label={String(COPY.header.agents)}>
          {agents.status === 'unavailable' ? <Unavailable reason={agents.reason} retry={agents.retry} /> : null}
          {agents.status === 'loading' ? <EmptyState title={String(COPY.text.loading)} /> : null}
          {agents.status === 'ok' && list.length === 0 ? <EmptyState title={String(COPY.text.noAgents)} /> : null}
          {groups.map((g) => (
            <section key={g.key}>
              <h2 className="agents-group-label">
                {g.label}
                <span className="agents-group-tip" data-tip={g.tip} tabIndex={0}>
                  <Icon name="info" />
                </span>
              </h2>
              {g.agents.map(row)}
            </section>
          ))}
                  <section className="agents-helper">
            <h2 className="agents-helper-label">
              {SECTION.helpers}
              <span className="agents-group-tip" data-tip={String(COPY.tip.helperSlot)} tabIndex={0}>
                <Icon name="info" />
              </span>
            </h2>
            <HelperSlot slots={slotList} />
          </section>
        </nav>

        <div className="agents-page">
          {current ? <AgentPage key={current.name} agent={current} list={list} slots={slotList} pickable={pickable} patch={patch.run} onBack={() => setDetail(false)} /> : null}
        </div>
      </div>

      <NewHermesModal
        open={addingHermes}
        onClose={() => setAddingHermes(false)}
        slots={pickable}
        onCreated={(made) => {
          setSelected(made)
          setDetail(true)
        }}
      />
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
  const modelLabel = useSlotModelLabel()
  const hermes = agent.kind === 'hermes-profile'
  const slot = agent.grants.default_slot
  const st = slots.find((s) => s.name === slot)
  const chat: Route = { area: 'chat', params: { agent: agent.name } }
  const load = useSlotLoad()
  const pick = async (name: string) => {
    const g = agent.grants
    const granted = g.slots.includes(name) ? g.slots : [...g.slots, name]
    await patch({ ...g, slots: granted, default_slot: name })
  }
  return (
    <div className="agents-page-in">
      <div className="agents-hero">
        <button type="button" className="agents-back" aria-label={String(COPY.label.backToAgents)} data-tip={String(COPY.label.backToAgents)} onClick={onBack}>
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
              data-lane={laneOf(s.name)}
              onClick={() => void pick(s.name)}
            >
              <b>
                <SlotDot slot={s.name} />
                {s.name}
              </b>
              <span>{modelLabel(s)}</span>
              <span>{isLoaded(s) ? String(COPY.text.loaded) : String(COPY.text.notLoaded)}</span>
            </button>
          ))}
        </div>
        {hermes && slot && st && !isLoaded(st) ? (
          <Banner
            tone="warn"
            title={fill(String(COPY.text.slotNotLoaded), { slot })}
            action={
              <IconButton icon="play" label={fill(String(COPY.text.loadSlot), { slot })} pending={load.isPending} onClick={() => load.mutate(slot)} />
            }
          />
        ) : null}
      </section>

      <div className="agents-same">
        <Icon name="map" />
        <span>{String(SECTION.canReach)}</span>
        <span className="agents-tip" data-tip={fill(String(COPY.text.reachTip), { name: agent.name })} tabIndex={0}>
          <Icon name="info" />
        </span>
      </div>

      {hermes ? <InstructionsBox name={agent.name} /> : null}

      {hermes ? <ServiceSection /> : null}

      <GrantsDrawer inline agent={agent} agents={list} slots={slots} onPatch={async (next) => void (await patch(next))} />

      <Installs agent={agent} baseUrl={window.location.origin} />
    </div>
  )
}
