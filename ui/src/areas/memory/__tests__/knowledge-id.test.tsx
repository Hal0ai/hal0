// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

afterEach(() => vi.unstubAllGlobals())

describe('the id in the address', () => {
  test('on the knowledge tab it names a page or a model, not a memory to fetch', async () => {
    const state = mockState()
    const calls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
        const url = new URL(String(input), 'http://box.example')
        const method = String(init?.method ?? 'GET')
        calls.push(`${method} ${url.pathname}`)
        const hit = resolveMock(method, url.pathname + url.search, null, state)
        return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
          status: hit ? hit.status : 404,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'knowledge', id: 'mm-2', params: {} }} />)
    await settle()
    expect(calls.filter((c) => c.startsWith('GET /api/memory2/mm-2'))).toEqual([])
    m.unmount()
  })
})
