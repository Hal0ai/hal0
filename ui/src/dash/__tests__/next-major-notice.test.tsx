// @vitest-environment happy-dom
//
// The next-major notice (#4485): a 1.x box told that a later major is out. The real
// useNotifications runs here; only the data hooks under it are mocked.
import React, { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

;(globalThis as unknown as { React: typeof React }).React = React
;(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

type Json = Record<string, unknown>

const { box } = vi.hoisted(() => ({
  box: { updates: undefined as Json | undefined },
}))

vi.mock('@/api/hooks/useSlots', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useSlots: () => ({ data: [], isLoading: false, isError: false }),
}))
vi.mock('@/api/hooks/useUpdates', async (importOriginal) => ({
  ...(await importOriginal<Json>()),
  useUpdateState: () => ({ data: box.updates }),
  useSlotDrift: () => ({ data: { count: 0, slots: [] }, isLoading: false, isError: false }),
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


const { announceNextMajor } = await import('../notifications.jsx')

const URL_ = 'https://hal0.dev/docs/guides/moving-to-2-0/'
const announce = (version: string | null) => {
  box.updates = {
    hal0: { current: '1.9.0', available: null, next_major: version ? { version, url: URL_ } : null },
  }
}

let host: HTMLDivElement
let root: Root

const byId = (id: string) => host.querySelector<HTMLElement>(`[data-testid="${id}"]`)
const render = () => act(() => root.render(React.createElement(NotificationBell)))
function open() {
  render()
  act(() => byId('tb-bell')!.click())
}
const rows = () => host.querySelectorAll('[data-testid="notif-msg"]')
const buttons = () => Array.from(host.querySelectorAll<HTMLButtonElement>('[data-testid="notif-msg"] button'))

beforeEach(() => {
  try { localStorage.clear() } catch { /* ignore */ }
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.restoreAllMocks()
  // The announcement belongs to the store and outlives an unmount; take it back.
  announceNextMajor(null, () => {})
})

describe('next-major notice', () => {
  it('stays when one of two consumers unmounts', () => {
    announce('2.4.0')
    const other = document.createElement('div')
    document.body.appendChild(other)
    const otherRoot = createRoot(other)
    act(() => otherRoot.render(React.createElement(NotificationBell)))
    open()
    expect(rows().length).toBe(1)
    act(() => otherRoot.unmount())
    other.remove()
    expect(rows().length).toBe(1)
  })

  it('goes when the state stops announcing it', () => {
    announce('2.5.0')
    open()
    expect(rows().length).toBe(1)
    announce(null)
    render()
    expect(rows().length).toBe(0)
  })

  it('shows nothing when the state carries no announcement', () => {
    announce(null)
    open()
    expect(rows().length).toBe(0)
  })

  it('says 2.0 is out, in fixed words, and is not an update', () => {
    announce('2.0.0')
    open()
    expect(rows().length).toBe(1)
    const text = rows()[0].textContent!
    expect(text).toContain('hal0 2.0.0 is out.')
    expect(text).toContain('fresh install, not an update')
    expect(text).toContain('settings and agents are not carried over')
    expect(text).toContain('Your model files are kept.')
    expect(text).not.toMatch(/update available/i)
    expect(host.querySelector('[data-testid="notif-sec-updates"]')).toBeNull()
  })

  it('opens the moving page in a new tab from one button', () => {
    announce('2.1.0')
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    open()
    const move = buttons().find((b) => b.textContent === 'How to move to 2.0')!
    expect(move).toBeTruthy()
    act(() => move.click())
    expect(openSpy).toHaveBeenCalledWith(URL_, '_blank', 'noopener')
  })

  it('stays dismissed for that version and returns for a newer one', () => {
    announce('2.2.0')
    open()
    act(() => host.querySelector<HTMLButtonElement>('[aria-label="Dismiss message"]')!.click())
    expect(rows().length).toBe(0)
    render()
    expect(rows().length).toBe(0)
    announce('2.3.0')
    render()
    expect(rows().length).toBe(1)
    expect(rows()[0].textContent).toContain('hal0 2.3.0 is out.')
  })
})
