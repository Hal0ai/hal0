import { Button, Icon, Select, StateMark, type Tone } from '../../ui'
import type { BankRow, EngineState } from '../../api/v2/memory'
import type { SlotLike } from '../../api/v2/types'
import { BanksCard } from './BanksCard'
import { COPY, text } from './copy'

export interface Issue {
  tone: Tone
  label: string
  tip: string
}

export interface OverviewTabProps {
  banks: BankRow[]
  unavailable?: { reason: string; retry(): void }
  issues: Issue[]
  /** Promoted memories in the shared bank. */
  promoted: number
  engine: EngineState | null
  slots: SlotLike[]
  /** The slot the engine runs on, or the empty string for its own model. */
  consolidationSlot: string
  running: string | null
  error: string | null
  onToggle: (id: string, on: boolean) => void
  onToggleAll: (on: boolean) => void
  onRunNow: (id: string) => void
  onOpenMemories: (bank: BankRow) => void
  onEmptyBank: (bank: BankRow) => void
  onEngine: (action: 'start' | 'stop' | 'restart') => void
  onPickSlot: (slot: string) => void
  onSeeBanks: () => void
  onSeePromoted: () => void
}

/** The overview: what needs a look, the banks, and the engine behind them. */
export function OverviewTab(props: OverviewTabProps) {
  const {
    banks,
    unavailable,
    issues,
    promoted,
    engine,
    slots,
    consolidationSlot,
    running,
    error,
    onToggle,
    onToggleAll,
    onRunNow,
    onOpenMemories,
    onEmptyBank,
    onEngine,
    onPickSlot,
    onSeeBanks,
    onSeePromoted,
  } = props

  const engineOn = engine !== null && engine.enabled && engine.reachable
  const offPrivate = banks.filter((b) => b.kind === 'private' && !b.consolidation).length
  const modelSlots = slots.filter((s) => (s.type === 'llm' || s.type === 'text') && Boolean(s.model))

  const total = banks.reduce((n, b) => n + b.memories, 0)
  const tone = issues.some((i) => i.tone === 'err') ? 'err' : issues.length > 0 ? 'warn' : 'ok'
  const figs: [string, string][] = [
    [String(total), COPY.label.memoriesFig],
    [String(banks.length), COPY.label.banksFig],
    [String(banks.filter((b) => b.consolidation).length), COPY.label.consolidatingFig],
  ]
  return (
    <>
      <section className={`mm-vd mm-vd-${tone}`}>
        <div className="mm-vd-top">
          <span className="mm-vd-ic">
            <Icon name={tone === 'ok' ? 'ok' : 'warn'} />
          </span>
          <div className="mm-vd-hd">
            <b>{issues.length > 0 ? issues[0].label : COPY.text.noIssues}</b>
            <span>{issues.length > 0 ? issues[0].tip : COPY.text.noIssuesTip}</span>
          </div>
          <div className="mm-vd-figs">
            {figs.map(([v, k]) => (
              <div key={k}>
                <b>{v}</b>
                <span>{k}</span>
              </div>
            ))}
          </div>
        </div>
        {offPrivate > 0 ? (
          <div className="mm-vd-row mm-vd-row-warn">
            <span data-tip={COPY.tip.crossAgent} tabIndex={0}>{text.crossAgentOff(offPrivate)}</span>
            <Button variant="ghost" size="sm" onClick={onSeeBanks}>
                {COPY.action.seeThose}
              </Button>
          </div>
        ) : null}
        {promoted > 0 ? (
          <div className="mm-vd-row mm-vd-row-ok">
            <span data-tip={COPY.tip.promotion} tabIndex={0}>{text.promoted(promoted)}</span>
            <Button variant="ghost" size="sm" onClick={onSeePromoted}>
                {COPY.action.seeThem}
              </Button>
          </div>
        ) : null}
        <div className="mm-setline">
          <div className="mm-engine" data-tip={COPY.tip.engine} title="">
            <StateMark tone={engineOn ? 'ok' : 'err'} tip={engineOn ? COPY.state.engineOn : COPY.state.engineOff} />
            <span className="mm-engine-text">
              {engine?.version ? text.engineVersion(engine.version) : COPY.label.engine}
            </span>
          </div>
          <div className="mm-engine-slot">
            <span className="mm-engine-slot-label">{COPY.label.runsOn}</span>
            <Select
              label={COPY.label.runsOn}
              value={consolidationSlot}
              options={[
                ...(consolidationSlot ? [{ value: consolidationSlot, label: consolidationSlot }] : []),
                ...modelSlots.filter((s) => s.name !== consolidationSlot).map((s) => ({ value: s.name, label: s.name })),
              ]}
              onChange={onPickSlot}
            />
          </div>
          <span className="mm-spacer" />
          {engineOn ? (
            <>
              <Button variant="ghost" size="sm" onClick={() => onEngine('stop')}>
                {COPY.action.stop}
              </Button>
              <Button variant="ghost" size="sm" onClick={() => onEngine('restart')}>
                {COPY.action.restart}
              </Button>
            </>
          ) : (
            <Button variant="primary" size="sm" onClick={() => onEngine('start')}>
              {COPY.action.start}
            </Button>
          )}
        </div>
      </section>

      <BanksCard
        banks={banks}
        unavailable={unavailable}
        allOn={banks.length > 0 && banks.every((b) => b.consolidation)}
        running={running}
        error={error}
        onToggle={onToggle}
        onToggleAll={onToggleAll}
        onRunNow={onRunNow}
        onOpenMemories={onOpenMemories}
        onEmptyBank={onEmptyBank}
      />
    </>
  )
}
