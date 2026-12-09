import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { isUtilitySlot } from '../../api/v2/agents'
import { useSlotModelLabel } from '../slots/useSlotModelLabel'
import type { Agent, Grants, SlotLike } from '../../api/v2/types'
import {
  AgentMark,
  Banner,
  Chip,
  Drawer,
  EmptyState,
  Icon,
  laneOf,
  ListGrid,
  SlotPill,
  StateMark,
  Switch,
  type Column,
} from '../../ui'
import { MemoryCard } from './MemoryCard'
import { BUNDLED_TOOLS, COPY, KIND_LABEL, TOOL_DETAIL, UTILITY_DETAIL, UTILITY_JOB, fill } from './copy'
import './agents.css'

export interface GrantsDrawerProps {
  agent: Agent
  agents: Agent[]
  slots: SlotLike[]
  open?: boolean
  onClose?(): void
  /** Render the reach in the page instead of in a drawer. */
  inline?: boolean
  onPatch(next: Grants): Promise<void>
  children?: ReactNode
}

interface ReachRow {
  key: string
  lead: ReactNode
  /** Lane of the tile behind the lead icon. */
  lane?: string
  /** Ready state beside the name. */
  mark?: ReactNode
  name: string
  nameTip: string
  detail: ReactNode
  detailTip: string
  control: ReactNode
}

/** Two grant sets are the same when every field matches. */
export function grantsEqual(a: Grants, b: Grants): boolean {
  const same = (x: string[], y: string[]) => [...x].sort().join('|') === [...y].sort().join('|')
  return (
    a.default_slot === b.default_slot &&
    a.shared === b.shared &&
    a.private_read === b.private_read &&
    a.private_write === b.private_write &&
    same(a.slots, b.slots) &&
    same(a.tools, b.tools) &&
    same(a.may_run, b.may_run)
  )
}

const REACH_COLUMNS: Column<ReachRow>[] = [
  { key: 'lead', header: '', kind: 'mark', cell: (r) => <span className="agents-tile" data-lane={r.lane}>{r.lead}</span>, phone: 'line' },
  {
    key: 'name',
    header: '',
    kind: 'text',
    cell: (r) => (
      <span className="agents-reach-name">
        <span className="agents-reach-title" data-lane={r.lane}>
          {r.name}
          {r.mark}
        </span>
        <span className="agents-reach-sub">{r.detail}</span>
      </span>
    ),
    tip: (r) => r.nameTip,
    phone: 'line',
  },
  { key: 'grant', header: '', kind: 'actions', cell: (r) => r.control, phone: 'line' },
]

/** Slot rows: coloured pill (with the state mark), what the slot is, its model, then the switch or the talks-to chip. */
const SLOT_COLUMNS: Column<ReachRow>[] = [
  { key: 'lead', header: '', kind: 'mark', cell: (r) => r.lead, phone: 'line' },
  { key: 'name', header: '', kind: 'text', cell: (r) => r.name, tip: (r) => r.nameTip, phone: 'line' },
  { key: 'model', header: '', kind: 'text', cell: (r) => r.detail, tip: (r) => r.detailTip, phone: 'drop' },
  { key: 'grant', header: '', kind: 'actions', cell: (r) => r.control, phone: 'line' },
]

const DELEGATE_COLUMNS: Column<ReachRow>[] = [
  { key: 'lead', header: '', kind: 'mark', cell: (r) => r.lead, phone: 'line' },
  { key: 'name', header: '', kind: 'text', cell: (r) => r.name, tip: (r) => r.nameTip, phone: 'line' },
  { key: 'detail', header: '', kind: 'text', cell: (r) => r.detail, tip: (r) => r.detailTip, phone: 'drop' },
  { key: 'grant', header: '', kind: 'actions', cell: (r) => r.control, phone: 'line' },
]

const isVoiceSlot = (s: SlotLike) => s.type === 'transcription' || s.type === 'tts'

/** What this agent reaches: slots, tool servers, voice or utility slots, and the other agents. */
export function GrantsDrawer({ agent, agents, slots, open = false, onClose = () => {}, inline, onPatch, children }: GrantsDrawerProps) {
  const slotModel = useSlotModelLabel()
  const [draft, setDraft] = useState<Grants | null>(null)
  const [error, setError] = useState<string | null>(null)
  const confirmed = agent.grants
  const current = draft ?? confirmed
  const hermes = agent.kind === 'hermes-profile'

  // The draft stays until the server sends the same grants back.
  useEffect(() => {
    if (draft && grantsEqual(draft, confirmed)) setDraft(null)
  }, [draft, confirmed])

  const apply = async (next: Grants) => {
    setError(null)
    setDraft(next)
    try {
      await onPatch(next)
    } catch (e) {
      setDraft(null)
      setError(e instanceof Error ? e.message : String(COPY.text.grantFailed))
    }
  }

  const toggleSlot = (name: string, on: boolean) => {
    const granted = on ? [...new Set([...current.slots, name])] : current.slots.filter((s) => s !== name)
    let def = current.default_slot
    if (!on && def === name) def = granted[0] ?? ''
    if (on && !def) def = name
    if (def && !granted.includes(def)) def = granted[0] ?? ''
    void apply({ ...current, slots: granted, default_slot: def })
  }

  const toggleTool = (id: string, on: boolean) => {
    const tools = on ? [...new Set([...current.tools, id])] : current.tools.filter((t) => t !== id)
    void apply({ ...current, tools })
  }

  const toggleDelegate = (name: string, on: boolean) => {
    const mayRun = on ? [...new Set([...current.may_run, name])] : current.may_run.filter((n) => n !== name)
    void apply({ ...current, may_run: mayRun })
  }

  const modelSlots = useMemo(() => slots.filter((s) => !isUtilitySlot(s)), [slots])
  const utilitySlots = useMemo(() => slots.filter(isUtilitySlot), [slots])
  const jobSlots = useMemo(
    () => {
      // One row per job (Listen, Speak, ...): the ready slot of that type, else the first.
      const wanted = hermes ? utilitySlots.filter(isVoiceSlot) : utilitySlots
      const byType = new Map<string, SlotLike>()
      for (const s of wanted) {
        const have = byType.get(s.type)
        if (!have || (have.state !== 'ready' && s.state === 'ready')) byType.set(s.type, s)
      }
      return [...byType.values()]
    },
    [hermes, utilitySlots],
  )

  const slotRows: ReachRow[] = modelSlots.map((s) => {
    const isDefault = s.name === current.default_slot
    const on = current.slots.includes(s.name)
    const ready = s.state === 'ready'
    const how = [isDefault ? COPY.tip.slotChat : COPY.tip.slotCall, ...(ready ? [] : [COPY.text.notLoaded])].join('. ')
    const what = s.profile ?? ''
    return {
      key: `slot-${s.name}`,
      lead: (
        <span className="agents-pillcell" data-state={ready ? 'ready' : 'off'}>
          <SlotPill slot={s.name} kind="model" off={!ready} />
        </span>
      ),
      lane: laneOf(s.name),
      name: what,
      nameTip: what ? `${what}. ${how}` : how,
      detail: slotModel(s),
      detailTip: slotModel(s),
      control: isDefault ? (
        <Chip tone="accent" tip={fill(COPY.tip.talksTo, { agent: agent.name })}>
          {COPY.label.talksTo}
        </Chip>
      ) : (
        <Switch
          checked={on}
          label={fill(COPY.tip.slotGrant, { agent: agent.name, slot: s.name })}
          onChange={(v) => toggleSlot(s.name, v)}
        />
      ),
    }
  })

  const toolIds = [...new Set([...BUNDLED_TOOLS, ...current.tools])]
  const toolRows: ReachRow[] = toolIds.map((id) => {
    const detail = TOOL_DETAIL[id] ?? ''
    return {
      key: `tool-${id}`,
      lead: <Icon name="tool" />,
      name: id,
      nameTip: detail ? fill(COPY.tip.tool, { tool: id, does: detail }) : fill(COPY.tip.toolNoDetail, { tool: id }),
      detail,
      detailTip: detail || fill(COPY.tip.toolNoDetail, { tool: id }),
      control: (
        <Switch
          checked={current.tools.includes(id)}
          label={fill(COPY.tip.toolGrant, { agent: agent.name, tool: id })}
          onChange={(v) => toggleTool(id, v)}
        />
      ),
    }
  })

  const jobRows: ReachRow[] = jobSlots.map((s) => {
    const job = UTILITY_JOB[s.type] ?? s.name
    const does = UTILITY_DETAIL[s.type] ?? ''
    const on = current.slots.includes(s.name)
    return {
      key: `job-${s.name}`,
      lead: <Icon name="slots" />,
      lane: laneOf(s.name),
      mark: (
        <StateMark
          tone={s.state === 'ready' ? 'ok' : 'idle'}
          tip={fill(s.state === 'ready' ? COPY.tip.slotReady : COPY.tip.slotOff, { slot: s.name })}
        />
      ),
      name: job,
      nameTip: fill(COPY.tip.job, { job, does }),
      detail: slotModel(s),
      detailTip: slotModel(s),
      control: (
        <Switch
          checked={on}
          label={fill(COPY.tip.jobGrant, { agent: agent.name, job })}
          onChange={(v) => toggleSlot(s.name, v)}
        />
      ),
    }
  })

  // Listen and Speak: one row each, from the ready speech slot of that type.
  const voiceRows: ReachRow[] = jobSlots.map((s) => {
    const listen = s.type === 'transcription'
    const job = listen ? String(COPY.label.listen) : String(COPY.label.speak)
    const does = listen ? String(COPY.tip.listen) : String(COPY.tip.speakRow)
    return {
      key: `voice-${s.name}`,
      lead: <Icon name={listen ? 'mic' : 'speaker'} />,
      lane: laneOf(s.name),
      name: job,
      nameTip: fill(COPY.tip.listenRow, { does, slot: s.name, model: slotModel(s) }),
      detail: does,
      detailTip: fill(COPY.tip.listenRow, { does, slot: s.name, model: slotModel(s) }),
      control: (
        <Switch
          checked={current.slots.includes(s.name)}
          label={fill(COPY.tip.voiceGrant, { agent: agent.name, job: job.toLowerCase() })}
          onChange={(v) => toggleSlot(s.name, v)}
        />
      ),
    }
  })
  // Read-only: whether the model in the slot the agent talks to sees images is the slot's own setting.
  const talksTo = slots.find((s) => s.name === current.default_slot)
  const imageRow = (s: SlotLike): ReachRow => {
    const vision = String((s as SlotLike & { tune_effective?: { vision?: unknown } }).tune_effective?.vision ?? 'off')
    const on = vision !== 'off'
    return {
      key: 'images',
      lead: <Icon name="eye" />,
      name: String(COPY.label.seeImages),
      nameTip: fill(COPY.tip.imagesRow, { slot: s.name, vision }),
      detail: fill(String(on ? COPY.text.imagesOn : COPY.text.imagesOff), { slot: s.name }),
      detailTip: fill(COPY.tip.imagesRow, { slot: s.name, vision }),
      control: <Chip tip={fill(COPY.tip.imagesRow, { slot: s.name, vision })}>{on ? String(COPY.label.builtIn) : String(COPY.label.off)}</Chip>,
    }
  }
  voiceRows.sort((a, b) => (a.name === String(COPY.label.listen) ? -1 : b.name === String(COPY.label.listen) ? 1 : 0))

  const others = agents.filter((a) => a.name !== agent.name)
  const delegateRows: ReachRow[] = others.map((a) => ({
    key: a.name,
    lead: <AgentMark name={a.name} />,
    name: a.name,
    nameTip: fill(COPY.tip.delegate, { name: a.name, kind: KIND_LABEL[a.kind] }),
    detail: a.grants.default_slot ? (
      <span className="agents-pillcell">
        <SlotPill slot={a.grants.default_slot} kind="model" />
      </span>
    ) : KIND_LABEL[a.kind],
    detailTip: KIND_LABEL[a.kind],
    control: (
      <Switch
        checked={current.may_run.includes(a.name)}
        label={fill(COPY.tip.delegateGrant, { agent: agent.name, name: a.name })}
        onChange={(v) => toggleDelegate(a.name, v)}
      />
    ),
  }))

  const sec = (title: string, tip: string, content: ReactNode) => (
    <section className="agents-section">
      <h3 className="agents-section-title">
        {title}
        <span className="agents-group-tip" data-tip={tip} tabIndex={0}>
          <Icon name="info" />
        </span>
      </h3>
      {content}
    </section>
  )

  const body = (
    <>
      {error ? <Banner tone="err" title={error} /> : null}

      <section className="agents-section">
        {inline ? null : <h3 className="agents-section-title">{COPY.header.grants}</h3>}
        <div className="agents-card">
          <ListGrid
            id="agent-slots"
            columns={SLOT_COLUMNS}
            groups={[{ key: 'slots', label: COPY.header.slots, rows: slotRows }]}
            rowKey={(r) => r.key}
            empty={<EmptyState title={String(COPY.text.noSlots)} />}
          />
        </div>
      </section>

      {hermes && voiceRows.length > 0
        ? sec(
            COPY.header.voice,
            fill(COPY.tip.voice, { agent: agent.name }),
            <div className="agents-card">
              <ListGrid id="agent-voice" columns={REACH_COLUMNS} groups={[{ key: 'voice', rows: voiceRows }]} rowKey={(r) => r.key} empty={null} />
            </div>,
          )
        : null}

      {hermes && talksTo
        ? sec(
            COPY.header.images,
            fill(COPY.tip.images, { agent: agent.name }),
            <div className="agents-card">
              <ListGrid
                id="agent-images"
                columns={REACH_COLUMNS}
                groups={[{ key: 'images', rows: [imageRow(talksTo)] }]}
                rowKey={(r) => r.key}
                empty={null}
              />
            </div>,
          )
        : null}

      {sec(
        COPY.header.tools,
        fill(COPY.tip.tools, { agent: agent.name }),
        <div className="agents-card">
          <ListGrid id="agent-tools" columns={REACH_COLUMNS} groups={[{ key: 'tools', rows: toolRows }]} rowKey={(r) => r.key} empty={null} />
        </div>,
      )}

      {!hermes && jobRows.length > 0 ? (
        <section className="agents-section">
          <div className="agents-card">
            <ListGrid
              id="agent-reach"
              columns={REACH_COLUMNS}
              groups={[{ key: 'utility', label: COPY.header.utility, rows: jobRows }]}
              rowKey={(r) => r.key}
              empty={null}
            />
          </div>
        </section>
      ) : null}

      {sec(
        COPY.header.memory,
        COPY.tip.memorySection,
        <MemoryCard agent={agent.name} grants={current} onChange={(next) => void apply(next)} />,
      )}

      {sec(
        COPY.header.delegates,
        fill(COPY.tip.delegatesTo, { agent: agent.name }),
        <div className="agents-card">
          <ListGrid
            id="agent-delegates"
            columns={DELEGATE_COLUMNS}
            groups={[{ key: 'delegates', rows: delegateRows }]}
            rowKey={(r) => r.key}
            empty={<p className="agents-muted-line">{String(COPY.text.noDelegates)}</p>}
          />
        </div>,
      )}

      {children}
    </>
  )
  return inline ? <div className="agents-reach">{body}</div> : <Drawer title={agent.name} open={open} onClose={onClose}>{body}</Drawer>
}
