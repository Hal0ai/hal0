// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import type { Agent, Install } from '../../../api/v2/types'
import { Installs } from '../Installs'
import { COPY } from '../copy'

const T = '2026-12-08T09:00:00Z'
const AGENT: Agent = {
  name: 'claude-code',
  kind: 'claude-code',
  created_at: T,
  grants: { slots: [], default_slot: '', shared: 'read', private_read: true, private_write: true, tools: [], may_run: [] },
}

const inst = (over: Partial<Install>): Install => ({
  id: 'i1',
  agent: 'claude-code',
  label: 'laptop',
  created_at: T,
  last_seen: new Date().toISOString(),
  revoked_at: null,
  memory_mode: 'hooks',
  via: 'signin',
  has_model_key: false,
  fingerprint: '3c9e',
  headless: false,
  ...over,
})

const ROWS = [
  inst({}),
  inst({ id: 'i2', label: 'server', via: 'key', memory_mode: 'tools-only', has_model_key: true, fingerprint: 'b71a' }),
  inst({ id: 'i3', label: 'old', revoked_at: T }),
]

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const all = (sel: string) => [...document.querySelectorAll<HTMLElement>(sel)]
const click = async (el: Element | null | undefined) => {
  if (!el) throw new Error('click: no element')
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })
const row = (label: string) =>
  all('.u-list[data-list="installs"] .u-list-row:not(.u-list-head)').find((r) => r.querySelector('[data-col="name"]')?.textContent?.trim() === label)!
const button = (root: ParentNode, text: string) => [...root.querySelectorAll('button')].find((b) => b.textContent?.trim() === text)

const calls: { url: string; method: string }[] = []
const stub = (revokeStatus = 200) => {
  calls.length = 0
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      calls.push({ url, method })
      if (method === 'POST' && url.endsWith('/rotate')) return Promise.resolve(json({ key: 'h0k_new', warning: 'shown once' }))
      if (method === 'POST' && url.endsWith('/revoke')) {
        return Promise.resolve(revokeStatus === 200 ? json({ ...ROWS[0], revoked_at: T }) : json({ detail: 'nope' }, revokeStatus))
      }
      if (url.includes('/installs')) return Promise.resolve(json({ installs: ROWS }))
      return Promise.resolve(json({}))
    }),
  )
}

const open = async () => {
  stub()
  const m = mount(<Installs agent={AGENT} baseUrl="https://box" />)
  await settle()
  return m
}

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('the installs rows', () => {
  test('test_columns_in_order_and_state_first', async () => {
    const m = await open()
    const cols = all('.u-list[data-list="installs"] .u-list-head [data-col]').map((c) => c.getAttribute('data-col'))
    expect(cols).toEqual(['state', 'name', 'via', 'memory', 'modelkey', 'seen', 'actions'])
    m.unmount()
  })

  test('test_no_state_word_visible', async () => {
    const m = await open()
    const text = document.querySelector('.u-list[data-list="installs"]')!.textContent ?? ''
    for (const w of [COPY.state.active, COPY.state.revoked, COPY.state.stale]) expect(text).not.toContain(w)
    expect(row('laptop').querySelector('.u-mark')?.getAttribute('data-tip')).toBe(COPY.state.active)
    expect(row('old').querySelector('.u-mark')?.getAttribute('data-tip')).toBe(COPY.state.revoked)
    m.unmount()
  })

  test('test_fingerprint_only_in_tip', async () => {
    const m = await open()
    expect(document.querySelector('.u-list[data-list="installs"]')!.textContent).not.toContain('3c9e')
    expect(row('laptop').querySelector('[data-col="name"] [data-tip]')?.getAttribute('data-tip')).toContain('3c9e')
    m.unmount()
  })

  test('test_revoked_row_offers_sign_in_again_only', async () => {
    const m = await open()
    const labels = [...row('old').querySelectorAll('button')].map((b) => b.textContent?.trim())
    expect(labels).toEqual([COPY.action.signInAgain])
    m.unmount()
  })

  test('test_tools_only_row_offers_turn_on', async () => {
    const m = await open()
    expect(button(row('server'), COPY.action.turnOn)).toBeTruthy()
    expect(button(row('laptop'), COPY.action.turnOn)).toBeUndefined()
    m.unmount()
  })

  test('test_model_key_tip_says_it_is_revoked_with_the_row', async () => {
    const m = await open()
    const tip = row('server').querySelector('[data-col="modelkey"] [data-tip]')?.getAttribute('data-tip')
    expect(tip).toBe(COPY.tip.modelKey)
    expect(tip).toContain('revoked with this row')
    m.unmount()
  })
})

describe('revoking', () => {
  test('test_revoke_confirms_and_names_the_install', async () => {
    const m = await open()
    await click(button(row('laptop'), 'Revoke'))
    expect(document.body.textContent).toContain('Revoke laptop')
    expect(calls.some((c) => c.url.endsWith('/revoke'))).toBe(false)
    m.unmount()
  })

  test('test_revoke_twice_sends_one_request', async () => {
    const m = await open()
    await click(button(row('laptop'), 'Revoke'))
    const modal = document.querySelector('.u-modal')!
    const confirm = button(modal, COPY.action.revoke)!
    await act(async () => {
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    })
    await settle()
    expect(calls.filter((c) => c.url.endsWith('/revoke')).length).toBe(1)
    m.unmount()
  })

  test('test_revoke_failure_keeps_row_active', async () => {
    stub(500)
    const m = mount(<Installs agent={AGENT} baseUrl="https://box" />)
    await settle()
    await click(button(row('laptop'), 'Revoke'))
    await click(button(document.querySelector('.u-modal')!, COPY.action.revoke))
    await settle()
    expect(row('laptop').querySelector('.u-mark')?.getAttribute('data-tip')).toBe(COPY.state.active)
    expect(button(row('laptop'), 'Revoke')).toBeTruthy()
    m.unmount()
  })
})

describe('rotating', () => {
  test('test_rotate_asks_first_and_sends_nothing_until_confirmed', async () => {
    const m = await open()
    await click(button(row('laptop'), COPY.action.rotate))
    const modal = document.querySelector('.u-modal')!
    expect(modal.textContent).toContain('Rotate the key of laptop?')
    expect(modal.textContent).toContain('The old key cannot be brought back')
    expect(calls.some((c) => c.url.endsWith('/rotate'))).toBe(false)
    await click(button(modal, COPY.action.cancel))
    expect(calls.some((c) => c.url.endsWith('/rotate'))).toBe(false)
    await click(button(row('laptop'), COPY.action.rotate))
    await click(button(document.querySelector('.u-modal')!, COPY.action.rotateKey))
    await settle()
    expect(calls.filter((c) => c.url.endsWith('/rotate')).length).toBe(1)
    m.unmount()
  })
})

describe('a Hermes profile installs', () => {
  test('test_hermes_profile_shows_this_box_row_when_plugin_health_is_missing', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) =>
        Promise.resolve(url.includes('/installs') ? json({ installs: [] }) : json({ error: { code: 'not_found' } }, 404)),
      ),
    )
    const hermes: Agent = { ...AGENT, name: 'hermes', kind: 'hermes-profile' }
    const m = mount(<Installs agent={hermes} baseUrl="https://box" />)
    await settle()
    const rows = all('.u-list[data-list="installs"] .u-list-row:not(.u-list-head)')
    expect(rows.length).toBe(1)
    expect(rows[0].textContent).toContain(String(COPY.label.thisBox))
    expect(rows[0].querySelector('[data-tip]')?.getAttribute('data-tip')).toBe(String(COPY.state.noReport))
    expect(button(document.body, String(COPY.action.add))).toBeUndefined()
    m.unmount()
  })
})
