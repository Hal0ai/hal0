// @vitest-environment happy-dom
// The project views of the chat page, run against the mock routes (which refuse what the box refuses).
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { View } from '../index'
import { resetKeptChats } from '../ChatView'
import { resetProjectMeta, setProjectMeta } from '../projectMeta'
import { resetPrefs } from '../sessionPrefs'

let state = mockState()
const calls: { method: string; path: string; body: unknown }[] = []

beforeEach(() => {
  state = mockState()
  calls.length = 0
  resetKeptChats()
  resetProjectMeta()
  resetPrefs()
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : null
      calls.push({ method, path: new URL(url, 'http://x').pathname, body })
      const reply = resolveMock(method, url, body, state)
      const status = reply?.status ?? 404
      return Promise.resolve(new Response(JSON.stringify(reply?.body ?? {}), { status, headers: { 'content-type': 'application/json' } }))
    }),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

const q = <T extends Element = HTMLElement>(sel: string) => document.querySelector<T>(sel)
const click = async (el: Element | null) => {
  if (!el) throw new Error('nothing to click')
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    await new Promise((r) => setTimeout(r, 5))
  })
}
const byText = (sel: string, text: string) => [...document.querySelectorAll(sel)].find((e) => e.textContent?.trim() === text) ?? null
const route = { area: 'chat', params: {} } as const

async function mountGroupedByProject() {
  const m = mount(<View route={route} />)
  await waitForDom(() => byText('.u-seg-opt', 'Projects') !== null, 'the grouping control')
  await click(byText('.u-seg-opt', 'Projects'))
  await waitForDom(() => q('.chat-gtitle') !== null, 'the project group')
  return m
}

describe('the project crumb', () => {
  test('test_crumb_is_an_amber_button_with_folder_caret_and_a_tip_with_the_path', async () => {
    const m = await mountGroupedByProject()
    expect(q('.chat-projtop')).toBeNull()
    // New chat here puts the page in the project.
    const group = q('.chat-gtitle')!.closest('.chat-sgroup') as HTMLElement
    await click(group.querySelector('.chat-gbtn[aria-label^="New chat here"]'))
    await waitForDom(() => q('.chat-projtop') !== null, 'the crumb')
    const crumb = q('.chat-projtop')!
    expect(crumb.tagName).toBe('BUTTON')
    expect(crumb.getAttribute('data-tip')).toContain('/srv/work/website')
    expect(crumb.querySelectorAll('svg')).toHaveLength(2)
    expect(crumb.textContent).toContain('website')
    m.unmount()
  })

  test('test_crumb_menu_edits_opens_details_and_the_picker_moves_the_chat_out', async () => {
    const m = await mountGroupedByProject()
    const group = q('.chat-gtitle')!.closest('.chat-sgroup') as HTMLElement
    await click(group.querySelector('.chat-gbtn[aria-label^="New chat here"]'))
    await waitForDom(() => q('.chat-projtop') !== null, 'the crumb')
    await click(q('.chat-projtop'))
    const items = [...document.querySelectorAll('.u-menu-item')].map((e) => e.textContent?.trim())
    expect(items).toEqual(expect.arrayContaining(['New chat', 'Edit', 'Details & files', 'Can reach']))
    await click(byText('.u-menu-item', 'Details & files'))
    await waitForDom(() => q('.u-drawer') !== null, 'the project drawer')
    await waitForDom(() => q('.u-drawer')?.textContent?.includes('src/index.ts') === true, 'the files')
    m.unmount()
  })
})

describe('the project form', () => {
  test('test_new_project_registers_the_folder_and_keeps_the_name_here', async () => {
    const m = mount(<View route={route} />)
    await waitForDom(() => q('.chat-side') !== null, 'the sessions column')
    // The picker in the composer ends in New project.
    await waitForDom(() => q('.chat-pchip') !== null, 'the project chip')
    await click(q('.chat-pchip'))
    await click(byText('[role="menuitem"], .u-menu-item', 'New project…'))
    await waitForDom(() => q('.u-modal') !== null, 'the project form')
    const folder = q<HTMLInputElement>('.u-modal input.mono')!
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(folder, '/srv/work/docs-site')
      folder.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await click(q('.u-modal .u-btn-primary'))
    await waitForDom(() => calls.some((c) => c.method === 'POST' && c.path === '/api/projects'), 'the register call')
    expect(calls.find((c) => c.method === 'POST' && c.path === '/api/projects')?.body).toEqual({ path: '/srv/work/docs-site' })
    expect(JSON.parse(globalThis.localStorage.getItem('hal0.chat.projectMeta') ?? '{}')['docs-site'].name).toBe('docs-site')
    m.unmount()
  })
})

const RUNS_DONE = () => {
  for (const r of state.runs) r.state = 'done'
}

describe('deleting a project', () => {
  test('test_delete_refused_while_a_run_is_live_says_why_and_keeps_the_project', async () => {
    setProjectMeta('website', { name: 'Website' })
    const m = mount(<View route={route} />)
    await waitForDom(() => byText('.u-seg-opt', 'Projects') !== null, 'the grouping control')
    await click(byText('.u-seg-opt', 'Projects'))
    await waitForDom(() => q('.chat-gtitle') !== null, 'the project group')
    await click(q('.chat-gtitle'))
    await waitForDom(() => q('.u-drawer') !== null, 'the project drawer')
    await click(document.querySelector('.u-drawer button[aria-label="Delete"]') as HTMLElement)
    await waitForDom(() => q('.u-modal') !== null, 'the delete dialog')
    expect(q('.u-modal')?.textContent).toContain('stay on disk')
    const input = q<HTMLInputElement>('.u-modal input')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'Website')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await click(q('.u-modal .u-btn-danger'))
    await waitForDom(() => q('.u-modal')?.textContent?.includes('still going') === true, 'the refusal reason')
    expect(state.projects.some((p) => p.slug === 'website')).toBe(true)
    expect(q('.u-modal')).not.toBeNull()
    m.unmount()
  })

  test('test_delete_unregisters_and_never_offers_the_folder', async () => {
    RUNS_DONE()
    setProjectMeta('website', { name: 'Website' })
    const m = mount(<View route={route} />)
    await waitForDom(() => byText('.u-seg-opt', 'Projects') !== null, 'the grouping control')
    await click(byText('.u-seg-opt', 'Projects'))
    await waitForDom(() => q('.chat-gtitle') !== null, 'the project group')
    await click(q('.chat-gtitle'))
    await waitForDom(() => q('.u-drawer') !== null, 'the project drawer')
    await waitForDom(() => q('.u-drawer')?.textContent?.includes('README.md') === true, 'the files')
    await click(document.querySelector('.u-drawer button[aria-label="Delete"]') as HTMLElement)
    await waitForDom(() => q('.u-modal') !== null, 'the delete dialog')
    expect(q('.u-modal')?.textContent?.toLowerCase()).not.toContain('delete the project folder')
    expect(q('.u-modal')?.textContent).toContain('stay on disk')
    const input = q<HTMLInputElement>('.u-modal input')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'Website')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await click(q('.u-modal .u-btn-danger'))
    await waitForDom(() => calls.some((c) => c.method === 'DELETE' && c.path === '/api/projects/website'), 'the delete call')
    expect(state.projects.some((p) => p.slug === 'website')).toBe(false)
    expect(JSON.parse(globalThis.localStorage.getItem('hal0.chat.projectMeta') ?? '{}').website).toBeUndefined()
    m.unmount()
  })
})
