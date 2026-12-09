import type { BankRow, EngineState, MentalModel } from '../../api/v2/memory'
import type { Issue } from './OverviewTab'
import { COPY, text } from './copy'

/** From this many memories waiting, a backlog is worth a row of its own. A few waiting is normal while agents chat. */
export const BACKLOG_AT = 25

export interface IssueInput {
  engine: EngineState | null
  banks: BankRow[]
  models: MentalModel[]
  /** The bank whose consolidation run is in flight. */
  running: string | null
  retrying: boolean
  refreshing: boolean
  startEngine: () => void
  restartEngine: () => void
  retryFailed: (banks: BankRow[]) => void
  runBank: (id: string) => void
  /** Consolidation is on for a bank but no slot answers for it: its work waits. */
  noModel: boolean
  openModels: () => void
  /** Reset the bank's failed memories, then consolidate them again. */
  retryConsolidation: (id: string) => void
  refreshModels: (models: MentalModel[]) => void
}

/** What needs a look in Memory, worst first. Every row carries the action that fixes it. */
export function buildIssues(i: IssueInput): Issue[] {
  const out: Issue[] = []
  const engineDown = i.engine !== null && !(i.engine.enabled && i.engine.reachable)
  if (engineDown) {
    out.push({
      id: 'engine',
      tone: 'err',
      title: COPY.text.engineStopped,
      detail: COPY.text.engineStartTip,
      actions: [{ key: 'start', label: COPY.action.startMemory, onClick: i.startEngine }],
    })
  }

  if (i.noModel && !engineDown) {
    out.push({
      id: 'no-model',
      tone: 'warn',
      title: COPY.text.waitingModelTitle,
      detail: COPY.text.waitingModelTip,
      actions: [{ key: 'models', label: COPY.action.pickModel, onClick: i.openModels }],
    })
  }

  const failedWrites = i.banks.filter((b) => (b.failed_operations ?? 0) > 0)
  const failedCount = failedWrites.reduce((n, b) => n + (b.failed_operations ?? 0), 0)
  if (failedCount > 0) {
    out.push({
      id: 'failed-stores',
      tone: 'err',
      title: text.failedStores(failedCount),
      detail: COPY.text.failedStoresTip,
      actions: [{ key: 'retry', label: COPY.action.retryAll, pending: i.retrying, onClick: () => i.retryFailed(failedWrites) }],
    })
  }

  for (const b of i.banks) {
    const n = b.failed_consolidation ?? 0
    if (n > 0) {
      out.push({
        id: `consolidation-${b.id}`,
        tone: 'err',
        title: text.consolidationFailed(b.name, n),
        detail: text.consolidationFailedTip(n),
        actions: [{ key: 'run', label: text.retryFailedMemories(n), pending: i.running === b.id, onClick: () => i.retryConsolidation(b.id) }],
      })
    }
  }

  const opsWaiting = i.banks.reduce((n, b) => n + Math.max(0, b.waiting - (b.waiting_consolidation ?? 0)), 0)
  if (opsWaiting >= BACKLOG_AT && !engineDown) {
    out.push({
      id: 'backlog-ops',
      tone: 'warn',
      title: text.backlogOps(opsWaiting),
      detail: COPY.text.backlogOpsTip,
      actions: [{ key: 'restart', label: COPY.action.restartMemory, onClick: i.restartEngine }],
    })
  }
  for (const b of i.banks) {
    const n = b.waiting_consolidation ?? 0
    if (n >= BACKLOG_AT) {
      out.push({
        id: `backlog-${b.id}`,
        tone: 'warn',
        title: text.backlogCons(n, b.name),
        detail: COPY.text.backlogConsTip,
        actions: [{ key: 'run', label: COPY.action.runNow, pending: i.running === b.id, onClick: () => i.runBank(b.id) }],
      })
    }
  }

  const stale = i.models.filter((m) => m.stale && !m.refresh_failed)
  if (stale.length > 0) {
    out.push({
      id: 'stale-models',
      tone: 'warn',
      title: text.staleModels(stale.length),
      detail: text.staleModelsTip(stale.map((m) => m.name), i.banks.length > 0 && i.banks.every((b) => !b.consolidation)),
      actions: [{ key: 'refresh', label: COPY.action.refreshModels, pending: i.refreshing, onClick: () => i.refreshModels(stale) }],
    })
  }
  const broken = i.models.filter((m) => m.refresh_failed)
  if (broken.length > 0) {
    out.push({
      id: 'refresh-failed',
      tone: 'err',
      title: text.refreshFailed(broken.length),
      detail: COPY.text.refreshFailedTip,
      actions: [{ key: 'refresh', label: COPY.action.refreshModels, pending: i.refreshing, onClick: () => i.refreshModels(broken) }],
    })
  }
  return out
}
