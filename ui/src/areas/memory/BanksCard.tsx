import type { ReactNode } from 'react'
import { AgentMarks, Banner, Button, Card, EmptyState, Icon, ListGrid, Menu, StateMark, Switch, Unavailable, count, relTime, type Column } from '../../ui'
import { bankWho, type BankRow } from '../../api/v2/memory'
import type { Agent } from '../../api/v2/types'
import { COPY, text } from './copy'

export interface BanksCardProps {
  banks: BankRow[]
  /** The agents with their grants: who reads and who writes each bank. Empty when the list could not be read. */
  agents: Agent[]
  /** Set when the banks list could not be read: the card shows why, with a retry, instead of an empty table. */
  unavailable?: { reason: string; retry(): void }
  /** True when every bank has consolidation on. */
  allOn: boolean
  /** The bank whose consolidation run is in flight. */
  running: string | null
  error: string | null
  onToggle: (id: string, on: boolean) => void
  onToggleAll: (on: boolean) => void
  onRunNow: (id: string) => void
  onOpenMemories: (bank: BankRow) => void
  onEmptyBank: (bank: BankRow) => void
  onDeleteBank: (bank: BankRow) => void
  onOpenAgents: () => void
}

/** A cell that folds under the bank name on a phone: its column name shows there, since the header row does not. */
function Folded({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="mm-fold">
      <span className="mm-fold-k">{label}</span>
      {children}
    </span>
  )
}

/** What the engine says about the last consolidation of one bank, in words. */
function lastResult(bank: BankRow): string | null {
  if (bank.last_result) return bank.last_result
  return bank.last_consolidated_at ? text.lastMerge(relTime(bank.last_consolidated_at, new Date())) : null
}

/** The consolidation mark of one bank: on, off, failed, or running now. */
function ConsolMark({ bank, running }: { bank: BankRow; running: string | null }) {
  if (running === bank.id) return <StateMark tone="live" tip={COPY.state.running} />
  if ((bank.failed_consolidation ?? 0) > 0) return <StateMark tone="err" tip={text.consolidationFailedTip(bank.failed_consolidation ?? 0)} />
  if (bank.consolidation) return <StateMark tone="ok" tip={COPY.text.bankOnTip(lastResult(bank))} />
  return <StateMark tone="idle" tip={COPY.text.bankOffTip(bank.kind === 'private')} />
}

/** The health mark of one bank: failed writes, writes waiting, or nothing wrong. */
function HealthMark({ bank }: { bank: BankRow }) {
  if (bank.failed > 0) return <StateMark tone="err" tip={text.failedStores(bank.failed)} />
  if (bank.waiting > 0) return <StateMark tone="warn" tip={text.waitingStores(bank.waiting)} />
  return <StateMark tone="ok" tip={COPY.text.bankHealthy} />
}

/** The banks table. One grid, one template, every row the same. */
export function BanksCard(props: BanksCardProps) {
  const { banks, agents, unavailable, allOn, running, error, onToggle, onToggleAll, onRunNow, onOpenMemories, onEmptyBank, onDeleteBank, onOpenAgents } = props
  const on = banks.filter((b) => b.consolidation).length

  const columns: Column<BankRow>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (b) => <HealthMark bank={b} />,
    },
    {
      key: 'bank',
      header: COPY.header.bank,
      kind: 'text',
      phone: 'line',
      tip: (b) => `${b.name}. ${b.id}`,
      cell: (b) => (
        <span className="mm-bank-name">
          {b.kind === 'private' ? (
            <span className="mm-bank-lock" data-tip={COPY.tip.bankPrivate}>
              <Icon name="lock" />
            </span>
          ) : null}
          <span>{b.name}</span>
        </span>
      ),
    },
    {
      key: 'read',
      header: COPY.header.read,
      kind: 'pill',
      phone: 1,
      cell: (b) => <Folded label={COPY.header.read}><AgentMarks names={bankWho(agents, b).read} /></Folded>,
    },
    {
      key: 'write',
      header: COPY.header.write,
      kind: 'pill',
      phone: 2,
      cell: (b) => <Folded label={COPY.header.write}><AgentMarks names={bankWho(agents, b).write} /></Folded>,
    },
    {
      key: 'consol',
      header: COPY.header.consol,
      kind: 'pill',
      phone: 3,
      cell: (b) => (
        <Folded label={COPY.header.consol}>
          <ConsolMark bank={b} running={running} />
        </Folded>
      ),
    },
    {
      key: 'memories',
      header: COPY.header.memories,
      kind: 'num',
      phone: 'line',
      cell: (b) => count(b.memories),
    },
    {
      key: 'waiting',
      header: COPY.header.waiting,
      kind: 'num',
      phone: 4,
      cell: (b) => <Folded label={COPY.header.waiting}>{count(b.waiting)}</Folded>,
    },
    {
      key: 'failed',
      header: COPY.header.failed,
      kind: 'num',
      phone: 5,
      cell: (b) => <Folded label={COPY.header.failed}>{count(b.failed)}</Folded>,
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (b) => (
        <Menu
          label={`${COPY.action.more} ${b.name}`}
          trigger={
            <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${b.name}`} data-tip={`${COPY.action.more} ${b.name}`}>
              <Icon name="dots" />
            </button>
          }
          items={[
            { key: 'open', label: COPY.action.openMemories, onSelect: () => onOpenMemories(b) },
            {
              key: 'consolidation',
              label: b.consolidation ? COPY.action.turnOff : COPY.action.turnOn,
              onSelect: () => onToggle(b.id, !b.consolidation),
            },
            { key: 'run', label: COPY.action.runNow, onSelect: () => onRunNow(b.id) },
            { key: 'empty', label: COPY.action.emptyBank, danger: true, onSelect: () => onEmptyBank(b) },
            {
              key: 'delete',
              label: COPY.action.deleteBank,
              danger: true,
              // The shared bank is the one every agent reads; it is emptied, never deleted.
              disabled: b.kind === 'shared',
              tip: b.kind === 'shared' ? COPY.tip.deleteShared : COPY.tip.deleteBank,
              onSelect: () => onDeleteBank(b),
            },
          ]}
        />
      ),
    },
  ]

  return (
    <Card
      title={COPY.label.banks}
      tip={COPY.tip.banks}
      actions={
        <span className="mm-card-actions">
          <Switch label={COPY.label.allBanks} checked={allOn} onChange={onToggleAll} />
          <span className="mm-count" data-tip={COPY.tip.count}>
            {text.count(on, banks.length)}
          </span>
        </span>
      }
    >
      {error ? <Banner tone="err" title={error} /> : null}
      {unavailable ? (
        <Unavailable reason={unavailable.reason} retry={unavailable.retry} />
      ) : (
      <ListGrid
        id="banks"
        columns={columns}
        groups={[{ key: 'banks', rows: banks }]}
        rowKey={(b) => b.id}
        empty={<EmptyState title={COPY.text.noBanks} />}
      />
      )}
      <div className="mm-bank-foot">
        <span>{COPY.text.banksFoot}</span>
        <span className="mm-spacer" />
        <Button variant="ghost" size="sm" onClick={onOpenAgents}>
          {COPY.action.openAgents}
          <Icon name="right" />
        </Button>
      </div>
    </Card>
  )
}
