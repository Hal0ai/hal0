import { useState } from 'react'
import { Banner, Button, Card, IconButton, ListGrid, Menu, StateMark, Unavailable, type Column, type Tone } from '../../ui'
import { useMemoryModels, type BankRow, type EngineSlot, type EngineState, type MemoryModels } from '../../api/v2/memory'
import type { SlotLike } from '../../api/v2/types'
import { useSlotModelLabel } from '../slots/useSlotModelLabel'
import { CommandBox } from './CommandBox'
import { extractionNotes } from './extraction-notes'
import { COPY, text } from './copy'
import { switchCommand } from './health'
import { ModelSettings } from './ModelSettings'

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
  /** Memory writes are paused while the store is rebuilt. */
  rebuilding?: boolean
}

interface OwnRow {
  key: string
  job: string
  model: string
  where: string
  tone: Tone
  tip: string
  action: 'slot' | 'reranker' | 'decision' | null
}

const providerWord = (provider: string) => (!provider || provider === 'local' ? COPY.label.inEngine : provider)

function ownRows(models: MemoryModels | null, consolidation: EngineSlot | null, slots: SlotLike[], consolOn: boolean, modelLabel: (slot: unknown) => string): OwnRow[] {
  const served = consolidation?.served_by ?? null
  const slot = slots.find((s) => s.name === (served ?? consolidation?.extraction_slot))
  const embeddingTone: Tone = models?.embedding.needsSwitch || models?.embedding.mixed ? 'warn' : 'ok'
  const decision = models?.decision
  return [
    {
      key: 'embedding',
      job: COPY.label.embedding,
      model: models?.embedding.model ?? '',
      where: providerWord(models?.embedding.provider ?? ''),
      tone: models ? embeddingTone : 'idle',
      tip: models?.embedding.needsSwitch ? COPY.text.needsSwitch : models?.embedding.mixed ? COPY.text.mixedStore : COPY.tip.embeddingFixed,
      action: null,
    },
    {
      key: 'reranking',
      job: COPY.label.reranking,
      model: models?.reranker.model ?? '',
      where: providerWord(models?.reranker.provider ?? ''),
      tone: models ? 'ok' : 'idle',
      tip: COPY.tip.rerankerOwn,
      action: 'reranker',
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
      // The lane is optional: with no decision server the extraction model decides, so this is a warning, never a fault.
      tone: !decision?.enabled ? 'idle' : decision.reachable ? 'ok' : 'warn',
      tip: decision?.enabled && !decision.reachable ? COPY.tip.decisionDown : COPY.tip.decisionOff,
      action: 'decision',
    },
  ]
}

/** Memory's own models, the two settings, and the engine they run in. */
export function ModelsTab(props: ModelsTabProps) {
  const { banks, engine, slots, consolidation, error, busy, onMode, onEngine, onPickSlot, rebuilding } = props
  const [editing, setEditing] = useState<'reranker' | 'decision' | null>(null)
  const modelsQ = useMemoryModels()
  const models = modelsQ.status === 'ok' ? modelsQ.data : null
  const consolOn = banks.filter((b) => b.consolidation).length
  const allOn = banks.length > 0 && consolOn === banks.length
  const allOff = consolOn === 0
  const engineOn = engine !== null && engine.enabled && engine.reachable
  const modelLabel = useSlotModelLabel()
  const notes = extractionNotes(consolidation?.status)
  const reembedCommand = models
    ? switchCommand({
        configured: { provider: models.embedding.provider, model: models.embedding.model },
        recorded: { provider: models.embedding.recordedProvider, model: models.embedding.recorded },
      })
    : null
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
        r.action === 'reranker' || r.action === 'decision' ? (
          <Button variant="ghost" size="sm" onClick={() => setEditing(r.action as 'reranker' | 'decision')}>
            {r.action === 'decision' && !models?.decision.enabled ? COPY.action.setUp : COPY.action.settings}
          </Button>
        ) : r.action === 'slot' ? (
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
        {rebuilding ? <Banner tone="warn" title={COPY.text.reembedBusy} /> : null}
        {models && (models.embedding.needsSwitch || models.embedding.mixed) ? (
          <>
            <Banner tone="warn" title={models.embedding.mixed && !models.embedding.needsSwitch ? COPY.text.mixedStore : COPY.text.needsSwitch} />
            {reembedCommand ? <CommandBox command={reembedCommand} note={COPY.tip.reembed} more={COPY.tip.reembedApply} /> : null}
          </>
        ) : null}
        <ListGrid id="memory-models" columns={columns} groups={[{ key: 'all', rows }]} rowKey={(r) => r.key} empty={null} />
      </Card>
      {notes.cause ? <Banner tone="err" title={notes.cause} /> : null}
      {notes.banks.map((n) => (
        <Banner key={n} tone="warn" title={n} />
      ))}
      {notes.throughput ? <Banner tone={notes.throughput.tone === 'ok' ? 'ok' : notes.throughput.tone === 'warn' ? 'warn' : 'info'} title={notes.throughput.text} /> : null}
      <ModelSettings kind={editing} decision={models?.decision} onClose={() => setEditing(null)} />
      <Card title={COPY.label.engine} tip={COPY.tip.engine}>
        <div className="mm-engine">
          <StateMark tone={engineOn ? 'ok' : 'err'} tip={engineOn ? COPY.state.engineOn : COPY.state.engineOff} />
          <span className="mm-engine-text">{engineOn ? COPY.text.engineRunning : COPY.text.engineStopped}</span>
          {engine?.version ? <span className="mm-note">{text.engineVersion(engine.version)}</span> : null}
          <span className="mm-spacer" />
          {engineOn ? (
            <>
              <IconButton icon="refresh" label={`${COPY.action.restart} ${COPY.label.engine}`} onClick={() => onEngine('restart')} />
              <IconButton icon="stop" label={`${COPY.action.stop} ${COPY.label.engine}`} onClick={() => onEngine('stop')} />
            </>
          ) : (
            <IconButton icon="play" framed="ok" label={COPY.action.startMemory} onClick={() => onEngine('start')} />
          )}
        </div>
      </Card>
    </>
  )
}
