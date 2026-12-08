import { useState } from 'react'
import { ConfirmModal, EmptyState, Tabs } from '../../ui'
import { toHash, type Route } from '../../app/route'
import { COPY as APP } from '../../app/copy'
import { useSlots } from '../../api/hooks/useSlots'
import {
  SHARED_BANK,
  isPromoted,
  useBanks,
  useEmptyBank,
  useEngineAction,
  useEngineSlot,
  useMemoryEngine,
  useMemoryItems,
  useRunConsolidation,
  useSetAllConsolidation,
  useSetBankConsolidation,
  useSetEngineSlot,
  type BankRow,
} from '../../api/v2/memory'
import { OverviewTab, type Issue } from './OverviewTab'
import { COPY } from './copy'
import './memory.css'

type MemoryTab = 'overview' | 'memories' | 'knowledge' | 'models'

/** The memory area: the overview, the memories, the knowledge and the mental models. */
export function MemoryView({ route }: { route: Route }) {
  const tab = (route.tab ?? 'overview') as MemoryTab
  const banksQ = useBanks()
  const engineQ = useMemoryEngine()
  const sharedQ = useMemoryItems(SHARED_BANK)
  const slotsQ = useSlots()
  const slotQ = useEngineSlot()
  const toggle = useSetBankConsolidation()
  const toggleAll = useSetAllConsolidation()
  const runNow = useRunConsolidation()
  const engineAction = useEngineAction()
  const setSlot = useSetEngineSlot()
  const emptyBank = useEmptyBank()

  const [running, setRunning] = useState<string | null>(null)
  const [emptyTarget, setEmptyTarget] = useState<BankRow | null>(null)

  const banks = banksQ.status === 'ok' ? banksQ.data : []
  const engine = engineQ.status === 'ok' ? engineQ.data : null
  const promoted = sharedQ.status === 'ok' ? sharedQ.data.filter(isPromoted).length : 0

  const issues: Issue[] = []
  if (engine && !(engine.enabled && engine.reachable)) {
    issues.push({ tone: 'err', label: COPY.label.engine, tip: COPY.text.engineStoppedTip() })
  }

  /** The area's own route: the tab and the filters live in the hash. */
  const go = (next: { tab?: string; params?: Record<string, string> }) => {
    window.location.hash = toHash({
      area: 'memory',
      tab: next.tab ?? tab,
      params: { ...route.params, ...next.params },
    })
  }

  const onToggle = (id: string, on: boolean) => {
    void toggle.run({ id, consolidation: on }).catch(() => undefined)
  }
  const onToggleAll = (on: boolean) => {
    void toggleAll.run({ ids: banks.map((b) => b.id), consolidation: on }).catch(() => undefined)
  }
  const onRunNow = async (id: string) => {
    setRunning(id)
    try {
      await runNow.run({ id })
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
    go({ tab: 'memories', params: { bank: SHARED_BANK, promoted: '1' } })
  }

  const error = toggle.error ?? toggleAll.error ?? runNow.error ?? engineAction.error ?? setSlot.error

  return (
    <div className="mm-page">
      <div className="mm-head">
        <h1 className="mm-title">{COPY.label.area}</h1>
        <span className="mm-spacer" />
        <Tabs
          label={COPY.label.area}
          value={tab}
          tabs={[
            { value: 'overview', label: COPY.tab.overview, count: issues.length, attention: issues.length > 0 },
            { value: 'memories', label: COPY.tab.memories },
            { value: 'knowledge', label: COPY.tab.knowledge },
            { value: 'models', label: COPY.tab.models },
          ]}
          onChange={(v) => go({ tab: v })}
        />
      </div>

      {tab === 'overview' ? (
        <OverviewTab
          banks={banks}
          issues={issues}
          promoted={promoted}
          engine={engine}
          slots={slotsQ.data ?? []}
          consolidationSlot={slotQ.status === 'ok' ? slotQ.data.extraction_slot : ''}
          running={running}
          error={error}
          onToggle={onToggle}
          onToggleAll={onToggleAll}
          onRunNow={(id) => void onRunNow(id)}
          onOpenMemories={(b) => go({ tab: 'memories', params: { bank: b.id } })}
          onEmptyBank={(b) => setEmptyTarget(b)}
          onEngine={onEngine}
          onPickSlot={onPickSlot}
          onSeeBanks={onSeeBanks}
          onSeePromoted={onSeePromoted}
        />
      ) : (
        <EmptyState title={String(APP.text.notBuilt)} />
      )}

      <ConfirmModal
        title={COPY.action.emptyBank}
        open={emptyTarget !== null}
        onClose={() => setEmptyTarget(null)}
        onConfirm={async () => {
          if (emptyTarget) await emptyBank.run({ bank: emptyTarget.id })
        }}
        confirmLabel={COPY.action.emptyBank}
        typeToConfirm={emptyTarget?.name}
      >
        <p>{COPY.tip.emptyBank}</p>
      </ConfirmModal>
    </div>
  )
}
