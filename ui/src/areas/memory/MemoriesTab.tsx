import { useEffect, useState } from 'react'
import { AgentMark, Chip, EmptyState, Icon, IconButton, ListGrid, Menu, Segmented, count, type Column, type IconName } from '../../ui'
import { TextInput } from '../../ui'
import { bankLabel, memoryHow, readableTags, type BankRow, type MemoryHow } from '../../api/v2/memory'
import type { MemoryItem } from '../../api/v2/types'
import { KINDS, shortDate, type MemoryFilters } from './filter'
import { GraphView } from './GraphView'
import { BankPicker } from './BankPicker'
import { BankBar } from './BankBar'
import { TagChip } from './TagChip'
import { MEMORY_PAGE } from '../../api/v2/memory'
import { COPY, text } from './copy'

export interface MemoriesTabProps {
  /** The memories after every filter, best match first when a search is on. */
  items: MemoryItem[]
  /** How many the bank holds before the filters. */
  total: number
  /** The loaded page of the bank, for the tag and kind counts. */
  page: MemoryItem[]
  /** More memories wait on the engine than are loaded. */
  hasMore?: boolean
  loadingMore?: boolean
  onLoadMore?: () => void
  banks: BankRow[]
  bank: string
  filters: MemoryFilters
  view: 'list' | 'graph'
  searching: boolean
  /** The engine could not search, so the words matched the loaded page only. */
  searchFellBack: boolean
  onBank: (id: string) => void
  onFilter: (next: Partial<MemoryFilters>) => void
  onOpen: (m: MemoryItem) => void
  onOpenId: (id: string) => void
  onView: (v: 'list' | 'graph') => void
  onAdd: () => void
  onExport: () => void
}

const HOW_ICON: Record<MemoryHow, IconName> = { asked: 'hand', hook: 'bolt', consolidated: 'refresh' }
const KIND_TIP: Record<(typeof KINDS)[number], string> = {
  fact: COPY.tip.kindFact,
  event: COPY.tip.kindEvent,
  learned: COPY.tip.kindLearned,
}
const KIND_TONE: Record<(typeof KINDS)[number], 'info' | 'warn' | 'ok'> = { fact: 'info', event: 'warn', learned: 'ok' }

/** How the memory got here: asked for, caught by a hook, or written by consolidation. */
function HowMark({ item }: { item: MemoryItem }) {
  const how = memoryHow(item)
  return (
    <span className="mm-how" data-how={how} role="img" aria-label={text.howLabel(how)} data-tip={text.howLabel(how)} tabIndex={0}>
      <Icon name={HOW_ICON[how]} />
    </span>
  )
}

/** The search box. It sends the words on after a short pause, and on Enter. */
function SearchBox({ value, onSearch }: { value: string; onSearch: (q: string) => void }) {
  const [draft, setDraft] = useState(value)
  useEffect(() => setDraft(value), [value])
  useEffect(() => {
    if (draft === value) return
    const t = setTimeout(() => onSearch(draft), 300)
    return () => clearTimeout(t)
  }, [draft, value, onSearch])
  return (
    <span className="mm-search">
      <Icon name="search" />
      <TextInput value={draft} onChange={setDraft} placeholder={COPY.label.search} label={COPY.label.search} onCommit={() => onSearch(draft)} />
      {draft ? (
        <button
          type="button"
          className="u-iconbtn"
          aria-label={COPY.action.clear} data-tip={COPY.action.clear}
          onClick={() => {
            setDraft('')
            onSearch('')
          }}
        >
          <Icon name="close" />
        </button>
      ) : null}
    </span>
  )
}

/** The memories of one bank. One grid, one template, every row the same. */
export function MemoriesTab(props: MemoriesTabProps) {
  const { items, total, page, hasMore, loadingMore, onLoadMore, banks, bank, filters, view, searching, searchFellBack, onBank, onFilter, onOpen, onOpenId, onView, onAdd, onExport } = props
  const current = banks.find((b) => b.id === bank)
  const kinds = { fact: 0, event: 0, learned: 0 }
  for (const m of page) kinds[m.kind] += 1
  const tagCount = new Map<string, number>()
  for (const m of page) for (const t of m.tags) if (!t.startsWith('visibility:')) tagCount.set(t, (tagCount.get(t) ?? 0) + 1)
  const tags = [...tagCount].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  const wrongCount = page.filter((m) => m.state === 'invalidated').length
  const narrowed = Boolean(filters.q || filters.kind || filters.tag)

  const columns: Column<MemoryItem>[] = [
    { key: 'how', header: '', kind: 'mark', phone: 'line', cell: (m) => <HowMark item={m} /> },
    {
      key: 'text',
      header: COPY.header.memories,
      kind: 'text',
      phone: 'line',
      tip: (m) => m.text,
      cell: (m) => (
        <span className="mm-text">
          <span className="mm-text-line">{m.text}</span>
          {m.state === 'invalidated' ? (
            <span className="mm-wrong" data-tip={COPY.tip.wrongStrip}>
              <Icon name="x" />
              {COPY.label.markedWrong}
            </span>
          ) : null}
        </span>
      ),
    },
    {
      key: 'kind',
      header: COPY.header.kind,
      kind: 'pill',
      phone: 'drop',
      cell: (m) => (
        <span className="mm-kind" data-kind={KIND_TONE[m.kind]} data-tip={KIND_TIP[m.kind]} tabIndex={0}>
          {text.kindLabel(m.kind)}
        </span>
      ),
    },
    {
      key: 'tags',
      header: COPY.header.tags,
      kind: 'chips',
      phone: 'drop',
      tip: (m) => readableTags(m).join(', '),
      cell: (m) => (
        <span className="mm-chips">
          {readableTags(m).map((t) => (
            <TagChip key={t} tag={t} />
          ))}
        </span>
      ),
    },
    {
      key: 'agent',
      header: COPY.header.agent,
      kind: 'pill',
      phone: 'drop',
      cell: (m) => (m.agent ? <AgentMark name={m.agent} /> : null),
    },
    {
      key: 'when',
      header: COPY.header.when,
      kind: 'num',
      phone: 'line',
      tip: (m) => m.created_at,
      cell: (m) => shortDate(m.created_at),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (m) => (
        <button type="button" className="u-iconbtn" aria-label={COPY.action.open} data-tip={COPY.action.open} onClick={() => onOpen(m)}>
          <Icon name="right" />
        </button>
      ),
    },
  ]

  const empty =
    total === 0 && !narrowed ? (
      <EmptyState
        title={`${text.bankEmpty(current?.name ?? bank)}. ${current?.agent ? text.emptyPrivate(current.agent) : COPY.text.emptyShared}`}
        action={
          <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={onAdd}>
            {COPY.action.addMemory}
          </button>
        }
      />
    ) : (
      <EmptyState
        title={`${COPY.text.noMatches} ${COPY.text.tryFewer}`}
        action={
          <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={() => onFilter({ q: '', kind: '', tag: '' })}>
            {COPY.action.clearFilters}
          </button>
        }
      />
    )

  return (
    <>
      <BankBar bank={bank} row={current} />
      <div className="mm-filters">
        <BankPicker banks={banks} bank={bank} onBank={onBank} fallbackCount={total} />
        <SearchBox value={filters.q} onSearch={(q) => onFilter({ q })} />
        <span className="mm-kinds" role="group" aria-label={COPY.label.kind}>
          {KINDS.map((k) => (
            <button
              key={k}
              type="button"
              className="mm-kind-btn"
              data-kind={KIND_TONE[k]}
              aria-pressed={filters.kind === k}
              data-tip={KIND_TIP[k]}
              onClick={() => onFilter({ kind: filters.kind === k ? '' : k })}
            >
              <i className="mm-dot" />
              {text.kindLabel(k)}
              <span className="mm-count">{kinds[k]}</span>
            </button>
          ))}
        </span>
        {tags.length > 0 ? (
          <Menu
            label={COPY.label.tag}
            trigger={
              <button type="button" className="u-btn u-btn-ghost u-btn-sm" aria-label={COPY.label.tag} data-tip={COPY.tip.anyTag}>
                <Icon name="hash" />
                <span>{filters.tag || COPY.label.anyTag}</span>
                <Icon name="caret" />
              </button>
            }
            items={[
              ...(filters.tag ? [{ key: '', label: COPY.label.anyTag, onSelect: () => onFilter({ tag: '' }) }] : []),
              ...tags.slice(0, 40).map(([t, n]) => ({ key: t, label: `${t} · ${n}`, onSelect: () => onFilter({ tag: t }) })),
            ]}
          />
        ) : null}
        {wrongCount > 0 ? (
          <button type="button" className="mm-kind-btn mm-wrong-btn" aria-pressed={filters.wrong} data-tip={COPY.tip.markedWrong} onClick={() => onFilter({ wrong: !filters.wrong })}>
            <Icon name="x" />
            {COPY.label.markedWrong}
            <span className="mm-count">{wrongCount}</span>
          </button>
        ) : null}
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
        <span className="mm-count" aria-live="polite">
          {searching
            ? COPY.text.searching
            : filters.q
              ? text.results(items.length)
              : narrowed || hasMore
                ? text.shown(narrowed ? items.length : page.length, total)
                : count(total)}
        </span>
        <IconButton icon="export" label={COPY.action.export} onClick={onExport} />
        <button type="button" className="u-btn u-btn-primary u-btn-sm" onClick={onAdd}>
          {COPY.action.add}
        </button>
      </div>
      {searchFellBack ? <p className="mm-note">{COPY.tip.searchFailed}</p> : null}
      {view === 'graph' ? (
        <GraphView bank={bank} onOpen={onOpenId} />
      ) : (
        <ListGrid
          id="memories"
          columns={columns}
          groups={[{ key: 'memories', rows: items }]}
          rowKey={(m) => m.id}
          onRowClick={onOpen}
          empty={empty}
        />
      )}
      {view === 'list' && hasMore && !filters.q ? (
        <div className="mm-more">
          <button type="button" className="u-btn u-btn-sm" disabled={loadingMore} onClick={onLoadMore}>
            {loadingMore ? COPY.text.searching : text.loadMore(Math.min(MEMORY_PAGE, Math.max(0, total - page.length)))}
          </button>
        </div>
      ) : null}
    </>
  )
}
