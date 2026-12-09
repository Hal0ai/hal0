// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { ServiceSection } from '../ServiceSection'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })
const click = (el: HTMLElement) => act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })

function serve() {
  const s = mockState()
  const f = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : null
    const hit = resolveMock(String(init?.method ?? 'GET'), url.pathname, body, s)
    return new Response(JSON.stringify(hit ? hit.body : {}), { status: hit ? hit.status : 404, headers: { 'Content-Type': 'application/json' } })
  })
  vi.stubGlobal('fetch', f)
  return f
}
const btn = (label: string) => [...document.querySelectorAll<HTMLElement>('button')].find((b) => b.textContent === label) as HTMLElement
const posts = (f: ReturnType<typeof serve>) => f.mock.calls.filter((c) => c[1]?.method === 'POST').map((c) => String(c[0]))
const puts = (f: ReturnType<typeof serve>) => f.mock.calls.filter((c) => c[1]?.method === 'PUT')

afterEach(() => vi.unstubAllGlobals())

describe('hermes service section', () => {
  test('test_restart_gateway_and_repair_post_their_routes', async () => {
    const f = serve()
    const m = mount(<ServiceSection />)
    await settle()
    for (const label of [COPY.tip.restartHermes, COPY.tip.restartGateway, COPY.tip.repairHermes]) {
      await click(m.all('button').find((b) => b.getAttribute('aria-label') === label) as HTMLElement)
      await settle()
    }
    expect(posts(f)).toEqual(['/api/agents/hermes/restart', '/api/agents/hermes/gateway/restart', '/api/agents/hermes/repair'])
    m.unmount()
  })

  test('test_loosening_approvals_asks_first_and_tightening_does_not', async () => {
    const f = serve()
    const m = mount(<ServiceSection />)
    await settle()
    const radio = (mode: string) => m.all('.u-seg button').find((b) => b.textContent?.toLowerCase() === mode) as HTMLElement
    expect(radio('manual').getAttribute('aria-pressed')).toBe('true')
    expect(radio('smart').getAttribute('aria-pressed')).toBe('false')
    expect(m.text()).toContain('Now: manual')
    await click(radio('smart'))
    await settle()
    expect(puts(f)).toHaveLength(0)
    await click(btn(COPY.action.keepApprovals))
    await settle()
    expect(puts(f)).toHaveLength(0)
    await click(radio('smart'))
    await settle()
    await click(btn(COPY.action.confirmLoosen))
    await settle()
    expect(puts(f)).toHaveLength(1)
    expect(JSON.parse(String(puts(f)[0][1]?.body))).toEqual({ mode: 'smart' })
    await settle()
    await click(radio('manual'))
    await settle()
    expect(puts(f)).toHaveLength(2)
    m.unmount()
  })
})
