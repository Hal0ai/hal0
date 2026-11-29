// @vitest-environment happy-dom
//
// useMemoryEnabledState (#4134): the memory gate as a read that can be pending or failed, so
// "memory is off" is never inferred from a status read that has not answered.
import React, { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'

;(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const { answer } = vi.hoisted(() => ({
  answer: { next: (): Promise<unknown> => new Promise(() => {}) },
}))

vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client')
  return { ...actual, apiGet: () => answer.next() }
})

const { useMemoryEnabledState, useMemoryEnabled } = await import('@/api/hooks/useMemory')

let root: Root | null = null
afterEach(() => {
  act(() => root?.unmount())
  root = null
})

type Seen = { state: ReturnType<typeof useMemoryEnabledState>; legacy: boolean }

async function read(next: () => Promise<unknown>): Promise<Seen> {
  answer.next = next
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const seen: Seen[] = []
  function Probe() {
    seen.push({ state: useMemoryEnabledState(), legacy: useMemoryEnabled() })
    return null
  }
  root = createRoot(document.createElement('div'))
  act(() => {
    root!.render(React.createElement(QueryClientProvider, { client: qc }, React.createElement(Probe)))
  })
  await act(async () => {
    await new Promise((r) => setTimeout(r, 10))
  })
  return seen[seen.length - 1]
}

describe('useMemoryEnabledState', () => {
  it('is pending, not off, while /api/status has not answered', async () => {
    const seen = await read(() => new Promise(() => {}))
    expect(seen.state).toEqual({ enabled: false, pending: true, failed: false })
    expect(seen.legacy).toBe(false) // why the banner cannot use useMemoryEnabled for this
  })

  it('is failed, not off, when /api/status failed with nothing held', async () => {
    const seen = await read(() => Promise.reject(new Error('502')))
    expect(seen.state).toEqual({ enabled: false, pending: false, failed: true })
  })

  it('says on and off once it has answered', async () => {
    expect((await read(() => Promise.resolve({ memory_enabled: true }))).state).toEqual({ enabled: true, pending: false, failed: false })
    act(() => root?.unmount())
    root = null
    expect((await read(() => Promise.resolve({ memory_enabled: false }))).state).toEqual({ enabled: false, pending: false, failed: false })
  })
})
