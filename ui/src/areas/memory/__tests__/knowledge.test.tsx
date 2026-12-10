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
  const route = { area: 'memory', tab: 'knowledge', params: { bank: 'hal0:shared' } } as const
  const rows = (id: string) => [...document.querySelectorAll<HTMLElement>(`[data-list="${id}"].u-list-row:not(.u-list-head)`)]
  const menuItem = (label: string) =>
    [...document.querySelectorAll<HTMLElement>('[role=menuitem]')].find((b) => b.textContent?.trim() === label) as HTMLElement
  const cardNew = (card: 0 | 1) => [...document.querySelectorAll<HTMLElement>('button')].filter((b) => b.textContent?.trim() === COPY.action.newModel)[card]
  const dialogButton = (label: string) =>
    [...document.querySelectorAll<HTMLElement>('[role=dialog] button')].find((b) => b.textContent?.trim() === label) as HTMLElement
  const typeInto = async (el: HTMLElement, value: string) => {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
    await act(async () => {
      Object.getOwnPropertyDescriptor(proto, 'value')?.set?.call(el, value)
      el.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }

  test('test_models_and_directives_cards_read_the_engines_routes', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(rows('mental-models')).toHaveLength(3)
    expect(rows('directives')).toHaveLength(4)
    expect(calls(f, 'GET', '/mental-models?detail=content&exclude_pages=true').length).toBeGreaterThan(0)
    expect(calls(f, 'GET', '/directives').length).toBeGreaterThan(0)
    // the engine's document tree is read for the pages card; a page's text only when it is opened
    expect(calls(f, 'GET', '/knowledge-base/tree').length).toBeGreaterThan(0)
    expect(calls(f, 'GET', '/knowledge-base/pages')).toHaveLength(0)
    // one stale model: a warn mark, and no "refresh out of date" button for a single one
    expect(m.all('[data-list="mental-models"] .u-mark-warn')).toHaveLength(1)
    expect(document.body.textContent).not.toContain(COPY.text.refreshStale(1))
    // the question sits under the name; the answer is not in the row
    expect(rows('mental-models')[1].textContent).toContain('What is the plan and the current state of the 2.0 launch?')
    expect(rows('mental-models')[1].textContent).not.toContain('The banner is ready')
    m.unmount()
  })

  test('test_directive_rows_show_priority_and_the_switch_state_from_is_active', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    const rules = rows('directives')
    expect(rules[0].textContent).toContain('Never store keys, passwords or tokens.')
    expect(rules[0].querySelector('.mm-pri')?.textContent).toBe('High')
    expect(rules[2].querySelector('.mm-pri')?.textContent).toBe('Normal')
    expect(rules.map((r) => r.querySelector('[role=switch]')?.getAttribute('aria-checked'))).toEqual(['true', 'true', 'true', 'false'])
    m.unmount()
  })

  test('test_refresh_posts_to_the_model_route', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(button(`${COPY.action.more} The 2.0 launch plan`))
    await click(menuItem(COPY.action.refresh))
    await settle()
    expect(calls(f, 'POST', '/mental-models/mm-2/refresh')).toHaveLength(1)
    m.unmount()
  })

  test('test_refresh_out_of_date_shows_with_two_and_refreshes_each', async () => {
    const f = serveFetch()
    const inner = f.getMockImplementation() as (input: unknown, init?: unknown) => Promise<Response>
    // The engine says the first model is stale too, and the third failed its last refresh.
    f.mockImplementation(async (input: unknown, init?: unknown) => {
      const res = await inner(input, init)
      const url = String(input)
      if (!/\/mental-models\?detail=content/.test(url) || !url.includes('hal0%3Ashared')) return res
      const body = (await res.json()) as { items: Record<string, unknown>[] }
      body.items[0].is_stale = true
      body.items[2].last_refresh_failed_at = '2026-12-08T11:00:00Z'
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
    })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.all('[data-list="mental-models"] .u-mark-warn')).toHaveLength(2)
    expect(m.all('[data-list="mental-models"] .u-mark-err')).toHaveLength(1)
    await click(button(COPY.text.refreshStale(3)))
    await settle()
    for (const id of ['mm-1', 'mm-2', 'mm-3']) expect(calls(f, 'POST', `/mental-models/${id}/refresh`)).toHaveLength(1)
    m.unmount()
  })

  test('test_drawer_reads_the_one_model_with_its_sources_and_the_refresh_policy', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(rows('mental-models')[1])
    await settle()
    const drawer = document.querySelector('[role=dialog]') as HTMLElement
    expect(calls(f, 'GET', '/mental-models/mm-2')).not.toHaveLength(0)
    expect(calls(f, 'GET', '/refresh-policy')).not.toHaveLength(0)
    expect(drawer.textContent).toContain(COPY.label.question)
    expect(drawer.textContent).toContain('The banner is ready')
    expect(drawer.textContent).toContain(COPY.text.staleStrip)
    expect(drawer.textContent).toContain(COPY.text.writtenFromN(41))
    expect(drawer.textContent).toContain('After consolidation')
    m.unmount()
  })

  test('test_new_model_needs_a_name_and_a_question_then_creates_with_source_query', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(cardNew(0))
    await click(dialogButton(COPY.action.create))
    expect(document.body.textContent).toContain(COPY.text.nameRequired)
    expect(document.body.textContent).toContain(COPY.text.questionRequired)
    expect(calls(f, 'POST', '/mental-models')).toHaveLength(0)
    await typeInto(document.querySelector('[role=dialog] input') as HTMLElement, 'Pricing')
    await typeInto(document.querySelector('[role=dialog] textarea') as HTMLElement, 'What do we charge?')
    await click(dialogButton(COPY.action.create))
    await settle()
    const post = calls(f, 'POST', '/mental-models').filter((c) => !String(c[0]).includes('/refresh'))
    expect(post).toHaveLength(1)
    expect(JSON.parse(String((post[0][1] as { body: string }).body))).toEqual({ name: 'Pricing', source_query: 'What do we charge?' })
    expect(rows('mental-models')).toHaveLength(4)
    m.unmount()
  })

  test('test_changing_the_question_patches_then_refreshes_but_a_rename_does_not', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(button(`${COPY.action.more} This box and its slots`))
    await click(menuItem(COPY.action.edit))
    await typeInto(document.querySelector('[role=dialog] input') as HTMLElement, 'This box')
    await click(dialogButton(COPY.action.save))
    await settle()
    expect(calls(f, 'PATCH', '/mental-models/mm-3')).toHaveLength(1)
    expect(calls(f, 'POST', '/mental-models/mm-3/refresh')).toHaveLength(0)
    await click(button(`${COPY.action.more} This box`))
    await click(menuItem(COPY.action.edit))
    await typeInto(document.querySelector('[role=dialog] textarea') as HTMLElement, 'What is in the box?')
    await click(dialogButton(COPY.action.save))
    await settle()
    expect(calls(f, 'PATCH', '/mental-models/mm-3')).toHaveLength(2)
    expect(calls(f, 'POST', '/mental-models/mm-3/refresh')).toHaveLength(1)
    m.unmount()
  })

  test('test_delete_model_asks_first', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(button(`${COPY.action.more} The 2.0 launch plan`))
    await click(menuItem(COPY.action.delete))
    expect(calls(f, 'DELETE', '/mental-models/mm-2')).toHaveLength(0)
    expect(document.body.textContent).toContain(COPY.text.deleteModelBody)
    await click(dialogButton(COPY.action.delete))
    await settle()
    expect(calls(f, 'DELETE', '/mental-models/mm-2')).toHaveLength(1)
    expect(rows('mental-models')).toHaveLength(2)
    m.unmount()
  })

  test('test_new_directive_sends_content_priority_and_a_name_the_engine_requires', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(cardNew(1))
    await click(dialogButton(COPY.action.create))
    expect(document.body.textContent).toContain(COPY.text.ruleRequired)
    await typeInto(document.querySelector('[role=dialog] textarea') as HTMLElement, 'Keep dates in full.')
    await click(dialogButton(COPY.text.priorityLabel('high')))
    await click(dialogButton(COPY.action.create))
    await settle()
    const post = calls(f, 'POST', '/directives')
    expect(post).toHaveLength(1)
    expect(JSON.parse(String((post[0][1] as { body: string }).body))).toEqual({ name: 'Keep dates in full.', content: 'Keep dates in full.', priority: 10, is_active: true })
    expect(rows('directives')).toHaveLength(5)
    m.unmount()
  })

  test('test_directive_switch_patches_is_active_and_edit_keeps_an_unchanged_priority', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(rows('directives')[3].querySelector('[role=switch]') as HTMLElement)
    await settle()
    const patch = calls(f, 'PATCH', '/directives/dr-4')
    expect(JSON.parse(String((patch[0][1] as { body: string }).body))).toEqual({ is_active: true })
    await click(button(`${COPY.action.more} Never store keys, passwords or tokens.`))
    await click(menuItem(COPY.action.edit))
    await typeInto(document.querySelector('[role=dialog] textarea') as HTMLElement, 'Never store secrets.')
    await click(dialogButton(COPY.action.save))
    await settle()
    const edit = calls(f, 'PATCH', '/directives/dr-1')
    expect(JSON.parse(String((edit[0][1] as { body: string }).body))).toEqual({ name: 'Never store secrets.', content: 'Never store secrets.' })
    m.unmount()
  })

  test('test_delete_directive_asks_first', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(button(`${COPY.action.more} Use the operator's wording for the names of things.`))
    await click(menuItem(COPY.action.delete))
    expect(calls(f, 'DELETE', '/directives/dr-4')).toHaveLength(0)
    await click(dialogButton(COPY.action.delete))
    await settle()
    expect(calls(f, 'DELETE', '/directives/dr-4')).toHaveLength(1)
    m.unmount()
  })

  test('test_bank_without_models_or_directives_shows_the_empty_states', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'knowledge', params: { bank: 'hal0:agent:scout' } }} />)
    await settle()
    expect(document.body.textContent).toContain(COPY.text.modelsEmpty('scout'))
    expect(document.body.textContent).toContain(COPY.text.rulesEmpty('scout'))
    expect(document.querySelectorAll('select')).toHaveLength(0)
    m.unmount()
  })

  test('test_the_bank_is_picked_from_a_menu', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(document.querySelector('.mm-bankpick')).toBeTruthy()
    m.unmount()
  })
})
