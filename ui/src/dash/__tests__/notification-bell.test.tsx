// @vitest-environment happy-dom
//
// The notification bell's empty panel (#4124, #4134). "Nothing needs your attention" is a
// finding, so the bell says it only once the slot list and the drift read have both answered;
// until then it says it is still checking, and a read that failed is named. The real
// useNotifications runs here: only the data hooks under it are mocked.
import React, { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

;(globalThis as unknown as { React: typeof React }).React = React
;(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

type Json = Record<string, unknown>

const { box } = vi.hoisted(() => ({
  box: { slots: {} as Json, drift: {} as Json },
}))

vi.mock('@/api/hooks/useSlots', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useSlots: () => box.slots,
}))
vi.mock('@/api/hooks/useUpdates', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useUpdateState: () => ({ data: undefined }),
  useSlotDrift: () => box.drift,
  useRestartDriftedSlots: () => ({ mutate: () => {}, isPending: false }),
}))
vi.mock('@/api/hooks/useModels', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useModels: () => ({ data: [] }),
  usePullsList: () => ({ jobs: [], hasActive: false }),
  useClearPullJob: () => ({ mutate: () => {} }),
  useModelUpdatesCheck: () => {},
  useModelUpdateAll: () => ({ mutate: () => {}, isPending: false }),
}))
vi.mock('@/api/hooks/useAgents', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useApprovalList: () => ({ data: { approvals: [] } }),
  useApproveApproval: () => ({ mutate: () => {} }),
  useDenyApproval: () => ({ mutate: () => {} }),
}))
vi.mock('@/api/hooks/useNpuOccupancy', () => ({ useNpuOccupancy: () => ({ data: undefined }) }))
vi.mock('@/api/hooks/useMemory', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useMemoryEnabled: () => true,
}))
vi.mock('@/api/hooks/useConfigUrls', () => ({ useConfigUrls: () => ({ data: undefined }) }))

await import('../chrome.jsx')
const { NotificationBell } = window as unknown as { NotificationBell: React.ComponentType }

const ANSWERED = { data: [], isLoading: false, isError: false }
const NO_DRIFT = { data: { count: 0, slots: [] }, isLoading: false, isError: false }
const LOADING = { data: undefined, isLoading: true, isError: false }
const FAILED = { data: undefined, isLoading: false, isError: true }

let host: HTMLDivElement
let root: Root

const byId = (id: string) => host.querySelector<HTMLElement>(`[data-testid="${id}"]`)
const render = () => act(() => root.render(React.createElement(NotificationBell)))
function open() {
  render()
  act(() => byId('tb-bell')!.click())
}
const header = () => byId('notif-pop')!.querySelector('.ct')!.textContent

beforeEach(() => {
  box.slots = ANSWERED
  box.drift = NO_DRIFT
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

describe('notification bell, empty panel', () => {
  it('says nothing needs attention once both reads have answered', () => {
    open()
    expect(header()).toBe('all clear')
    expect(byId('notif-empty')!.textContent!.trim()).toBe('nothing needs your attention')
    expect(byId('notif-checking')).toBeNull()
  })

  it.each([
    ['the slot list', { slots: LOADING, drift: NO_DRIFT }],
    ['the drift read', { slots: ANSWERED, drift: LOADING }],
    ['both', { slots: LOADING, drift: LOADING }],
  ])('says checking while %s has not answered', (_name, reads) => {
    Object.assign(box, reads)
    open()
    expect(header()).toBe('checking…')
    expect(byId('notif-checking')!.textContent!.trim()).toBe('checking…')
    expect(byId('notif-empty')).toBeNull()
    expect(byId('notif-pop')!.textContent).not.toContain('nothing needs your attention')
  })

  it('moves from checking to the finding when the reads answer', () => {
    box.slots = LOADING
    open()
    expect(byId('notif-checking')).not.toBeNull()
    box.slots = ANSWERED
    render()
    expect(byId('notif-checking')).toBeNull()
    expect(byId('notif-empty')).not.toBeNull()
  })

  it.each([
    ['the slot list', { slots: FAILED, drift: NO_DRIFT }, 'could not read the slot list'],
    ['the drift read', { slots: ANSWERED, drift: FAILED }, 'could not read slot drift'],
    ['both', { slots: FAILED, drift: FAILED }, 'could not read the slot list or slot drift'],
  ])('names %s when it could not be read, and does not say all clear', (_name, reads, text) => {
    Object.assign(box, reads)
    open()
    expect(header()).toBe('unknown')
    expect(byId('notif-unknown')!.textContent!.trim()).toBe(text)
    expect(byId('notif-empty')).toBeNull()
    expect(byId('notif-checking')).toBeNull()
  })

  it('a refresh that failed while the last answer is held still reads as the finding', () => {
    box.slots = { ...ANSWERED, isError: true }
    box.drift = { ...NO_DRIFT, isError: true }
    open()
    expect(header()).toBe('all clear')
    expect(byId('notif-empty')).not.toBeNull()
  })
})
