// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { bankFailureNotes, chunkCheckNote, extractionNotes, throughputNote } from '../extraction-notes'

const warn = { verdict: 'warn', message: 'extraction_max_tokens 4096 is below the retain chunk of 8192 in bank "shared".' }

describe('extraction notes', () => {
  test('the throughput sentence is shown with its verdict, and not for an upstream model', () => {
    expect(throughputNote({ throughput: { verdict: 'too_slow', message: 'Too slow.' } })).toEqual({ tone: 'warn', text: 'Too slow.' })
    expect(throughputNote({ throughput: { verdict: 'ok', message: 'Fast enough.' } })?.tone).toBe('ok')
    expect(throughputNote({ throughput: { verdict: 'unknown', message: 'Not measured.' } })?.tone).toBe('info')
    expect(throughputNote({ throughput: { verdict: 'ok', message: 'x' }, target: { kind: 'upstream' } })).toBeNull()
    expect(throughputNote({ throughput: { verdict: 'ok', message: ' ' } })).toBeNull()
    expect(throughputNote(null)).toBeNull()
  })

  test('failing banks are named, largest first, and junk is dropped', () => {
    expect(bankFailureNotes({ failed_by_bank: { b: 1, a: 3, c: 0, d: 'x' } })).toEqual(['Bank "a" has 3 failed operations.', 'Bank "b" has 1 failed operation.'])
    expect(bankFailureNotes({ failed_by_bank: [1] })).toEqual([])
    expect(bankFailureNotes({})).toEqual([])
  })

  test('the chunk check speaks only on a warn verdict with a message', () => {
    expect(chunkCheckNote({ chunk_check: warn })).toBe(warn.message)
    expect(chunkCheckNote({ chunk_check: { verdict: 'ok', message: 'x' } })).toBeNull()
    expect(chunkCheckNote({ chunk_check: { verdict: 'warn' } })).toBeNull()
    expect(chunkCheckNote({ chunk_check: null })).toBeNull()
  })

  test('the cause is shown only beside failing banks', () => {
    expect(extractionNotes({ chunk_check: warn }).cause).toBeNull()
    expect(extractionNotes({ chunk_check: warn, failed_by_bank: { shared: 2 } }).cause).toBe(warn.message)
  })
})

describe('the notes on the Models tab', () => {
  afterEach(() => vi.unstubAllGlobals())

  test('the cause comes before the failing banks and the measurement', async () => {
    const state = mockState()
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
        const url = new URL(String(input), 'http://box.example')
        const method = String(init?.method ?? 'GET')
        let hit: { status: number; body: unknown } | null = resolveMock(method, url.pathname + url.search, null, state)
        if (url.pathname === '/api/memory/graph/status' && hit) {
          hit = { status: 200, body: { ...(hit.body as object), failed_by_bank: { 'hal0:shared': 2 }, chunk_check: warn, throughput: { verdict: 'too_slow', message: 'This slot is too slow for one extraction.' } } }
        }
        return new Response(JSON.stringify(hit ? hit.body : {}), { status: hit ? hit.status : 404, headers: { 'Content-Type': 'application/json' } })
      }),
    )
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'models', params: {} } as never} />)
    await act(async () => { await new Promise((r) => setTimeout(r, 30)) })
    const banners = m.all('.u-banner').map((b) => b.textContent ?? '')
    const at = (needle: string) => banners.findIndex((t) => t.includes(needle))
    expect(at('retain chunk')).toBeGreaterThanOrEqual(0)
    expect(at('retain chunk')).toBeLessThan(at('has 2 failed operations'))
    expect(at('has 2 failed operations')).toBeLessThan(at('too slow for one extraction'))
    m.unmount()
  })
})
