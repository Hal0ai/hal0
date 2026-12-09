import { Banner, Button, Card, ListGrid, Menu, StateMark, Unavailable, type Column, type Tone } from '../../ui'
import { useMemoryModels, type BankRow, type EngineSlot, type EngineState, type MemoryModels } from '../../api/v2/memory'
import type { SlotLike } from '../../api/v2/types'
import { useSlotModelLabel } from '../slots/useSlotModelLabel'
import { COPY, text } from './copy'

export interface ModelsTabProps {
  banks: BankRow[]
  engine: EngineState | null
  slots: SlotLike[]
  /** What the consolidation model runs on; null while it has not been read. */
  consolidation: EngineSlot | null
  error: string | null
  busy: boolean
  onMode: (on: boolean) => void
  onEngine: (action: 'start' | 'stop' | 'restart') => void
  onPickSlot: (slot: string) => void
}

interface OwnRow {
  key: string
  job: string
  model: string
  where: string
  tone: Tone
  tip: string
  action: 'slot' | null
}

const providerWord = (provider: string) => (!provider || provider === 'local' ? COPY.label.inEngine : provider)

function ownRows(models: MemoryModels | null, consolidation: EngineSlot | null, slots: SlotLike[], consolOn: boolean, modelLabel: (slot: unknown) => string): OwnRow[] {
  const served = consolidation?.served_by ?? null
  const slot = slots.find((s) => s.name === (served ?? consolidation?.extraction_slot))
  const embeddingTone: Tone = models?.embedding.needsSwitch ? 'warn' : 'ok'
  const decision = models?.decision
  return [
    {
      key: 'embedding',
      job: COPY.label.embedding,
      model: models?.embedding.model ?? '',
      where: providerWord(models?.embedding.provider ?? ''),
      tone: models ? embeddingTone : 'idle',
      tip: models?.embedding.needsSwitch ? COPY.text.needsSwitch : COPY.tip.embeddingFixed,
      action: null,
    },
    {
      key: 'reranking',
      job: COPY.label.reranking,
      model: models?.reranker.model ?? '',
      where: providerWord(models?.reranker.provider ?? ''),
      tone: models ? 'ok' : 'idle',
      tip: COPY.tip.ownModels,
      action: null,
    },
    {
      key: 'consolidation',
      job: COPY.label.consolidation,
      model: consolOn ? (slot ? modelLabel(slot) : '') : COPY.label.off,
      where: consolidation?.extraction_slot ?? '',
      tone: !consolOn ? 'idle' : served ? 'ok' : 'err',
      tip: !consolOn ? COPY.text.consolOffText : served ? COPY.tip.runsOn : COPY.text.noConsolModel,
      action: 'slot',
    },
    {
      key: 'decision',
      job: COPY.label.decision,
      model: decision?.enabled ? decision.model : COPY.label.off,
      where: decision?.enabled ? providerWord(decision.provider) : decision && !decision.installed ? COPY.text.notInstalled : '',
      tone: !decision?.enabled ? 'idle' : decision.reachable ? 'ok' : 'err',
      tip: COPY.tip.decisionOff,
      action: null,
    },
  ]
}

/** Memory's own models, the two settings, and the engine they run in. */
export function ModelsTab(props: ModelsTabProps) {
  const { banks, engine, slots, consolidation, error, busy, onMode, onEngine, onPickSlot } = props
  const modelsQ = useMemoryModels()
  const models = modelsQ.status === 'ok' ? modelsQ.data : null
  const consolOn = banks.filter((b) => b.consolidation).length
  const allOn = banks.length > 0 && consolOn === banks.length
  const allOff = consolOn === 0
  const engineOn = engine !== null && engine.enabled && engine.reachable
  const modelLabel = useSlotModelLabel()
  const rows = ownRows(models, consolidation, slots, consolOn > 0, modelLabel)
  const modelSlots = slots.filter((s) => (s.type === 'llm' || s.type === 'text') && Boolean(s.model))
  const current = consolidation?.extraction_slot ?? ''

  const columns: Column<OwnRow>[] = [
    { key: 'state', header: '', kind: 'mark', phone: 'line', cell: (r) => <StateMark tone={r.tone} tip={r.tip} /> },
    { key: 'job', header: COPY.header.job, kind: 'text', phone: 'line', cell: (r) => r.job },
    {
      key: 'model',
      header: COPY.header.model,
      kind: 'text',
      phone: 1,
      tip: (r) => r.model,
      cell: (r) => <span className="mm-model-name">{r.model}</span>,
    },
    { key: 'where', header: COPY.header.where, kind: 'text', phone: 2, tip: (r) => r.where, cell: (r) => r.where },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (r) =>
        r.action === 'slot' ? (
          <Menu
            label={COPY.label.runsOn}
            trigger={
              <Button variant="ghost" size="sm">
                {COPY.action.change}
              </Button>
            }
            items={[...(current ? [current] : []), ...modelSlots.map((s) => s.name).filter((n) => n !== current)].map((name) => ({
              key: name,
              label: name,
              icon: name === current ? ('ok' as const) : undefined,
              onSelect: () => onPickSlot(name),
            }))}
          />
        ) : null,
    },
  ]

  const mode = (on: boolean, checked: boolean, title: string, body: string) => (
    <button type="button" role="radio" aria-checked={checked} className="mm-mode" disabled={busy || banks.length === 0} onClick={() => onMode(on)}>
      <span className="mm-mode-head">
        <span className="mm-mode-dot" aria-hidden="true" />
        {title}
      </span>
      <span>{body}</span>
    </button>
  )

  return (
    <>
      {error ? <Banner tone="err" title={error} /> : null}
      <div className="mm-modes" role="radiogroup" aria-label={COPY.tab.models}>
        {mode(false, allOff, COPY.label.light, COPY.text.lightText)}
        {mode(true, allOn, COPY.label.consolOnMode, COPY.text.consolText)}
      </div>
      {banks.length === 0 ? <span className="mm-note">{COPY.text.noBanksYet}</span> : null}
      {!allOn && !allOff ? <span className="mm-note">{text.modeMixed(consolOn, banks.length)}</span> : null}
      <Card title={COPY.label.ownModels} tip={COPY.tip.ownModels}>
        {modelsQ.status === 'unavailable' ? <Unavailable reason={COPY.text.modelsUnavailable} retry={modelsQ.retry} /> : null}
        {models?.embedding.needsSwitch ? <Banner tone="warn" title={COPY.text.needsSwitch} /> : null}
        <ListGrid id="memory-models" columns={columns} groups={[{ key: 'all', rows }]} rowKey={(r) => r.key} empty={null} />
      </Card>
      <Card title={COPY.label.engine} tip={COPY.tip.engine}>
        <div className="mm-engine">
          <StateMark tone={engineOn ? 'ok' : 'err'} tip={engineOn ? COPY.state.engineOn : COPY.state.engineOff} />
          <span className="mm-engine-text">{engineOn ? COPY.text.engineRunning : COPY.text.engineStopped}</span>
          {engine?.version ? <span className="mm-note">{text.engineVersion(engine.version)}</span> : null}
          <span className="mm-spacer" />
          {engineOn ? (
            <>
              <Button variant="ghost" size="sm" icon="refresh" onClick={() => onEngine('restart')}>
                {COPY.action.restart}
              </Button>
              <Button variant="ghost" size="sm" onClick={() => onEngine('stop')}>
                {COPY.action.stop}
              </Button>
            </>
          ) : (
            <Button variant="primary" size="sm" onClick={() => onEngine('start')}>
              {COPY.action.startMemory}
            </Button>
          )}
        </div>
      </Card>
    </>
  )
}
