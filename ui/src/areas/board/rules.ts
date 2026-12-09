import type { IconName } from '../../ui'
import { COLUMNS, type Status } from '../../api/v2/board'

/**
 * The plugin's move rules (hermes_cli/kanban_workflow.py DEFAULT_WORKFLOW at the pinned Hermes):
 * the columns a card may be dragged to, and the manual allow-list from each status.
 * Card actions and drag use the same table.
 */
export const DRAG_TARGETS: readonly string[] = ['triage', 'todo', 'ready', 'blocked', 'done']

const MANUAL: Record<string, readonly string[]> = {
  triage: ['todo', 'ready'],
  todo: ['triage', 'scheduled', 'ready'],
  scheduled: ['triage', 'todo', 'ready'],
  ready: ['triage', 'todo', 'scheduled', 'blocked', 'review', 'done'],
  running: ['triage', 'todo', 'scheduled', 'ready', 'blocked', 'review', 'done'],
  blocked: ['triage', 'todo', 'scheduled', 'ready', 'done'],
  review: ['triage', 'todo', 'ready', 'done'],
  done: ['triage', 'todo', 'ready'],
}

/** Whether a card in `from` may move to `to` by hand. */
export const canMove = (from: string, to: string): boolean => from !== to && DRAG_TARGETS.includes(to) && (MANUAL[from] ?? []).includes(to)

export const isColumn = (s: string): s is Status => (COLUMNS as readonly string[]).includes(s)

export type CardAction = 'start' | 'unblock' | 'block' | 'complete' | 'reopen' | 'reclaim' | 'specify' | 'split'

export interface ActionDef {
  action: CardAction
  icon: IconName
  /** A status move (PATCH status) or a verb route. */
  move?: string
}

/** The icon buttons a card offers in each status. A move is offered only when `canMove` allows it. */
const BY_STATUS: Record<string, ActionDef[]> = {
  triage: [
    { action: 'specify', icon: 'edit' },
    { action: 'split', icon: 'link' },
    { action: 'start', icon: 'play', move: 'ready' },
  ],
  todo: [{ action: 'start', icon: 'play', move: 'ready' }],
  scheduled: [{ action: 'start', icon: 'play', move: 'ready' }],
  ready: [
    { action: 'block', icon: 'pause', move: 'blocked' },
    { action: 'complete', icon: 'ok', move: 'done' },
  ],
  running: [
    { action: 'reclaim', icon: 'refresh' },
    { action: 'block', icon: 'pause', move: 'blocked' },
    { action: 'complete', icon: 'ok', move: 'done' },
  ],
  blocked: [{ action: 'unblock', icon: 'play', move: 'ready' }],
  review: [
    { action: 'complete', icon: 'ok', move: 'done' },
    { action: 'reopen', icon: 'back', move: 'ready' },
  ],
  done: [{ action: 'reopen', icon: 'back', move: 'ready' }],
}

export function actionsFor(status: string): ActionDef[] {
  return (BY_STATUS[status] ?? []).filter((a) => !a.move || canMove(status, a.move))
}
