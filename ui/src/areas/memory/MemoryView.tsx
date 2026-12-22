import { useState } from 'react'
import type { MemoryItem } from '../../api/v2/types'
import { Button, ConfirmModal, Field, Modal, PageHeader, Tabs, TextInput, copyWithToast, toast } from '../../ui'
import { toRunInActivity } from '../../app/links'
import { toHash, type Route } from '../../app/route'
import { useAgents } from '../../api/v2/agents'
import { useSlots } from '../../api/hooks/useSlots'
import {
  SHARED_BANK,
  isPromoted,
  useAddMemory,
  useAllMentalModels,
  useBanks,
  useDeleteBank,
  useDeleteMemory,
  usePromoteMemory,
  useEditMemory,
  useEmptyBank,
  useEngineAction,
  useEngineSlot,
  useExportBank,
  useMemoryEngine,
  useMemoryHealth,
  useMemoryItem,
  useMemoryItems,
  useMemoryPages,
  useMemorySearch,
  useRefreshMentalModel,
  useRetryFailedOperations,
  useRetryFailedConsolidation,
  useRunConsolidation,
  useSetAllConsolidation,
  useSetBankConsolidation,
  useSetEngineSlot,
  type BankRow,
} from '../../api/v2/memory'
import { MemoryDrawer } from './MemoryDrawer'
import { MemoriesTab } from './MemoriesTab'
import { applyFilters, matchWords, sortItems, type MemoryFilters, type MemorySort } from './filter'
import { KnowledgeTab } from './KnowledgeTab'
import { ModelsTab } from './ModelsTab'
import { OperationsTab } from './OperationsTab'
import { OverviewTab } from './OverviewTab'
import { buildIssues } from './issues'
import { NoticeSlot } from './NoticeSlot'
import { buildNotices } from './notices'
import { COPY, text } from './copy'
import './memory.css'

type MemoryTab = 'overview' | 'memories' | 'knowledge' | 'models' | 'operations'

/** The memory area: the overview, the memories, the knowledge and the mental models. */
export function MemoryView({ route }: { route: Route }) {
  const tab = (route.tab ?? 'overview') as MemoryTab
  const view = route.params.view === 'graph' ? 'graph' : 'list'
  const filters: MemoryFilters = {
    q: route.params.q ?? '',
    tag: route.params.tag ?? '',
    kind: route.params.kind ?? '',
    wrong: route.params.wrong === '1',
    from: route.params.from ?? '',
    to: route.params.to ?? '',
    src: route.params.src ?? '',
    sort: route.params.sort === 'connected' ? 'connected' : 'newest',
  }
  const pageNo = Math.max(1, Number.parseInt(route.params.p ?? '1', 10) || 1)

  const banksQ = useBanks()
  // With no bank in the route: the shared bank, or the first bank that holds anything (a 1.x box keeps its memories in one private bank).
  const listed = banksQ.status === 'ok' ? banksQ.data : []
  const firstFilled = listed.find((b) => b.memories > 0)
  const bank = route.params.bank ?? (listed.find((b) => b.id === SHARED_BANK)?.memories ? SHARED_BANK : (firstFilled?.id ?? SHARED_BANK))
  const agentsQ = useAgents()
  const engineQ = useMemoryEngine()
  const healthQ = useMemoryHealth()
  const sharedQ = useMemoryItems(SHARED_BANK)
  const pages = useMemoryPages(bank, tab === 'memories' ? { kind: filters.kind, tag: filters.tag, from: filters.from, to: filters.to, src: filters.src, sort: filters.sort } : {})
  const itemsQ = pages.items
  const searchQ = useMemorySearch(bank, tab === 'memories' ? filters.q : '')
  // The address's id names a memory only on the memories tab; the knowledge tab uses it for a page or a model.
  const oneQ = useMemoryItem(tab === 'memories' ? (route.id ?? null) : null)
  const slotsQ = useSlots()
  const slotQ = useEngineSlot()
  const toggle = useSetBankConsolidation()
  const toggleAll = useSetAllConsolidation()
  const runNow = useRunConsolidation()
  const retryConsolidation = useRetryFailedConsolidation()
  const retryFailed = useRetryFailedOperations()
  const refreshModel = useRefreshMentalModel()
  const engineAction = useEngineAction()
  const setSlot = useSetEngineSlot()
  const emptyBank = useEmptyBank()
  const deleteBank = useDeleteBank()
  const edit = useEditMemory()
  const add = useAddMemory()
  const del = useDeleteMemory()
  const promote = usePromoteMemory()
  const exportBank = useExportBank()

  /** Say how an action ended: a toast on success when `done` is given, and always one on failure. */
  const report = (p: Promise<unknown>, done: string | null, failed: (why: string) => string): Promise<boolean> =>
    p.then(
      () => {
        if (done) toast(done)
        return true
      },
      (e: unknown) => {
        toast(failed(e instanceof Error ? e.message : 'see the log'))
        return false
      },
    )

  const [running, setRunning] = useState<string | null>(null)
  const [emptyTarget, setEmptyTarget] = useState<BankRow | null>(null)
  const [dropTarget, setDropTarget] = useState<BankRow | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<MemoryItem | null>(null)
  const [promoteTarget, setPromoteTarget] = useState<MemoryItem | null>(null)
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState('')

  const banks = banksQ.status === 'ok' ? banksQ.data : []
  const engine = engineQ.status === 'ok' ? engineQ.data : null
  const promoted = sharedQ.status === 'ok' ? sharedQ.data.filter(isPromoted).length : 0
  const items = itemsQ.status === 'ok' ? itemsQ.data : []
  const searching = filters.q.trim() !== '' && searchQ.status === 'loading'
  const searchFellBack = filters.q.trim() !== '' && searchQ.status === 'unavailable'
  const found = filters.q.trim() === '' ? items : searchQ.status === 'ok' ? searchQ.data : searchFellBack ? matchWords(items, filters.q) : []
  // A search keeps the engine's order, best match first. The engine also orders the most connected first, so only newest first is sorted here.
  const narrowed = applyFilters(found, filters)
  const shown = filters.q.trim() === '' && filters.sort !== 'connected' ? sortItems(narrowed, 'newest', []) : narrowed
  const selected = items.find((m) => m.id === route.id) ?? (oneQ.status === 'ok' ? oneQ.data : null)

  const agents = agentsQ.status === 'ok' ? agentsQ.data : []
  const allModels = useAllMentalModels(banks)

  /** The area's own route: the tab, the filters and the open memory live in the hash. */
  const go = (next: { tab?: string; id?: string | null; params?: Record<string, string | null> }) => {
    const params = { ...route.params }
    for (const [k, v] of Object.entries(next.params ?? {})) {
      if (v === null || v === '') delete params[k]
      else params[k] = v
    }
    window.location.hash = toHash({
      area: 'memory',
      tab: next.tab ?? tab,
      id: next.id === null ? undefined : next.id ?? route.id,
      params,
    })
  }

  const onToggle = (id: string, on: boolean) => {
    void toggle.run({ id, consolidation: on }).catch(() => undefined)
  }
  const onToggleAll = (on: boolean) => {
    void toggleAll.run({ ids: banks.map((b) => b.id), consolidation: on }).catch(() => undefined)
  }
  const onRunNow = async (id: string, retry = false) => {
    setRunning(id)
    try {
      await (retry ? retryConsolidation : runNow).run({ id })
      toast(text.consolidationQueued)
    } catch {
      // The card shows the reason; the row keeps its old state.
    } finally {
      setRunning(null)
    }
  }
  const onEngine = (action: 'start' | 'stop' | 'restart') => {
    void engineAction.run({ action }).catch(() => undefined)
  }
  const onPickSlot = (slot: string) => {
    void setSlot.run({ slot }).catch(() => undefined)
  }
  const onSeeBanks = () => {
    const first = banks.find((b) => b.kind === 'private' && !b.consolidation)
    go({ tab: 'memories', params: first ? { bank: first.id } : {} })
  }
  const onSeePromoted = () => {
    go({ tab: 'memories', params: { bank: SHARED_BANK, kind: 'learned' } })
  }
  const onExport = async (bankId: string) => {
    try {
      const exported = await exportBank.run({ bank: bankId })
      await copyWithToast(exported)
    } catch {
      // The mutation keeps the reason; the toast reports the copy failure.
    }
  }

  // The tab's own marker: writes the engine could not store.
  const failedWrites = banks.reduce((n, b) => n + (b.failed_operations ?? 0), 0)
  const error = toggle.error ?? toggleAll.error ?? runNow.error ?? retryConsolidation.error ?? engineAction.error ?? setSlot.error ?? retryFailed.error ?? refreshModel.error

  const issues = buildIssues({
    engine,
    banks,
    models: allModels,
    running,
    retrying: retryFailed.pending,
    refreshing: refreshModel.pending,
    startEngine: () => onEngine('start'),
    restartEngine: () => onEngine('restart'),
    retryFailed: () => {
      // One request: the engine requeues every failed operation in every bank.
      void retryFailed.run().then(() => toast(text.retryQueued), () => undefined)
    },
    runBank: (id) => void onRunNow(id),
    retryConsolidation: (id) => void onRunNow(id, true),
    noModel: slotQ.status === 'ok' && slotQ.data.served_by === null && banks.some((b) => b.consolidation),
    openModels: () => go({ tab: 'models', id: null }),
    refreshModels: (rows) => {
      void (async () => {
        for (const m of rows) await refreshModel.run({ bank: m.bank, id: m.id }).catch(() => undefined)
      })()
    },
  })

  const notices = buildNotices({ health: healthQ.status === 'ok' ? healthQ.data : null })

  return (
    <div className="mm-page">
      <NoticeSlot notices={notices} />
      <PageHeader
        title={COPY.label.area}
        tip={String(COPY.text.pageTip)}
        tabs={
          <Tabs
            label={COPY.label.area}
            value={tab}
            tabs={[
              { value: 'overview', label: COPY.tab.overview, count: issues.length, attention: issues.length > 0 },
              { value: 'memories', label: COPY.tab.memories, count: shown.length },
              { value: 'knowledge', label: COPY.tab.knowledge },
              { value: 'models', label: COPY.tab.models },
              { value: 'operations', label: COPY.tab.operations, attention: failedWrites > 0 },
            ]}
            onChange={(v) => go({ tab: v, id: null })}
          />
        }
      />

      {tab === 'overview' ? (
        <OverviewTab
          banks={banks}
          agents={agents}
          unavailable={banksQ.status === 'unavailable' ? { reason: banksQ.reason, retry: banksQ.retry } : undefined}
          issues={issues}
          promoted={promoted}
          engine={engine}
          health={{ read: healthQ, checking: healthQ.checking, recheck: healthQ.recheck }}
          onGoHealth={(to) => (to === 'slots' ? void (window.location.hash = toHash({ area: 'slots', params: {} })) : go({ tab: to, id: null }))}
          running={running}
          error={error}
          onToggle={onToggle}
          onToggleAll={onToggleAll}
          onRunNow={(id) => void onRunNow(id)}
          onOpenMemories={(b) => go({ tab: 'memories', id: null, params: { bank: b.id } })}
          onEmptyBank={(b) => setEmptyTarget(b)}
          onDeleteBank={(b) => setDropTarget(b)}
          onSeeBanks={onSeeBanks}
          onSeePromoted={onSeePromoted}
          onOpenAgents={() => {
            window.location.hash = toHash({ area: 'agents', params: {} })
          }}
          onOpenModels={() => go({ tab: 'models', id: null })}
        />
      ) : null}

      {tab === 'memories' ? (
        <MemoriesTab
          items={shown}
          total={pages.total ?? banks.find((b) => b.id === bank)?.memories ?? items.length}
          page={items}
          hasMore={pages.hasMore}
          loadingMore={pages.loadingMore}
          onLoadMore={pages.loadMore}
          searching={searching}
          searchFellBack={searchFellBack}
          banks={banks}
          bank={bank}
          filters={filters}
          onBank={(b) => go({ params: { bank: b } })}
          onFilter={(next) =>
            go({
              params: {
                q: next.q ?? filters.q,
                tag: next.tag ?? filters.tag,
                kind: next.kind ?? filters.kind,
                wrong: (next.wrong ?? filters.wrong) ? '1' : '',
                from: next.from ?? filters.from,
                to: next.to ?? filters.to,
                src: next.src ?? filters.src,
                // A different list starts on its first page.
                p: '',
              },
            })
          }
          onSort={(sort: MemorySort) => go({ params: { sort: sort === 'connected' ? 'connected' : '', p: '' } })}
          pageNo={pageNo}
          onPageNo={(p) => go({ params: { p: p > 1 ? String(p) : '' } })}
          selectedId={route.id}
          onOpen={(m) => go({ id: m.id })}
          onOpenId={(id) => go({ id })}
          view={view}
          onView={(v) => go({ params: { view: v === 'graph' ? 'graph' : '' } })}
          onAdd={() => {
            setDraft('')
            setAdding(true)
          }}
          onExport={() => void onExport(bank)}
        />
      ) : null}

      {tab === 'knowledge' ? (
        <KnowledgeTab
          banks={banks}
          bank={bank}
          // What is open belongs to the bank that was left, so choosing a bank closes it.
          onBank={(b) => go({ id: null, params: { bank: b } })}
          openId={route.id ?? null}
          onOpen={(id) => go({ id })}
          onOpenOperations={() => go({ tab: 'operations', id: null })}
          engineOn={engine?.reachable ?? true}
        />
      ) : null}
      {tab === 'models' ? (
        <ModelsTab
          banks={banks}
          engine={engine}
          slots={slotsQ.data ?? []}
          consolidation={slotQ.status === 'ok' ? slotQ.data : null}
          error={error}
          busy={toggleAll.pending}
          onMode={onToggleAll}
          onEngine={onEngine}
          onPickSlot={onPickSlot}
          rebuilding={healthQ.status === 'ok' && (healthQ.data.kind === 'ready' || healthQ.data.kind === 'unreachable') && healthQ.data.report.writes !== null}
        />
      ) : null}

      {tab === 'operations' ? (
        <OperationsTab
          banks={banks}
          unavailable={banksQ.status === 'unavailable' ? { reason: banksQ.reason, retry: banksQ.retry } : undefined}
          banksLoading={banksQ.status === 'loading'}
          engine={engine}
          bank={route.params.bank ?? null}
          onBank={(b) => go({ params: { bank: b } })}
          onOpenModels={() => go({ tab: 'models', id: null })}
        />
      ) : null}

      {selected ? (
        <MemoryDrawer
          item={selected}
          page={items}
          onClose={() => go({ id: null })}
          onEdit={(body) => {
            void report(edit.run({ bank: selected.bank, id: selected.id, text: body }), text.memoryUpdated, text.updateFailed)
          }}
          onDelete={() => setDeleteTarget(selected)}
          onPromote={() => setPromoteTarget(selected)}
          onMarkWrong={() => {
            void report(edit.run({ bank: selected.bank, id: selected.id, wrong: true }), text.markedWrongDone, text.updateFailed)
          }}
          onRestore={() => {
            void report(edit.run({ bank: selected.bank, id: selected.id, wrong: false }), text.restoredDone, text.updateFailed)
          }}
          onOpenMemory={(id) => go({ id })}
        />
      ) : null}

      <Modal
        title={COPY.action.add}
        open={adding}
        onClose={() => setAdding(false)}
        footer={
          <>
            <Button
              variant="primary"
              size="sm"
              disabled={!draft.trim()}
              onClick={() => {
                void report(add.run({ bank, text: draft.trim() }), text.memoryAdded, text.addFailed).then((done) => {
                  if (done) setAdding(false)
                })
              }}
            >
              {COPY.action.save}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setAdding(false)}>
              {COPY.action.cancel}
            </Button>
          </>
        }
      >
        <Field label={COPY.label.memoryText} tip={COPY.tip.addMemory}>
          <TextInput value={draft} onChange={setDraft} label={COPY.label.memoryText} />
        </Field>
      </Modal>

      <ConfirmModal
        title={COPY.action.promote}
        open={promoteTarget !== null}
        onClose={() => setPromoteTarget(null)}
        onConfirm={async () => {
          if (!promoteTarget) return
          try {
            const r = await promote.run({ bank: promoteTarget.bank, id: promoteTarget.id })
            toast(r.alreadyPromoted ? text.alreadyPromotedDone : text.promotedDone)
          } catch (e) {
            toast(text.promoteFailed(e instanceof Error ? e.message : String(e)))
            throw e
          }
        }}
        confirmLabel={COPY.action.promote}
      >
        <p>{COPY.tip.promote}</p>
      </ConfirmModal>

      <ConfirmModal
        title={COPY.action.deleteFact}
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        onConfirm={async () => {
          if (!deleteTarget) return
          try {
            await del.run({ bank: deleteTarget.bank, id: deleteTarget.id })
          } catch (e) {
            toast(`Delete failed: ${e instanceof Error ? e.message : String(e)}`)
            throw e
          }
          go({ id: null })
        }}
        confirmLabel={COPY.action.deleteFact}
      >
        <p>{COPY.tip.deleteFact}</p>
        <p>{COPY.tip.deleteFactScope}</p>
      </ConfirmModal>

      <ConfirmModal
        title={COPY.action.deleteBank}
        open={dropTarget !== null}
        onClose={() => setDropTarget(null)}
        onConfirm={async () => {
          if (!dropTarget || dropTarget.kind === 'shared') return
          const gone = dropTarget
          try {
            await deleteBank.run({ bank: gone.id })
          } catch (e) {
            toast(text.deleteFailed(e instanceof Error ? e.message : 'see the log'))
            throw e
          }
          toast(text.bankDeleted(gone.id))
          // A bank that no longer exists must not stay in the address.
          if (route.params.bank === gone.id) go({ id: null, params: { bank: null } })
        }}
        confirmLabel={COPY.action.deleteBank}
        typeToConfirm={dropTarget?.id}
        purpose={dropTarget ? text.deleteBankPurpose(dropTarget.id) : undefined}
        affects={dropTarget ? text.deleteBankAffects(dropTarget.memories) : undefined}
      />

      <ConfirmModal
        title={COPY.action.emptyBank}
        open={emptyTarget !== null}
        onClose={() => setEmptyTarget(null)}
        onConfirm={async () => {
          if (!emptyTarget) return
          await emptyBank.run({ bank: emptyTarget.id })
          toast(text.bankEmptied(emptyTarget.id))
        }}
        confirmLabel={COPY.action.emptyBank}
        typeToConfirm={emptyTarget?.name}
      >
        <p>{COPY.tip.emptyBank}</p>
      </ConfirmModal>
    </div>
  )
}
