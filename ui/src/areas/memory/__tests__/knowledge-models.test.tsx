// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

function serveFetch() {
  const state = mockState()
  const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    const hit = resolveMock(method, url.pathname + url.search, body, state)
    return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
      status: hit ? hit.status : 404,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

const button = (label: string) =>
  [...document.querySelectorAll<HTMLElement>('button,[role=menuitem]')].find((b) => b.textContent?.trim() === label || b.getAttribute('aria-label') === label) as HTMLElement

const calls = (f: ReturnType<typeof vi.fn>, method: string, frag: string) =>
  f.mock.calls.filter((c) => String((c[1] as { method?: string } | undefined)?.method ?? 'GET') === method && String(c[0]).includes(frag))

afterEach(() => vi.unstubAllGlobals())

describe('knowledge tab', () => {
  test('test_stale_page_mark_and_refresh', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'knowledge', params: { bank: 'hal0:shared' } }} />)
    await settle()
    expect(m.all('.u-list-row:not(.u-list-head)').length).toBe(3)
    expect(m.all('.u-mark-warn').length).toBe(1)
    await click(button(`${COPY.action.more} The 2.0 launch plan`))
    await click(button(COPY.action.refresh))
    await settle()
    expect(calls(f, 'POST', '/mental-models/mm-2/refresh')).toHaveLength(1)
    m.unmount()
  })

  test('test_new_page_requires_title', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'knowledge', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(button(COPY.action.newPage))
    await click(button(COPY.action.create))
    expect(document.body.textContent).toContain(COPY.text.titleRequired)
    expect(calls(f, 'POST', '/knowledge-base/pages')).toHaveLength(0)
    m.unmount()
  })
})

describe('models tab', () => {
  test('test_mental_model_toggle_sends_one_request', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'models', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(button(`${COPY.action.more} The 2.0 launch plan`))
    await click(button(COPY.action.turnModelOn))
    await settle()
    expect(calls(f, 'PATCH', '/mental-models/mm-2')).toHaveLength(1)
    m.unmount()
  })

  test('test_delete_asks_first', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'models', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(button(`${COPY.action.more} The 2.0 launch plan`))
    await click(button(COPY.action.delete))
    expect(calls(f, 'DELETE', '/mental-models/mm-2')).toHaveLength(0)
    expect(document.body.textContent).toContain(COPY.tip.deleteModel)
    const confirm = [...document.querySelectorAll<HTMLElement>('[role=dialog] button')].find((b) => b.textContent?.trim() === COPY.action.delete)
    await click(confirm as HTMLElement)
    await settle()
    expect(calls(f, 'DELETE', '/mental-models/mm-2')).toHaveLength(1)
    m.unmount()
  })
})
