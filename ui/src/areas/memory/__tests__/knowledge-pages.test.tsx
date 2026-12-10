// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })
const click = (el: HTMLElement) => act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
const key = (el: HTMLElement, k: string) => act(async () => { el.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true })) })

/** Serve the mock backend; `fail` answers a matching request with 500 and `message`. */
function serveFetch(fail?: { method: string; frag: string; message: string }) {
  const state = mockState()
  const f = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    if (fail && method === fail.method && url.pathname.includes(fail.frag)) {
      return new Response(JSON.stringify({ error: { code: 'engine_error', message: fail.message } }), { status: 500, headers: { 'Content-Type': 'application/json' } })
    }
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    const hit = resolveMock(method, url.pathname + url.search, body, state)
    return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), { status: hit ? hit.status : 404, headers: { 'Content-Type': 'application/json' } })
  })
  vi.stubGlobal('fetch', f)
  return f
}

const route = (id?: string) => ({ area: 'memory', tab: 'knowledge', id, params: { bank: 'hal0:shared' } }) as const
const node = (id: string) => document.querySelector<HTMLElement>(`[data-node-id="${id}"]`) as HTMLElement
const calls = (f: ReturnType<typeof vi.fn>, method: string, frag: string) =>
  f.mock.calls.filter((c) => String((c[1] as { method?: string } | undefined)?.method ?? 'GET') === method && String(c[0]).includes(frag))

afterEach(() => {
  vi.unstubAllGlobals()
  window.location.hash = ''
})

describe('knowledge pages', () => {
  test('test_the_tree_is_an_aria_tree_with_one_tab_stop', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const tree = document.querySelector('[role=tree]') as HTMLElement
    expect(tree.getAttribute('aria-label')).toBe(COPY.text.pagesTreeLabel)
    expect([...tree.querySelectorAll('[role=treeitem]')].map((n) => n.getAttribute('data-node-id'))).toEqual(['kb-guides', 'kb-setup', 'kb-habits'])
    expect(tree.querySelectorAll('[tabindex="0"]')).toHaveLength(1)
    expect(node('kb-guides').getAttribute('aria-expanded')).toBe('true')
    expect(node('kb-setup').getAttribute('aria-level')).toBe('2')
    // Down moves the focus without opening a page; Left on a page steps out to its folder.
    node('kb-guides').focus()
    await key(node('kb-guides'), 'ArrowDown')
    expect(document.activeElement).toBe(node('kb-setup'))
    expect(document.querySelector('[role=dialog]')).toBeNull()
    await key(node('kb-setup'), 'ArrowLeft')
    expect(document.activeElement).toBe(node('kb-guides'))
    await key(node('kb-guides'), 'ArrowLeft')
    expect(node('kb-guides').getAttribute('aria-expanded')).toBe('false')
    expect(document.querySelector('[data-node-id="kb-setup"]')).toBeNull()
    m.unmount()
  })

  test('test_opening_a_page_reads_it_once_and_draws_its_markdown', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(calls(f, 'GET', '/knowledge-base/pages')).toHaveLength(0)
    await click(node('kb-setup'))
    await settle()
    // The address carries the open page.
    expect(window.location.hash).toContain('kb-setup')
    expect(calls(f, 'GET', '/knowledge-base/pages/kb-setup')).toHaveLength(1)
    const drawer = document.querySelector('[role=dialog]') as HTMLElement
    expect(drawer.querySelector('h4')?.textContent).toBe('Setup')
    expect(drawer.querySelectorAll('li')).toHaveLength(3)
    expect(drawer.querySelector('a')?.getAttribute('href')).toBe('https://example.com/docs')
    expect(node('kb-setup').getAttribute('aria-selected')).toBe('true')
    expect(node('kb-setup').textContent).toContain(COPY.text.openWord)
    m.unmount()
  })

  test('test_a_page_with_no_text_says_so', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route('kb-habits')} />)
    await settle()
    expect((document.querySelector('[role=dialog]') as HTMLElement).textContent).toContain(COPY.text.pageNotWritten)
    expect(node('kb-habits').textContent).toContain(COPY.text.pageStale)
    m.unmount()
  })

  test('test_an_address_that_names_nothing_gets_a_short_line_and_no_drawer', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route('gone')} />)
    await settle()
    expect(document.body.textContent).toContain(COPY.text.missing('shared'))
    expect(document.querySelector('[role=dialog]')).toBeNull()
    m.unmount()
  })

  test('test_the_summary_counts_pages_models_directives_and_the_last_refresh', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const cell = (id: string) => (document.querySelector(`[data-cell="${id}"]`) as HTMLElement).textContent ?? ''
    expect(cell('pages')).toContain(COPY.text.summaryPages)
    expect(cell('pages')).toContain('2')
    expect(cell('models')).toContain('3')
    expect(cell('rules')).toContain('4')
    expect(cell('rules')).toContain(COPY.text.summaryActive(3))
    expect(cell('last')).toContain(COPY.text.summaryLast)
    expect(cell('last')).not.toContain(COPY.text.summaryNever)
    m.unmount()
  })
})

describe('knowledge errors and refresh', () => {
  const type = async (el: HTMLElement, value: string) =>
    act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(el, value)
      el.dispatchEvent(new Event('input', { bubbles: true }))
    })

  test('test_a_failed_directive_save_says_not_saved_with_the_reason', async () => {
    serveFetch({ method: 'POST', frag: '/directives', message: 'Rule too long. Shorten it.' })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const add = [...document.querySelectorAll<HTMLElement>('button')].filter((b) => b.textContent?.trim() === COPY.action.newDirective)[1]
    await click(add)
    await type(document.querySelector('[role=dialog] textarea') as HTMLElement, 'Do the thing')
    await click([...document.querySelectorAll<HTMLElement>('[role=dialog] button')].find((b) => b.textContent?.trim() === COPY.action.create) as HTMLElement)
    await settle()
    expect(document.querySelector('[role=alert]')?.textContent).toBe(COPY.text.notSaved('Rule too long.'))
    m.unmount()
  })

  test('test_a_failed_switch_says_not_changed_and_a_failed_delete_says_not_deleted', async () => {
    serveFetch({ method: 'PATCH', frag: '/directives/dr-4', message: 'Engine is busy.' })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const row = () => [...document.querySelectorAll<HTMLElement>('[data-list="directives"].u-list-row:not(.u-list-head)')][3]
    await click(row().querySelector('[role=switch]') as HTMLElement)
    await settle()
    expect(document.querySelector('[role=alert]')?.textContent).toBe(COPY.text.notChanged('Engine is busy.'))
    m.unmount()
  })

  test('test_a_failed_delete_says_not_deleted', async () => {
    serveFetch({ method: 'DELETE', frag: '/directives/dr-4', message: 'Not allowed.' })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const row = [...document.querySelectorAll<HTMLElement>('[data-list="directives"].u-list-row:not(.u-list-head)')][3]
    await click(row.querySelector(`button[aria-label^="${COPY.action.more}"]`) as HTMLElement)
    await click([...document.querySelectorAll<HTMLElement>('[role=menuitem]')].find((b) => b.textContent?.trim() === COPY.action.delete) as HTMLElement)
    await click([...document.querySelectorAll<HTMLElement>('[role=dialog] button')].find((b) => b.textContent?.trim() === COPY.action.delete) as HTMLElement)
    await settle()
    expect(document.body.textContent).toContain(COPY.text.notDeleted('Not allowed.'))
    m.unmount()
  })

  test('test_the_status_line_is_live_from_the_start_and_says_when_a_refresh_finished', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const status = document.querySelector('p.kn-status[role=status]') as HTMLElement
    expect(status.textContent).toBe('')
    const row = [...document.querySelectorAll<HTMLElement>('[data-list="mental-models"].u-list-row:not(.u-list-head)')][1]
    await click(row.querySelector(`button[aria-label^="${COPY.action.more}"]`) as HTMLElement)
    await click([...document.querySelectorAll<HTMLElement>('[role=menuitem]')].find((b) => b.textContent?.trim() === COPY.action.refresh) as HTMLElement)
    await settle()
    await act(async () => { await new Promise((r) => setTimeout(r, 50)) })
    expect(document.body.textContent).toContain(COPY.text.refreshFinished)
    m.unmount()
  })
})
