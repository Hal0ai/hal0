// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { IMAGE_STATUS } from '../../../mocks/v2/image'
import { COPY } from '../copy'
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
