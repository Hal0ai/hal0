// Memory, Operations: the engine's queue. What is waiting, running, finished and failed, why a
// queue is stuck, and what to do about the writes that failed. Ported from the 1.9 tab
// (ui/src/dash/memory-area/OperationsTab.jsx); the figures live on Overview.
//
//   scope        every bank, or one. The choice is the address (`?bank=`), nothing else.
//   cause        only while storing memories is itself failing: the reason, and where to fix it.
//   failed       retry all, and discard behind a confirmation.
//   operations   the rows, with a status filter and page controls.
//
// While storing is failing every retry on this tab is held back with its reason, because a retry
// would fail. Discard stays available.
import { useEffect, useRef, useState } from 'react'
import { Banner, Button, Card, ConfirmModal, EmptyState, Icon, ListGrid, Menu, Segmented, StateMark, Unavailable, type Column } from '../../ui'
import { bankLabel, type BankRow, type EngineState } from '../../api/v2/memory'
import { collectFailed, discardOperation, retryOperation, useOperationLists, useQueueHealth, useQueueRefresh, type OperationListEntry } from '../../api/v2/memoryOps'
import { OPS_COPY as T } from './ops-copy'
import {
  BULK_CAP,
  MERGE_PER_BANK,
  OPERATION_FILTERS,
  PAGE_SIZE,
  banksForFilter,
  bulkText,
  clampOffset,
  filterStatus,
  formatRelative,
  liveBankIds,
  mergeOperationLists,
  nextTryText,
  operationStatus,
  operationTarget,
  operationType,
  pageWindow,
  plainError,
  readQueueHealth,
  retriedText,
  shortError,
  type BulkAction,
  type BulkRun,
  type ExtractionCause,
  type OperationFilter,
  type OperationRow,
  type QueueBank,
  type ShortError,
} from './ops-pure'
import './ops.css'

export interface OperationsTabProps {
  banks: BankRow[]
  /** Set when the banks list could not be read. */
  unavailable?: { reason: string; retry(): void }
  banksLoading: boolean
  engine: EngineState | null
  /** The bank in the address, or null for every bank. */
  bank: string | null
  onBank: (id: string | null) => void
  /** Where storing is fixed: the Models tab. */
  onOpenModels: () => void
}

// Runs "retry all" or "discard" over the failed operations of `bankIds`: read them, then one
// request each, stopping at the first that fails. It stops asking when the tab is left.
type Found = Awaited<ReturnType<typeof collectFailed>>
interface PrepareDiscard {
  (): Promise<Found | null>
}

function useBulkRun(refresh: () => void): [BulkRun | null, (action: BulkAction, bankIds: string[], frozen?: Found) => void] {
  const [run, setRun] = useState<BulkRun | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  // `frozen` is a list the person was shown: exactly those operations are handled, none that failed since.
  const start = (action: BulkAction, bankIds: string[], frozen?: Found) => {
    if (run && run.phase !== 'finished') return
    void (async () => {
      const finish = (result: { done: number; total: number; error?: string | null; more?: boolean }) => {
        if (!alive.current) return
        setRun({ phase: 'finished', action, more: false, error: null, ...result })
        refresh()
      }
      let found: Found
      try {
        if (frozen) found = frozen
        else {
          setRun({ phase: 'collecting', action })
          found = await collectFailed(bankIds, BULK_CAP)
        }
      } catch (error) {
        finish({ done: 0, total: 0, error: plainError(error, 'The failed operations could not be read.') })
        return
      }
      const total = found.targets.length
      const act = action === 'retry' ? retryOperation : discardOperation
      let done = 0
      for (const target of found.targets) {
        if (!alive.current) return
        setRun({ phase: 'running', action, done, total })
        try {
          await act(target.bank, target.id)
        } catch (error) {
          finish({ done, total, error: plainError(error) })
          return
        }
        done += 1
      }
      finish({ done, total, more: found.more })
    })()
  }
  return [run, start]
}

/** The bank in scope: one button that opens a menu of "all banks" and each bank. */
function ScopePicker({ banks, bank, onBank }: { banks: BankRow[]; bank: string | null; onBank: (id: string | null) => void }) {
  const current = bank ? banks.find((b) => b.id === bank) : null
  const name = bank ? (current ? bankLabel(current) : bank) : T.label.allBanks
  return (
    <Menu
      label={T.label.scope}
      trigger={
        <button type="button" className="u-btn u-btn-ghost u-btn-sm mm-bankpick" aria-label={`${T.label.scope} ${name}`} data-tip={`${T.label.scope} ${name}`}>
          <Icon name="bank" />
          <span>{name}</span>
          <Icon name="caret" />
        </button>
      }
      items={[
        { key: 'all', label: T.label.allBanks, icon: bank === null ? 'ok' : undefined, onSelect: () => onBank(null) },
        ...banks.map((b) => ({ key: b.id, label: bankLabel(b), icon: b.id === bank ? ('ok' as const) : undefined, onSelect: () => onBank(b.id) })),
      ]}
    />
  )
}

/** Why storing memories is the step to fix first, and the engine's own words for it. */
function CauseCard({ cause, onOpenModels }: { cause: ExtractionCause; onOpenModels: () => void }) {
  const first =
    cause.reason === 'slot_unresolved' || cause.reason === 'llm_unreachable'
      ? cause.slot
        ? T.text.stuckSlot(cause.slot, cause.reason === 'slot_unresolved')
        : cause.reason === 'slot_unresolved'
          ? T.text.stuckNoModel
          : T.text.stuckNoAnswer
      : cause.reason === 'recent_failures' && cause.failures !== null
        ? T.text.stuckFailures(cause.failures, cause.window)
        : T.text.stuckGeneral
  return (
    <Card
      title={T.label.cause}
      actions={
        <Button variant="ghost" size="sm" onClick={onOpenModels}>
          {T.action.models}
          <Icon name="right" />
        </Button>
      }
    >
      <div className="mm-ops-body" data-testid="ops-cause">
        <b>{T.text.stuckTitle}</b>
        <p className="mm-note">{first}</p>
        <p className="mm-note">{T.tip.stuckBody}</p>
        {cause.top ? (
          <p className="mm-note mm-ops-reason" data-testid="ops-cause-reason">
            {T.text.stuckReason(cause.top.count, cause.top.message, cause.otherMessages)}
          </p>
        ) : null}
      </div>
    </Card>
  )
}

/** The failed operations of the scope, and the two things to do with all of them: queue them again, or discard them. */
function FailedCard(props: { count: number; bank: string | null; blocked: boolean; run: BulkRun | null; onRetryAll: () => void; onPrepareDiscard: PrepareDiscard; onDiscard: (found: Found) => void }) {
  const { count, bank, blocked, run, onRetryAll, onPrepareDiscard, onDiscard } = props
  // The failed operations read when Discard was pressed: the confirmation names these, and only these are discarded.
  const [frozen, setFrozen] = useState<Found | null>(null)
  const [reading, setReading] = useState(false)
  const confirming = frozen !== null
  if (count === 0 && !run) return null
  const busy = !!run && run.phase !== 'finished'
  const shown = frozen ? frozen.targets.length : count
  const one = shown === 1
  return (
    <Card title={T.label.failedOps}>
      <div className="mm-ops-body" data-testid="ops-failed">
        {count > 0 ? (
          <>
            <b data-testid="ops-failed-count">{T.text.failedCount(count, bank)}</b>
            <p className="mm-note">{T.tip.failedBody}</p>
            <div className="mm-ops-acts">
              <Button variant="ghost" size="sm" disabled={busy || blocked} tip={blocked ? T.tip.retryBlocked : undefined} onClick={onRetryAll}>
                {T.action.retryAll}
              </Button>
              <Button variant="danger" size="sm" pending={reading} disabled={busy} onClick={() => { setReading(true); void onPrepareDiscard().then((found) => { setReading(false); if (found) setFrozen(found) }) }}>
                {T.action.discard}
              </Button>
            </div>
            {blocked ? <p className="mm-note" data-testid="ops-retry-blocked">{T.tip.retryBlocked}</p> : null}
          </>
        ) : null}
        <p className="mm-note mm-ops-run" role="status" data-testid="ops-run" data-phase={run?.phase}>
          {run ? bulkText(run) : ''}
        </p>
      </div>
      <ConfirmModal
        title={T.text.confirmTitle}
        open={confirming}
        onClose={() => setFrozen(null)}
        onConfirm={async () => {
          if (frozen) onDiscard(frozen)
        }}
        confirmLabel={T.text.discardLabel(shown)}
        cancelLabel={one ? T.action.keepOne : T.action.keepMany}
      >
        <p>{one ? T.text.confirmOne : `${T.text.confirmMany(shown)} ${T.text.confirmManyTail}`}</p>
        <p>{T.text.confirmUndo}</p>
      </ConfirmModal>
    </Card>
  )
}

type RowNote = { kind: 'pending' } | { kind: 'done' | 'error'; text: string }

/** A failed row's error: one line, and the whole message behind a control when there is more. */
function RowError({ error }: { error: ShortError }) {
  const [open, setOpen] = useState(false)
  return (
    <span className="mm-ops-error">
      <span data-testid="ops-error-text">{open ? error.full : error.line}</span>
      {error.more ? (
        <Button variant="ghost" size="sm" onClick={() => setOpen((was) => !was)}>
          {open ? T.action.showLess : T.action.showFull}
        </Button>
      ) : null}
    </span>
  )
}

function OperationsList(props: { bank: string | null; bankIds: string[]; byBank: QueueBank[] | null; blocked: boolean; onChanged: () => void; onPickBank: () => void }) {
  const { bank, bankIds, byBank, blocked, onChanged, onPickBank } = props
  const [filter, setFilter] = useState<OperationFilter>('all')
  // The page belongs to the scope and filter it was turned in; a change of either starts over.
  const view = `${bank ?? ''}|${filter}`
  const [paging, setPaging] = useState({ view, offset: 0 })
  const offset = paging.view === view ? paging.offset : 0
  const [notes, setNotes] = useState<Record<string, RowNote>>({})

  const merged = bank === null
  const asked = merged ? banksForFilter(filter, bankIds, byBank) : [bank]
  const { entries, refetch } = useOperationLists(asked, { status: filterStatus(filter), limit: merged ? MERGE_PER_BANK : PAGE_SIZE, offset: merged ? 0 : offset })

  const loading = entries.some((e) => e.isLoading)
  const failedBanks = entries.filter((e) => e.isError)
  const answered = entries.filter((e) => !e.isLoading && !e.isError)
  const allFailed = entries.length > 0 && failedBanks.length === entries.length

  let rows: OperationRow[] = []
  let page = pageWindow(0, PAGE_SIZE, 0)
  let capped: { shown: number; total: number | null } | null = null
  if (!loading && !allFailed) {
    if (merged) {
      const list = mergeOperationLists(answered)
      page = pageWindow(list.rows.length, PAGE_SIZE, offset)
      rows = list.rows.slice(page.from === 0 ? 0 : page.from - 1, page.to)
      if (list.capped) capped = { shown: list.rows.length, total: list.total }
    } else {
      const entry: OperationListEntry | undefined = answered[0]
      const total = entry?.total ?? offset + (entry?.operations.length ?? 0)
      page = pageWindow(total, PAGE_SIZE, offset)
      rows = (entry?.operations ?? []).map((op) => ({ ...op, bank }))
    }
  }

  // A page that emptied (its rows were retried or discarded) falls back to the last one left.
  const lastOffset = clampOffset(page.total, PAGE_SIZE, offset)
  useEffect(() => {
    if (!loading && !allFailed && offset !== lastOffset) setPaging({ view, offset: lastOffset })
  }, [loading, allFailed, offset, lastOffset, view])

  const retryOne = async (row: OperationRow) => {
    setNotes((was) => ({ ...was, [row.id]: { kind: 'pending' } }))
    try {
      await retryOperation(row.bank, row.id)
      setNotes((was) => ({ ...was, [row.id]: { kind: 'done', text: T.text.rowNoteDone } }))
      onChanged()
    } catch (error) {
      setNotes((was) => ({ ...was, [row.id]: { kind: 'error', text: T.text.rowNoteFailed(plainError(error)) } }))
    }
  }

  const now = Date.now()
  const where = bank ?? T.label.allBanks
  let body
  if (loading) {
    body = <EmptyState title={T.text.loading} />
  } else if (allFailed) {
    body = (
      <div className="mm-ops-body" data-testid="ops-list-error">
        <b>{T.text.listFailed}</b>
        <p className="mm-note">{plainError(failedBanks[0]?.error, T.text.listFailedBody)}</p>
        <div className="mm-ops-acts">
          <Button variant="ghost" size="sm" onClick={refetch}>
            {T.action.checkAgain}
          </Button>
        </div>
      </div>
    )
  } else if (rows.length === 0 && filter !== 'all') {
    body = (
      <div className="mm-ops-body" data-testid="ops-filter-empty">
        <b>{T.text.emptyWord(filter)}</b>
        <p className="mm-note">{T.text.emptyFilter(filter, where)}</p>
        <div className="mm-ops-acts">
          <Button variant="ghost" size="sm" onClick={() => setFilter('all')}>
            {T.action.showAll}
          </Button>
        </div>
      </div>
    )
  } else if (rows.length === 0) {
    body = (
      <div className="mm-ops-body" data-testid="ops-list-empty">
        <b>{T.text.empty}</b>
        <p className="mm-note">{T.tip.clearBody}</p>
      </div>
    )
  } else {
    const columns: Column<OperationRow>[] = [
      {
        key: 'state',
        header: '',
        kind: 'mark',
        phone: 'line',
        cell: (row) => {
          const status = operationStatus(row.status)
          return <StateMark tone={status.tone} tip={[status.word, retriedText(row.retry_count), status.kind === 'waiting' || status.kind === 'failed' ? nextTryText(row.next_retry_at, now) : null].filter(Boolean).join(', ')} />
        },
      },
      {
        key: 'op',
        header: T.header.op,
        kind: 'chips',
        phone: 'line',
        cell: (row) => {
          const type = operationType(row)
          const target = operationTarget(row)
          const error = operationStatus(row.status).kind === 'failed' ? shortError(row.error_message) : null
          const note = notes[row.id]
          return (
            <span className="mm-ops-main" data-op={row.id} data-status={operationStatus(row.status).kind}>
              <span className="mm-ops-type" data-tip={type.raw || undefined}>
                {type.label}
                {target ? (
                  <span className="mm-ops-target" data-tip={target.title}>
                    {target.text}
                  </span>
                ) : null}
              </span>
              {error ? <RowError error={error} /> : null}
              {note && note.kind !== 'pending' ? (
                <span className="mm-ops-rownote" role="status" data-testid="ops-row-note">
                  {note.text}
                </span>
              ) : null}
            </span>
          )
        },
      },
      {
        key: 'bank',
        header: T.header.bank,
        kind: 'text',
        phone: 1,
        cell: (row) => row.bank,
      },
      {
        key: 'queued',
        header: T.header.queued,
        kind: 'text',
        phone: 2,
        tip: (row) => row.created_at ?? '',
        cell: (row) => formatRelative(row.created_at, now) ?? '',
      },
      {
        key: 'actions',
        header: '',
        kind: 'actions',
        phone: 'line',
        cell: (row) => {
          if (operationStatus(row.status).kind !== 'failed') return null
          const type = operationType(row)
          const pending = notes[row.id]?.kind === 'pending'
          return (
            <Button variant="ghost" size="sm" pending={pending} disabled={blocked} tip={blocked ? T.tip.retryBlocked : T.text.retryAria(type.label, operationTarget(row)?.text ?? null, formatRelative(row.created_at, now))} onClick={() => void retryOne(row)}>
              {pending ? T.action.retrying : T.action.retry}
            </Button>
          )
        },
      },
    ]
    body = <ListGrid id="ops" columns={columns} groups={[{ key: 'ops', rows }]} rowKey={(row) => `${row.bank}/${row.id}`} empty={null} />
  }

  const listed = !loading && !allFailed && rows.length > 0
  return (
    <Card
      title={T.label.operations}
      actions={
        <Segmented
          label={T.label.filter}
          value={filter}
          options={OPERATION_FILTERS.map((f) => ({ value: f, label: T.filter[f] }))}
          onChange={setFilter}
        />
      }
    >
      <div data-testid="ops-list" data-filter={filter}>
        <div data-testid="ops-table">{body}</div>
        {listed ? (
          <nav className="mm-ops-foot" aria-label={T.label.operations} data-testid="ops-pages">
            <span data-testid="ops-range">
              {T.text.range(page.from, page.to, page.total)}
              {page.pages > 1 ? ` · ${T.text.pageOf(page.page, page.pages)}` : ''}
            </span>
            <span className="mm-spacer" />
            {page.hasPrev ? (
              <Button variant="ghost" size="sm" onClick={() => setPaging({ view, offset: page.prevOffset })}>
                {T.action.prev}
              </Button>
            ) : null}
            {page.hasNext ? (
              <Button variant="ghost" size="sm" onClick={() => setPaging({ view, offset: page.nextOffset })}>
                {T.action.next}
              </Button>
            ) : null}
          </nav>
        ) : null}
        {listed && capped ? (
          <div className="mm-ops-foot" data-testid="ops-capped">
            <span>{T.text.capped(capped.shown, capped.total)}</span>
            <span>{T.tip.cappedPick}</span>
            <Button variant="ghost" size="sm" onClick={onPickBank}>
              {T.action.pickBank}
            </Button>
          </div>
        ) : null}
        {!loading && !allFailed && failedBanks.length > 0 ? (
          <div className="mm-ops-foot" data-testid="ops-banks-unread">
            {T.text.unread(failedBanks.length)}
          </div>
        ) : null}
      </div>
    </Card>
  )
}

/** The operations tab. */
export function OperationsTab(props: OperationsTabProps) {
  const { banks, unavailable, banksLoading, engine, bank, onBank, onOpenModels } = props
  const healthQuery = useQueueHealth()
  const health = readQueueHealth(healthQuery)
  const refresh = useQueueRefresh()
  const [run, startBulk] = useBulkRun(refresh)
  const scopeRef = useRef<HTMLDivElement>(null)

  const state = (title: string, tip: string, tone: 'info' | 'warn' = 'info') => (
    <div className="mm-ops" data-testid="ops" data-state={tone}>
      <Banner tone={tone} title={title} tip={tip} />
    </div>
  )

  if (health.kind === 'unsupported') return state(T.text.unsupported, T.tip.unsupported)
  if (engine !== null && !engine.enabled) return state(T.text.off, T.tip.off)
  if (engine !== null && !engine.reachable) return state(T.text.unreachable, T.tip.unreachable, 'warn')
  if (health.kind === 'off') return state(T.text.off, T.tip.off)
  if (health.kind === 'unreachable') return state(T.text.unreachable, T.tip.unreachable, 'warn')
  if (unavailable) {
    return (
      <div className="mm-ops" data-testid="ops" data-state="banks-error">
        <Unavailable reason={unavailable.reason} retry={unavailable.retry} />
      </div>
    )
  }
  if (banksLoading) {
    return (
      <div className="mm-ops" data-testid="ops" data-state="loading">
        <EmptyState title={T.text.loading} />
      </div>
    )
  }
  if (banks.length === 0) return state(T.text.noBanks, T.tip.noBanks)

  const report = health.kind === 'ready' ? health : null
  const bankIds = banks.map((b) => b.id)
  const unknownBank = bank !== null && !bankIds.includes(bank)
  const live = liveBankIds(bankIds, report?.bankList)
  const blocked = !!report?.cause
  const picker = (
    <div className="mm-ops-scope" ref={scopeRef}>
      <ScopePicker banks={banks} bank={bank} onBank={onBank} />
    </div>
  )

  // The address names a bank the engine does not list. Another bank's operations are never shown under its name.
  if (unknownBank) {
    return (
      <div className="mm-ops" data-testid="ops" data-state="unknown-bank">
        {picker}
        <Card title={T.label.unknownBank}>
          <div className="mm-ops-body" data-testid="ops-unknown-bank">
            <b>{T.text.unknownBankTitle}</b>
            <p className="mm-note">{T.text.unknownBankNamed(bank)}</p>
            <p className="mm-note">{T.text.unknownBankBody}</p>
          </div>
        </Card>
      </div>
    )
  }

  // What failed, from the banks' own figures: the same ones the Overview reads.
  const failedOf = (ids: string[]) => banks.filter((b) => ids.includes(b.id)).reduce((n, b) => n + (b.failed_operations ?? 0), 0)
  const failedCount = failedOf(bank !== null ? [bank] : live)
  // The banks a many-at-once action touches: the one in scope, or every live bank with a failure.
  const failedBanks = bank !== null ? [bank] : banksForFilter('failed', live, report?.byBank ?? null)

  return (
    <div className="mm-ops" data-testid="ops" data-state={report ? (blocked ? 'stuck' : 'ready') : health.kind}>
      {picker}
      {bank === null && live.length < bankIds.length ? <p className="mm-note" data-testid="ops-retired-note">{T.tip.retiredNote}</p> : null}
      {report?.cause ? <CauseCard cause={report.cause} onOpenModels={onOpenModels} /> : null}
      <FailedCard count={failedCount} bank={bank} blocked={blocked} run={run} onRetryAll={() => startBulk('retry', failedBanks)} onPrepareDiscard={async () => {
          try {
            const found = await collectFailed(failedBanks, BULK_CAP)
            if (found.targets.length === 0) {
              startBulk('discard', failedBanks, found)
              return null
            }
            return found
          } catch (error) {
            // Let the run read them again and say why they could not be read.
            void error
            startBulk('discard', failedBanks)
            return null
          }
        }}
        onDiscard={(found) => startBulk('discard', failedBanks, found)}
      />
      <OperationsList
        bank={bank}
        bankIds={live}
        byBank={report?.byBank ?? null}
        blocked={blocked}
        onChanged={refresh}
        onPickBank={() => scopeRef.current?.querySelector('button')?.focus()}
      />
    </div>
  )
}
