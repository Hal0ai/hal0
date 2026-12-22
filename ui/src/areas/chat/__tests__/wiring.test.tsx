// @vitest-environment happy-dom
// The composer wired into the chat page: the body of a start, a steer, and the slot popover.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { stubEventSource } from '../../activity/__tests__/helpers'
import { View } from '../index'
import { resetKeptChats } from '../ChatView'
import { resetProjectMeta } from '../projectMeta'
import { resetPrefs } from '../sessionPrefs'

let restoreSse = () => {}
let state = mockState()
const calls: { method: string; path: string; body: unknown }[] = []

beforeEach(() => {
  state = mockState()
  restoreSse = stubEventSource().restore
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
      return Promise.resolve(
        new Response(JSON.stringify(reply?.body ?? {}), {
          status,
          headers: { 'content-type': 'application/json' },
        }),
      )
    }),
  )
})

afterEach(() => {
  restoreSse()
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

async function typeInto(el: HTMLTextAreaElement, value: string) {
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!
    set.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    await new Promise((r) => setTimeout(r, 5))
  })
}

describe('the composer in the chat page', () => {
  test('test_a_chosen_slot_and_a_message_to_a_live_run_reach_the_routes', async () => {
    const m = mount(<View route={route} />)
    await waitForDom(() => q('.chat-input') !== null && q('.chat-pick-slot') !== null, 'the composer')
    await typeInto(q<HTMLTextAreaElement>('.chat-input')!, 'hello')
    await click(q('.chat-send'))
    const start = calls.find((c) => c.method === 'POST' && c.path === '/api/runs')
    expect(start?.body).toMatchObject({ task: 'hello' })
    // The agent's own slot is not sent; the route uses the default.
    expect(start?.body).not.toHaveProperty('slot')
    await waitForDom(() => q('.chat-send-steer') !== null, 'the steer button')
    await typeInto(q<HTMLTextAreaElement>('.chat-input')!, 'also this')
    await click(q('.chat-send-steer'))
    const steer = calls.find((c) => c.method === 'POST' && /\/api\/runs\/[^/]+\/steer$/.test(c.path))
    expect(steer?.body).toEqual({ text: 'also this' })
    await waitForDom(() => q('.chat-steered-row') !== null, 'the steered step')
    expect(q('.chat-steered-row')!.textContent).toContain('You steered')
    m.unmount()
  })

  test('test_queued_run_shows_queue_reason_from_start_response', async () => {
    state.startAs = { state: 'queued', queue_reason: 'the code slot is busy with coder (run-9)' }
    const m = mount(<View route={route} />)
    await waitForDom(() => q('.chat-input') !== null && q('.chat-pick-slot') !== null, 'the composer')
    await typeInto(q<HTMLTextAreaElement>('.chat-input')!, 'wait for slot')
    await click(q('.chat-send'))
    await waitForDom(
      () => q('.chat-status')?.textContent?.includes('the code slot is busy with coder (run-9)') ?? false,
      'the queued status line with reason',
    )
    expect(q('.chat-status')!.textContent).toContain('Waiting: the code slot is busy with coder (run-9). Waited')
    m.unmount()
  })

  test('test_queued_run_refreshes_queue_reason_when_blocker_changes', async () => {
    state.startAs = { state: 'queued', queue_reason: 'the code slot is busy with coder (run-9)' }
    let treeCalls = 0
    const baseFetch = globalThis.fetch
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
        const pathname = new URL(url, 'http://x').pathname
        if ((init?.method ?? 'GET') === 'GET' && /^\/api\/runs\/[^/]+\/tree$/.test(pathname)) {
          treeCalls += 1
          const res = await baseFetch(url, init)
          const data = (await res.json()) as Record<string, unknown>
          const reason =
            treeCalls === 1
              ? 'the code slot is busy with coder (run-9)'
              : 'the code slot is busy with reviewer (run-10)'
          return new Response(JSON.stringify({ ...data, state: 'queued', queue_reason: reason }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          })
        }
        return baseFetch(url, init)
      }),
    )
    const m = mount(<View route={route} />)
    await waitForDom(() => q('.chat-input') !== null && q('.chat-pick-slot') !== null, 'the composer')
    await typeInto(q<HTMLTextAreaElement>('.chat-input')!, 'wait for slot')
    await click(q('.chat-send'))
    await waitForDom(
      () => q('.chat-status')?.textContent?.includes('the code slot is busy with coder (run-9)') ?? false,
      'the initial blocker',
    )
    await act(async () => {
      await new Promise((r) => setTimeout(r, 2200))
    })
    await waitForDom(
      () => q('.chat-status')?.textContent?.includes('the code slot is busy with reviewer (run-10)') ?? false,
      'the refreshed blocker',
    )
    expect(treeCalls).toBeGreaterThanOrEqual(2)
    m.unmount()
  })
})
