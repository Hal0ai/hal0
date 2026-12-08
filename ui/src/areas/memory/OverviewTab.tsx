import { Button, Icon, Menu, StateMark, relTime, type IconName } from '../../ui'
import type { BankRow, EngineState } from '../../api/v2/memory'
import type { Agent, SlotLike } from '../../api/v2/types'
import { BanksCard } from './BanksCard'
import { COPY, text } from './copy'

/** One thing that needs a look, with the actions that fix it. */
export interface Issue {
  id: string
  tone: 'err' | 'warn' | 'info'
  title: string
  detail: string
  actions: { key: string; label: string; onClick: () => void; pending?: boolean }[]
}

export interface OverviewTabProps {
  banks: BankRow[]
  agents: Agent[]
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
  onOpenAgents: () => void
  onOpenModels: () => void
}

const ISSUE_ICON: Record<Issue['tone'], IconName> = { err: 'x', warn: 'refresh', info: 'info' }

/** The overview: what needs a look, the banks, and the engine behind them. */
export function OverviewTab(props: OverviewTabProps) {
  const {
    banks,
    agents,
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
    onOpenAgents,
    onOpenModels,
  } = props

  const engineOn = engine !== null && engine.enabled && engine.reachable
  const offPrivate = banks.filter((b) => b.kind === 'private' && !b.consolidation).length
  const modelSlots = slots.filter((s) => (s.type === 'llm' || s.type === 'text') && Boolean(s.model))

  const total = banks.reduce((n, b) => n + b.memories, 0)
  const waiting = banks.reduce((n, b) => n + b.waiting, 0)
  const failed = banks.reduce((n, b) => n + b.failed, 0)
  const lastMerge = banks.reduce<string | null>((best, b) => {
    const at = b.last_consolidated_at ?? null
    return at && (best === null || Date.parse(at) > Date.parse(best)) ? at : best
  }, null)
  const consolOn = banks.filter((b) => b.consolidation).length
  const tone = issues.some((i) => i.tone === 'err') ? 'err' : issues.length > 0 ? 'warn' : 'ok'
  const sub = !engineOn && engine !== null ? COPY.text.subStopped : total === 0 ? COPY.text.subEmpty : consolOn > 0 ? COPY.text.subOn : COPY.text.subLight
  const figs: [string, string][] = [
    [String(total), COPY.label.memoriesFig],
    [String(waiting), COPY.label.waitingFig],
    [String(failed), COPY.label.failedFig],
    [relTime(lastMerge ?? '', new Date()), COPY.label.lastMergeFig],
  ]
  const allOn = banks.length > 0 && consolOn === banks.length
  const modeTitle = allOn ? COPY.label.consolMode : consolOn > 0 ? text.modeOnSome(consolOn, banks.length) : COPY.label.lightMode

  return (
    <>
      <section className={`mm-vd mm-vd-${tone}`}>
        <div className="mm-vd-top">
          <span className="mm-vd-ic">
            <Icon name={tone === 'ok' ? 'ok' : 'warn'} />
          </span>
          <div className="mm-vd-hd">
            <b>{issues.length > 0 ? text.needLook(issues.length) : COPY.text.noIssues}</b>
            <span>{sub}</span>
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
        {issues.map((i) => (
          <div key={i.id} className={`mm-iss mm-iss-${i.tone}`}>
            <span className="mm-iss-ic">
              <Icon name={ISSUE_ICON[i.tone]} />
            </span>
            <div className="mm-iss-tx">
              <b>{i.title}</b>
              <span>{i.detail}</span>
            </div>
            <div className="mm-iss-acts">
              {i.actions.map((a) => (
                <Button key={a.key} variant="ghost" size="sm" pending={a.pending} onClick={a.onClick}>
                  {a.label}
                </Button>
              ))}
            </div>
          </div>
        ))}
        <div className="mm-setline">
          <span>
            <b>{modeTitle}</b> {consolOn > 0 ? COPY.text.modeOn : COPY.text.modeLight}
          </span>
          <span className="mm-spacer" />
          <Button variant="ghost" size="sm" onClick={onOpenModels}>
            {COPY.action.openModels}
            <Icon name="right" />
          </Button>
        </div>
        <div className="mm-setline">
          <div className="mm-engine" data-tip={COPY.tip.engine} title="">
            <StateMark tone={engineOn ? 'ok' : 'err'} tip={engineOn ? COPY.state.engineOn : COPY.state.engineOff} />
            <span className="mm-engine-text">
              {engine?.version ? text.engineVersion(engine.version) : COPY.label.engine}
            </span>
          </div>
          <div className="mm-engine-slot">
            <span className="mm-engine-slot-label">{COPY.label.runsOn}</span>
            <Menu
              label={COPY.label.runsOn}
              trigger={
                <button type="button" className="u-btn u-btn-ghost u-btn-sm mm-slotpick" aria-label={`${COPY.label.runsOn}: ${consolidationSlot || COPY.text.noSlot}`}>
                  <span>{consolidationSlot || COPY.text.noSlot}</span>
                  <Icon name="caret" />
                </button>
              }
              items={[
                ...(consolidationSlot ? [consolidationSlot] : []),
                ...modelSlots.filter((s) => s.name !== consolidationSlot).map((s) => s.name),
              ].map((name) => ({ key: name, label: name, icon: name === consolidationSlot ? ('ok' as const) : undefined, onSelect: () => onPickSlot(name) }))}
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
        agents={agents}
        unavailable={unavailable}
        allOn={allOn}
        running={running}
        error={error}
        onToggle={onToggle}
        onToggleAll={onToggleAll}
        onRunNow={onRunNow}
        onOpenMemories={onOpenMemories}
        onEmptyBank={onEmptyBank}
        onOpenAgents={onOpenAgents}
      />
    </>
  )
}
