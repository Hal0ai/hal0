// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { ServiceSection } from '../ServiceSection'
import { reasonLabel, phaseWord } from '../phase'
import { useToastStore } from '../../../ui/toastStore'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

function serve(overview: unknown) {
  const f = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const path = new URL(String(input), 'http://box.example').pathname
    const method = String(init?.method ?? 'GET')
    const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { 'Content-Type': 'application/json' } })
    if (path.endsWith('/overview')) return json(overview)
    if (path.endsWith('/command-approvals')) return json({ mode: 'manual', effective: 'manual', allowed: ['smart', 'manual'], in_sync: false, rendered: 'smart' })
    if (path.endsWith('/personas')) return json({ active: 'default', personas: [] })
    if (path.endsWith('/personas/default')) return json(method === 'PUT' ? { ok: true } : { id: 'default', system_prompt: 'Be brief.' })
    return json({})
  })
  vi.stubGlobal('fetch', f)
  return f
}
afterEach(() => vi.unstubAllGlobals())

describe('hermes status', () => {
  test('test_words_and_labels', () => {
    expect(phaseWord('serving').word).toBe('serving')
    expect(phaseWord('down').tone).toBe('err')
    expect(reasonLabel('approvals_drift')).toBe('approvals out of sync')
    expect(reasonLabel('some_new_reason')).toBe('some new reason')
  })

  test('test_degraded_reasons_show_top_three_then_count_and_resync_offers_the_mode', async () => {
    const reasons = ['gateway_down', 'approvals_drift', 'provision_failed', 'doctor_drift', 'api_unhealthy'].map((reason) => ({
      reason,
      fix: reason === 'gateway_down' ? 'restart_gateway' : reason === 'approvals_drift' ? 'resync_approvals' : null,
    }))
    const f = serve({ installed: true, phase: 'degraded', degraded: reasons, approvals: { pending: 2 } })
    const m = mount(<ServiceSection />)
    await settle()
    expect(m.all('.agents-reason').length).toBe(3)
    expect(document.body.textContent).toContain('+2 more')
    const resync = m.all('button').find((b) => b.textContent === 'Re-sync') as HTMLElement
    expect(resync.getAttribute('data-tip') ?? resync.title).toContain('manual')
    expect(document.body.textContent).toContain('inbox · 2')
    await act(async () => { resync.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    await settle()
    const put = f.mock.calls.find((c) => c[1]?.method === 'PUT' && String(c[0]).endsWith('/command-approvals'))
    expect(JSON.parse(String(put?.[1]?.body))).toEqual({ mode: 'manual' })
    m.unmount()
  })

  test('test_not_installed_shows_pin_and_copyable_command', async () => {
    serve({ installed: false, phase: 'not_installed', degraded: [], pin: { ref: 'v9' }, commands: { install: 'sudo hal0 agent install hermes' } })
    const m = mount(<ServiceSection />)
    await settle()
    expect(document.body.textContent).toContain('Installs v9')
    expect(document.querySelector('[data-testid="agent-action-copy-install"]')?.textContent).toContain('sudo hal0 agent install hermes')
    m.unmount()
  })

  test('test_chips_show_approvals_mode_and_terminal_state', async () => {
    serve({ installed: true, phase: 'serving', degraded: [], approvals: { effective: 'smart', pending: 0 }, provision: { terminal_tool: 'on' } })
    const m = mount(<ServiceSection />)
    await settle()
    expect(document.body.textContent).toContain('approvals · smart')
    expect(document.body.textContent).toContain('terminal · on')
    expect(document.body.textContent).not.toContain('persona')
    m.unmount()
  })

  test('test_drift_line_has_resync_that_reapplies_the_mode', async () => {
    const f = serve({ installed: true, phase: 'serving', degraded: [] })
    const m = mount(<ServiceSection />)
    await settle()
    expect(document.body.textContent).toContain('config.yaml says "smart", not "manual"')
    const resync = m.all('button').find((b) => b.textContent === 'Re-sync') as HTMLElement
    await act(async () => { resync.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    await settle()
    const put = f.mock.calls.find((c) => c[1]?.method === 'PUT' && String(c[0]).endsWith('/command-approvals'))
    expect(JSON.parse(String(put?.[1]?.body))).toEqual({ mode: 'manual' })
    m.unmount()
  })

  test('test_a_failed_action_toasts_in_its_own_words', async () => {
    useToastStore.setState({ items: [] })
    const f = vi.fn(async (input: unknown, init?: { method?: string }) => {
      const path = new URL(String(input), 'http://box.example').pathname
      const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { 'Content-Type': 'application/json' } })
      if (init?.method === 'POST' && path.endsWith('/gateway/restart')) return json({ detail: 'no unit' }, 500)
      if (path.endsWith('/overview')) return json({ installed: true, phase: 'serving', degraded: [] })
      return json({})
    })
    vi.stubGlobal('fetch', f)
    const m = mount(<ServiceSection />)
    await settle()
    const btn = m.all('button').find((b) => (b.getAttribute('aria-label') ?? '').includes('gateway')) as HTMLElement
    await act(async () => { btn.dispatchEvent(new MouseEvent('click', { bubbles: true })) })
    await settle()
    expect(useToastStore.getState().items.some((t) => t.text.startsWith('Gateway restart failed: '))).toBe(true)
    m.unmount()
  })
})
