// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { IMAGE_STATUS } from '../../../mocks/v2/image'
import { COPY } from '../copy'
import { GenerateTab } from '../GenerateTab'
import { ImageView } from '../ImageView'
import { stubImage } from './helpers'

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})
const gate = (state: string) => ({ ...IMAGE_STATUS, gate: { state, version_seen: null } })
const mountImage = async (status: unknown) => {
  restore.push(stubImage({ 'GET /api/comfyui/status': status }))
  const m = mount(<ImageView route={{ area: 'image', tab: 'monitor', params: {} }} />)
  await waitForDom(() => m.all('.u-kv-row').length > 0, 'the engine card')
  return m
}

describe('GPU gate state', () => {
  test('no credential shows the blocked banner with the fix in its tip', async () => {
    const m = await mountImage(gate('no_credential'))
    const b = m.q('.u-banner-err')
    expect(b?.textContent).toBe(COPY.text.gateBlocked)
    const tip = b?.querySelector('[data-tip]')?.getAttribute('data-tip') ?? ''
    expect(tip).toContain('ADR-0040')
    expect(tip).toContain('HAL0_COMFYUI_GATE_FAIL_OPEN=1')
  })
  test('a current gate shows no banner', async () => {
    const m = await mountImage(gate('current'))
    expect(m.all('.u-banner-err').length).toBe(0)
  })
  test('an older backend without the field shows no banner', async () => {
    const { gate: _g, ...old } = IMAGE_STATUS
    const m = await mountImage(old)
    expect(m.all('.u-banner-err').length).toBe(0)
  })
})

describe('GPU gate refusal and stale gate', () => {
  test('a stale gate shows a warn banner with a restart action', async () => {
    const m = await mountImage(gate('stale'))
    const b = m.q('.u-banner-warn')
    expect(b?.textContent).toContain(COPY.text.gateStale)
    expect(b?.querySelector('[data-tip]')?.getAttribute('data-tip')).toBe(COPY.tip.gateStale)
    expect(Array.from(b?.querySelectorAll('button') ?? []).some((x) => x.textContent === COPY.action.restart)).toBe(true)
  })
  test('the Generate tab shows the status refusal reason', async () => {
    restore.push(stubImage({ 'GET /api/comfyui/status': { ...IMAGE_STATUS, gate_refusal: { at: 1796800000, reason: 'GPU slots are busy' } } }))
    const m = mount(<GenerateTab />)
    await waitForDom(() => m.all('.u-banner-warn').length > 0, 'the refusal banner')
    expect(m.q('.u-banner-warn')?.textContent).toContain(`${COPY.text.gateRefused}`)
    expect(m.q('.u-banner-warn')?.textContent).toContain('GPU slots are busy')
    m.unmount()
  })
  test('a render the gate refused shows the reason, not the generic failure', async () => {
    const undo = stubImage()
    const inner = globalThis.fetch
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
      if (raw.split('?')[0] === '/v1/images/generations') {
        return new Response(JSON.stringify({ error: { code: 'image.gate_refused', message: 'LLM slots hold the GPU' } }), { status: 503, headers: { 'Content-Type': 'application/json' } })
      }
      return inner(input, init)
    }) as typeof globalThis.fetch
    restore.push(() => {
      globalThis.fetch = inner
      undo()
    })
    const m = mount(<GenerateTab />)
    await waitForDom(() => m.container.querySelector('[aria-label="Prompt"]') !== null, 'the form')
    const input = m.q('input[aria-label="Prompt"]') as HTMLInputElement
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'a cat')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      ;(Array.from(m.all('button')).find((b) => b.textContent === 'Generate') as HTMLButtonElement).click()
      await new Promise((r) => setTimeout(r, 50))
    })
    expect(m.q('.u-banner-warn')?.textContent).toContain('LLM slots hold the GPU')
    m.unmount()
  })
})
