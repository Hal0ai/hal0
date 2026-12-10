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
  /** Further notices a lane raises itself, kept in the order given. */
  extra?: PageNotice[]
}

/** The notices to show above the tabs, most urgent first. */
export function buildNotices(input: NoticeInput = {}): PageNotice[] {
  const order: Record<PageNotice['tone'], number> = { err: 0, warn: 1, info: 2 }
  return [...(input.extra ?? [])].sort((a, b) => order[a.tone] - order[b.tone])
}
