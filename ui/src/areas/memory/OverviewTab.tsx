import { Banner, Button, Card, Select, StateMark, Strip, type Tone } from '../../ui'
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

  return (
    <>
      <div className="mm-issues">
        <Strip items={issues.map((i) => ({ tone: i.tone, label: i.label, tip: i.tip }))} empty={COPY.text.noIssues} />
      </div>

      {offPrivate > 0 ? (
        <Banner
          tone="warn"
          title={text.crossAgentOff(offPrivate)}
          tip={COPY.tip.crossAgent}
          action={
            <Button variant="ghost" size="sm" onClick={onSeeBanks}>
              {COPY.action.seeThose}
            </Button>
          }
        />
      ) : null}

      {promoted > 0 ? (
        <Banner
          tone="ok"
          title={text.promoted(promoted)}
          tip={COPY.tip.promotion}
          action={
            <Button variant="ghost" size="sm" onClick={onSeePromoted}>
              {COPY.action.seeThem}
            </Button>
          }
        />
      ) : null}

      <Card title={COPY.label.engine} tip={COPY.tip.engine}>
        <div className="mm-engine">
          <StateMark tone={engineOn ? 'ok' : 'err'} tip={engineOn ? COPY.state.engineOn : COPY.state.engineOff} />
          <span className="mm-engine-text">
            {engine?.version ? text.engineVersion(engine.version) : COPY.label.engine}
          </span>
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
      </Card>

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
