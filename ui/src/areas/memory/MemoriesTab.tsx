import { AgentMark, Chip, EmptyState, Icon, ListGrid, Segmented, Select, Switch, count, relTime, type Column } from '../../ui'
import { bankLabel, memoryHow, type BankRow } from '../../api/v2/memory'
import type { MemoryItem } from '../../api/v2/types'
import { GraphView } from './GraphView'
import { TagChip } from './TagChip'
import { COPY, text } from './copy'

export interface MemoryFilters {
  tag: string
  kind: string
  promoted: boolean
}

export interface MemoriesTabProps {
  items: MemoryItem[]
  banks: BankRow[]
  /** The picture: the list or the graph. */
  view: 'list' | 'graph'
  /** The bank whose memories are listed. */
  bank: string
  filters: MemoryFilters
  onBank: (bank: string) => void
  onFilter: (next: { tag?: string; kind?: string; promoted?: boolean }) => void
  onOpen: (item: MemoryItem) => void
  onView: (view: 'list' | 'graph') => void
  onAdd: () => void
  onExport: () => void
}

/** The mark says how the memory was saved: asked for, caught by a hook, or promoted. */
function HowMark({ item }: { item: MemoryItem }) {
  const how = memoryHow(item)
  if (how === 'promoted') return <span className="u-mark u-mark-ok" role="img" aria-label={COPY.state.promoted} data-tip={COPY.tip.howPromoted} tabIndex={0} />
  if (how === 'hook') return <span className="u-mark u-mark-live" role="img" aria-label={COPY.state.hook} data-tip={COPY.tip.howHook} tabIndex={0} />
  return <span className="u-mark u-mark-idle" role="img" aria-label={COPY.state.asked} data-tip={COPY.tip.howAsked} tabIndex={0} />
}

/** The memories of one bank. One grid, one template, every row the same. */
export function MemoriesTab(props: MemoriesTabProps) {
  const { items, banks, bank, filters, view, onBank, onFilter, onOpen, onView, onAdd, onExport } = props
  const tags = [...new Set(items.flatMap((m) => m.tags))].sort()
  const bankNames = new Map(banks.map((b) => [b.id, bankLabel(b)]))

  const columns: Column<MemoryItem>[] = [
    {
      key: 'how',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (m) => <HowMark item={m} />,
    },
    {
      key: 'text',
      header: COPY.header.memories,
      kind: 'text',
      phone: 'line',
      tip: (m) => m.text,
      cell: (m) => m.text,
    },
    {
      key: 'when',
      header: COPY.header.when,
      kind: 'num',
      phone: 'line',
      cell: (m) => relTime(m.created_at, new Date()),
    },
    {
      key: 'bank',
      header: COPY.header.bank,
      kind: 'pill',
      phone: 'drop',
      cell: (m) => <Chip tone="mem">{bankNames.get(m.bank) ?? m.bank}</Chip>,
    },
    {
      key: 'agent',
      header: COPY.header.agent,
      kind: 'pill',
      phone: 'drop',
      tip: (m) => [m.agent, m.install, m.run].filter(Boolean).join(' · '),
      cell: (m) => (m.agent ? <AgentMark name={m.agent} /> : null),
    },
    {
      key: 'tags',
      header: COPY.header.tags,
      kind: 'chips',
      phone: 'drop',
      tip: (m) => m.tags.join(', '),
      cell: (m) => (
        <span className="mm-chips">
          <Chip>{text.kindLabel(m.kind)}</Chip>
          {m.tags.map((t) => (
            <TagChip key={t} tag={t} />
          ))}
        </span>
      ),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (m) => (
        <button type="button" className="u-iconbtn" aria-label={COPY.action.open} onClick={() => onOpen(m)}>
          <Icon name="right" />
        </button>
      ),
    },
  ]

  return (
    <>
      <div className="mm-filters">
        <Select
          label={COPY.label.bank}
          value={bank}
          options={banks.map((b) => ({ value: b.id, label: bankLabel(b) }))}
          onChange={onBank}
        />
        <Select
          label={COPY.label.kind}
          value={filters.kind}
          options={[
            { value: '', label: COPY.label.anyKind },
            { value: 'fact', label: text.kindLabel('fact') },
            { value: 'decision', label: text.kindLabel('decision') },
            { value: 'outcome', label: text.kindLabel('outcome') },
            { value: 'plan', label: text.kindLabel('plan') },
          ]}
          onChange={(v) => onFilter({ kind: v })}
        />
        <Select
          label={COPY.label.tag}
          value={filters.tag}
          options={[{ value: '', label: COPY.label.anyTag }, ...tags.map((t) => ({ value: t, label: t }))]}
          onChange={(v) => onFilter({ tag: v })}
        />
        <Switch label={COPY.label.promotedOnly} checked={filters.promoted} onChange={(v) => onFilter({ promoted: v })} />
        <span className="mm-spacer" />
        <Segmented
          label={COPY.label.view}
          value={view}
          options={[
            { value: 'list', label: COPY.label.list, tip: COPY.tip.listView },
            { value: 'graph', label: COPY.label.graph, tip: COPY.tip.graphView },
          ]}
          onChange={onView}
        />
        <span className="mm-count">{count(items.length)}</span>
        <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={onExport}>
          {COPY.action.export}
        </button>
        <button type="button" className="u-btn u-btn-primary u-btn-sm" onClick={onAdd}>
          {COPY.action.add}
        </button>
      </div>
      {view === 'graph' ? (
        <GraphView items={items} onOpen={(id) => onOpen(items.find((m) => m.id === id) ?? items[0])} />
      ) : (
        <ListGrid
          id="memories"
          columns={columns}
          groups={[{ key: 'memories', rows: items }]}
          rowKey={(m) => m.id}
          onRowClick={onOpen}
          empty={<EmptyState title={COPY.text.noMemories} />}
        />
      )}
    </>
  )
}
