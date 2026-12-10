import type { HealthRead } from '../../api/v2/memory'
import { COPY, text } from './copy'
import { formatDateTime } from './health-format'

/** A notice that sits above the tabs of the memory area, whichever tab is open. */
export interface PageNotice {
  id: string
  tone: 'info' | 'warn' | 'err'
  title: string
  /** The longer reason, shown as a tip on the title. */
  tip?: string
  action?: { label: string; onClick: () => void }
}

/** What the page-level notices are worked out from. Lanes add their facts here. */
export interface NoticeInput {
  /** What the health route said; its `writes` section names a held write gate. */
  health?: HealthRead | null
  /** Further notices a lane raises itself, kept in the order given. */
  extra?: PageNotice[]
}

/** The notice for a held write gate, or null while writes are allowed. */
function writesPaused(health: HealthRead | null | undefined): PageNotice | null {
  if (!health || (health.kind !== 'ready' && health.kind !== 'unreachable')) return null
  const gate = health.report.writes
  if (!gate) return null
  return { id: 'writes-paused', tone: 'warn', title: String(COPY.text.writesPaused), tip: text.writesPausedTip(gate.reason, formatDateTime(gate.since)) }
}

/** The notices to show above the tabs, most urgent first. */
export function buildNotices(input: NoticeInput = {}): PageNotice[] {
  const gate = writesPaused(input.health)
  const order: Record<PageNotice['tone'], number> = { err: 0, warn: 1, info: 2 }
  return [...(gate ? [gate] : []), ...(input.extra ?? [])].sort((a, b) => order[a.tone] - order[b.tone])
}
