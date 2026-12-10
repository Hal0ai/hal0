// @vitest-environment happy-dom
import { act, type ReactElement } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { Agent } from '../../../api/v2/types'
import { useToastStore } from '../../../ui/toastStore'
import { AddInstallModal } from '../AddInstallModal'
import { COPY, HOOK_COMMAND, MCP_COMMAND } from '../copy'

const T = '2026-12-08T09:00:00Z'
const grants = { slots: [], default_slot: '', shared: 'read' as const, private_read: true, private_write: true, tools: [], may_run: [] }
const CLAUDE: Agent = { name: 'claude-code', kind: 'claude-code', created_at: T, grants }
const GENERIC: Agent = { name: 'bot', kind: 'generic-mcp', created_at: T, grants }
const KEY = 'hk_secret_0123456789'
const URL = 'https://box.example'

const json = (b: unknown) => new Response(JSON.stringify(b), { headers: { 'Content-Type': 'application/json' } })
const all = (sel: string) => [...document.querySelectorAll<HTMLElement>(sel)]
const btn = (text: string) => [...document.querySelectorAll('button')].find((b) => b.textContent?.trim() === text)
const click = async (el: Element | null | undefined) => {
  if (!el) throw new Error('click: no element')
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })
const type = async (input: HTMLInputElement, value: string) => {
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    set.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

const stub = () =>
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if ((init?.method ?? 'GET') === 'POST' && url.includes('/installs')) {
        return Promise.resolve(
          json({ id: 'i9', agent: 'bot', label: 'x', created_at: T, last_seen: null, revoked_at: null, memory_mode: 'tools-only', via: 'key', has_model_key: false, fingerprint: 'abcd', headless: false, key: KEY, warning: 'Shown one time.' }),
        )
      }
      if ((init?.method ?? 'GET') === 'POST') return Promise.resolve(json({ name: 'bot', kind: 'generic-mcp', created_at: T, grants }))
      return Promise.resolve(json({}))
    }),
  )

/** Own mount: these tests need the client and a re-render, which the shared helper does not give. */
function mount(node: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = createRoot(container)
  const render = (n: ReactElement) => act(() => root.render(<QueryClientProvider client={client}>{n}</QueryClientProvider>))
  render(node)
  return { client, rerender: render, unmount: () => act(() => root.unmount()) }
}

const modal = (agent: Agent | null, open = true) => (
  <AddInstallModal agent={agent} open={open} onClose={() => {}} baseUrl={URL} />
)

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = ''
})

const showKey = async (m: ReturnType<typeof mount>) => {
  await click(btn(COPY.action.continue))
  await click(btn(COPY.action.cantSignIn))
  const inputs = all('input') as HTMLInputElement[]
  await type(inputs[0], 'bot')
  await type(inputs[1], 'laptop')
  await click(btn(COPY.action.showKey))
  await settle()
  return m
}

describe('add an install', () => {
  test('test_kind_pick_changes_the_command', async () => {
    const m = mount(modal(null))
    await click([...document.querySelectorAll('.u-seg-opt')].find((b) => b.textContent === 'Codex'))
    await click(btn(COPY.action.continue))
    expect(document.querySelector('.agents-command')?.textContent).toBe(MCP_COMMAND.codex!.replace('{url}', URL))
    m.unmount()
  })

  test('test_command_contains_base_url_and_no_key', async () => {
    const m = mount(modal(CLAUDE))
    const cmd = document.querySelector('.agents-command')!.textContent!
    expect(cmd).toContain(`${URL}/mcp`)
    expect(cmd).not.toMatch(/hk_|key/i)
    m.unmount()
  })

  test('test_new_agent_name_validated_before_continue', async () => {
    stub()
    const m = mount(modal(null))
    await click(btn(COPY.action.continue))
    await click(btn(COPY.action.cantSignIn))
    const inputs = all('input') as HTMLInputElement[]
    await type(inputs[0], 'Bad Name')
    await type(inputs[1], 'laptop')
    expect((btn(COPY.action.showKey) as HTMLButtonElement).disabled).toBe(true)
    await type(inputs[0], 'good-name')
    expect((btn(COPY.action.showKey) as HTMLButtonElement).disabled).toBe(false)
    m.unmount()
  })

  test('test_reserved_agent_names_are_refused_with_the_list', async () => {
    stub()
    const m = mount(modal(null))
    await click(btn(COPY.action.continue))
    await click(btn(COPY.action.cantSignIn))
    const inputs = all('input') as HTMLInputElement[]
    await type(inputs[1], 'laptop')
    for (const name of ['admin', 'anonymous', 'shared', 'unknown', 'unresolved', 'operator', 'hal0', 'hal0-cli']) {
      await type(inputs[0], name)
      expect((btn(COPY.action.showKey) as HTMLButtonElement).disabled).toBe(true)
      expect(document.body.textContent).toContain(String(COPY.text.nameReserved))
    }
    await type(inputs[0], 'hermes')
    expect((btn(COPY.action.showKey) as HTMLButtonElement).disabled).toBe(false)
    m.unmount()
  })

  test('test_key_step_shows_warning_from_response', async () => {
    stub()
    const m = await showKey(mount(modal(null)))
    expect(document.body.textContent).toContain(KEY)
    expect(document.querySelector('.u-banner')?.textContent).toBe('Shown one time.')
    m.unmount()
  })

  test('test_key_not_in_query_cache_or_storage', async () => {
    stub()
    const hash = location.hash
    const m = await showKey(mount(modal(null)))
    expect(document.body.textContent).toContain(KEY)
    expect(JSON.stringify(Object.entries(localStorage))).not.toContain(KEY)
    expect(JSON.stringify(Object.entries(sessionStorage))).not.toContain(KEY)
    expect(location.hash).toBe(hash)
    const cache = m.client.getQueryCache().getAll().map((q) => JSON.stringify(q.state.data ?? null))
    expect(cache.join('')).not.toContain(KEY)
    expect(m.client.getMutationCache().getAll().map((x) => JSON.stringify(x.state.data ?? null)).join('')).not.toContain(KEY)
    m.unmount()
  })

  test('test_key_gone_after_close', async () => {
    stub()
    const m = await showKey(mount(modal(null)))
    m.rerender(modal(null, false))
    m.rerender(modal(null, true))
    expect(document.body.textContent).not.toContain(KEY)
    expect(document.querySelector('.u-seg')).toBeTruthy()
    m.unmount()
  })

  test('test_copy_failure_is_reported', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: () => Promise.reject(new Error('no')) }, configurable: true })
    document.execCommand = () => false
    const m = mount(modal(CLAUDE))
    await click(document.querySelector('.u-iconbtn[aria-label="Copy"]'))
    await settle()
    expect(useToastStore.getState().items.map((t) => t.text)).toContain('Copy failed')
    m.unmount()
  })

  test('test_memory_offer_skip_and_accept_both_close', async () => {
    for (const label of [COPY.action.skip, COPY.action.copy]) {
      const onClose = vi.fn()
      const m = mount(<AddInstallModal agent={CLAUDE} open onClose={onClose} baseUrl={URL} />)
      await click(btn(COPY.action.signedIn))
      expect(document.querySelector('.agents-command')?.textContent).toBe(HOOK_COMMAND['claude-code']!.replace('{url}', URL))
      await click(btn(label))
      expect(onClose).toHaveBeenCalledTimes(1)
      m.unmount()
    }
  })

  test('test_generic_mcp_has_no_memory_offer', async () => {
    const m = mount(modal(GENERIC))
    expect(btn(COPY.action.showKey)).toBeTruthy()
    expect(document.body.textContent).not.toContain('hal0-hooks')
    m.unmount()
  })
})
