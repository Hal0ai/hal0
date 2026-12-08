// @vitest-environment happy-dom
// Chat with no agent to talk to: the list failed to load, or the box has none.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mount } from '../../../test/mount'
import { stubEventSource } from '../../activity/__tests__/helpers'
import { resetKeptChats } from '../ChatView'
import { resetProjectMeta } from '../projectMeta'
import { resetPrefs } from '../sessionPrefs'
import { View } from '../index'

let restoreSse = () => {}
let failAgents = false
let state = mockState('empty')
const route = { area: 'chat', params: {} } as const

beforeEach(() => {
  state = mockState('empty')
  failAgents = false
  restoreSse = stubEventSource().restore
  resetKeptChats()
  resetProjectMeta()
  resetPrefs()
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      if (failAgents && new URL(url, 'http://x').pathname === '/api/identity/agents') {
        return Promise.resolve(new Response(JSON.stringify({ error: { message: 'The box did not answer.' } }), { status: 500, headers: { 'content-type': 'application/json' } }))
      }
      const reply = resolveMock(method, url, null, state)
      return Promise.resolve(new Response(JSON.stringify(reply?.body ?? {}), { status: reply?.status ?? 404, headers: { 'content-type': 'application/json' } }))
    }),
  )
})
afterEach(() => {
  restoreSse()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

const settle = () => act(async () => void (await new Promise((r) => setTimeout(r, 60))))

describe('chat with no agent', () => {
  test('test_no_agent_offers_to_add_one', async () => {
    const m = mount(<View route={route} />)
    await settle()
    const home = document.querySelector('.chat-home[data-state="empty"]')
    expect(home?.textContent).toContain('No agent yet')
    expect(home?.querySelector('button')?.textContent).toBe('Add an agent')
    m.unmount()
  })

  test('test_agents_failing_shows_the_reason_and_a_retry_that_refetches', async () => {
    failAgents = true
    const m = mount(<View route={route} />)
    await settle()
    const failed = document.querySelector('.chat-home[data-state="failed"]') as HTMLElement
    expect(failed.textContent).toContain('The agents did not load')
    failAgents = false
    state.agents = mockState().agents
    const retry = [...failed.querySelectorAll('button')].find((b) => b.textContent === 'Retry') as HTMLButtonElement
    await act(async () => {
      retry.dispatchEvent(new MouseEvent('click', { bubbles: true }))
      await new Promise((r) => setTimeout(r, 80))
    })
    expect(document.querySelector('.chat-home[data-state="failed"]')).toBeNull()
    expect(document.querySelector('.chat-hero')?.textContent).toContain('What should')
    m.unmount()
  })
})

describe('reach from the page', () => {
  test('test_header_reach_button_opens_the_drawer_with_switch_rows_for_tools_and_agents', async () => {
    state = mockState()
    const m = mount(<View route={route} />)
    await settle()
    const btn = document.querySelector('.chat-reachbtn') as HTMLButtonElement
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('click', { bubbles: true }))
      await new Promise((r) => setTimeout(r, 20))
    })
    const drawer = document.querySelector('.u-drawer') as HTMLElement
    expect(drawer.querySelectorAll('[data-tool] button[role="switch"]').length).toBeGreaterThan(0)
    expect(drawer.querySelectorAll('.chat-reach-sec').length).toBe(5)
    m.unmount()
  })
})
