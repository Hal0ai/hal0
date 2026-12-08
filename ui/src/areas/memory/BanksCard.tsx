import { AgentMark, Banner, Card, EmptyState, Icon, ListGrid, Menu, StateMark, Switch, Unavailable, count, type Column } from '../../ui'
import type { BankRow } from '../../api/v2/memory'
import { COPY, text } from './copy'

export interface BanksCardProps {
  banks: BankRow[]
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
}

/** The consolidation mark of one bank: on, off, or running now. */
function BankMark({ bank, running }: { bank: BankRow; running: string | null }) {
  if (running === bank.id) return <StateMark tone="live" tip={COPY.state.running} />
  if (bank.consolidation) return <StateMark tone="ok" tip={COPY.text.bankOnTip(bank.last_result)} />
  return <StateMark tone="idle" tip={COPY.text.bankOffTip(bank.kind === 'private')} />
}

/** The banks table. One grid, one template, every row the same. */
export function BanksCard(props: BanksCardProps) {
  const { banks, unavailable, allOn, running, error, onToggle, onToggleAll, onRunNow, onOpenMemories, onEmptyBank } = props
  const on = banks.filter((b) => b.consolidation).length

  const columns: Column<BankRow>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (b) => <BankMark bank={b} running={running} />,
    },
    {
      key: 'bank',
      header: COPY.header.bank,
      kind: 'text',
      phone: 'line',
      tip: (b) => b.id,
      cell: (b) => b.name,
    },
    {
      key: 'memories',
      header: COPY.header.memories,
      kind: 'num',
      phone: 'line',
      cell: (b) => count(b.memories),
    },
    {
      key: 'agent',
      header: COPY.header.agent,
      kind: 'pill',
      phone: 'drop',
      cell: (b) => (b.agent ? <AgentMark name={b.agent} /> : null),
    },
    {
      key: 'waiting',
      header: COPY.header.waiting,
      kind: 'num',
      phone: 'drop',
      cell: (b) => count(b.waiting),
    },
    {
      key: 'failed',
      header: COPY.header.failed,
      kind: 'num',
      phone: 'drop',
      cell: (b) => count(b.failed),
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
            <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${b.name}`}>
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
    </Card>
  )
}
